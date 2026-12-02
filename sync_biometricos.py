# -*- coding: utf-8 -*-
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import re

import pandas as pd

from db import get_conn


def normalizar_pin(pin_raw: str) -> str:
    """Limpia espacios y quita ceros a la izquierda en PINs numéricos."""
    clean = str(pin_raw or "").strip()
    if clean.isdigit():
        stripped = clean.lstrip("0")
        return stripped if stripped else "0"
    return clean


def es_cedula_valida_o_pin_real(pin_norm: str) -> bool:
    """
    Filtra IDs correlativos cortos de prueba (ej. 1..999) frente a cédulas reales
    (9 o 10 dígitos numéricos tras quitar o mantener el cero inicial).
    """
    return pin_norm.isdigit() and 9 <= len(pin_norm) <= 10


def limpiar_nombre_zk(nombre_raw: str, pin_fallback: str) -> str:
    """Limpia caracteres corruptos de firmwares ZKTeco; si queda vacío, usa un placeholder."""
    txt = str(nombre_raw or "").strip()
    txt = re.sub(r"[^\w\s\.\-ÁÉÍÓÚÑáéíóúñ]", "", txt).strip()
    if not txt or txt.isdigit():
        return f"SIN NOMBRE ({pin_fallback})"
    return txt.upper()[:60]


def _uid_desde_pin(pin_str: str, usados: set | None = None) -> int:
    """Genera un UID de 16 bits válido (1..65535) para el formato 'H' de pyzk."""
    usados = usados if usados is not None else set()
    digits = "".join(ch for ch in str(pin_str) if ch.isdigit())
    base_uid = ((int(digits) % 65534) + 1) if digits else 1
    uid_candidato = base_uid
    intentos = 0
    while uid_candidato in usados and intentos < 65534:
        uid_candidato = (uid_candidato % 65534) + 1
        intentos += 1
    usados.add(uid_candidato)
    return uid_candidato


def _asegurar_tabla_plantillas(cur) -> None:
    """Crea la tabla de respaldo de plantillas biométricas si aún no existe."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS plantillas_biometricas (
            id SERIAL PRIMARY KEY,
            pin_empleado VARCHAR(32) NOT NULL,
            tipo_biometria VARCHAR(20) NOT NULL,
            indice_dato INTEGER NOT NULL DEFAULT 0,
            plantilla_b64 TEXT NOT NULL,
            firmware_origen VARCHAR(80),
            sn_origen VARCHAR(64),
            actualizado_en TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (pin_empleado, tipo_biometria, indice_dato)
        );
        """
    )
    cur.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_plantillas_bio_pin
        ON plantillas_biometricas (pin_empleado);
        """
    )


def _interpretar_capacidades_firmware(firmware_str: str | None) -> dict:
    """Determina qué métodos biométricos aplican según el firmware registrado del reloj."""
    fw = str(firmware_str or "").strip().upper()
    permite_rostro = any(k in fw for k in ("FACE", "ROSTRO", "AI", "PRO", "SPEED", "FACIAL"))
    permite_huella = "SOLO_ROSTRO" not in fw and "FACE_ONLY" not in fw
    return {
        "firmware": fw or "NO_ESPECIFICADO",
        "permite_huella": permite_huella,
        "permite_rostro": permite_rostro,
    }


def _extraer_plantillas_zk(conn_zk, fw_caps: dict) -> list[dict]:
    """Extrae plantillas del reloj filtrando según el firmware registrado."""
    if not hasattr(conn_zk, "get_templates"):
        return []
    if not fw_caps["permite_huella"] and not fw_caps["permite_rostro"]:
        return []

    try:
        raw_tpls = conn_zk.get_templates() or []
    except Exception:
        return []

    uid_a_pin = {}
    try:
        for u in conn_zk.get_users() or []:
            u_uid = int(getattr(u, "uid", 0) or 0)
            u_pin = normalizar_pin(getattr(u, "user_id", "") or "")
            if u_uid and u_pin:
                uid_a_pin[u_uid] = u_pin
    except Exception:
        pass

    salida = []
    for tpl in raw_tpls:
        uid_val = int(getattr(tpl, "uid", 0) or 0)
        pin_norm = uid_a_pin.get(uid_val) or normalizar_pin(getattr(tpl, "user_id", "") or "")
        if not pin_norm or pin_norm == "0":
            continue

        raw_blob = getattr(tpl, "template", None)
        if not raw_blob:
            continue

        if isinstance(raw_blob, (bytes, bytearray, memoryview)):
            b64_str = base64.b64encode(bytes(raw_blob)).decode("ascii")
        else:
            b64_str = str(raw_blob).strip()

        if not b64_str:
            continue

        fid = int(getattr(tpl, "fid", getattr(tpl, "finger_id", 0)) or 0)
        tipo_raw = str(getattr(tpl, "type", getattr(tpl, "bio_type", "")) or "").upper()
        es_rostro = "FACE" in tipo_raw or "ROSTRO" in tipo_raw or fid >= 10
        tipo_bio = "ROSTRO" if es_rostro else "HUELLA"

        if es_rostro and not fw_caps["permite_rostro"]:
            continue
        if not es_rostro and not fw_caps["permite_huella"]:
            continue

        salida.append(
            {
                "pin_empleado": pin_norm,
                "tipo_biometria": tipo_bio,
                "indice_dato": fid,
                "plantilla_b64": b64_str,
            }
        )

    return salida


def _leer_dispositivo_zk(dev: dict, timeout: int = 6, incluir_plantillas: bool = False) -> dict:
    """Conecta a un reloj ZKTeco y extrae sus usuarios, marcaciones y opcionalmente plantillas."""
    from zk import ZK

    sn = dev["sn"]
    ip = str(dev["ip_address"]).strip()
    port = int(dev.get("port") or 4370)
    fw_caps = _interpretar_capacidades_firmware(dev.get("firmware"))

    resultado = {
        "sn": sn,
        "nombre": dev["nombre"],
        "ip": ip,
        "port": port,
        "empacadora_id": int(dev["empacadora_id"]),
        "area_fisica": str(dev["rol"]).strip().upper(),
        "firmware": fw_caps["firmware"],
        "ok": False,
        "error": None,
        "usuarios": [],
        "marcaciones": [],
        "plantillas": [],
    }

    zk = ZK(ip, port=port, timeout=timeout)
    conn_zk = None
    try:
        conn_zk = zk.connect()
        raw_users = conn_zk.get_users() or []
        raw_att = conn_zk.get_attendance() or []

        for u in raw_users:
            resultado["usuarios"].append(
                {
                    "uid": int(getattr(u, "uid", 0) or 0),
                    "user_id": str(getattr(u, "user_id", "") or "").strip(),
                    "name": str(getattr(u, "name", "") or "").strip(),
                }
            )

        for a in raw_att:
            ts = getattr(a, "timestamp", None)
            if ts:
                resultado["marcaciones"].append(
                    {
                        "user_id": str(getattr(a, "user_id", "") or "").strip(),
                        "fecha_hora": ts.strftime("%Y-%m-%d %H:%M:%S"),
                        "status": int(getattr(a, "status", 1) or 1),
                    }
                )

        if incluir_plantillas:
            resultado["plantillas"] = _extraer_plantillas_zk(conn_zk, fw_caps)

        resultado["ok"] = True
    except Exception as ex:
        resultado["error"] = str(ex)
    finally:
        if conn_zk:
            try:
                conn_zk.disconnect()
            except Exception:
                pass

    return resultado


def _enviar_empleados_a_un_reloj_zk(
    dev: dict,
    empleados_df: pd.DataFrame,
    plantillas_por_pin: dict[str, list[tuple[str, int, str]]] | None = None,
    timeout: int = 6,
) -> dict:
    """Sube o actualiza empleados autorizados (y plantillas compatibles según firmware) en un reloj PULL."""
    from zk import ZK

    sn = dev["sn"]
    ip = str(dev["ip_address"]).strip()
    port = int(dev.get("port") or 4370)
    area = str(dev["rol"]).strip().upper()
    fw_caps = _interpretar_capacidades_firmware(dev.get("firmware"))

    res = {
        "sn": sn,
        "dispositivo": dev["nombre"],
        "ip": ip,
        "area": area,
        "firmware": fw_caps["firmware"],
        "ok": False,
        "enviados": 0,
        "plantillas_enviadas": 0,
        "errores": [],
    }

    zk = ZK(ip, port=port, timeout=timeout)
    conn_zk = None
    try:
        conn_zk = zk.connect()
        uid_por_pin = {}
        uids_en_uso = set()
        try:
            for u in conn_zk.get_users() or []:
                u_uid = int(getattr(u, "uid", 0) or 0)
                u_pin = normalizar_pin(getattr(u, "user_id", "") or "")
                if 1 <= u_uid <= 65535:
                    uids_en_uso.add(u_uid)
                    if u_pin:
                        uid_por_pin[u_pin] = u_uid
        except Exception:
            pass

        for _, emp in empleados_df.iterrows():
            pin_raw = str(emp["pin"]).strip()
            pin_zk = normalizar_pin(pin_raw)
            nombre_str = str(emp["nombres"]).strip()[:24]
            try:
                uid_asig = uid_por_pin.get(pin_zk) or _uid_desde_pin(pin_zk, uids_en_uso)
                conn_zk.set_user(
                    uid=uid_asig,
                    name=nombre_str,
                    privilege=0,
                    password="",
                    card=0,
                    user_id=pin_zk,
                )
                res["enviados"] += 1

                if plantillas_por_pin and hasattr(conn_zk, "set_template"):
                    for tipo_bio, idx_dato, b64_str in plantillas_por_pin.get(pin_zk, []):
                        if tipo_bio == "ROSTRO" and not fw_caps["permite_rostro"]:
                            continue
                        if tipo_bio == "HUELLA" and not fw_caps["permite_huella"]:
                            continue
                        try:
                            raw_bytes = base64.b64decode(b64_str.encode("ascii"))
                            conn_zk.set_template(uid=uid_asig, fid=int(idx_dato), template=raw_bytes)
                            res["plantillas_enviadas"] += 1
                        except Exception as ex_t:
                            res["errores"].append(f"Plantilla PIN {pin_raw} ({tipo_bio}): {ex_t}")
            except Exception as ex_u:
                res["errores"].append(f"PIN {pin_raw}: {ex_u}")

        res["ok"] = len(res["errores"]) == 0
    except Exception as ex_c:
        res["errores"].append(str(ex_c))
    finally:
        if conn_zk:
            try:
                conn_zk.disconnect()
            except Exception:
                pass

    return res


def _procesar_lote_dispositivos(
    dispositivos: list[dict],
    solo_cedulas_reales: bool = True,
    incluir_plantillas: bool = False,
    max_workers: int = 6,
    timeout_por_reloj: int = 6,
) -> dict:
    """Núcleo compartido para descargar usuarios/marcaciones (y opcionalmente plantillas) hacia PostgreSQL."""
    conn = get_conn()
    cur = conn.cursor()

    resumen = {
        "total_dispositivos": len(dispositivos),
        "dispositivos_ok": 0,
        "dispositivos_falla": 0,
        "empleados_nuevos": 0,
        "permisos_agregados": 0,
        "marcaciones_nuevas": 0,
        "plantillas_guardadas": 0,
        "ids_cortos_omitidos": 0,
        "detalle_dispositivos": [],
    }

    if not dispositivos:
        cur.close()
        conn.close()
        return resumen

    try:
        if incluir_plantillas:
            _asegurar_tabla_plantillas(cur)

        cur.execute("SELECT pin, nombres FROM empleados;")
        mapa_pin_existente = {}
        for pin_db, _nom_db in cur.fetchall():
            p_norm = normalizar_pin(pin_db)
            mapa_pin_existente[p_norm] = str(pin_db).strip()

        lecturas = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_leer_dispositivo_zk, dev, timeout_por_reloj, incluir_plantillas): dev
                for dev in dispositivos
            }
            for future in as_completed(futures):
                lecturas.append(future.result())

        for lec in lecturas:
            sn = lec["sn"]
            hac_id = lec["empacadora_id"]
            area = lec["area_fisica"]
            fw_nom = lec["firmware"]

            if not lec["ok"]:
                resumen["dispositivos_falla"] += 1
                resumen["detalle_dispositivos"].append(
                    {
                        "sn": sn,
                        "dispositivo": lec["nombre"],
                        "ip": lec["ip"],
                        "area": area,
                        "firmware": fw_nom,
                        "estado": f"ERROR: {lec['error']}",
                        "usuarios_leidos": 0,
                        "marcaciones_nuevas": 0,
                    }
                )
                continue

            resumen["dispositivos_ok"] += 1
            cur.execute("UPDATE dispositivos SET ultima_conexion = %s WHERE sn = %s;", (datetime.now(), sn))

            for u in lec["usuarios"]:
                pin_norm = normalizar_pin(u["user_id"])
                if not pin_norm or pin_norm == "0":
                    continue

                if solo_cedulas_reales and not es_cedula_valida_o_pin_real(pin_norm):
                    resumen["ids_cortos_omitidos"] += 1
                    continue

                if pin_norm in mapa_pin_existente:
                    pin_maestro = mapa_pin_existente[pin_norm]
                else:
                    pin_maestro = pin_norm
                    nombre_limpio = limpiar_nombre_zk(u["name"], pin_maestro)
                    cur.execute(
                        """
                        INSERT INTO empleados (pin, cedula, nombres, empacadora_id, area, activo)
                        VALUES (%s, %s, %s, %s, %s, TRUE)
                        ON CONFLICT (pin) DO NOTHING;
                        """,
                        (pin_maestro, pin_maestro, nombre_limpio, hac_id, area),
                    )
                    if cur.rowcount > 0:
                        resumen["empleados_nuevos"] += 1
                    mapa_pin_existente[pin_norm] = pin_maestro

                cur.execute(
                    """
                    INSERT INTO empleado_haciendas (pin_empleado, empacadora_id, area_autorizada)
                    VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING;
                    """,
                    (pin_maestro, hac_id, area),
                )
                if cur.rowcount > 0:
                    resumen["permisos_agregados"] += 1

            if incluir_plantillas and lec["plantillas"]:
                for tpl in lec["plantillas"]:
                    pin_t = mapa_pin_existente.get(tpl["pin_empleado"], tpl["pin_empleado"])
                    cur.execute(
                        """
                        INSERT INTO plantillas_biometricas (
                            pin_empleado, tipo_biometria, indice_dato, plantilla_b64, firmware_origen, sn_origen, actualizado_en
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (pin_empleado, tipo_biometria, indice_dato) DO UPDATE SET
                            plantilla_b64 = EXCLUDED.plantilla_b64,
                            firmware_origen = EXCLUDED.firmware_origen,
                            sn_origen = EXCLUDED.sn_origen,
                            actualizado_en = NOW();
                        """,
                        (
                            pin_t,
                            tpl["tipo_biometria"],
                            tpl["indice_dato"],
                            tpl["plantilla_b64"],
                            fw_nom,
                            sn,
                        ),
                    )
                    resumen["plantillas_guardadas"] += 1

            marc_dev_nuevas = 0
            for m in lec["marcaciones"]:
                pin_m_norm = normalizar_pin(m["user_id"])
                if not pin_m_norm:
                    continue

                pin_destino = mapa_pin_existente.get(pin_m_norm, pin_m_norm)
                cur.execute(
                    """
                    INSERT INTO marcaciones (pin_empleado, fecha_hora, sn_dispositivo, estado_verificacion)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT ON CONSTRAINT uq_marcacion_unica DO NOTHING;
                """,
                    (pin_destino, m["fecha_hora"], sn, m["status"]),
                )
                if cur.rowcount > 0:
                    marc_dev_nuevas += 1
                    resumen["marcaciones_nuevas"] += 1

            resumen["detalle_dispositivos"].append(
                {
                    "sn": sn,
                    "dispositivo": lec["nombre"],
                    "ip": lec["ip"],
                    "area": area,
                    "firmware": fw_nom,
                    "estado": "OK",
                    "usuarios_leidos": len(lec["usuarios"]),
                    "marcaciones_nuevas": marc_dev_nuevas,
                }
            )

        conn.commit()
        return resumen
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        cur.close()
        conn.close()


def sincronizar_area_biometricos(
    empacadora_id: int,
    area_fisica: str,
    accion: str = "descargar",
    solo_cedulas_reales: bool = True,
    incluir_plantillas: bool = False,
    max_workers: int = 6,
    timeout_por_reloj: int = 6,
) -> dict:
    """
    Sincronización en bloque por Sucursal + Área:
    - accion='descargar': lee todos los relojes de esa área y guarda marcaciones/permisos en PostgreSQL.
    - accion='enviar': envía los empleados activos con permiso en (empacadora_id, area_fisica) a todos los relojes del área.
    """
    area_norm = " ".join(str(area_fisica or "").strip().upper().split())
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT d.sn, d.nombre, d.ip_address, d.port, d.empacadora_id,
                   UPPER(TRIM(d.rol)) AS rol, COALESCE(d.firmware, '') AS firmware,
                   e.codigo AS cod_emp, e.nombre AS emp_nombre
            FROM dispositivos d
            JOIN empacadoras e ON d.empacadora_id = e.id
            WHERE d.empacadora_id = %s
              AND UPPER(TRIM(d.rol)) = %s
              AND d.ip_address IS NOT NULL
              AND TRIM(d.ip_address) <> ''
            ORDER BY d.nombre ASC;
            """,
            (int(empacadora_id), area_norm),
        )
        cols = [desc[0] for desc in cur.description]
        dispositivos = [dict(zip(cols, row)) for row in cur.fetchall()]

        emps_df = pd.DataFrame(columns=["pin", "nombres"])
        plantillas_por_pin: dict[str, list[tuple[str, int, str]]] = {}

        if accion == "enviar":
            cur.execute(
                """
                SELECT DISTINCT e.pin, e.nombres
                FROM empleados e
                JOIN empleado_haciendas eh ON TRIM(e.pin) = TRIM(eh.pin_empleado)
                WHERE eh.empacadora_id = %s
                  AND UPPER(TRIM(eh.area_autorizada)) = %s
                  AND e.activo = TRUE
                ORDER BY e.nombres ASC;
                """,
                (int(empacadora_id), area_norm),
            )
            e_cols = [desc[0] for desc in cur.description]
            emps_df = pd.DataFrame(cur.fetchall(), columns=e_cols)

            if incluir_plantillas and not emps_df.empty:
                _asegurar_tabla_plantillas(cur)
                pines_norm = [normalizar_pin(p) for p in emps_df["pin"].tolist()]
                cur.execute(
                    """
                    SELECT pin_empleado, tipo_biometria, indice_dato, plantilla_b64
                    FROM plantillas_biometricas
                    WHERE pin_empleado = ANY(%s);
                    """,
                    (pines_norm,),
                )
                for p_emp, t_bio, idx_d, b64_s in cur.fetchall():
                    plantillas_por_pin.setdefault(normalizar_pin(p_emp), []).append(
                        (str(t_bio).upper(), int(idx_d), str(b64_s))
                    )
    finally:
        cur.close()
        conn.close()

    if accion == "enviar":
        if not dispositivos or emps_df.empty:
            return {
                "total_dispositivos": len(dispositivos),
                "dispositivos_ok": 0,
                "dispositivos_falla": len(dispositivos),
                "empleados_autorizados": len(emps_df),
                "detalle": [],
            }

        detalles = []
        ok_cnt = 0
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(
                    _enviar_empleados_a_un_reloj_zk,
                    dev,
                    emps_df,
                    plantillas_por_pin if incluir_plantillas else None,
                    timeout_por_reloj,
                )
                for dev in dispositivos
            ]
            for fut in as_completed(futs):
                r_item = fut.result()
                if r_item["ok"]:
                    ok_cnt += 1
                detalles.append(
                    {
                        "sn": r_item["sn"],
                        "dispositivo": r_item["dispositivo"],
                        "ip": r_item["ip"],
                        "area": r_item["area"],
                        "firmware": r_item["firmware"],
                        "estado": "OK" if r_item["ok"] else f"ERROR: {', '.join(r_item['errores'])}",
                        "empleados_enviados": r_item["enviados"],
                        "plantillas_enviadas": r_item["plantillas_enviadas"],
                    }
                )

        return {
            "total_dispositivos": len(dispositivos),
            "dispositivos_ok": ok_cnt,
            "dispositivos_falla": len(dispositivos) - ok_cnt,
            "empleados_autorizados": len(emps_df),
            "detalle": detalles,
        }

    return _procesar_lote_dispositivos(
        dispositivos=dispositivos,
        solo_cedulas_reales=solo_cedulas_reales,
        incluir_plantillas=incluir_plantillas,
        max_workers=max_workers,
        timeout_por_reloj=timeout_por_reloj,
    )


def obtener_reporte_marcaciones_respaldo(sn_dispositivo: str | None = None) -> pd.DataFrame:
    """Exporta desde PostgreSQL el histórico guardado para consulta o respaldo opcional."""
    conn = get_conn()
    cur = conn.cursor()
    try:
        if sn_dispositivo:
            cur.execute(
                """
                SELECT m.fecha_hora,
                       m.pin_empleado,
                       COALESCE(emp.nombres, '') AS empleado,
                       m.sn_dispositivo,
                       COALESCE(d.nombre, '') AS dispositivo,
                       COALESCE(UPPER(TRIM(d.rol)), '') AS area_fisica,
                       COALESCE(e.nombre, '') AS sucursal,
                       m.estado_verificacion
                FROM marcaciones m
                LEFT JOIN empleados emp ON TRIM(m.pin_empleado) = TRIM(emp.pin)
                LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                LEFT JOIN empacadoras e ON d.empacadora_id = e.id
                WHERE m.sn_dispositivo = %s
                ORDER BY m.fecha_hora DESC;
                """,
                (str(sn_dispositivo).strip(),),
            )
        else:
            cur.execute(
                """
                SELECT m.fecha_hora,
                       m.pin_empleado,
                       COALESCE(emp.nombres, '') AS empleado,
                       m.sn_dispositivo,
                       COALESCE(d.nombre, '') AS dispositivo,
                       COALESCE(UPPER(TRIM(d.rol)), '') AS area_fisica,
                       COALESCE(e.nombre, '') AS sucursal,
                       m.estado_verificacion
                FROM marcaciones m
                LEFT JOIN empleados emp ON TRIM(m.pin_empleado) = TRIM(emp.pin)
                LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                LEFT JOIN empacadoras e ON d.empacadora_id = e.id
                ORDER BY m.fecha_hora DESC;
                """
            )
        cols = [desc[0] for desc in cur.description]
        rows = cur.fetchall()
        return pd.DataFrame(rows, columns=cols)
    finally:
        cur.close()
        conn.close()


def sincronizar_dispositivos_seleccionados(
    sns_seleccionados: list[str],
    solo_cedulas_reales: bool = True,
    incluir_plantillas: bool = False,
    max_workers: int = 6,
    timeout_por_reloj: int = 6,
) -> dict:
    """
    Sincronización selectiva Biométricos marcados -> PostgreSQL:
    Solo lee y sincroniza los `sn` indicados por el usuario.
    """
    sns_limpios = [str(s).strip() for s in (sns_seleccionados or []) if str(s).strip()]
    if not sns_limpios:
        return {
            "total_dispositivos": 0,
            "dispositivos_ok": 0,
            "dispositivos_falla": 0,
            "empleados_nuevos": 0,
            "permisos_agregados": 0,
            "marcaciones_nuevas": 0,
            "plantillas_guardadas": 0,
            "ids_cortos_omitidos": 0,
            "detalle_dispositivos": [],
        }

    conn = get_conn()
    cur = conn.cursor()
    try:
        placeholders = ",".join(["%s"] * len(sns_limpios))
        cur.execute(
            f"""
            SELECT d.sn, d.nombre, d.ip_address, d.port, d.empacadora_id,
                   d.rol, COALESCE(d.firmware, '') AS firmware,
                   e.codigo AS cod_emp, e.nombre AS emp_nombre
            FROM dispositivos d
            JOIN empacadoras e ON d.empacadora_id = e.id
            WHERE d.sn IN ({placeholders})
              AND d.ip_address IS NOT NULL
              AND TRIM(d.ip_address) <> ''
              AND d.rol IS NOT NULL
              AND TRIM(d.rol) <> ''
            ORDER BY e.codigo ASC, d.nombre ASC;
            """,
            tuple(sns_limpios),
        )
        cols = [desc[0] for desc in cur.description]
        dispositivos = [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        cur.close()
        conn.close()

    return _procesar_lote_dispositivos(
        dispositivos=dispositivos,
        solo_cedulas_reales=solo_cedulas_reales,
        incluir_plantillas=incluir_plantillas,
        max_workers=max_workers,
        timeout_por_reloj=timeout_por_reloj,
    )


def sincronizar_todos_los_biometricos(
    solo_cedulas_reales: bool = True,
    incluir_plantillas: bool = False,
    max_workers: int = 8,
    timeout_por_reloj: int = 6,
) -> dict:
    """Sincronización por lotes de todos los biométricos activos -> PostgreSQL."""
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT d.sn, d.nombre, d.ip_address, d.port, d.empacadora_id,
                   d.rol, COALESCE(d.firmware, '') AS firmware,
                   e.codigo AS cod_emp, e.nombre AS emp_nombre
            FROM dispositivos d
            JOIN empacadoras e ON d.empacadora_id = e.id
            WHERE d.ip_address IS NOT NULL
              AND TRIM(d.ip_address) <> ''
              AND d.rol IS NOT NULL
              AND TRIM(d.rol) <> ''
            ORDER BY e.codigo ASC, d.nombre ASC;
            """
        )
        cols = [desc[0] for desc in cur.description]
        dispositivos = [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        cur.close()
        conn.close()

    return _procesar_lote_dispositivos(
        dispositivos=dispositivos,
        solo_cedulas_reales=solo_cedulas_reales,
        incluir_plantillas=incluir_plantillas,
        max_workers=max_workers,
        timeout_por_reloj=timeout_por_reloj,
    )


if __name__ == "__main__":
    print("Iniciando sincronización de biométricos...")
    rep = sincronizar_todos_los_biometricos()
    print(rep)