# -*- coding: utf-8 -*-
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import math
import socket
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
if str(_RAIZ_PROYECTO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_PROYECTO))

from db import get_conn
from sync_biometricos import sincronizar_area_biometricos

try:
    from views import sincronizacion as _sinc_vista
except ImportError:
    import sincronizacion as _sinc_vista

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


def _sincronizar_area_dispositivo(
    empacadora_id: int,
    area_fisica: str,
    incluir_plantillas: bool = True,
) -> str:
    """Envía colaboradores autorizados y plantillas de (empacadora_id, area_fisica) a los relojes del área."""
    try:
        rep = sincronizar_area_biometricos(
            empacadora_id=int(empacadora_id),
            area_fisica=_norm_area(area_fisica),
            accion="enviar",
            incluir_plantillas=bool(incluir_plantillas),
        )
        ok_d = int(rep.get("dispositivos_ok") or 0)
        tot_d = int(rep.get("total_dispositivos") or 0)
        emp_a = int(rep.get("empleados_autorizados") or 0)
        tpl_e = sum(int(x.get("plantillas_enviadas", 0) or 0) for x in (rep.get("detalle") or []))
        if tot_d == 0:
            return " · Sin relojes con IP configurada en el área para envío directo."
        return f" · Sincronización área: {ok_d}/{tot_d} reloj(es) OK, {emp_a} colaborador(es), {tpl_e} plantilla(s)."
    except Exception as ex:
        return f" · Aviso sincronización área: {ex}"


def _aplicar_hallazgo_a_registro(hallazgo: dict, tipos_bd: list[str]) -> None:
    """Rellena los campos del formulario de registro con los datos detectados en red."""
    ip_h = str(hallazgo.get("Dirección IP Activa") or "").strip()
    puertos_h = str(hallazgo.get("Puertos en Escucha") or "").strip()
    sn_h = str(hallazgo.get("Número de Serie (SN)") or "").strip()
    fw_h = str(hallazgo.get("Firmware Detectado") or "").strip()

    puerto_sel = 4370
    for p_tok in puertos_h.split(","):
        p_clean = p_tok.strip()
        if p_clean.isdigit():
            puerto_sel = int(p_clean)
            if puerto_sel == 4370:
                break

    sn_limpio = "" if sn_h in ("", "No disponible por SDK", "No reportado", "Puerto HTTP/ADMS u otro") else sn_h
    fw_limpio = "" if fw_h in ("", "No reportado", "—") else fw_h
    alias_sugerido = f"ZK-{ip_h.split('.')[-1]}" if ip_h else "ZK-BIOMETRICO"

    st.session_state["reg_disp_sn"] = sn_limpio
    st.session_state["reg_disp_nombre"] = alias_sugerido
    st.session_state["reg_disp_ip"] = ip_h
    st.session_state["reg_disp_port"] = puerto_sel if 1 <= puerto_sel <= 65535 else 4370
    st.session_state["reg_disp_fw"] = fw_limpio
    if "PULL_SDK" in tipos_bd:
        st.session_state["reg_disp_tipo"] = "PULL_SDK"
    st.session_state["reg_disp_auto_msg"] = (
        f"Cargado desde red: IP `{ip_h}` · Puerto `{puerto_sel}`"
        + (f" · SN `{sn_limpio}`" if sn_limpio else "")
        + (f" · Firmware `{fw_limpio}`" if fw_limpio else "")
    )


def _render_escaner_red(tipos_bd: list[str] | None = None):
    """Renderiza el escáner de red local por segmento IP / VLAN y puertos para autocompletar el registro."""
    _titulo_con_ayuda(
        "🔍 Escáner de Red Local para Biométricos ZKTeco",
        "Indique el prefijo de red y los puertos a verificar para detectar IPs activas, puertos en escucha, Número de Serie (SN) y firmware.",
        nivel="sub",
    )

    col_e1, col_e2, col_e3 = st.columns([2, 2, 1.2])
    with col_e1:
        segmento_input = st.text_input(
            "Prefijo de Red / Segmento IP *",
            value=st.session_state.get("scan_seg_input", ""),
            placeholder="Ej: 192.168.1",
            key="scan_seg_input",
        )
    with col_e2:
        puertos_input = st.text_input(
            "Puertos a Escanear (separados por coma)",
            value=st.session_state.get("scan_ports_input", ""),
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

            st.session_state.disp_scan_resultados = {
                "prefix": prefix,
                "puertos_lbl": puertos_lbl,
                "hallazgos": hallazgos,
            }

            if hallazgos and tipos_bd is not None:
                _aplicar_hallazgo_a_registro(hallazgos[0], tipos_bd)

    scan_cache = st.session_state.get("disp_scan_resultados")
    if scan_cache is not None:
        prefix_c = scan_cache["prefix"]
        puertos_c = scan_cache["puertos_lbl"]
        hallazgos_c = scan_cache["hallazgos"]

        if hallazgos_c:
            st.success(f"¡Se encontraron {len(hallazgos_c)} equipo(s) activo(s) respondiendo en el segmento `{prefix_c}.x`!")
            st.dataframe(pd.DataFrame(hallazgos_c), use_container_width=True, hide_index=True)

            st.caption("Seleccione un equipo detectado para actualizar automáticamente los campos del registro:")
            for idx_h, h_item in enumerate(hallazgos_c):
                ip_h = str(h_item.get("Dirección IP Activa") or "").strip()
                puertos_h = str(h_item.get("Puertos en Escucha") or "").strip()
                sn_h = str(h_item.get("Número de Serie (SN)") or "").strip()
                fw_h = str(h_item.get("Firmware Detectado") or "").strip()

                c_info, c_btn = st.columns([4.2, 1.3])
                with c_info:
                    st.markdown(
                        f"**{ip_h}** · Puertos: `{puertos_h}` · SN: `{sn_h or '—'}` · Firmware: `{fw_h or '—'}`"
                    )
                with c_btn:
                    if st.button(
                        "⚡ Rellenar Registro",
                        key=f"btn_add_scan_reg_{idx_h}_{ip_h}",
                        type="primary",
                        use_container_width=True,
                    ):
                        tipos_ref = tipos_bd if tipos_bd is not None else _cargar_tipos_conexion_bd()
                        _aplicar_hallazgo_a_registro(h_item, tipos_ref)
                        st.rerun()
        else:
            st.warning(
                f"No se detectaron equipos respondiendo en los puertos `{puertos_c}` dentro del segmento `{prefix_c}.x`."
            )


def _inicializar_campos_registro(tipos_bd: list[str]) -> None:
    st.session_state.setdefault("reg_disp_sn", "")
    st.session_state.setdefault("reg_disp_nombre", "")
    st.session_state.setdefault("reg_disp_ip", "")
    st.session_state.setdefault("reg_disp_port", 4370)
    st.session_state.setdefault("reg_disp_fw", "")
    st.session_state.setdefault("reg_disp_tipo", tipos_bd[0] if tipos_bd else "PULL_SDK")
    if st.session_state["reg_disp_tipo"] not in tipos_bd and tipos_bd:
        st.session_state["reg_disp_tipo"] = tipos_bd[0]


def render():
    if "disp_modo_vista" not in st.session_state:
        st.session_state.disp_modo_vista = "listado"
    if "disp_editar_sn" not in st.session_state:
        st.session_state.disp_editar_sn = None
    if "disp_pagina" not in st.session_state:
        st.session_state.disp_pagina = 1
    if "disp_estado_nonce" not in st.session_state:
        st.session_state.disp_estado_nonce = 0
    if "disp_scan_resultados" not in st.session_state:
        st.session_state.disp_scan_resultados = None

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

    modo_actual = st.session_state.disp_modo_vista

    with st.container():
        st.markdown('<span class="bc-emp-header-anchor"></span>', unsafe_allow_html=True)
        if modo_actual == "listado":
            h_left, h_btn_1, h_btn_2, h_btn_3 = st.columns([3.4, 1.5, 1.35, 1.25])
            with h_left:
                st.markdown('<div class="bc-emp-title">🖨️ Administración de Biométricos</div>', unsafe_allow_html=True)
            with h_btn_1:
                if st.button("+ Registrar Dispositivo", type="primary", use_container_width=True, key="btn_disp_crear_top"):
                    st.session_state.disp_modo_vista = "crear"
                    st.session_state.disp_editar_sn = None
                    st.rerun()
            with h_btn_2:
                if st.button("🔄 Sincronización", type="secondary", use_container_width=True, key="btn_disp_sync_top"):
                    st.session_state.disp_modo_vista = "sincronizar"
                    st.session_state.disp_editar_sn = None
                    st.rerun()
            with h_btn_3:
                if st.button("Actualizar Estado", use_container_width=True, key="btn_disp_refresh_top"):
                    st.session_state.disp_estado_nonce += 1
                    st.rerun()
        else:
            h_left, h_btn_back = st.columns([5.8, 1.5])
            with h_left:
                st.markdown('<div class="bc-emp-title">🖨️ Administración de Biométricos</div>', unsafe_allow_html=True)
            with h_btn_back:
                if st.button("← Retroceder", type="secondary", use_container_width=True, key=f"btn_disp_retroceder_{modo_actual}"):
                    st.session_state.disp_modo_vista = "listado"
                    st.session_state.disp_editar_sn = None
                    st.rerun()

    if st.session_state.disp_modo_vista == "sincronizar":
        _sinc_vista.render(df_haciendas)
        return

    if st.session_state.disp_modo_vista == "listado":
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

    elif st.session_state.disp_modo_vista == "crear":
        _titulo_con_ayuda(
            "Registrar Nuevo Dispositivo ZKTeco",
            "Escanea la red aquí mismo para autocompletar SN, IP, puerto y firmware, o ingrésalos manualmente y asigna sucursal y área física.",
            nivel="sub",
        )

        if df_haciendas.empty:
            st.warning("Debe registrar al menos una hacienda empacadora antes de añadir dispositivos.")
        else:
            mapa_hac = {f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"]) for _, r in df_haciendas.iterrows()}
            labels_hac = list(mapa_hac.keys())
            tipos_bd = _cargar_tipos_conexion_bd()
            _inicializar_campos_registro(tipos_bd)

            d_hac_label = st.selectbox("Hacienda Empacadora Asignada *", labels_hac, key="crear_disp_hac")
            hac_id_crear = mapa_hac[d_hac_label]
            areas_bd_crear = _cargar_areas_sucursal_bd(hac_id_crear)

            _render_escaner_red(tipos_bd=tipos_bd)

            if msg_auto := st.session_state.get("reg_disp_auto_msg"):
                st.info(msg_auto)

            if not areas_bd_crear:
                st.warning(
                    "⚠️ Esta sucursal aún no tiene áreas físicas creadas en la base de datos. "
                    "Cree primero el área en **Gestión de Áreas (Ubicación Biométricos)** antes de registrar el biométrico."
                )
            else:
                with st.form("form_crear_dispositivo_unificado", clear_on_submit=False):
                    col1, col2 = st.columns(2)
                    with col1:
                        d_sn = st.text_input("Número de Serie (SN) *", key="reg_disp_sn")
                        d_nombre = st.text_input("Nombre / Alias Descriptivo del Reloj *", key="reg_disp_nombre")
                        d_rol = st.selectbox("Área Física de Control (Desde BD) *", areas_bd_crear, key="reg_disp_area")
                        d_fw = st.text_input(
                            "Firmware / Modelo",
                            placeholder="Se detecta automáticamente si queda vacío",
                            key="reg_disp_fw",
                        )
                    with col2:
                        d_tipo = st.selectbox("Tipo de Conexión *", tipos_bd, key="reg_disp_tipo")
                        d_ip = st.text_input("Dirección IP", key="reg_disp_ip")
                        d_port = st.number_input(
                            "Puerto de Comunicación",
                            min_value=1,
                            max_value=65535,
                            key="reg_disp_port",
                        )

                    sync_al_crear = st.checkbox(
                        "Enviar colaboradores y plantillas autorizadas de esta área al guardar (ideal para reemplazo de biométrico)",
                        value=True,
                        key="reg_disp_sync",
                    )
                    inc_tpl_crear = st.checkbox(
                        "Incluir plantillas biométricas (huellas/rostros) según firmware",
                        value=True,
                        key="reg_disp_tpl",
                    )

                    st.divider()
                    if st.form_submit_button("Guardar Dispositivo", type="primary", use_container_width=True):
                        sn_limpio = str(d_sn or "").strip()
                        nom_limpio = str(d_nombre or "").strip()
                        area_limpia = _norm_area(d_rol)
                        tipo_limpio = str(d_tipo or "").strip()
                        ip_limpia = str(d_ip or "").strip() or None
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
                                st.session_state["reg_disp_sn"] = ""
                                st.session_state["reg_disp_nombre"] = ""
                                st.session_state["reg_disp_ip"] = ""
                                st.session_state["reg_disp_port"] = 4370
                                st.session_state["reg_disp_fw"] = ""
                                st.session_state.pop("reg_disp_auto_msg", None)

                                sync_msg = (
                                    _sincronizar_area_dispositivo(hac_id_crear, area_limpia, inc_tpl_crear)
                                    if sync_al_crear
                                    else ""
                                )
                                fw_msg = f" · Firmware: `{fw_limpio}`" if fw_limpio else ""
                                st.success(
                                    f"¡Dispositivo '{nom_limpio}' guardado/actualizado en el área '{area_limpia}'{fw_msg}!{sync_msg}"
                                )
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

                    sync_al_editar = st.checkbox(
                        "Enviar colaboradores y plantillas autorizadas de esta área al actualizar",
                        value=True,
                    )
                    inc_tpl_editar = st.checkbox(
                        "Incluir plantillas biométricas (huellas/rostros) según firmware",
                        value=True,
                    )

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
                                sync_msg = (
                                    _sincronizar_area_dispositivo(hac_id_edit, area_ed_limpia, inc_tpl_editar)
                                    if sync_al_editar
                                    else ""
                                )
                                st.success(f"¡Dispositivo actualizado correctamente!{sync_msg}")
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