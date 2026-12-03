# -*- coding: utf-8 -*-
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import math
import socket

import pandas as pd
import streamlit as st

from db import get_conn
from sync_biometricos import (
    obtener_reporte_marcaciones_respaldo,
    sincronizar_area_biometricos,
    sincronizar_dispositivos_seleccionados,
)

POR_PAGINA = 10


def _titulo_con_ayuda(titulo: str, ayuda: str, nivel: str = "h4"):
    """Muestra un encabezado limpio con '?' en gris y explicación al pasar el cursor."""
    prefijo = "###" if nivel == "sub" else "####"
    st.markdown(f"{prefijo} {titulo} :grey[?]", help=ayuda)


def run_query(query, params=None, fetch=False):
    conn = get_conn()
    cur = conn.cursor()
    try:
        if params:
            cur.execute(query, params)
        else:
            cur.execute(query)
        if fetch:
            cols = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
            return pd.DataFrame(rows, columns=cols)
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        cur.close()
        conn.close()


def _norm_area(area_str: str | None) -> str:
    return " ".join(str(area_str or "").strip().upper().split())


def _obtener_tablas_publicas() -> set[str]:
    try:
        df_t = run_query(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public';
            """,
            fetch=True,
        )
        if not df_t.empty:
            return set(df_t["table_name"].astype(str).str.lower().tolist())
    except Exception:
        pass
    return set()


def _cargar_areas_sucursal_bd(empacadora_id: int) -> list[str]:
    """Consulta desde la BD las áreas activas/registradas para la sucursal seleccionada."""
    areas: list[str] = []
    tablas = _obtener_tablas_publicas()

    if "areas_biometricos" in tablas:
        try:
            df_a = run_query(
                """
                SELECT DISTINCT UPPER(TRIM(nombre)) AS area_nom
                FROM areas_biometricos
                WHERE empacadora_id = %s
                  AND COALESCE(activa, TRUE) = TRUE
                  AND nombre IS NOT NULL
                  AND TRIM(nombre) <> ''
                ORDER BY 1 ASC;
                """,
                (int(empacadora_id),),
                fetch=True,
            )
            for _, r in df_a.iterrows():
                val = _norm_area(r["area_nom"])
                if val and val not in areas:
                    areas.append(val)
        except Exception:
            pass

    if not areas:
        try:
            df_d = run_query(
                """
                SELECT DISTINCT UPPER(TRIM(rol)) AS area_nom
                FROM dispositivos
                WHERE empacadora_id = %s
                  AND rol IS NOT NULL
                  AND TRIM(rol) <> ''
                ORDER BY 1 ASC;
                """,
                (int(empacadora_id),),
                fetch=True,
            )
            for _, r in df_d.iterrows():
                val = _norm_area(r["area_nom"])
                if val and val not in areas:
                    areas.append(val)
        except Exception:
            pass

    return areas


def _cargar_tipos_conexion_bd() -> list[str]:
    """Obtiene tipos de conexión desde la BD y asegura disponibilidad de PUSH_ADMS y PULL_SDK."""
    tipos: list[str] = []
    try:
        df_tc = run_query(
            """
            SELECT DISTINCT TRIM(tipo_conexion) AS tipo_c
            FROM dispositivos
            WHERE tipo_conexion IS NOT NULL
              AND TRIM(tipo_conexion) <> ''
            ORDER BY 1 ASC;
            """,
            fetch=True,
        )
        for _, r in df_tc.iterrows():
            val = str(r["tipo_c"] or "").strip()
            if val and val not in tipos:
                tipos.append(val)
    except Exception:
        pass

    for modo_soportado in ("PUSH_ADMS", "PULL_SDK"):
        if modo_soportado not in tipos:
            tipos.append(modo_soportado)

    return tipos


def probar_ip_puerto(ip, port=4370, timeout=0.45):
    """Comprueba si un dispositivo ZKTeco responde en TCP/IP."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect((ip, port))
            return ip
    except Exception:
        return None


def _parsear_puertos_scan(texto_puertos: str) -> list[int]:
    """Convierte una lista de puertos separados por coma en enteros válidos (1..65535)."""
    puertos = []
    for parte in str(texto_puertos or "").split(","):
        p_str = parte.strip()
        if p_str.isdigit():
            p_num = int(p_str)
            if 1 <= p_num <= 65535 and p_num not in puertos:
                puertos.append(p_num)
    return puertos or [4370, 8081]


def escanear_puertos_ip(ip: str, puertos: list[int], timeout: float = 0.4) -> list[int]:
    """Devuelve la lista de puertos TCP abiertos/en escucha para una IP."""
    abiertos = []
    for p in puertos:
        if probar_ip_puerto(ip, port=p, timeout=timeout):
            abiertos.append(p)
    return abiertos


def _esta_conectado_push(ultima_conexion, max_segundos: int = 300) -> bool:
    """Evalúa si un reloj PUSH_ADMS reportó recientemente."""
    if not ultima_conexion or pd.isna(ultima_conexion):
        return False
    if isinstance(ultima_conexion, pd.Timestamp):
        dt_ult = ultima_conexion.to_pydatetime()
    elif isinstance(ultima_conexion, str):
        try:
            dt_ult = datetime.fromisoformat(ultima_conexion)
        except ValueError:
            return False
    else:
        dt_ult = ultima_conexion

    if getattr(dt_ult, "tzinfo", None) is not None:
        dt_ult = dt_ult.replace(tzinfo=None)

    return (datetime.now() - dt_ult).total_seconds() <= max_segundos


def _esta_conectado_pull(ip, port, timeout: float = 0.45) -> bool:
    """Evalúa si un reloj PULL_SDK responde por TCP en su IP y puerto."""
    ip_limpia = str(ip or "").strip()
    if not ip_limpia:
        return False
    puerto = int(port or 4370)
    try:
        with socket.create_connection((ip_limpia, puerto), timeout=timeout):
            return True
    except Exception:
        return False


@st.cache_data(ttl=20, show_spinner=False)
def _obtener_estados_red_cache(
    firma_dispositivos: tuple[tuple[str, str, int, str], ...], nonce: int = 0
) -> dict[str, str | None]:
    """Evalúa estados PUSH/PULL en paralelo y los cachea por 20s."""
    estados: dict[str, str | None] = {}
    pull_candidatos: list[tuple[str, str, int]] = []

    for sn, ip_str, port_int, ult_str in firma_dispositivos:
        if _esta_conectado_push(ult_str, max_segundos=300):
            estados[sn] = "PUSH"
        elif ip_str:
            pull_candidatos.append((sn, ip_str, port_int))
        else:
            estados[sn] = None

    if pull_candidatos:
        max_w = min(16, len(pull_candidatos))
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            fut_map = {
                pool.submit(_esta_conectado_pull, ip_s, p_i, 0.45): sn_s
                for sn_s, ip_s, p_i in pull_candidatos
            }
            for fut in as_completed(fut_map):
                sn_s = fut_map[fut]
                try:
                    estados[sn_s] = "PULL" if fut.result() else None
                except Exception:
                    estados[sn_s] = None

    return estados


def obtener_sn_zk(ip: str, port: int = 4370, timeout: int = 3) -> str:
    """Intenta leer el Número de Serie (SN) de un reloj ZKTeco por red."""
    try:
        from zk import ZK

        zk = ZK(ip, port=int(port or 4370), timeout=timeout)
        conn = zk.connect()
        try:
            sn = conn.get_serialnumber()
            return str(sn).strip() if sn else "No reportado"
        finally:
            conn.disconnect()
    except Exception:
        return "No disponible por SDK"


def detectar_firmware_zk(ip: str, port: int = 4370, timeout: int = 3) -> str:
    """Consulta el reloj ZKTeco por SDK y obtiene/deduce su etiqueta de firmware y capacidad."""
    ip_limpia = str(ip or "").strip()
    if not ip_limpia:
        return ""
    try:
        from zk import ZK

        zk = ZK(ip_limpia, port=int(port or 4370), timeout=timeout)
        conn = zk.connect()
        try:
            partes: list[str] = []
            for fn_name in ("get_firmware_version", "get_platform", "get_device_name"):
                if hasattr(conn, fn_name):
                    try:
                        val = getattr(conn, fn_name)()
                        if val:
                            s_val = str(val).strip()
                            if s_val and s_val not in partes:
                                partes.append(s_val)
                    except Exception:
                        pass

            tiene_rostro = False
            if hasattr(conn, "get_templates"):
                try:
                    for tpl in conn.get_templates() or []:
                        fid = int(getattr(tpl, "fid", getattr(tpl, "finger_id", 0)) or 0)
                        t_raw = str(getattr(tpl, "type", getattr(tpl, "bio_type", "")) or "").upper()
                        if "FACE" in t_raw or "ROSTRO" in t_raw or fid >= 10:
                            tiene_rostro = True
                            break
                except Exception:
                    pass

            if not partes and not tiene_rostro:
                return ""

            etiqueta = " / ".join(partes).upper()
            if tiene_rostro and "FACE" not in etiqueta and "ROSTRO" not in etiqueta:
                etiqueta = f"{etiqueta} FACE".strip()
            return etiqueta[:80]
        finally:
            conn.disconnect()
    except Exception:
        return ""


def _resolver_firmware_automatico(
    fw_ingresado: str | None,
    tipo_conexion: str | None,
    ip_address: str | None,
    port: int = 4370,
) -> str | None:
    """Usa el firmware ingresado o lo recoge automáticamente del reloj PULL si está vacío."""
    fw_limpio = str(fw_ingresado or "").strip().upper()
    if fw_limpio:
        return fw_limpio[:80]

    tipo_u = str(tipo_conexion or "").strip().upper()
    if tipo_u != "PUSH_ADMS" and str(ip_address or "").strip():
        fw_auto = detectar_firmware_zk(str(ip_address).strip(), port=int(port or 4370), timeout=3)
        if fw_auto:
            return fw_auto

    return None


def _normalizar_pin_zk(pin_str: str) -> str:
    """Limpia espacios y quita ceros a la izquierda si es numérico."""
    clean = str(pin_str or "").strip()
    if clean.isdigit():
        stripped = clean.lstrip("0")
        return stripped if stripped else "0"
    return clean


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


def _resolver_pin_existente_bd(pin_ingresado: str) -> str:
    """Evita duplicados en empleados si ya existe el PIN exacto o sin ceros iniciales."""
    raw = str(pin_ingresado or "").strip()
    if not raw:
        return ""
    norm = _normalizar_pin_zk(raw)
    df_ex = run_query(
        """
        SELECT pin
        FROM empleados
        WHERE TRIM(pin) = %s OR TRIM(pin) = %s
        ORDER BY CASE WHEN TRIM(pin) = %s THEN 0 ELSE 1 END, LENGTH(TRIM(pin)) DESC
        LIMIT 1;
        """,
        (raw, norm, raw),
        fetch=True,
    )
    if not df_ex.empty:
        return str(df_ex.iloc[0]["pin"]).strip()
    return raw


def _contar_marcaciones_pin(pin_str: str) -> int:
    """Cuenta marcaciones asociadas al PIN (o su variante sin ceros iniciales)."""
    pin_raw = str(pin_str or "").strip()
    if not pin_raw:
        return 0
    pin_norm = _normalizar_pin_zk(pin_raw)
    df_cnt = run_query(
        """
        SELECT COUNT(*) AS total
        FROM marcaciones
        WHERE TRIM(pin_empleado) = %s OR TRIM(pin_empleado) = %s;
        """,
        (pin_raw, pin_norm),
        fetch=True,
    )
    if df_cnt.empty:
        return 0
    return int(df_cnt.iloc[0]["total"] or 0)


def enviar_empleados_a_reloj(ip: str, port: int, empleados_df: pd.DataFrame):
    """Conecta a un reloj ZKTeco y sube/actualiza los empleados recibidos."""
    from zk import ZK

    zk = ZK(ip, port=int(port or 4370), timeout=5)
    conn_zk = zk.connect()
    enviados = 0
    errores = []

    try:
        uid_por_user_id = {}
        uids_en_uso = set()
        try:
            usuarios_actuales = conn_zk.get_users() or []
            for u in usuarios_actuales:
                u_uid = int(getattr(u, "uid", 0) or 0)
                u_pin = _normalizar_pin_zk(getattr(u, "user_id", "") or "")
                if 1 <= u_uid <= 65535:
                    uids_en_uso.add(u_uid)
                    if u_pin:
                        uid_por_user_id[u_pin] = u_uid
        except Exception:
            pass

        for _, emp in empleados_df.iterrows():
            pin_raw = str(emp["pin"]).strip()
            pin_zk = _normalizar_pin_zk(pin_raw)
            nombre_str = str(emp["nombres"]).strip()[:24]
            try:
                if pin_zk in uid_por_user_id:
                    uid_asignado = uid_por_user_id[pin_zk]
                elif pin_raw in uid_por_user_id:
                    uid_asignado = uid_por_user_id[pin_raw]
                else:
                    uid_asignado = _uid_desde_pin(pin_zk, uids_en_uso)

                conn_zk.set_user(
                    uid=uid_asignado,
                    name=nombre_str,
                    privilege=0,
                    password="",
                    card=0,
                    user_id=pin_zk,
                )
                enviados += 1
            except Exception as sub_ex:
                errores.append(f"PIN {pin_raw} (zk:{pin_zk}): {sub_ex}")
    finally:
        conn_zk.disconnect()

    return enviados, errores


def _enviar_a_multiples_relojes_paralelo(
    relojes_rows: list[dict], uno_df: pd.DataFrame
) -> tuple[list[str], list[str]]:
    """Envía a varios relojes en paralelo para reducir tiempos de espera."""
    ok_relojes: list[str] = []
    falla_relojes: list[str] = []

    def _task(r_dev: dict):
        dev_label = f"{r_dev['nombre']} ({r_dev['ip_address']}:{r_dev['port']})"
        try:
            env, errs = enviar_empleados_a_reloj(
                str(r_dev["ip_address"]).strip(),
                int(r_dev["port"] or 4370),
                uno_df,
            )
            if env > 0 and not errs:
                return True, dev_label
            return False, f"{dev_label}: {', '.join(errs) if errs else 'sin confirmación'}"
        except Exception as dev_ex:
            return False, f"{dev_label}: {dev_ex}"

    max_w = min(8, len(relojes_rows)) or 1
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        futures = [pool.submit(_task, r_d) for r_d in relojes_rows]
        for fut in as_completed(futures):
            ok, msg = fut.result()
            if ok:
                ok_relojes.append(msg)
            else:
                falla_relojes.append(msg)

    return ok_relojes, falla_relojes


def _render_escaner_red():
    """Renderiza el escáner de red local por segmento IP / VLAN y puertos."""
    _titulo_con_ayuda(
        "🔍 Escáner de Red Local para Biométricos ZKTeco",
        "Indique el prefijo de red y los puertos a verificar para detectar IPs activas, puertos en escucha, Número de Serie (SN) y firmware.",
        nivel="sub",
    )

    col_e1, col_e2, col_e3 = st.columns([2, 2, 1.2])
    with col_e1:
        segmento_input = st.text_input(
            "Prefijo de Red / Segmento IP *",
            value="",
            placeholder="Ej: 192.168.1",
            key="scan_seg_input",
        )
    with col_e2:
        puertos_input = st.text_input(
            "Puertos a Escanear (separados por coma)",
            value="",
            placeholder="Ej: 4370, 8081",
            key="scan_ports_input",
        )
    with col_e3:
        st.write("")
        st.write("")
        btn_escanear = st.button(
            "🚀 Iniciar Escáner IP",
            type="primary",
            use_container_width=True,
            key="btn_start_scan",
        )

    if btn_escanear:
        if not segmento_input.strip():
            st.error("Por favor ingrese un segmento de red válido.")
        else:
            prefix = segmento_input.strip().rstrip(".")
            puertos_scan = _parsear_puertos_scan(puertos_input)
            puertos_lbl = ", ".join(str(p) for p in puertos_scan)
            st.info(f"Escaneando el segmento `{prefix}.1` al `{prefix}.254` en los puertos `{puertos_lbl}`...")

            ips_a_probar = [f"{prefix}.{i}" for i in range(1, 255)]
            puertos_por_ip: dict[str, list[int]] = {}

            progress_bar = st.progress(0)
            status_text = st.empty()

            completed_count = 0
            with ThreadPoolExecutor(max_workers=64) as executor:
                futures = {
                    executor.submit(escanear_puertos_ip, ip, puertos_scan, 0.4): ip
                    for ip in ips_a_probar
                }
                for future in as_completed(futures):
                    completed_count += 1
                    if completed_count % 16 == 0 or completed_count == 254:
                        progress_bar.progress(completed_count / 254)
                        status_text.text(f"Analizando IPs y puertos ({puertos_lbl})... ({completed_count}/254)")

                    ip_eval = futures[future]
                    abiertos_ip = future.result() or []
                    if abiertos_ip:
                        puertos_por_ip[ip_eval] = sorted(abiertos_ip)

            ips_activas = sorted(puertos_por_ip.keys(), key=lambda x: int(x.split(".")[-1]))
            hallazgos = []

            if ips_activas:
                status_text.text(f"Consultando Número de Serie y firmware en {len(ips_activas)} equipo(s)...")
                for ip_ok in ips_activas:
                    abiertos_ok = puertos_por_ip[ip_ok]
                    puerto_zk = 4370 if 4370 in abiertos_ok else abiertos_ok[0]
                    es_zk_sdk = 4370 in abiertos_ok or len(abiertos_ok) == 1
                    sn_detectado = (
                        obtener_sn_zk(ip_ok, port=puerto_zk, timeout=3)
                        if es_zk_sdk
                        else "Puerto HTTP/ADMS u otro"
                    )
                    fw_detectado = (
                        detectar_firmware_zk(ip_ok, port=puerto_zk, timeout=3) or "No reportado"
                        if es_zk_sdk
                        else "—"
                    )
                    hallazgos.append({
                        "Dirección IP Activa": ip_ok,
                        "Puertos en Escucha": ", ".join(str(p) for p in abiertos_ok),
                        "Puerto 8081": "SÍ" if 8081 in abiertos_ok else "No",
                        "Puerto 4370": "SÍ" if 4370 in abiertos_ok else "No",
                        "Número de Serie (SN)": sn_detectado,
                        "Firmware Detectado": fw_detectado,
                    })

            progress_bar.progress(1.0)
            status_text.text("¡Escaneo completado!")

            if hallazgos:
                st.success(f"¡Se encontraron {len(hallazgos)} equipo(s) activo(s) respondiendo en el segmento `{prefix}.x`!")
                st.dataframe(pd.DataFrame(hallazgos), use_container_width=True, hide_index=True)
            else:
                st.warning(
                    f"No se detectaron equipos respondiendo en los puertos `{puertos_lbl}` dentro del segmento `{prefix}.x`."
                )


def _render_sincronizacion(df_haciendas: pd.DataFrame):
    """Renderiza sincronización por área, localidad, colaborador, usuarios, descarga y envío."""
    _titulo_con_ayuda(
        "🔄 Sincronización con Biométrico",
        "Ejecute Descargar o Enviar por Área, por localidad, por colaborador, administre usuarios del reloj o descargue/limpie marcaciones.",
        nivel="sub",
    )

    df_pull = run_query(
        """
        SELECT d.sn, d.nombre, d.ip_address, d.port, d.empacadora_id, d.rol AS area_fisica,
               COALESCE(d.firmware, '') AS firmware,
               e.codigo AS cod_emp, e.nombre AS emp_nombre
        FROM dispositivos d
        JOIN empacadoras e ON d.empacadora_id = e.id
        WHERE d.ip_address IS NOT NULL AND TRIM(d.ip_address) <> ''
        ORDER BY e.codigo ASC, d.nombre ASC;
        """,
        fetch=True,
    )

    if df_pull.empty:
        st.info("No hay dispositivos con Dirección IP configurada para red local.")
        return

    pull_dict = {
        f"{r['nombre']} (Área: {r['area_fisica']}) - [{r['cod_emp']}] {r['emp_nombre']} ({r['ip_address']}:{r['port']})": (
            str(r["sn"]).strip(),
            str(r["ip_address"]).strip(),
            int(r["port"] or 4370),
            int(r["empacadora_id"]),
            _norm_area(r["area_fisica"]),
            str(r["firmware"] or "").strip(),
        )
        for _, r in df_pull.iterrows()
    }

    opciones_menu = [
        "🧭 Por Área",
        "🏡 Por Hacienda",
        "🎯 Por Colaborador",
        "🛠️ Usuarios del Reloj",
        "🔄 Descargar",
        "📤 Enviar Datos",
    ]
    opcion_activa = st.radio(
        "Opciones de Sincronización",
        opciones_menu,
        horizontal=True,
        key="sync_menu_opcion",
        label_visibility="collapsed",
    )

    st.divider()

    if opcion_activa == "🧭 Por Área":
        _titulo_con_ayuda(
            "🧭 Descargar / Enviar en Bloque por Área",
            "Aplica Descargar (relojes del área → PostgreSQL) o Enviar (empleados autorizados de esa área → relojes del área) sobre todos los biométricos asignados a la sucursal y área elegida.",
        )

        loc_area_opts = {
            f"[{r_hac['codigo']}] {r_hac['nombre']} ({r_hac['compania']})": int(r_hac["id"])
            for _, r_hac in df_haciendas.iterrows()
        }
        sel_loc_area = st.selectbox(
            "Sucursal / Empacadora:",
            list(loc_area_opts.keys()),
            key="sel_loc_por_area",
        )
        hac_area_id = loc_area_opts[sel_loc_area]
        areas_disp = _cargar_areas_sucursal_bd(hac_area_id)

        if not areas_disp:
            st.info("Esta sucursal no tiene áreas registradas aún.")
        else:
            area_sel_sync = st.selectbox(
                "Área Física:",
                areas_disp,
                key="sel_area_por_area",
            )
            relojes_area = df_pull[
                (df_pull["empacadora_id"] == hac_area_id)
                & (df_pull["area_fisica"].apply(_norm_area) == _norm_area(area_sel_sync))
            ]
            st.caption(f"Biométricos en **{area_sel_sync}**: {len(relojes_area)} reloj(es) con IP configurada.")

            inc_tpl_area = st.checkbox(
                "Incluir respaldo/envío de plantillas biométricas según firmware registrado",
                value=False,
                key="chk_tpl_por_area",
            )

            c_b1, c_b2 = st.columns(2)
            with c_b1:
                if st.button(
                    "📥 Descargar Área → Servidor",
                    type="primary",
                    use_container_width=True,
                    key="btn_descargar_area_lote",
                ):
                    with st.spinner(f"Descargando marcaciones del área {area_sel_sync}..."):
                        rep_a = sincronizar_area_biometricos(
                            empacadora_id=hac_area_id,
                            area_fisica=area_sel_sync,
                            accion="descargar",
                            incluir_plantillas=inc_tpl_area,
                        )
                    st.success(
                        f"Área **{area_sel_sync}**: {rep_a['dispositivos_ok']}/{rep_a['total_dispositivos']} reloj(es) OK · "
                        f"{rep_a['marcaciones_nuevas']} marcación(es) nueva(s) · "
                        f"{rep_a.get('plantillas_guardadas', 0)} plantilla(s)."
                    )
                    if rep_a["detalle_dispositivos"]:
                        st.dataframe(pd.DataFrame(rep_a["detalle_dispositivos"]), use_container_width=True, hide_index=True)

            with c_b2:
                if st.button(
                    "📤 Enviar Área ← Servidor",
                    type="secondary",
                    use_container_width=True,
                    key="btn_enviar_area_lote",
                ):
                    with st.spinner(f"Enviando empleados autorizados al área {area_sel_sync}..."):
                        rep_e = sincronizar_area_biometricos(
                            empacadora_id=hac_area_id,
                            area_fisica=area_sel_sync,
                            accion="enviar",
                            incluir_plantillas=inc_tpl_area,
                        )
                    total_tpl_env = sum(int(x.get("plantillas_enviadas", 0) or 0) for x in (rep_e.get("detalle") or []))
                    st.success(
                        f"Envío a **{area_sel_sync}**: {rep_e['dispositivos_ok']}/{rep_e['total_dispositivos']} reloj(es) OK · "
                        f"{rep_e['empleados_autorizados']} colaborador(es) autorizado(s) · "
                        f"{total_tpl_env} plantilla(s)."
                    )
                    if rep_e["detalle"]:
                        st.dataframe(pd.DataFrame(rep_e["detalle"]), use_container_width=True, hide_index=True)

    elif opcion_activa == "🏡 Por Hacienda":
        _titulo_con_ayuda(
            "🏡 Sincronizar Biométricos por Localidad / Hacienda → Servidor",
            "Sincronización integral de los biométricos marcados de una localidad: importa colaboradores nuevos, acumula permisos de área/hacienda y descarga marcaciones sin duplicar.",
        )

        loc_opts = {
            f"[{r_hac['codigo']}] {r_hac['nombre']} ({r_hac['compania']})": int(r_hac["id"])
            for _, r_hac in df_haciendas.iterrows()
        }
        sel_loc_label = st.selectbox(
            "Localidad / Hacienda Empacadora:",
            list(loc_opts.keys()),
            key="sel_loc_sync_chk",
        )
        loc_id_sel = loc_opts[sel_loc_label]
        df_devs_loc = df_pull[df_pull["empacadora_id"] == loc_id_sel]

        if df_devs_loc.empty:
            st.info("Esta localidad no tiene biométricos con IP configurada.")
        else:
            sns_marcados = []
            for idx_d, r_d in df_devs_loc.iterrows():
                sn_d = str(r_d["sn"]).strip()
                chk_val = st.checkbox(
                    f"{r_d['nombre']} — {_norm_area(r_d['area_fisica'])} | {r_d['ip_address']}:{r_d['port']} ({sn_d})",
                    value=True,
                    key=f"chk_sync_loc_{loc_id_sel}_{sn_d}_{idx_d}",
                )
                if chk_val:
                    sns_marcados.append(sn_d)

            solo_cedulas_loc = st.checkbox(
                "Ignorar IDs cortos de prueba y sincronizar automáticamente solo cédulas reales",
                value=True,
                key=f"chk_solo_ced_loc_{loc_id_sel}",
            )

            if st.button(
                "🔄 Sincronizar Biométricos Marcados de Esta Localidad",
                type="primary",
                key=f"btn_sync_loc_{loc_id_sel}",
            ):
                if not sns_marcados:
                    st.warning("Marque al menos un biométrico con el checkbox para sincronizar.")
                else:
                    try:
                        with st.spinner(f"Sincronizando {len(sns_marcados)} biométrico(s) de la localidad..."):
                            rep = sincronizar_dispositivos_seleccionados(
                                sns_seleccionados=sns_marcados,
                                solo_cedulas_reales=solo_cedulas_loc,
                            )

                        c1, c2, c3, c4 = st.columns(4)
                        c1.metric("Biométricos OK", f"{rep['dispositivos_ok']} / {rep['total_dispositivos']}")
                        c2.metric("Empleados Nuevos", rep["empleados_nuevos"])
                        c3.metric("Permisos Área/Hac. Nuevos", rep["permisos_agregados"])
                        c4.metric("Marcaciones Nuevas", rep["marcaciones_nuevas"])

                        if rep["ids_cortos_omitidos"] > 0:
                            st.info(f"Se omitieron {rep['ids_cortos_omitidos']} registros con IDs cortos antiguos.")

                        if rep["detalle_dispositivos"]:
                            st.dataframe(pd.DataFrame(rep["detalle_dispositivos"]), use_container_width=True, hide_index=True)
                    except Exception as ex_loc:
                        st.error(f"Error al sincronizar los biométricos seleccionados: {ex_loc}")

    elif opcion_activa == "🎯 Por Colaborador":
        _titulo_con_ayuda(
            "🎯 Sincronizar Colaborador Específico con Sus Biométricos Autorizados",
            "Envío puntual: ubique al colaborador por Cédula/PIN o por nombre y envíelo a todos los relojes biométricos que coincidan con sus permisos de Hacienda y Área.",
        )

        df_emps_activos = run_query(
            """
            SELECT e.pin, e.nombres,
                   STRING_AGG(DISTINCT CONCAT('[', emp.codigo, '] ', emp.nombre, ' (', UPPER(TRIM(eh.area_autorizada)), ')'), ', ') AS permisos
            FROM empleados e
            JOIN empleado_haciendas eh ON TRIM(e.pin) = TRIM(eh.pin_empleado)
            JOIN empacadoras emp ON eh.empacadora_id = emp.id
            WHERE e.activo = TRUE
            GROUP BY e.pin, e.nombres
            ORDER BY e.nombres ASC;
            """,
            fetch=True,
        )

        if df_emps_activos.empty:
            st.info("No hay empleados activos con permisos Hacienda + Área asignados.")
        else:
            c_modo, c_busq = st.columns([1.6, 2.4])
            with c_modo:
                modo_busq_emp = st.radio(
                    "Buscar colaborador por:",
                    ["Cédula / PIN", "Nombre"],
                    horizontal=True,
                    key="modo_busq_emp_sync",
                )
            with c_busq:
                if modo_busq_emp == "Cédula / PIN":
                    filtro_emp_txt = st.text_input(
                        "Cédula / PIN del colaborador:",
                        value="",
                        key="txt_filtro_pin_sync",
                    ).strip()
                else:
                    filtro_emp_txt = st.text_input(
                        "Nombre del colaborador:",
                        value="",
                        key="txt_filtro_nom_sync",
                    ).strip()

            df_emp_filtrado = df_emps_activos.copy()
            if filtro_emp_txt:
                q_low = filtro_emp_txt.lower()
                if modo_busq_emp == "Cédula / PIN":
                    q_norm = _normalizar_pin_zk(filtro_emp_txt).lower()
                    df_emp_filtrado = df_emp_filtrado[
                        df_emp_filtrado["pin"].astype(str).str.lower().str.contains(q_low, na=False)
                        | df_emp_filtrado["pin"].astype(str).apply(_normalizar_pin_zk).str.lower().str.contains(q_norm, na=False)
                    ]
                else:
                    df_emp_filtrado = df_emp_filtrado[
                        df_emp_filtrado["nombres"].astype(str).str.lower().str.contains(q_low, na=False)
                    ]

            if df_emp_filtrado.empty:
                st.warning("No se encontró ningún colaborador activo con ese criterio de búsqueda.")
            else:
                emp_sync_map = {
                    f"[{r['pin']}] {r['nombres']} -> {r['permisos']}": (str(r["pin"]), str(r["nombres"]))
                    for _, r in df_emp_filtrado.iterrows()
                }
                sel_emp_sync = st.selectbox(
                    "Seleccione el colaborador a sincronizar:",
                    list(emp_sync_map.keys()),
                    key="sel_emp_sync_main",
                )
                pin_sync, nom_sync = emp_sync_map[sel_emp_sync]

                df_relojes_emp = run_query(
                    """
                    SELECT DISTINCT d.sn, d.nombre, d.ip_address, d.port, UPPER(TRIM(d.rol)) AS area_fisica,
                                    emp.codigo AS cod_emp, emp.nombre AS emp_nombre
                    FROM empleado_haciendas eh
                    JOIN dispositivos d
                      ON d.empacadora_id = eh.empacadora_id
                     AND UPPER(TRIM(d.rol)) = UPPER(TRIM(eh.area_autorizada))
                    JOIN empacadoras emp ON d.empacadora_id = emp.id
                    WHERE TRIM(eh.pin_empleado) = TRIM(%s)
                      AND d.ip_address IS NOT NULL
                      AND TRIM(d.ip_address) <> '';
                    """,
                    (pin_sync,),
                    fetch=True,
                )

                if df_relojes_emp.empty:
                    st.warning("Este colaborador no tiene relojes biométricos con IP configurada en sus áreas autorizadas.")
                else:
                    if st.button(
                        "📡 Sincronizar Colaborador en Todos Sus Biométricos",
                        type="primary",
                        key="btn_sync_emp_todos",
                    ):
                        uno_df = pd.DataFrame([{"pin": pin_sync, "nombres": nom_sync}])
                        with st.spinner(f"Sincronizando a {nom_sync} en {len(df_relojes_emp)} biométrico(s)..."):
                            ok_relojes, falla_relojes = _enviar_a_multiples_relojes_paralelo(
                                df_relojes_emp.to_dict("records"),
                                uno_df,
                            )

                        for ok_lbl in ok_relojes:
                            st.success(f"Sincronizado en **{ok_lbl}**")
                        for fl_lbl in falla_relojes:
                            st.error(f"Error en **{fl_lbl}**")

    elif opcion_activa == "🛠️ Usuarios del Reloj":
        _titulo_con_ayuda(
            "🛠️ Consultar Usuarios del Biométrico y Modificar Datos",
            "Carga usuarios desde el biométrico, permite filtrarlos por Cédula/PIN o Nombre y guardar cambios asignando la hacienda y área del biométrico.",
        )

        sel_usr_label = st.selectbox(
            "Seleccione el Reloj Biométrico:",
            list(pull_dict.keys()),
            key="sel_reloj_usr_tab",
        )
        sn_usr, ip_usr, port_usr, hac_id_usr, area_usr, _ = pull_dict[sel_usr_label]

        btn_leer_zk = st.button(
            "🔎 Consultar Base de Usuarios del Biométrico",
            key=f"btn_leer_zk_{sn_usr}",
        )
        if btn_leer_zk:
            try:
                from zk import ZK

                with st.spinner(f"Leyendo usuarios desde {ip_usr}:{port_usr}..."):
                    zk_read = ZK(ip_usr, port=port_usr, timeout=5)
                    conn_read = zk_read.connect()
                    try:
                        raw_users = conn_read.get_users() or []
                    finally:
                        conn_read.disconnect()

                usuarios_leidos = [
                    {
                        "uid": int(getattr(u, "uid", 0) or 0),
                        "user_id": str(getattr(u, "user_id", "") or "").strip(),
                        "name": str(getattr(u, "name", "") or "").strip(),
                        "privilege": int(getattr(u, "privilege", 0) or 0),
                    }
                    for u in raw_users
                ]
                st.session_state[f"zk_users_{sn_usr}"] = usuarios_leidos
                if not usuarios_leidos:
                    st.info("El biométrico no devolvió usuarios registrados.")
            except Exception as ex_read:
                st.error(f"No se pudo consultar la base de usuarios del biométrico: {ex_read}")

        usuarios_cache = st.session_state.get(f"zk_users_{sn_usr}", [])
        if usuarios_cache:
            c_usr_modo, c_usr_busq = st.columns([1.6, 2.4])
            with c_usr_modo:
                modo_busq_usr = st.radio(
                    "Filtrar empleado por:",
                    ["Cédula / PIN", "Nombre"],
                    horizontal=True,
                    key=f"modo_busq_zk_usr_{sn_usr}",
                )
            with c_usr_busq:
                if modo_busq_usr == "Cédula / PIN":
                    filtro_usr_txt = st.text_input(
                        "Cédula / PIN del empleado:",
                        value="",
                        key=f"txt_filtro_zk_pin_{sn_usr}",
                    ).strip()
                else:
                    filtro_usr_txt = st.text_input(
                        "Nombre del empleado:",
                        value="",
                        key=f"txt_filtro_zk_nom_{sn_usr}",
                    ).strip()

            usuarios_filtrados = []
            for idx_orig, u_item in enumerate(usuarios_cache):
                pin_val = str(u_item.get("user_id") or "")
                nom_val = str(u_item.get("name") or "")
                coincide = True
                if filtro_usr_txt:
                    q_low = filtro_usr_txt.lower()
                    if modo_busq_usr == "Cédula / PIN":
                        q_norm = _normalizar_pin_zk(filtro_usr_txt).lower()
                        coincide = (
                            q_low in pin_val.lower()
                            or q_norm in _normalizar_pin_zk(pin_val).lower()
                        )
                    else:
                        coincide = q_low in nom_val.lower()
                if coincide:
                    usuarios_filtrados.append((idx_orig, u_item))

            if not usuarios_filtrados:
                st.warning("No se encontró ningún empleado en el biométrico con ese criterio de búsqueda.")
            else:
                usr_sel_map = {
                    f"[{u_item['user_id'] or '—'}] {u_item['name'] or '—'} (UID: {u_item['uid']})": (idx_orig, u_item)
                    for idx_orig, u_item in usuarios_filtrados
                }
                sel_usr_item_lbl = st.selectbox(
                    "Seleccione el empleado del biométrico:",
                    list(usr_sel_map.keys()),
                    key=f"sel_zk_usr_item_{sn_usr}",
                )
                idx_sel_usr, u_sel_item = usr_sel_map[sel_usr_item_lbl]

                u_uid = u_sel_item["uid"]
                u_pin = u_sel_item["user_id"]
                u_nom = u_sel_item["name"]

                total_marc_usr = _contar_marcaciones_pin(u_pin)
                tiene_marcaciones = total_marc_usr > 0

                st.markdown(
                    f"**UID:** `{u_uid}` | **PIN:** `{u_pin or '—'}` | **Nombre:** `{u_nom or '—'}` | **Biométrico / Área por defecto:** `{sn_usr}` (`{area_usr}`)"
                )
                if tiene_marcaciones:
                    st.warning(
                        f"Este registro ya tiene **{total_marc_usr}** marcación(es) asociada(s): **no se permite modificar la Cédula / PIN** para evitar desalinear el historial de asistencias."
                    )

                c_ed1, c_ed2, c_ed3 = st.columns([1, 2, 2])
                with c_ed1:
                    nuevo_uid = st.number_input(
                        "UID",
                        min_value=1,
                        max_value=65535,
                        value=u_uid if 1 <= u_uid <= 65535 else 10,
                        key=f"inp_uid_{sn_usr}_{u_uid}_{idx_sel_usr}",
                    )
                with c_ed2:
                    nuevo_pin = st.text_input(
                        "ID / PIN (Cédula)",
                        value=u_pin,
                        disabled=tiene_marcaciones,
                        key=f"inp_pin_{sn_usr}_{u_uid}_{idx_sel_usr}",
                    )
                with c_ed3:
                    nuevo_nombre = st.text_input(
                        "Nuevo Nombre",
                        value=u_nom,
                        key=f"inp_nom_{sn_usr}_{u_uid}_{idx_sel_usr}",
                    )

                sincronizar_bd_emp = st.checkbox(
                    "Actualizar también en base de datos del servidor",
                    value=True,
                    key=f"chk_sync_bd_{sn_usr}_{u_uid}_{idx_sel_usr}",
                )

                if st.button(
                    "💾 Guardar Cambios en Biométrico y BD",
                    type="primary",
                    key=f"btn_save_zk_users_{sn_usr}",
                ):
                    from zk import ZK

                    ok_updates = []
                    err_updates = []

                    pin_solicitado = u_pin.strip() if tiene_marcaciones else nuevo_pin.strip()
                    pin_final = _resolver_pin_existente_bd(pin_solicitado)
                    nom_limpio = nuevo_nombre.strip()[:24]

                    if not pin_final or not nom_limpio:
                        err_updates.append(f"UID {u_uid}: PIN y Nombre son obligatorios.")
                    elif tiene_marcaciones and _normalizar_pin_zk(nuevo_pin.strip()) != _normalizar_pin_zk(u_pin.strip()):
                        err_updates.append("No se permite actualizar la Cédula / PIN porque el empleado ya tiene marcaciones.")
                    else:
                        try:
                            zk_w = ZK(ip_usr, port=port_usr, timeout=5)
                            conn_w = zk_w.connect()
                            try:
                                conn_w.set_user(
                                    uid=int(nuevo_uid),
                                    name=nom_limpio,
                                    privilege=0,
                                    password="",
                                    card=0,
                                    user_id=_normalizar_pin_zk(pin_final),
                                )
                                ok_updates.append(f"ID {pin_final} ({nom_limpio}) — Biométrico {sn_usr} / Área {area_usr}")
                            except Exception as ex_set:
                                err_updates.append(f"ID {pin_final}: {ex_set}")
                            finally:
                                conn_w.disconnect()
                        except Exception as ex_conn:
                            err_updates.append(f"Conexión al reloj: {ex_conn}")

                        if sincronizar_bd_emp:
                            conn_db = None
                            cur_db = None
                            try:
                                conn_db = get_conn()
                                cur_db = conn_db.cursor()
                                cur_db.execute(
                                    """
                                    INSERT INTO empleados (pin, cedula, nombres, empacadora_id, area, activo)
                                    VALUES (%s, %s, %s, %s, %s, TRUE)
                                    ON CONFLICT (pin) DO UPDATE SET
                                        cedula = EXCLUDED.cedula,
                                        nombres = EXCLUDED.nombres,
                                        empacadora_id = EXCLUDED.empacadora_id,
                                        area = EXCLUDED.area,
                                        activo = TRUE;
                                    """,
                                    (pin_final, pin_final, nom_limpio.upper(), hac_id_usr, area_usr),
                                )
                                cur_db.execute(
                                    """
                                    INSERT INTO empleado_haciendas (pin_empleado, empacadora_id, area_autorizada)
                                    VALUES (%s, %s, %s)
                                    ON CONFLICT DO NOTHING;
                                    """,
                                    (pin_final, hac_id_usr, area_usr),
                                )
                                conn_db.commit()
                            except Exception as ex_db:
                                if conn_db is not None:
                                    try:
                                        conn_db.rollback()
                                    except Exception:
                                        pass
                                err_updates.append(f"BD empleado {pin_final}: {ex_db}")
                            finally:
                                if cur_db is not None:
                                    try:
                                        cur_db.close()
                                    except Exception:
                                        pass
                                if conn_db is not None:
                                    try:
                                        conn_db.close()
                                    except Exception:
                                        pass

                    for ok_msg in ok_updates:
                        st.success(f"Guardado y actualizado: **{ok_msg}**")
                    for err_msg in err_updates:
                        st.error(err_msg)
                    if ok_updates:
                        st.session_state.pop(f"zk_users_{sn_usr}", None)

    elif opcion_activa == "🔄 Descargar":
        _titulo_con_ayuda(
            "📥 Descargar Asistencias",
            "Descarga marcaciones del reloj hacia PostgreSQL (y permite exportar CSV opcional o limpiar memoria del reloj cuando ya estén guardadas en BD).",
        )

        sel_desc_label = st.selectbox(
            "Seleccione el Reloj Biométrico objetivo:",
            list(pull_dict.keys()),
            key="sel_reloj_descarga",
        )
        sn_target, ip_target, port_target, _, _, _ = pull_dict[sel_desc_label]

        if st.button(
            "🚀 Descargar Marcaciones Ahora",
            type="primary",
            key="btn_descargar_marc_main",
        ):
            try:
                from zk import ZK

                with st.spinner(f"Conectando al reloj en {ip_target}:{port_target}..."):
                    zk = ZK(ip_target, port=port_target, timeout=5)
                    conn_zk = zk.connect()
                    try:
                        attendance = conn_zk.get_attendance()
                    finally:
                        conn_zk.disconnect()

                if attendance:
                    nuevos_count = 0
                    conn_db = get_conn()
                    cur_db = conn_db.cursor()
                    try:
                        for att in attendance:
                            pin_emp = _normalizar_pin_zk(str(att.user_id))
                            f_hora = att.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                            status = int(att.status) if hasattr(att, "status") else 1
                            try:
                                cur_db.execute(
                                    """
                                    INSERT INTO marcaciones (pin_empleado, fecha_hora, sn_dispositivo, estado_verificacion)
                                    VALUES (%s, %s, %s, %s)
                                    ON CONFLICT ON CONSTRAINT uq_marcacion_unica DO NOTHING;
                                    """,
                                    (pin_emp, f_hora, sn_target, status),
                                )
                                if cur_db.rowcount > 0:
                                    nuevos_count += 1
                            except Exception:
                                conn_db.rollback()
                        conn_db.commit()
                    finally:
                        cur_db.close()
                        conn_db.close()
                    st.success(f"¡Sincronización exitosa! Se guardaron {nuevos_count} marcaciones nuevas en PostgreSQL.")
                else:
                    st.info("El reloj respondió, pero no devolvió registros nuevos.")
            except Exception as ex:
                st.error(f"Error al conectar con el reloj: {ex}")

        st.divider()
        st.caption("Opcional: exportar CSV desde PostgreSQL o limpiar memoria del reloj tras descargar a la base de datos.")
        df_resp = obtener_reporte_marcaciones_respaldo(sn_target)
        c_exp, c_clr = st.columns([1.4, 1.6])
        with c_exp:
            if not df_resp.empty:
                st.download_button(
                    label=f"⬇️ Exportar CSV ({len(df_resp)} reg.)",
                    data=df_resp.to_csv(index=False).encode("utf-8-sig"),
                    file_name=f"marcaciones_{sn_target}_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                    mime="text/csv",
                    use_container_width=True,
                    key=f"btn_dl_respaldo_{sn_target}",
                )
        with c_clr:
            if st.button(
                "🧹 Limpiar Memoria del Reloj",
                use_container_width=True,
                key=f"btn_clear_att_{sn_target}",
            ):
                from zk import ZK

                try:
                    zk_c = ZK(ip_target, port=port_target, timeout=6)
                    conn_c = zk_c.connect()
                    try:
                        conn_c.clear_attendance()
                    finally:
                        conn_c.disconnect()
                    st.success(f"Memoria de marcaciones limpiada en `{sn_target}`.")
                except Exception as ex_c:
                    st.error(f"No se pudo limpiar la memoria del reloj: {ex_c}")

    elif opcion_activa == "📤 Enviar Datos":
        sel_env_label = st.selectbox(
            "Seleccione el Reloj Biométrico objetivo:",
            list(pull_dict.keys()),
            key="sel_reloj_envio",
        )
        _, ip_target, port_target, hac_id_target, area_fisica_target, _ = pull_dict[sel_env_label]

        df_emps_reloj = run_query(
            """
            SELECT DISTINCT e.pin, e.nombres
            FROM empleados e
            JOIN empleado_haciendas eh ON TRIM(e.pin) = TRIM(eh.pin_empleado)
            WHERE eh.empacadora_id = %s
              AND UPPER(TRIM(eh.area_autorizada)) = %s
              AND e.activo = TRUE
            ORDER BY e.nombres ASC;
            """,
            (hac_id_target, area_fisica_target),
            fetch=True,
        )

        _titulo_con_ayuda(
            f"📤 Enviar Empleados ({len(df_emps_reloj)} en {area_fisica_target})",
            f"Envía al biométrico objetivo los colaboradores activos autorizados para esta hacienda y el área {area_fisica_target}.",
        )

        if st.button(
            "👥 Enviar Base de Empleados al Biométrico",
            type="secondary",
            key="btn_enviar_emps_main",
        ):
            if df_emps_reloj.empty:
                st.warning(f"No hay empleados activos autorizados para esta hacienda y el área '{area_fisica_target}'.")
            else:
                try:
                    with st.spinner(f"Enviando {len(df_emps_reloj)} empleados al reloj {ip_target}:{port_target}..."):
                        enviados, errores = enviar_empleados_a_reloj(ip_target, port_target, df_emps_reloj)
                    if errores:
                        st.warning(f"Se enviaron {enviados} empleados con {len(errores)} incidencia(s): {' | '.join(errores[:5])}")
                    else:
                        st.success(f"¡Sincronización completa! Se grabaron {enviados} empleados en el biométrico.")
                except Exception as ex:
                    st.error(f"Error al conectar con el dispositivo: {ex}")


def render():
    if "disp_modo_vista" not in st.session_state:
        st.session_state.disp_modo_vista = "listado"
    if "disp_editar_sn" not in st.session_state:
        st.session_state.disp_editar_sn = None
    if "disp_pagina" not in st.session_state:
        st.session_state.disp_pagina = 1
    if "disp_mostrar_escaner" not in st.session_state:
        st.session_state.disp_mostrar_escaner = False
    if "disp_estado_nonce" not in st.session_state:
        st.session_state.disp_estado_nonce = 0

    df_haciendas = run_query(
        """
        SELECT e.id, e.codigo, e.nombre, c.nombre AS compania
        FROM empacadoras e
        JOIN companias c ON e.compania_id = c.id
        WHERE e.activa = TRUE
        ORDER BY c.nombre ASC, e.codigo ASC;
        """,
        fetch=True,
    )

    with st.container():
        st.markdown('<span class="bc-emp-header-anchor"></span>', unsafe_allow_html=True)
        h_left, h_btn_add, h_btn_scan, h_btn_ref = st.columns([3.0, 1.35, 1.25, 1.15])
        with h_left:
            st.markdown('<div class="bc-emp-title">🖨️ Administración de Biométricos</div>', unsafe_allow_html=True)
        with h_btn_add:
            if st.session_state.disp_modo_vista != "listado":
                if st.button("← Listado", use_container_width=True, key="btn_disp_volver_lista"):
                    st.session_state.disp_modo_vista = "listado"
                    st.session_state.disp_editar_sn = None
                    st.rerun()
            else:
                if st.button("+ Registrar Dispositivo", type="primary", use_container_width=True, key="btn_disp_crear_top"):
                    st.session_state.disp_modo_vista = "crear"
                    st.session_state.disp_editar_sn = None
                    st.session_state.disp_mostrar_escaner = False
                    st.rerun()
        with h_btn_scan:
            lbl_scan = "Cerrar Escáner" if st.session_state.disp_mostrar_escaner else "🔍 Escáner de Red"
            if st.button(lbl_scan, use_container_width=True, key="btn_disp_scan_top"):
                st.session_state.disp_modo_vista = "listado"
                st.session_state.disp_mostrar_escaner = not st.session_state.disp_mostrar_escaner
                st.rerun()
        with h_btn_ref:
            if st.button("Actualizar Estado", use_container_width=True, key="btn_disp_refresh_top"):
                st.session_state.disp_estado_nonce += 1
                st.rerun()

    if st.session_state.disp_modo_vista == "listado":
        if st.session_state.disp_mostrar_escaner:
            with st.container():
                st.markdown('<span class="bc-emp-filter-anchor"></span>', unsafe_allow_html=True)
                _render_escaner_red()

        if df_haciendas.empty:
            st.info("No hay haciendas empacadoras registradas en el sistema.")
        else:
            filtro_hac_opts = {"Todas las haciendas": None}
            for _, r in df_haciendas.iterrows():
                filtro_hac_opts[f"[{r['codigo']}] {r['nombre']} ({r['compania']})"] = int(r["id"])

            with st.container():
                st.markdown('<span class="bc-emp-filter-anchor"></span>', unsafe_allow_html=True)
                filtro_sel = st.selectbox(
                    "Filtrar dispositivos por Hacienda Empacadora:",
                    list(filtro_hac_opts.keys()),
                    key="disp_filtro_hac",
                )
            hac_filtro_id = filtro_hac_opts[filtro_sel]

            if st.session_state.get("disp_ultimo_filtro") != hac_filtro_id:
                st.session_state.disp_ultimo_filtro = hac_filtro_id
                st.session_state.disp_pagina = 1

            base_sql = """
                SELECT d.sn, d.nombre AS dispositivo, e.codigo AS cod_emp, e.nombre AS empacadora,
                       d.rol AS area_fisica, COALESCE(d.firmware, '') AS firmware,
                       d.tipo_conexion, d.ip_address, d.port, d.ultima_conexion, d.empacadora_id
                FROM dispositivos d
                JOIN empacadoras e ON d.empacadora_id = e.id
            """
            params = []
            if hac_filtro_id:
                base_sql += " WHERE d.empacadora_id = %s"
                params.append(hac_filtro_id)

            base_sql += " ORDER BY e.codigo ASC, d.nombre ASC;"
            df_disp = run_query(base_sql, tuple(params) if params else None, fetch=True)

            if df_disp.empty:
                st.info("No hay dispositivos biométricos registrados para el filtro seleccionado.")
            else:
                total_reg = len(df_disp)
                total_pags = max(1, math.ceil(total_reg / POR_PAGINA))
                if st.session_state.disp_pagina > total_pags:
                    st.session_state.disp_pagina = 1
                pag_actual = st.session_state.disp_pagina

                ini_idx = (pag_actual - 1) * POR_PAGINA
                fin_idx = ini_idx + POR_PAGINA
                df_pag = df_disp.iloc[ini_idx:fin_idx].copy()

                firma_pag = tuple(
                    (
                        str(r["sn"]),
                        str(r["ip_address"] or "").strip(),
                        int(r["port"] or 4370),
                        str(r["ultima_conexion"] or ""),
                    )
                    for _, r in df_pag.iterrows()
                )
                estados_red = _obtener_estados_red_cache(firma_pag, st.session_state.disp_estado_nonce)

                with st.container():
                    st.markdown('<span class="bc-emp-thead-anchor"></span>', unsafe_allow_html=True)
                    hc0, hc1, hc2, hc3, hc4, hc5, hc6 = st.columns([1.8, 1.8, 1.3, 1.25, 1.35, 1.35, 1.05])
                    hc0.markdown("**SN**")
                    hc1.markdown("**Localidad**")
                    hc2.markdown("**Área**")
                    hc3.markdown("**Estado**")
                    hc4.markdown("**Dirección IP**")
                    hc5.markdown("**Última Sincronización**")
                    hc6.markdown("**Acciones**")

                for idx_row, row in df_pag.iterrows():
                    sn_val = str(row["sn"])
                    nom_val = str(row["dispositivo"] or "")
                    loc_val = f"[{row['cod_emp']}] {row['empacadora']}"
                    area_val = _norm_area(row["area_fisica"]) or "—"
                    modo_detectado = estados_red.get(sn_val)
                    ip_val = str(row["ip_address"] or "—")
                    ult_val = str(row["ultima_conexion"] or "—")[:16] if row["ultima_conexion"] and not pd.isna(row["ultima_conexion"]) else "—"

                    estado_html = (
                        f'<span class="bc-emp-pill-activo">● {modo_detectado}</span>'
                        if modo_detectado
                        else '<span class="bc-emp-pill-inactivo">● Sin Conexión</span>'
                    )

                    rc0, rc1, rc2, rc3, rc4, rc5, rc6 = st.columns([1.8, 1.8, 1.3, 1.25, 1.35, 1.35, 1.05])
                    rc0.markdown(f"**{sn_val}**")
                    rc1.markdown(loc_val)
                    rc2.markdown(f"**{area_val}**")
                    rc3.markdown(estado_html, unsafe_allow_html=True)
                    rc4.markdown(ip_val)
                    rc5.markdown(ult_val)

                    b_edit, b_del = rc6.columns(2)
                    if b_edit.button("✏️", key=f"disp_edit_{sn_val}_{idx_row}", help="Modificar o eliminar dispositivo"):
                        st.session_state.disp_editar_sn = sn_val
                        st.session_state.disp_modo_vista = "editar"
                        st.rerun()
                    if b_del.button("🗑️", key=f"disp_del_{sn_val}_{idx_row}", help="Eliminar dispositivo"):
                        try:
                            run_query("DELETE FROM dispositivos WHERE sn=%s;", (sn_val,))
                            _obtener_estados_red_cache.clear()
                            st.success(f"¡Dispositivo '{nom_val}' eliminado correctamente!")
                            st.rerun()
                        except Exception as ex:
                            st.error(f"No se puede eliminar este dispositivo porque tiene marcaciones asociadas: {ex}")

                p_info, p_nav = st.columns([2.5, 3.5])
                p_info.markdown(
                    f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>',
                    unsafe_allow_html=True,
                )
                with p_nav:
                    cols_pag = st.columns(total_pags + 2)
                    if cols_pag[0].button("←", key="disp_pag_prev", disabled=(pag_actual <= 1), help="Página anterior"):
                        st.session_state.disp_pagina = max(1, pag_actual - 1)
                        st.rerun()
                    for num_p in range(1, total_pags + 1):
                        tipo_btn = "primary" if num_p == pag_actual else "secondary"
                        if cols_pag[num_p].button(str(num_p), type=tipo_btn, key=f"disp_pag_{num_p}"):
                            st.session_state.disp_pagina = num_p
                            st.rerun()
                    if cols_pag[-1].button("→", key="disp_pag_next", disabled=(pag_actual >= total_pags), help="Siguiente página"):
                        st.session_state.disp_pagina = min(total_pags, pag_actual + 1)
                        st.rerun()

        st.divider()
        _render_sincronizacion(df_haciendas)

    elif st.session_state.disp_modo_vista == "crear":
        _titulo_con_ayuda(
            "Registrar Nuevo Dispositivo ZKTeco",
            "Registra un reloj biométrico asignándole su hacienda empacadora, número de serie (SN), un área física previamente creada en BD, firmware (automático si se deja vacío en PULL) y datos de red.",
            nivel="sub",
        )

        if df_haciendas.empty:
            st.warning("Debe registrar al menos una hacienda empacadora antes de añadir dispositivos.")
        else:
            mapa_hac = {f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"]) for _, r in df_haciendas.iterrows()}
            labels_hac = list(mapa_hac.keys())

            d_hac_label = st.selectbox("Hacienda Empacadora Asignada *", labels_hac, key="crear_disp_hac")
            hac_id_crear = mapa_hac[d_hac_label]
            areas_bd_crear = _cargar_areas_sucursal_bd(hac_id_crear)
            tipos_bd = _cargar_tipos_conexion_bd()

            if not areas_bd_crear:
                st.warning(
                    "⚠️ Esta sucursal aún no tiene áreas físicas creadas en la base de datos. "
                    "Cree primero el área en **Gestión de Áreas (Ubicación Biométricos)** antes de registrar el biométrico."
                )
            else:
                with st.form("form_crear_dispositivo_clean", clear_on_submit=True):
                    col1, col2 = st.columns(2)
                    with col1:
                        d_sn = st.text_input("Número de Serie (SN) *")
                        d_nombre = st.text_input("Nombre / Alias Descriptivo del Reloj *")
                        d_rol = st.selectbox("Área Física de Control (Desde BD) *", areas_bd_crear)
                        d_fw = st.text_input(
                            "Firmware / Modelo",
                            value="",
                            placeholder="Se detecta automáticamente si queda vacío",
                        )
                    with col2:
                        d_tipo = st.selectbox("Tipo de Conexión *", tipos_bd)
                        d_ip = st.text_input("Dirección IP")
                        d_port = st.number_input("Puerto de Comunicación", min_value=1, max_value=65535, value=4370)

                    st.divider()
                    if st.form_submit_button("Guardar Dispositivo", type="primary", use_container_width=True):
                        sn_limpio = d_sn.strip()
                        nom_limpio = d_nombre.strip()
                        area_limpia = _norm_area(d_rol)
                        tipo_limpio = str(d_tipo or "").strip()
                        ip_limpia = d_ip.strip() if d_ip.strip() else None
                        puerto_limpio = int(d_port)
                        fw_limpio = _resolver_firmware_automatico(d_fw, tipo_limpio, ip_limpia, puerto_limpio)

                        if not sn_limpio or not nom_limpio or not area_limpia or not tipo_limpio:
                            st.error("SN, Nombre / Alias, Área Física y Tipo de Conexión son obligatorios.")
                        else:
                            try:
                                run_query(
                                    """
                                    INSERT INTO dispositivos (sn, empacadora_id, nombre, rol, firmware, tipo_conexion, ip_address, port)
                                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                                    ON CONFLICT (sn) DO UPDATE SET
                                        empacadora_id = EXCLUDED.empacadora_id,
                                        nombre = EXCLUDED.nombre,
                                        rol = EXCLUDED.rol,
                                        firmware = EXCLUDED.firmware,
                                        tipo_conexion = EXCLUDED.tipo_conexion,
                                        ip_address = EXCLUDED.ip_address,
                                        port = EXCLUDED.port;
                                    """,
                                    (
                                        sn_limpio,
                                        hac_id_crear,
                                        nom_limpio,
                                        area_limpia,
                                        fw_limpio,
                                        tipo_limpio,
                                        ip_limpia,
                                        puerto_limpio,
                                    ),
                                )
                                _obtener_estados_red_cache.clear()
                                fw_msg = f" · Firmware: `{fw_limpio}`" if fw_limpio else ""
                                st.success(f"¡Dispositivo '{nom_limpio}' guardado/actualizado en el área '{area_limpia}'{fw_msg}!")
                            except Exception as ex:
                                st.error(f"Error al guardar dispositivo '{sn_limpio}': {ex}")

    else:
        _titulo_con_ayuda(
            "Modificar o Eliminar Dispositivo Existente",
            "Actualiza la hacienda, área física, firmware (automático si se deja vacío en PULL), tipo de conexión, IP o puerto del biométrico, o elimínalo si no tiene marcaciones asociadas.",
            nivel="sub",
        )

        sn_buscar = st.session_state.get("disp_editar_sn")
        df_disp_ed = (
            run_query(
                """
                SELECT d.sn, d.nombre, d.empacadora_id, d.rol, COALESCE(d.firmware, '') AS firmware,
                       d.tipo_conexion, d.ip_address, d.port,
                       e.codigo AS cod_emp, e.nombre AS empacadora
                FROM dispositivos d
                JOIN empacadoras e ON d.empacadora_id = e.id
                WHERE d.sn = %s;
                """,
                (sn_buscar,),
                fetch=True,
            )
            if sn_buscar
            else pd.DataFrame()
        )

        if df_haciendas.empty or df_disp_ed.empty:
            st.info("Seleccione un dispositivo con el botón ✏️ del listado para editarlo.")
        else:
            mapa_hac = {f"[{r['codigo']}] {r['nombre']}": int(r["id"]) for _, r in df_haciendas.iterrows()}
            labels_hac = list(mapa_hac.keys())
            disp_actual = df_disp_ed.iloc[0]

            idx_hac_actual = next(
                (i for i, lbl in enumerate(labels_hac) if mapa_hac[lbl] == disp_actual["empacadora_id"]),
                0,
            )
            ed_hac_label = st.selectbox(
                "Hacienda Empacadora *",
                labels_hac,
                index=idx_hac_actual,
                key=f"edit_disp_hac_{disp_actual['sn']}",
            )
            hac_id_edit = mapa_hac[ed_hac_label]

            areas_bd_edit = _cargar_areas_sucursal_bd(hac_id_edit)
            rol_act_norm = _norm_area(disp_actual["rol"])
            if rol_act_norm and rol_act_norm not in areas_bd_edit:
                areas_bd_edit.insert(0, rol_act_norm)

            tipos_bd = _cargar_tipos_conexion_bd()
            tipo_act_str = str(disp_actual["tipo_conexion"] or "").strip()
            if tipo_act_str and tipo_act_str not in tipos_bd:
                tipos_bd.insert(0, tipo_act_str)

            if not areas_bd_edit:
                st.warning(
                    "⚠️ Esta sucursal no tiene áreas físicas registradas en la base de datos. "
                    "Cree primero el área en **Gestión de Áreas (Ubicación Biométricos)**."
                )
            else:
                idx_rol = areas_bd_edit.index(rol_act_norm) if rol_act_norm in areas_bd_edit else 0
                idx_tipo = tipos_bd.index(tipo_act_str) if tipo_act_str in tipos_bd else 0

                with st.form(f"form_editar_dispositivo_{disp_actual['sn']}"):
                    col1, col2 = st.columns(2)
                    with col1:
                        ed_sn = st.text_input("Número de Serie (SN) *", value=disp_actual["sn"], disabled=True)
                        ed_nombre = st.text_input("Nombre / Alias Descriptivo del Reloj *", value=disp_actual["nombre"])
                        ed_rol = st.selectbox("Área Física de Control (Desde BD) *", areas_bd_edit, index=idx_rol)
                        ed_fw = st.text_input(
                            "Firmware / Modelo",
                            value=disp_actual["firmware"] or "",
                            placeholder="Se detecta automáticamente si queda vacío",
                        )
                    with col2:
                        ed_tipo = st.selectbox("Tipo de Conexión *", tipos_bd, index=idx_tipo)
                        ed_ip = st.text_input("Dirección IP", value=disp_actual["ip_address"] or "")
                        ed_port = st.number_input("Puerto", min_value=1, max_value=65535, value=int(disp_actual["port"] or 4370))

                    st.divider()
                    db1, db2 = st.columns(2)
                    btn_d_upd = db1.form_submit_button("Actualizar Cambios", type="primary", use_container_width=True)
                    btn_d_del = db2.form_submit_button("🗑️ Eliminar Dispositivo", use_container_width=True)

                    if btn_d_upd:
                        area_ed_limpia = _norm_area(ed_rol)
                        tipo_ed_limpio = str(ed_tipo or "").strip()
                        ip_ed_limpia = ed_ip.strip() if ed_ip.strip() else None
                        puerto_ed_limpio = int(ed_port)
                        fw_ed_limpio = _resolver_firmware_automatico(ed_fw, tipo_ed_limpio, ip_ed_limpia, puerto_ed_limpio)

                        if not ed_nombre.strip() or not area_ed_limpia or not tipo_ed_limpio:
                            st.error("Nombre / Alias, Área Física y Tipo de Conexión son obligatorios.")
                        else:
                            try:
                                run_query(
                                    """
                                    UPDATE dispositivos
                                    SET empacadora_id=%s, nombre=%s, rol=%s, firmware=%s, tipo_conexion=%s, ip_address=%s, port=%s
                                    WHERE sn=%s;
                                    """,
                                    (
                                        hac_id_edit,
                                        ed_nombre.strip(),
                                        area_ed_limpia,
                                        fw_ed_limpio,
                                        tipo_ed_limpio,
                                        ip_ed_limpia,
                                        puerto_ed_limpio,
                                        disp_actual["sn"],
                                    ),
                                )
                                _obtener_estados_red_cache.clear()
                                st.success("¡Dispositivo actualizado correctamente!")
                                st.rerun()
                            except Exception as ex:
                                st.error(f"Error al actualizar: {ex}")

                    if btn_d_del:
                        try:
                            run_query("DELETE FROM dispositivos WHERE sn=%s;", (disp_actual["sn"],))
                            _obtener_estados_red_cache.clear()
                            st.session_state.disp_editar_sn = None
                            st.session_state.disp_modo_vista = "listado"
                            st.success("¡Dispositivo eliminado correctamente!")
                            st.rerun()
                        except Exception as ex:
                            st.error(f"No se puede eliminar este dispositivo porque tiene marcaciones asociadas: {ex}")