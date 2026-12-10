# -*- coding: utf-8 -*-
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
import re
import sys

import pandas as pd

_RAIZ_SYNC = Path(__file__).resolve().parent
_VIEWS_DIR = _RAIZ_SYNC / "views"
for _p in (str(_RAIZ_SYNC), str(_VIEWS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from db import get_conn

try:
    from views.empleados_db import obtener_columnas_tabla
    from views.empleados_pin_validaciones import resolver_pin_unico_en_candidatos
except ImportError:
    from empleados_db import obtener_columnas_tabla  # type: ignore[import-not-found]
    from empleados_pin_validaciones import resolver_pin_unico_en_candidatos  # type: ignore[import-not-found]


def normalizar_pin(pin_raw: str) -> str:
    """Limpia espacios y quita ceros a la izquierda en PINs numéricos."""
    clean = str(pin_raw or "").strip()
    if clean.isdigit():
        stripped = clean.lstrip("0")
        return stripped if stripped else "0"
    return clean


def candidatos_cedula_ec(valor: str) -> list[str]:
    """Genera variantes de cédula/PIN (con y sin cero inicial) para cruzar contra BD."""
    limpio = "".join(ch for ch in str(valor or "").strip() if ch.isdigit())
    if not limpio:
        return []
    variantes = {limpio, limpio.lstrip("0")}
    if len(limpio) == 9:
        variantes.add(f"0{limpio}")
    return [v for v in variantes if v]


def resolver_cedula_empleado_bd(
    cur,
    pin_o_cedula: str,
    mapa_manual: dict[str, str] | None = None,
) -> str | None:
    """
    Resuelve un PIN del reloj (incluyendo PINs de prueba mapeados manualmente)
    hacia el `pin` real del empleado en `empleados` (tolerando cédulas con o sin cero inicial).
    """
    clave_raw = str(pin_o_cedula or "").strip()
    clave_norm = normalizar_pin(clave_raw)

    objetivo = clave_raw
    if mapa_manual:
        if clave_raw in mapa_manual:
            objetivo = str(mapa_manual[clave_raw]).strip()
        elif clave_norm in mapa_manual:
            objetivo = str(mapa_manual[clave_norm]).strip()

    candidatos = candidatos_cedula_ec(objetivo)
    if not candidatos:
        return None

    cur.execute(
        """
        SELECT pin
        FROM empleados
        WHERE pin = ANY(%s)
           OR COALESCE(cedula, '') = ANY(%s)
           OR LTRIM(TRIM(pin), '0') = ANY(%s)
           OR LTRIM(TRIM(COALESCE(cedula, '')), '0') = ANY(%s)
        LIMIT 1;
        """,
        (candidatos, candidatos, candidatos, candidatos),
    )
    fila = cur.fetchone()
    return str(fila[0]).strip() if fila and fila[0] else None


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


def _asegurar_cola_push_biometria(cur) -> None:
    """Crea una cola ligera si se requiere despachar biometría a dispositivos PUSH_ADMS."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cola_biometria_push (
            id SERIAL PRIMARY KEY,
            sn_destino VARCHAR(64) NOT NULL,
            pin_empleado VARCHAR(32) NOT NULL,
            nombre_empleado VARCHAR(60),
            tipo_biometria VARCHAR(20) NOT NULL DEFAULT 'HUELLA',
            indice_slot INTEGER NOT NULL DEFAULT 0,
            plantilla_b64 TEXT NOT NULL,
            estado VARCHAR(20) NOT NULL DEFAULT 'PENDIENTE',
            creado_en TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (sn_destino, pin_empleado, tipo_biometria, indice_slot)
        );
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

    uid_a_pin: dict[int, str] = {}
    cedulas_en_reloj: list[str] = []
    try:
        for u in conn_zk.get_users() or []:
            u_uid = int(getattr(u, "uid", 0) or 0)
            u_pin = str(getattr(u, "user_id", "") or "").strip()
            u_norm = normalizar_pin(u_pin)
            if u_uid and u_pin:
                uid_a_pin[u_uid] = u_pin
            if es_cedula_valida_o_pin_real(u_norm) and u_pin not in cedulas_en_reloj:
                cedulas_en_reloj.append(u_pin)
    except Exception:
        pass

    salida = []
    for tpl in raw_tpls:
        uid_val = int(getattr(tpl, "uid", 0) or 0)
        pin_raw = (
            uid_a_pin.get(uid_val)
            or str(getattr(tpl, "user_id", "") or "").strip()
            or (cedulas_en_reloj[0] if len(cedulas_en_reloj) == 1 else "")
        )
        pin_norm = normalizar_pin(pin_raw)
        if not pin_norm or pin_norm == "0" or not es_cedula_valida_o_pin_real(pin_norm):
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


def _guardar_plantilla_biometria_empleados(
    cur,
    pin_resuelto: str,
    tipo_bio: str,
    indice_dato: int,
    b64_str: str,
    sn_origen: str,
) -> None:
    """Guarda o actualiza plantilla_raw (TEXT/Base64) en biometria_empleados respetando índices únicos."""
    if not b64_str or not pin_resuelto:
        return

    cols_bio = obtener_columnas_tabla("biometria_empleados")
    if not cols_bio or "plantilla_raw" not in cols_bio or "pin_empleado" not in cols_bio:
        return

    tipo_norm = str(tipo_bio or "HUELLA").strip().upper()
    slot_int = max(0, int(indice_dato or 0))
    sn_limpio = str(sn_origen or "").strip()

    tiene_tipo = "tipo" in cols_bio
    tiene_tipo_bio = "tipo_biometria" in cols_bio
    tiene_slot = "indice_slot" in cols_bio
    tiene_clave = "clave_biometria" in cols_bio
    tiene_origen = "origen" in cols_bio
    tiene_act = "actualizado_en" in cols_bio
    tiene_sn = "sn" in cols_bio
    tiene_ref = "plantilla_ref" in cols_bio

    condiciones = ["pin_empleado = %s"]
    params_sel: list = [pin_resuelto]

    if tiene_tipo and tiene_tipo_bio:
        condiciones.append(
            "(UPPER(TRIM(COALESCE(tipo, ''))) = %s OR UPPER(TRIM(COALESCE(tipo_biometria, ''))) = %s)"
        )
        params_sel.extend([tipo_norm, tipo_norm])
    elif tiene_tipo:
        condiciones.append("UPPER(TRIM(COALESCE(tipo, ''))) = %s")
        params_sel.append(tipo_norm)
    elif tiene_tipo_bio:
        condiciones.append("UPPER(TRIM(COALESCE(tipo_biometria, ''))) = %s")
        params_sel.append(tipo_norm)

    if tiene_slot:
        condiciones.append("COALESCE(indice_slot, 0) = %s")
        params_sel.append(slot_int)

    cur.execute(
        f"SELECT id FROM biometria_empleados WHERE {' AND '.join(condiciones)} ORDER BY id ASC LIMIT 1;",
        tuple(params_sel),
    )
    fila_existente = cur.fetchone()

    def _aplicar_update(row_id: int) -> None:
        sets = ["plantilla_raw = %s"]
        vals_upd: list = [b64_str]
        if tiene_tipo:
            sets.append("tipo = %s")
            vals_upd.append(tipo_norm)
        if tiene_tipo_bio:
            sets.append("tipo_biometria = %s")
            vals_upd.append(tipo_norm)
        if tiene_ref:
            sets.append("plantilla_ref = %s")
            vals_upd.append(f"PULL_{tipo_norm}_{slot_int}")
        if tiene_origen:
            sets.append("origen = %s")
            vals_upd.append("PULL_PYZK")
        if tiene_act:
            sets.append("actualizado_en = NOW()")
        vals_upd.append(row_id)
        cur.execute(f"UPDATE biometria_empleados SET {', '.join(sets)} WHERE id = %s;", tuple(vals_upd))

    if fila_existente:
        _aplicar_update(int(fila_existente[0]))
        return

    ins_cols = ["pin_empleado", "plantilla_raw"]
    ins_vals: list = [pin_resuelto, b64_str]

    if tiene_tipo:
        ins_cols.append("tipo")
        ins_vals.append(tipo_norm)
    if tiene_tipo_bio:
        ins_cols.append("tipo_biometria")
        ins_vals.append(tipo_norm)
    if tiene_slot:
        ins_cols.append("indice_slot")
        ins_vals.append(slot_int)
    if tiene_sn:
        ins_cols.append("sn")
        ins_vals.append(sn_limpio)
    if tiene_ref:
        ins_cols.append("plantilla_ref")
        ins_vals.append(f"PULL_{tipo_norm}_{slot_int}")
    if tiene_clave:
        ins_cols.append("clave_biometria")
        ins_vals.append(f"{pin_resuelto}:{tipo_norm}:{slot_int}:{sn_limpio}")
    if tiene_origen:
        ins_cols.append("origen")
        ins_vals.append("PULL_PYZK")
    if tiene_act:
        ins_cols.append("actualizado_en")
        ins_vals.append("NOW()")

    placeholders = ", ".join("NOW()" if v == "NOW()" else "%s" for v in ins_vals)
    params_ins = [v for v in ins_vals if v != "NOW()"]

    cur.execute("SAVEPOINT sp_bio_emp;")
    try:
        cur.execute(
            f"INSERT INTO biometria_empleados ({', '.join(ins_cols)}) VALUES ({placeholders});",
            tuple(params_ins),
        )
        cur.execute("RELEASE SAVEPOINT sp_bio_emp;")
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT sp_bio_emp;")
        cur.execute(
            "SELECT id FROM biometria_empleados WHERE pin_empleado = %s ORDER BY id DESC LIMIT 1;",
            (pin_resuelto,),
        )
        fallback_row = cur.fetchone()
        if fallback_row:
            _aplicar_update(int(fallback_row[0]))


def obtener_plantillas_empleado_bd(cur, pin_empleado: str) -> list[dict]:
    """
    Lee todas las plantillas válidas (Base64) de un empleado en PostgreSQL:
    prioriza `biometria_empleados.plantilla_raw` y completa desde `plantillas_biometricas.plantilla_b64`.
    """
    pin_limpio = str(pin_empleado or "").strip()
    pines_candidatos = list(
        {p for p in (pin_limpio, *candidatos_cedula_ec(pin_limpio), normalizar_pin(pin_limpio)) if p}
    )
    if not pines_candidatos:
        return []

    plantillas_por_clave: dict[tuple[str, int], dict] = {}

    cols_bio = obtener_columnas_tabla("biometria_empleados")
    if cols_bio and "plantilla_raw" in cols_bio and "pin_empleado" in cols_bio:
        expr_tipo = (
            "COALESCE(NULLIF(TRIM(tipo_biometria), ''), NULLIF(TRIM(tipo), ''), 'HUELLA')"
            if ("tipo_biometria" in cols_bio and "tipo" in cols_bio)
            else (
                "COALESCE(NULLIF(TRIM(tipo_biometria), ''), 'HUELLA')"
                if "tipo_biometria" in cols_bio
                else (
                    "COALESCE(NULLIF(TRIM(tipo), ''), 'HUELLA')"
                    if "tipo" in cols_bio
                    else "'HUELLA'"
                )
            )
        )
        expr_slot = "COALESCE(indice_slot, 0)" if "indice_slot" in cols_bio else "0"
        expr_order = "id DESC" if "id" in cols_bio else "1"

        cur.execute(
            f"""
            SELECT {expr_tipo}, {expr_slot}, plantilla_raw
            FROM biometria_empleados
            WHERE (pin_empleado = ANY(%s) OR TRIM(pin_empleado) = ANY(%s))
              AND plantilla_raw IS NOT NULL
              AND TRIM(plantilla_raw) <> ''
            ORDER BY {expr_order};
            """,
            (pines_candidatos, pines_candidatos),
        )
        for t_bio, slot_val, b64_raw in cur.fetchall():
            b64_str = str(b64_raw or "").strip()
            if not b64_str:
                continue
            try:
                base64.b64decode(b64_str.encode("ascii"), validate=True)
            except Exception:
                continue
            tipo_norm = str(t_bio or "HUELLA").strip().upper()
            slot_int = max(0, int(slot_val or 0))
            clave = (tipo_norm, slot_int)
            if clave not in plantillas_por_clave:
                plantillas_por_clave[clave] = {
                    "tipo_biometria": tipo_norm,
                    "indice_slot": slot_int,
                    "plantilla_b64": b64_str,
                }

    _asegurar_tabla_plantillas(cur)
    cur.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(tipo_biometria), ''), 'HUELLA'),
               COALESCE(indice_dato, 0),
               plantilla_b64
        FROM plantillas_biometricas
        WHERE (pin_empleado = ANY(%s) OR TRIM(pin_empleado) = ANY(%s))
          AND plantilla_b64 IS NOT NULL
          AND TRIM(plantilla_b64) <> ''
        ORDER BY id DESC;
        """,
        (pines_candidatos, pines_candidatos),
    )
    for t_bio, slot_val, b64_raw in cur.fetchall():
        b64_str = str(b64_raw or "").strip()
        if not b64_str:
            continue
        try:
            base64.b64decode(b64_str.encode("ascii"), validate=True)
        except Exception:
            continue
        tipo_norm = str(t_bio or "HUELLA").strip().upper()
        slot_int = max(0, int(slot_val or 0))
        clave = (tipo_norm, slot_int)
        if clave not in plantillas_por_clave:
            plantillas_por_clave[clave] = {
                "tipo_biometria": tipo_norm,
                "indice_slot": slot_int,
                "plantilla_b64": b64_str,
            }

    return list(plantillas_por_clave.values())


def repartir_plantillas_empleado_a_permitidos(
    pin_empleado: str,
    sn_origen: str | None = None,
    timeout_por_reloj: int = 8,
    conn_externa=None,
) -> dict:
    """
    Distribuye las plantillas guardadas en PostgreSQL de `pin_empleado` hacia todos los
    biométricos donde el empleado está autorizado según `empleado_haciendas`,
    omitiendo el reloj `sn_origen` (si se indica) y respetando PULL_SDK vs PUSH_ADMS y firmware.
    """
    pin_limpio = str(pin_empleado or "").strip()
    pin_norm = normalizar_pin(pin_limpio)
    sn_excluir = str(sn_origen or "").strip()

    own_conn = conn_externa is None
    conn = conn_externa if conn_externa is not None else get_conn()
    cur = conn.cursor()

    resultado = {
        "pin_empleado": pin_limpio or pin_norm,
        "plantillas_disponibles": 0,
        "destinos_evaluados": 0,
        "enviados_pull_ok": 0,
        "encolados_push": 0,
        "errores": [],
        "detalle": [],
    }

    try:
        plantillas = obtener_plantillas_empleado_bd(cur, pin_limpio or pin_norm)
        resultado["plantillas_disponibles"] = len(plantillas)
        if not plantillas:
            if own_conn:
                conn.commit()
            return resultado

        pines_permiso = list(
            {p for p in (pin_limpio, pin_norm, *candidatos_cedula_ec(pin_limpio)) if p}
        )

        cur.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(nombres), ''), pin)
            FROM empleados
            WHERE pin = ANY(%s) OR TRIM(pin) = ANY(%s)
            LIMIT 1;
            """,
            (pines_permiso, pines_permiso),
        )
        r_emp = cur.fetchone()
        nombre_emp = str((r_emp[0] if r_emp and r_emp[0] else (pin_limpio or pin_norm))).strip()[:24]

        cur.execute(
            """
            SELECT DISTINCT
                   d.sn,
                   d.nombre,
                   d.ip_address,
                   COALESCE(d.port, 4370) AS port,
                   COALESCE(UPPER(TRIM(d.tipo_conexion)), 'PULL_SDK') AS tipo_conexion,
                   COALESCE(UPPER(TRIM(d.firmware)), '') AS firmware,
                   eh.empacadora_id,
                   UPPER(TRIM(eh.area_autorizada)) AS area_autorizada
            FROM empleado_haciendas eh
            JOIN dispositivos d
              ON d.empacadora_id = eh.empacadora_id
             AND UPPER(TRIM(d.rol)) = UPPER(TRIM(eh.area_autorizada))
            WHERE (eh.pin_empleado = ANY(%s) OR TRIM(eh.pin_empleado) = ANY(%s))
            ORDER BY d.nombre ASC;
            """,
            (pines_permiso, pines_permiso),
        )
        cols_d = [desc[0] for desc in cur.description]
        destinos = [dict(zip(cols_d, row)) for row in cur.fetchall()]

        if sn_excluir:
            destinos = [d for d in destinos if str(d.get("sn") or "").strip() != sn_excluir]

        resultado["destinos_evaluados"] = len(destinos)
        if not destinos:
            if own_conn:
                conn.commit()
            return resultado

        tiene_push = any(str(d.get("tipo_conexion") or "").upper() == "PUSH_ADMS" for d in destinos)
        if tiene_push:
            _asegurar_cola_push_biometria(cur)

        pin_zk = normalizar_pin(pin_limpio or pin_norm)

        for dev in destinos:
            sn_dest = str(dev["sn"]).strip()
            nom_dest = str(dev["nombre"] or sn_dest).strip()
            tipo_conn = str(dev.get("tipo_conexion") or "PULL_SDK").strip().upper()
            fw_caps = _interpretar_capacidades_firmware(dev.get("firmware"))

            tpls_compatibles = []
            for tpl in plantillas:
                t_bio = str(tpl["tipo_biometria"] or "HUELLA").upper()
                if t_bio == "ROSTRO" and not fw_caps["permite_rostro"]:
                    continue
                if t_bio == "HUELLA" and not fw_caps["permite_huella"]:
                    continue
                tpls_compatibles.append(tpl)

            if not tpls_compatibles:
                resultado["detalle"].append(
                    {
                        "sn": sn_dest,
                        "dispositivo": nom_dest,
                        "tipo_conexion": tipo_conn,
                        "estado": "OMITIDO_FIRMWARE",
                        "plantillas": 0,
                    }
                )
                continue

            if tipo_conn == "PUSH_ADMS":
                encoladas_dev = 0
                for tpl in tpls_compatibles:
                    cur.execute(
                        """
                        INSERT INTO cola_biometria_push (
                            sn_destino, pin_empleado, nombre_empleado,
                            tipo_biometria, indice_slot, plantilla_b64, estado
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, 'PENDIENTE')
                        ON CONFLICT (sn_destino, pin_empleado, tipo_biometria, indice_slot)
                        DO UPDATE SET
                            nombre_empleado = EXCLUDED.nombre_empleado,
                            plantilla_b64 = EXCLUDED.plantilla_b64,
                            estado = 'PENDIENTE',
                            creado_en = NOW();
                        """,
                        (
                            sn_dest,
                            pin_zk,
                            nombre_emp,
                            tpl["tipo_biometria"],
                            int(tpl["indice_slot"]),
                            tpl["plantilla_b64"],
                        ),
                    )
                    encoladas_dev += 1
                resultado["encolados_push"] += encoladas_dev
                resultado["detalle"].append(
                    {
                        "sn": sn_dest,
                        "dispositivo": nom_dest,
                        "tipo_conexion": tipo_conn,
                        "estado": "ENCOLADO_PUSH",
                        "plantillas": encoladas_dev,
                    }
                )
                continue

            ip_dest = str(dev.get("ip_address") or "").strip()
            port_dest = int(dev.get("port") or 4370)
            if not ip_dest:
                err_msg = f"{sn_dest} ({nom_dest}): sin IP configurada"
                resultado["errores"].append(err_msg)
                resultado["detalle"].append(
                    {
                        "sn": sn_dest,
                        "dispositivo": nom_dest,
                        "tipo_conexion": tipo_conn,
                        "estado": f"ERROR: {err_msg}",
                        "plantillas": 0,
                    }
                )
                continue

            from zk import ZK

            zk = ZK(ip_dest, port=port_dest, timeout=max(int(timeout_por_reloj or 8), 8))
            conn_zk = None
            try:
                conn_zk = zk.connect()
                uids_en_uso: set[int] = set()
                uid_existente = None
                try:
                    for u in conn_zk.get_users() or []:
                        u_uid = int(getattr(u, "uid", 0) or 0)
                        u_pin = normalizar_pin(getattr(u, "user_id", "") or "")
                        if 1 <= u_uid <= 65535:
                            uids_en_uso.add(u_uid)
                        if u_pin == pin_zk and 1 <= u_uid <= 65535 and uid_existente is None:
                            uid_existente = u_uid
                except Exception:
                    pass

                uid_eff = uid_existente if uid_existente is not None else _uid_desde_pin(pin_zk, uids_en_uso)

                conn_zk.set_user(
                    uid=uid_eff,
                    name=nombre_emp,
                    privilege=0,
                    password="",
                    card=0,
                    user_id=pin_zk,
                )

                enviadas_dev = 0
                for tpl in tpls_compatibles:
                    raw_bytes = base64.b64decode(tpl["plantilla_b64"].encode("ascii"))
                    if hasattr(conn_zk, "set_template"):
                        conn_zk.set_template(
                            uid=uid_eff,
                            fid=int(tpl["indice_slot"]),
                            template=raw_bytes,
                        )
                        enviadas_dev += 1

                resultado["enviados_pull_ok"] += enviadas_dev
                resultado["detalle"].append(
                    {
                        "sn": sn_dest,
                        "dispositivo": nom_dest,
                        "tipo_conexion": tipo_conn,
                        "estado": "OK",
                        "plantillas": enviadas_dev,
                    }
                )
            except Exception as ex_zk:
                err_msg = f"{sn_dest} ({nom_dest} - {ip_dest}): {ex_zk}"
                resultado["errores"].append(err_msg)
                resultado["detalle"].append(
                    {
                        "sn": sn_dest,
                        "dispositivo": nom_dest,
                        "tipo_conexion": tipo_conn,
                        "estado": f"ERROR: {ex_zk}",
                        "plantillas": 0,
                    }
                )
            finally:
                if conn_zk:
                    try:
                        conn_zk.disconnect()
                    except Exception:
                        pass

        if own_conn:
            conn.commit()
        return resultado
    except Exception as ex:
        if own_conn:
            conn.rollback()
        raise ex
    finally:
        if own_conn:
            cur.close()
            conn.close()


def _leer_dispositivo_zk(dev: dict, timeout: int = 8, incluir_plantillas: bool = False) -> dict:
    """Conecta a un reloj ZKTeco PULL y extrae sus usuarios, marcaciones y opcionalmente plantillas."""
    from zk import ZK

    sn = dev["sn"]
    ip = str(dev["ip_address"]).strip()
    port = int(dev.get("port") or 4370)
    fw_caps = _interpretar_capacidades_firmware(dev.get("firmware"))
    t_eff = max(int(timeout or 8), 8)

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

    zk = ZK(ip, port=port, timeout=t_eff)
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
    timeout: int = 8,
) -> dict:
    """Sube o actualiza empleados autorizados (y plantillas compatibles según firmware) en un reloj PULL."""
    from zk import ZK

    sn = dev["sn"]
    ip = str(dev["ip_address"]).strip()
    port = int(dev.get("port") or 4370)
    area = str(dev["rol"]).strip().upper()
    fw_caps = _interpretar_capacidades_firmware(dev.get("firmware"))
    t_eff = max(int(timeout or 8), 8)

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

    zk = ZK(ip, port=port, timeout=t_eff)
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
    timeout_por_reloj: int = 8,
    mapa_pin_a_cedula: dict[str, str] | None = None,
) -> dict:
    """Núcleo compartido para descargar usuarios/marcaciones, guardar plantillas y repartir a permitidos."""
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
        "plantillas_repartidas": 0,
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
        pins_empleados_bd: list[str] = []
        mapa_pin_existente: dict[str, str] = {}
        for pin_db, _nom_db in cur.fetchall():
            pin_str = str(pin_db or "").strip()
            if not pin_str:
                continue
            pins_empleados_bd.append(pin_str)
            mapa_pin_existente[normalizar_pin(pin_str)] = pin_str
            for c_ec in candidatos_cedula_ec(pin_str):
                mapa_pin_existente.setdefault(c_ec, pin_str)

        def _resolver_pin(pin_cand: str) -> str:
            p_limpio = str(pin_cand or "").strip()
            if not p_limpio:
                return ""
            ced_bd = resolver_cedula_empleado_bd(cur, p_limpio, mapa_pin_a_cedula)
            if ced_bd:
                return ced_bd
            match_pin, _ = resolver_pin_unico_en_candidatos(p_limpio, pins_empleados_bd)
            if match_pin:
                return match_pin
            for c_ec in candidatos_cedula_ec(p_limpio):
                if c_ec in mapa_pin_existente:
                    return mapa_pin_existente[c_ec]
            p_norm = normalizar_pin(p_limpio)
            return mapa_pin_existente.get(p_norm, p_norm)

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

                pin_resuelto = _resolver_pin(u["user_id"])
                if solo_cedulas_reales and not es_cedula_valida_o_pin_real(normalizar_pin(pin_resuelto)):
                    resumen["ids_cortos_omitidos"] += 1
                    continue

                if pin_resuelto in pins_empleados_bd:
                    pin_maestro = pin_resuelto
                else:
                    pin_maestro = pin_resuelto or pin_norm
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
                    pins_empleados_bd.append(pin_maestro)
                mapa_pin_existente[pin_norm] = pin_maestro
                for c_ec in candidatos_cedula_ec(pin_maestro):
                    mapa_pin_existente[c_ec] = pin_maestro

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

            pines_con_plantilla: set[str] = set()
            if incluir_plantillas and lec["plantillas"]:
                for tpl in lec["plantillas"]:
                    pin_t = _resolver_pin(tpl["pin_empleado"])
                    if not pin_t:
                        continue
                    if solo_cedulas_reales and not es_cedula_valida_o_pin_real(normalizar_pin(pin_t)):
                        continue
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
                    _guardar_plantilla_biometria_empleados(
                        cur=cur,
                        pin_resuelto=pin_t,
                        tipo_bio=tpl["tipo_biometria"],
                        indice_dato=tpl["indice_dato"],
                        b64_str=tpl["plantilla_b64"],
                        sn_origen=sn,
                    )
                    resumen["plantillas_guardadas"] += 1
                    pines_con_plantilla.add(pin_t)

                for pin_rep in sorted(pines_con_plantilla):
                    rep_info = repartir_plantillas_empleado_a_permitidos(
                        pin_empleado=pin_rep,
                        sn_origen=sn,
                        timeout_por_reloj=timeout_por_reloj,
                        conn_externa=conn,
                    )
                    resumen["plantillas_repartidas"] += int(rep_info.get("enviados_pull_ok") or 0) + int(
                        rep_info.get("encolados_push") or 0
                    )

            marc_dev_nuevas = 0
            for m in lec["marcaciones"]:
                pin_m_norm = normalizar_pin(m["user_id"])
                if not pin_m_norm:
                    continue

                pin_destino = _resolver_pin(m["user_id"]) or mapa_pin_existente.get(pin_m_norm, pin_m_norm)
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
    timeout_por_reloj: int = 8,
    mapa_pin_a_cedula: dict[str, str] | None = None,
) -> dict:
    """
    Sincronización en bloque por Sucursal + Área (solo relojes PULL_SDK):
    - accion='descargar': lee relojes PULL de esa área y guarda marcaciones/permisos/plantillas en PostgreSQL.
    - accion='enviar': envía empleados activos con permiso a relojes PULL del área.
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
              AND COALESCE(UPPER(TRIM(d.tipo_conexion)), 'PULL_SDK') <> 'PUSH_ADMS'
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
                for p_raw in emps_df["pin"].tolist():
                    p_norm = normalizar_pin(p_raw)
                    tpls_emp = obtener_plantillas_empleado_bd(cur, str(p_raw))
                    for t_item in tpls_emp:
                        plantillas_por_pin.setdefault(p_norm, []).append(
                            (
                                str(t_item["tipo_biometria"]).upper(),
                                int(t_item["indice_slot"]),
                                str(t_item["plantilla_b64"]),
                            )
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
        mapa_pin_a_cedula=mapa_pin_a_cedula,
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
    timeout_por_reloj: int = 8,
    mapa_pin_a_cedula: dict[str, str] | None = None,
) -> dict:
    """
    Sincronización selectiva Biométricos PULL marcados -> PostgreSQL:
    Solo lee y sincroniza los `sn` indicados por el usuario que no sean PUSH_ADMS.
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
            "plantillas_repartidas": 0,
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
              AND COALESCE(UPPER(TRIM(d.tipo_conexion)), 'PULL_SDK') <> 'PUSH_ADMS'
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
        mapa_pin_a_cedula=mapa_pin_a_cedula,
    )


def sincronizar_todos_los_biometricos(
    solo_cedulas_reales: bool = True,
    incluir_plantillas: bool = False,
    max_workers: int = 8,
    timeout_por_reloj: int = 8,
    mapa_pin_a_cedula: dict[str, str] | None = None,
) -> dict:
    """Sincronización por lotes de todos los biométricos PULL activos -> PostgreSQL."""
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
              AND COALESCE(UPPER(TRIM(d.tipo_conexion)), 'PULL_SDK') <> 'PUSH_ADMS'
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
        mapa_pin_a_cedula=mapa_pin_a_cedula,
    )


if __name__ == "__main__":
    print("Iniciando sincronización de biométricos PULL...")
    rep = sincronizar_todos_los_biometricos(incluir_plantillas=True)
    print(rep)