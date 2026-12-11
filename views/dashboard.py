# -*- coding: utf-8 -*-
from datetime import datetime
import os
from pathlib import Path
import urllib.error
import urllib.request

import pandas as pd
import streamlit as st

from config import settings
from db import get_conn


def _leer_cfg(clave: str, defecto=None):
    """Lee configuración desde settings o variables de entorno."""
    if hasattr(settings, clave):
        val = getattr(settings, clave)
        if val is not None and str(val).strip() != "":
            return val

    env_val = os.getenv(clave)
    if env_val is not None and str(env_val).strip() != "":
        return env_val

    return defecto


def _leer_bool_cfg(clave: str, defecto: bool = False) -> bool:
    val = _leer_cfg(clave, defecto)
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "si", "sí", "on", "activa")


def _leer_int_cfg(clave: str, defecto: int = 0) -> int:
    val = _leer_cfg(clave, defecto)
    try:
        return int(str(val).strip())
    except Exception:
        return defecto


def verificar_conexion_db() -> tuple[bool, str]:
    """Valida conexión activa a PostgreSQL sin exponer credenciales sensibles."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT 1;")
        cur.fetchone()
        cur.close()
        return True, "Conectada"
    except Exception as exc:
        return False, str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _obtener_columnas_tabla(cur, tabla: str) -> set[str]:
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s;
        """,
        (tabla,),
    )
    return {str(r[0]).lower() for r in cur.fetchall()}


def _obtener_tabla_y_columnas_comandos(cur) -> tuple[str | None, set[str]]:
    """Detecta la tabla activa de comandos PUSH/ADMS y sus columnas en minúsculas."""
    cur.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_name IN ('comandos_biometricos', 'cola_comandos_adms', 'comandos_adms', 'comandos_push')
        ORDER BY table_name ASC
        LIMIT 1;
        """
    )
    fila_t = cur.fetchone()
    if not fila_t:
        return None, set()

    tabla_cmd = str(fila_t[0])
    cols_cmd = _obtener_columnas_tabla(cur, tabla_cmd)
    return tabla_cmd, cols_cmd


def _notificar_servicio_adms() -> str | None:
    """Dispara opcionalmente un endpoint HTTP del servicio ADMS/PUSH si está configurado."""
    url = str(_leer_cfg("ADMS_DISPATCH_URL", "") or _leer_cfg("PUSH_DISPATCH_URL", "")).strip()
    if not url:
        return None

    req = urllib.request.Request(url, data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return f"Servicio ADMS notificado (HTTP {resp.status})."
    except urllib.error.URLError as exc:
        return f"Cola actualizada, pero el endpoint ADMS no respondió: {exc.reason}"
    except Exception as exc:
        return f"Cola actualizada, pero falló la notificación ADMS: {exc}"


def _formatear_dt_legible(valor) -> tuple[str, datetime | None]:
    """Devuelve texto formateado y datetime naive si el valor es válido."""
    if valor is None or pd.isna(valor):
        return "Sin reporte", None
    dt_obj = valor.to_pydatetime() if isinstance(valor, pd.Timestamp) else valor
    if not isinstance(dt_obj, datetime):
        return str(valor), None
    dt_naive = dt_obj.replace(tzinfo=None) if getattr(dt_obj, "tzinfo", None) is not None else dt_obj
    return dt_naive.strftime("%Y-%m-%d %H:%M:%S"), dt_naive


@st.cache_data(ttl=15, show_spinner=False)
def _obtener_resumen_dashboard() -> dict:
    """Obtiene conteos del dashboard, comandos pendientes y estado de áreas/biométricos."""
    resumen = {
        "companias": 0,
        "sucursales": 0,
        "empleados": 0,
        "dispositivos": 0,
        "marcaciones_hoy": 0,
        "comandos_pendientes": 0,
        "df_comandos_pendientes": pd.DataFrame(),
        "tabla_comandos": None,
        "df_areas_estado": pd.DataFrame(
            columns=[
                "area",
                "sn",
                "hacienda",
                "tipo_conexion",
                "ip_address",
                "puerto",
                "hora_biometrico",
                "ultima_conexion",
            ]
        ),
        "errores": [],
    }
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()

        consultas = [
            ("companias", "SELECT COUNT(*) FROM companias;"),
            ("sucursales", "SELECT COUNT(*) FROM empacadoras WHERE activa = TRUE;"),
            ("empleados", "SELECT COUNT(*) FROM empleados WHERE activo = TRUE;"),
            ("dispositivos", "SELECT COUNT(*) FROM dispositivos;"),
            ("marcaciones_hoy", "SELECT COUNT(*) FROM marcaciones WHERE fecha_hora::date = CURRENT_DATE;"),
        ]
        for clave, sql in consultas:
            try:
                cur.execute(sql)
                resumen[clave] = int(cur.fetchone()[0] or 0)
            except Exception as exc_q:
                try:
                    conn.rollback()
                except Exception:
                    pass
                resumen["errores"].append(f"{clave}: {exc_q}")

        try:
            tabla_cmd, cols_cmd = _obtener_tabla_y_columnas_comandos(cur)
            if tabla_cmd:
                resumen["tabla_comandos"] = tabla_cmd
                col_estado = next(
                    (c for c in ("estado", "status", "state") if c in cols_cmd),
                    None,
                )
                col_orden = next(
                    (c for c in ("id", "actualizado_en", "creado_en", "fecha_creacion", "created_at") if c in cols_cmd),
                    None,
                )
                if col_estado:
                    where_pend = (
                        f"UPPER(COALESCE({col_estado}::text, '')) IN "
                        "('PENDIENTE', 'PENDING', 'ENCOLADO', 'QUEUED', 'ERROR', 'FAILED', 'TIMEOUT', 'REINTENTAR')"
                    )
                else:
                    where_pend = "TRUE"

                cur.execute(f"SELECT COUNT(*) FROM {tabla_cmd} WHERE {where_pend};")
                resumen["comandos_pendientes"] = int(cur.fetchone()[0] or 0)

                order_sql = f" ORDER BY {col_orden} DESC" if col_orden else ""
                df_cmd = pd.read_sql_query(
                    f"SELECT * FROM {tabla_cmd} WHERE {where_pend}{order_sql} LIMIT 25;",
                    conn,
                )
                resumen["df_comandos_pendientes"] = df_cmd
        except Exception as exc_cmd:
            try:
                conn.rollback()
            except Exception:
                pass
            resumen["errores"].append(f"comandos_pendientes: {exc_cmd}")

        try:
            cols_disp = _obtener_columnas_tabla(cur, "dispositivos")
            cols_emp = _obtener_columnas_tabla(cur, "empacadoras")
            col_area_disp = next((c for c in ("rol", "area", "area_nombre", "nombre_area") if c in cols_disp), "rol")
            col_hora_bio = next(
                (
                    c
                    for c in (
                        "fecha_hora_dispositivo",
                        "hora_dispositivo",
                        "hora_reloj",
                        "fecha_hora_reloj",
                        "device_time",
                        "ultima_conexion",
                    )
                    if c in cols_disp
                ),
                None,
            )
            col_tipo = "tipo_conexion" if "tipo_conexion" in cols_disp else "NULL::text"
            col_ip = "ip_address" if "ip_address" in cols_disp else "NULL::text"
            col_puerto = "puerto" if "puerto" in cols_disp else "NULL::int"
            col_ult = "ultima_conexion" if "ultima_conexion" in cols_disp else "NULL::timestamp"
            expr_hora_bio = f"d.{col_hora_bio}" if col_hora_bio else "NULL::timestamp"

            filtros_where = []
            if "activo" in cols_disp:
                filtros_where.append("COALESCE(d.activo, TRUE) = TRUE")
            if "activa" in cols_emp:
                filtros_where.append("COALESCE(e.activa, TRUE) = TRUE")
            where_sql = f"WHERE {' AND '.join(filtros_where)}" if filtros_where else ""

            cur.execute(
                f"""
                SELECT
                    COALESCE(NULLIF(UPPER(TRIM(d.{col_area_disp}::text)), ''), 'SIN ÁREA') AS area,
                    COALESCE(d.sn::text, '') AS sn,
                    COALESCE(e.nombre::text, '') AS hacienda,
                    COALESCE({col_tipo}::text, 'PUSH_ADMS') AS tipo_conexion,
                    COALESCE({col_ip}::text, '') AS ip_address,
                    {col_puerto} AS puerto,
                    {expr_hora_bio} AS hora_biometrico,
                    {col_ult} AS ultima_conexion
                FROM dispositivos d
                LEFT JOIN empacadoras e ON d.empacadora_id = e.id
                {where_sql}
                ORDER BY area ASC, d.sn ASC;
                """
            )
            filas_a = cur.fetchall()
            if filas_a:
                resumen["df_areas_estado"] = pd.DataFrame(
                    filas_a,
                    columns=[
                        "area",
                        "sn",
                        "hacienda",
                        "tipo_conexion",
                        "ip_address",
                        "puerto",
                        "hora_biometrico",
                        "ultima_conexion",
                    ],
                )
        except Exception as exc_a:
            try:
                conn.rollback()
            except Exception:
                pass
            resumen["errores"].append(f"areas_estado: {exc_a}")

        cur.close()
    except Exception as exc_c:
        resumen["errores"].append(f"conexion: {exc_c}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return resumen


def _actualizar_hora_biometrico_con_pc(
    sn: str,
    area: str,
    tipo_conexion: str,
    ip_address: str,
    puerto,
    hora_pc: datetime,
) -> tuple[bool, str]:
    """Actualiza la hora del biométrico usando la hora actual del PC (vía PULL o comando ADMS)."""
    hora_str = hora_pc.strftime("%Y-%m-%d %H:%M:%S")
    sn_limpio = str(sn or "").strip()
    tipo_limpio = str(tipo_conexion or "").strip().upper()
    ip_limpia = str(ip_address or "").strip()

    if tipo_limpio != "PUSH_ADMS" and ip_limpia:
        try:
            puerto_int = int(puerto) if puerto is not None and not pd.isna(puerto) else 4370
        except Exception:
            puerto_int = 4370

        for ruta_mod in ("views.empleados_biometria", "services.zk_pull", "services.biometrico_pull"):
            try:
                mod = __import__(ruta_mod, fromlist=["establecer_hora_reloj_pull", "sincronizar_hora_reloj"])
                for fn_name in ("establecer_hora_reloj_pull", "sincronizar_hora_reloj"):
                    fn = getattr(mod, fn_name, None)
                    if callable(fn):
                        ok_r = fn(ip_limpia, puerto_int, hora_pc)
                        if ok_r is not False:
                            return True, f"Hora del PC ({hora_str}) enviada a {area} [{sn_limpio}]."
            except Exception:
                pass

    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        tabla_cmd, cols_cmd = _obtener_tabla_y_columnas_comandos(cur)
        if not tabla_cmd:
            return False, "No se encontró tabla de comandos para encolar la hora del PC."

        col_sn = next((c for c in ("sn", "sn_dispositivo", "device_sn") if c in cols_cmd), None)
        col_cmd = next((c for c in ("comando", "command", "cmd", "instruccion") if c in cols_cmd), None)
        col_estado = next((c for c in ("estado", "status", "state") if c in cols_cmd), None)

        if not col_sn or not col_cmd:
            return False, f"La tabla `{tabla_cmd}` no tiene columnas compatibles (`sn` / `comando`)."

        cols_ins = [col_sn, col_cmd]
        vals_ins = [sn_limpio, f"SET OPTIONS DateTime={hora_str}"]

        if col_estado:
            cols_ins.append(col_estado)
            vals_ins.append("PENDIENTE")

        for col_extra, val_extra in (
            ("area", area),
            ("creado_en", hora_pc),
            ("actualizado_en", hora_pc),
        ):
            if col_extra in cols_cmd and col_extra not in cols_ins:
                cols_ins.append(col_extra)
                vals_ins.append(val_extra)

        placeholders = ", ".join(["%s"] * len(cols_ins))
        cols_sql = ", ".join(cols_ins)
        cur.execute(
            f"INSERT INTO {tabla_cmd} ({cols_sql}) VALUES ({placeholders});",
            tuple(vals_ins),
        )
        conn.commit()
        cur.close()

        aviso_adms = _notificar_servicio_adms()
        msg = f"Hora del PC ({hora_str}) programada para {area} [{sn_limpio}] en `{tabla_cmd}`."
        if aviso_adms:
            msg = f"{msg} {aviso_adms}"
        return True, msg
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return False, f"No se pudo actualizar la hora del biométrico [{sn_limpio}]: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _reintentar_comandos_pendientes_dash(excluir_sin_dispositivo: bool = True) -> tuple[bool, str]:
    """Re-ejecuta los comandos pendientes: intenta sincronizar PULL si aplica y reencola/notifica PUSH."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        tabla_cmd, cols_cmd = _obtener_tabla_y_columnas_comandos(cur)
        if not tabla_cmd:
            return False, "No se encontró tabla de cola de comandos en la base de datos."

        if "estado" not in cols_cmd:
            return False, f"La tabla `{tabla_cmd}` no tiene columna `estado`."

        col_pin = next((c for c in ("pin_empleado", "pin", "user_pin", "cedula") if c in cols_cmd), None)
        col_sn = next((c for c in ("sn", "sn_dispositivo", "device_sn") if c in cols_cmd), None)
        col_id = "id" if "id" in cols_cmd else None

        set_act = ", actualizado_en = NOW()" if "actualizado_en" in cols_cmd else ""
        intentos_sql = ", intentos = COALESCE(intentos, 0) + 1" if "intentos" in cols_cmd else ""
        filtro_sn = ""
        if excluir_sin_dispositivo and col_sn:
            filtro_sn = f" AND {col_sn} IN (SELECT sn FROM dispositivos WHERE sn IS NOT NULL)"

        cur.execute(
            f"""
            SELECT *
            FROM {tabla_cmd}
            WHERE UPPER(COALESCE(estado::text, '')) IN ('ENCOLADO', 'ERROR', 'TIMEOUT', 'FAILED', 'REINTENTAR', 'PENDIENTE')
            {filtro_sn}
            LIMIT 100;
            """
        )
        cols_desc = [d[0].lower() for d in (cur.description or [])]
        filas_cmd = [dict(zip(cols_desc, r)) for r in cur.fetchall()]

        if not filas_cmd:
            cur.close()
            return True, f"No hay comandos pendientes para re-ejecutar en `{tabla_cmd}`."

        cur.execute(
            f"""
            UPDATE {tabla_cmd}
            SET estado = 'PENDIENTE'{intentos_sql}{set_act}
            WHERE UPPER(COALESCE(estado::text, '')) IN ('ENCOLADO', 'ERROR', 'TIMEOUT', 'FAILED', 'REINTENTAR', 'PENDIENTE')
            {filtro_sn};
            """
        )
        conn.commit()

        ejecutados_pull = 0
        reencolados_push = 0
        avisos_pull: list[str] = []

        try:
            from views.empleados_biometria import sincronizar_usuario_relojes_pull
        except Exception:
            sincronizar_usuario_relojes_pull = None

        for f_cmd in filas_cmd:
            pin_v = str(f_cmd.get(col_pin) or "").strip() if col_pin else ""
            sn_v = str(f_cmd.get(col_sn) or "").strip() if col_sn else ""
            cmd_id_v = f_cmd.get(col_id) if col_id else None

            es_pull_objetivo = False
            asigs_pull: list[tuple[int, str]] = []
            nom_v = pin_v or "COLABORADOR"
            act_v = True

            if pin_v:
                cur.execute(
                    """
                    SELECT nombres, COALESCE(activo, TRUE)
                    FROM empleados
                    WHERE pin = %s
                    LIMIT 1;
                    """,
                    (pin_v,),
                )
                row_e = cur.fetchone()
                if row_e:
                    nom_v = str(row_e[0] or pin_v)
                    act_v = bool(row_e[1])

                if sn_v:
                    cur.execute(
                        """
                        SELECT empacadora_id, UPPER(TRIM(rol)), COALESCE(UPPER(TRIM(tipo_conexion)), 'PULL_SDK'), ip_address
                        FROM dispositivos
                        WHERE sn = %s
                        LIMIT 1;
                        """,
                        (sn_v,),
                    )
                    row_d = cur.fetchone()
                    if row_d and row_d[0] is not None and row_d[1] and row_d[2] != "PUSH_ADMS" and str(row_d[3] or "").strip():
                        es_pull_objetivo = True
                        asigs_pull = [(int(row_d[0]), str(row_d[1]))]
                else:
                    cur.execute(
                        """
                        SELECT DISTINCT eh.empacadora_id, UPPER(TRIM(eh.area_autorizada))
                        FROM empleado_haciendas eh
                        JOIN dispositivos d
                          ON d.empacadora_id = eh.empacadora_id
                         AND UPPER(TRIM(d.rol)) = UPPER(TRIM(eh.area_autorizada))
                        WHERE eh.pin_empleado = %s
                          AND d.ip_address IS NOT NULL
                          AND TRIM(d.ip_address) <> ''
                          AND COALESCE(UPPER(TRIM(d.tipo_conexion)), 'PULL_SDK') <> 'PUSH_ADMS';
                        """,
                        (pin_v,),
                    )
                    asigs_pull = [(int(r[0]), str(r[1])) for r in cur.fetchall() if r[0] is not None and r[1]]
                    if asigs_pull:
                        es_pull_objetivo = True

            if es_pull_objetivo and sincronizar_usuario_relojes_pull and asigs_pull:
                ok_p, errs_p, _ = sincronizar_usuario_relojes_pull(pin_v, nom_v, asigs_pull, activo=act_v)
                if ok_p > 0 and not errs_p:
                    ejecutados_pull += 1
                    if cmd_id_v is not None:
                        cur.execute(
                            f"UPDATE {tabla_cmd} SET estado = 'EJECUTADO'{set_act} WHERE {col_id} = %s;",
                            (cmd_id_v,),
                        )
                        conn.commit()
                else:
                    reencolados_push += 1
                    for e_item in errs_p or []:
                        if e_item not in avisos_pull:
                            avisos_pull.append(e_item)
            else:
                reencolados_push += 1

        cur.close()
        aviso_adms = _notificar_servicio_adms()
        partes = [f"Re-ejecución en `{tabla_cmd}`: {ejecutados_pull} aplicado(s) en reloj PULL, {reencolados_push} listo(s)/en cola."]
        if avisos_pull:
            partes.append("Avisos reloj: " + " | ".join(avisos_pull) + ".")
        if aviso_adms:
            partes.append(aviso_adms)
        return True, " ".join(partes)
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return False, f"Error al re-ejecutar comandos pendientes: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def render(base_dir: Path | None = None) -> None:
    """Renderiza la vista del Dashboard General equilibrada en una pantalla."""
    if "db_status" not in st.session_state:
        st.session_state.db_status = verificar_conexion_db()

    db_ok, db_detalle = st.session_state.db_status
    modo_hibrido = _leer_bool_cfg("RAILWAY_ENABLED", False)
    heartbeat_seg = _leer_int_cfg("PUSH_HEARTBEAT_SEGUNDOS", 300)
    umbral_seg = max(heartbeat_seg, _leer_int_cfg("DASHBOARD_ONLINE_MIN_SEG", 300))

    db_host = str(_leer_cfg("DB_HOST", ""))
    db_port = str(_leer_cfg("DB_PORT", ""))
    db_name = str(_leer_cfg("DB_NAME", ""))
    db_user = str(_leer_cfg("DB_USER", ""))
    server_port = str(_leer_cfg("SERVER_PORT", ""))

    if db_ok:
        datos_dash = _obtener_resumen_dashboard()
        tabla_cmd = datos_dash.get("tabla_comandos")
        total_cmd = int(datos_dash.get("comandos_pendientes", 0))
        st.session_state.setdefault("dash_mostrar_cmds", False)

        h_tit, h_cmd1, h_cmd2, h_cmd3 = st.columns([2.1, 2.35, 1.05, 1.50], vertical_alignment="center")
        with h_tit:
            st.markdown(
                """
                <style>
                .block-container {
                    padding-top: 1.35rem !important;
                    padding-bottom: 0.75rem !important;
                }
                div[data-testid="stVerticalBlock"] {
                    gap: 0.55rem !important;
                }
                hr, div[data-testid="stDivider"] {
                    display: none !important;
                }
                div[data-testid="stMarkdownContainer"] > p:empty,
                div[data-testid="stMarkdownContainer"] > div:empty,
                div[data-testid="stMarkdownContainer"]:has(> div.bc-panel-card:empty) {
                    display: none !important;
                    height: 0 !important;
                    margin: 0 !important;
                    padding: 0 !important;
                }
                .bc-title-row {
                    margin-top: 0.25rem !important;
                    margin-bottom: 0 !important;
                    padding: 0 !important;
                }
                .bc-title-row h1 {
                    font-size: 1.45rem !important;
                    margin: 0 !important;
                    line-height: 1.2 !important;
                }
                div[data-testid="stMetric"] {
                    padding: 12px 14px !important;
                }
                div[data-testid="stMetricLabel"] p {
                    font-size: 0.78rem !important;
                    margin-bottom: 2px !important;
                }
                div[data-testid="stMetricValue"] {
                    font-size: 1.40rem !important;
                    line-height: 1.15 !important;
                }
                .bc-panel-card {
                    padding: 14px 18px !important;
                    margin-bottom: 0 !important;
                }
                .bc-panel-header {
                    margin-bottom: 10px !important;
                    font-size: 0.96rem !important;
                }
                .bc-conn-grid {
                    gap: 9px 12px !important;
                }
                .bc-conn-item {
                    padding: 9px 12px !important;
                }
                .bc-conn-label {
                    font-size: 0.70rem !important;
                    margin-bottom: 2px !important;
                }
                .bc-conn-val {
                    font-size: 0.90rem !important;
                }
                .bc-area-row {
                    padding: 7px 10px !important;
                    margin-bottom: 6px !important;
                    border-radius: 10px !important;
                    border: 1px solid #e2e8f0 !important;
                    background: #f8fafc !important;
                }
                .bc-area-times {
                    font-size: 0.74rem !important;
                    color: #334155 !important;
                    margin-top: 2px !important;
                }
                div[data-testid="stButton"] > button {
                    min-height: 32px !important;
                    height: 32px !important;
                    padding: 2px 10px !important;
                    font-size: 0.78rem !important;
                }
                </style>
                <div class="bc-title-row">
                    <h1>Panel de Control</h1>
                    <span class="bc-help-badge" data-tooltip="Resumen operativo de compañías, sucursales, personal, dispositivos ZKTeco y marcaciones del día.">?</span>
                </div>
                """,
                unsafe_allow_html=True,
            )
        with h_cmd1:
            if tabla_cmd:
                st.markdown(
                    f"<div style='font-size:0.86rem; text-align:right; padding-right:4px;'>"
                    f"<strong>Comandos Pendientes</strong> (<code>{tabla_cmd}</code>): <strong>{total_cmd}</strong> en cola"
                    f"</div>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    "<div style='font-size:0.86rem; text-align:right;'><strong>Comandos Pendientes:</strong> Sin tabla de cola</div>",
                    unsafe_allow_html=True,
                )
        with h_cmd2:
            lbl_cmd = "Ocultar cola" if st.session_state.dash_mostrar_cmds else f"Ver cola ({total_cmd})"
            if st.button(lbl_cmd, use_container_width=True, key="btn_toggle_cmds_dash"):
                st.session_state.dash_mostrar_cmds = not st.session_state.dash_mostrar_cmds
                st.rerun()
        with h_cmd3:
            if st.button("Re-ejecutar pendientes", type="primary", use_container_width=True, key="btn_reejecutar_cmds_dash"):
                with st.spinner("Re-ejecutando comandos pendientes..."):
                    ok_e, msg_e = _reintentar_comandos_pendientes_dash(excluir_sin_dispositivo=True)
                _obtener_resumen_dashboard.clear()
                if ok_e:
                    st.success(msg_e)
                else:
                    st.warning(msg_e)
                st.rerun()

        if st.session_state.dash_mostrar_cmds:
            df_cmds = datos_dash.get("df_comandos_pendientes")
            if df_cmds is not None and not df_cmds.empty:
                st.dataframe(df_cmds, use_container_width=True, hide_index=True, height=210)
            elif tabla_cmd:
                st.caption("No hay comandos pendientes en este momento.")
            else:
                st.caption("Se revisan automáticamente las tablas `comandos_biometricos`, `cola_comandos_adms`, `comandos_adms` y `comandos_push`.")

        _, col_m1, col_m2, col_m3, col_m4, col_m5, col_m6, _ = st.columns([0.04, 1, 1, 1, 1, 1, 1.05, 0.04])
        col_m1.metric("Compañías", datos_dash["companias"])
        col_m2.metric("Sucursales Activas", datos_dash["sucursales"])
        col_m3.metric("Empleados Activos", datos_dash["empleados"])
        col_m4.metric("Biométricos", datos_dash["dispositivos"])
        col_m5.metric("Marcaciones Hoy", datos_dash["marcaciones_hoy"])
        col_m6.metric("Cmds Pendientes", datos_dash["comandos_pendientes"])

        if datos_dash["errores"]:
            errores_txt = "\n".join(datos_dash["errores"])
            st.error(f"Errores en consultas del dashboard:\n{errores_txt}")

        col_conn, col_areas = st.columns([2.85, 2.55])
        with col_conn:
            badge_html = (
                f'<span class="bc-conn-badge-ok">BD Conectada ({db_name})</span>'
                if db_ok
                else '<span class="bc-conn-badge-err">BD Sin conexión</span>'
            )
            estado_replica = "Activa" if modo_hibrido else "Desactivada"
            st.markdown(
                f"""
                <div class="bc-panel-card">
                    <div class="bc-panel-header">
                        <span>Estado de Conexión</span>
                        {badge_html}
                    </div>
                    <div class="bc-conn-grid">
                        <div class="bc-conn-item">
                            <div class="bc-conn-label">Host / Puerto</div>
                            <div class="bc-conn-val">{db_host}:{db_port}</div>
                        </div>
                        <div class="bc-conn-item">
                            <div class="bc-conn-label">Base de datos</div>
                            <div class="bc-conn-val">{db_name}</div>
                        </div>
                        <div class="bc-conn-item">
                            <div class="bc-conn-label">Usuario</div>
                            <div class="bc-conn-val">{db_user}</div>
                        </div>
                        <div class="bc-conn-item">
                            <div class="bc-conn-label">Puerto servicio</div>
                            <div class="bc-conn-val">{server_port}</div>
                        </div>
                        <div class="bc-conn-item">
                            <div class="bc-conn-label">Réplica nube</div>
                            <div class="bc-conn-val">{estado_replica}</div>
                        </div>
                        <div class="bc-conn-item">
                            <div class="bc-conn-label">Heartbeat PUSH</div>
                            <div class="bc-conn-val">{heartbeat_seg}s</div>
                        </div>
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            if not db_ok and db_detalle:
                st.caption(f"Detalle de conexión: {db_detalle}")
            if st.button("Reprobar conexión", use_container_width=True, key="btn_reprobar_conn_panel"):
                _obtener_resumen_dashboard.clear()
                st.session_state.db_status = verificar_conexion_db()
                st.rerun()

        with col_areas:
            st.markdown('<div class="bc-panel-card">', unsafe_allow_html=True)
            st.markdown(
                '<div class="bc-panel-header"><span>Áreas</span><span>Estado</span></div>',
                unsafe_allow_html=True,
            )
            df_a = datos_dash.get("df_areas_estado")
            if df_a is not None and not df_a.empty:
                ahora_pc = datetime.now()
                hora_pc_txt = ahora_pc.strftime("%Y-%m-%d %H:%M:%S")
                for idx_a, row_a in enumerate(df_a.to_dict(orient="records")):
                    area_nom = str(row_a.get("area") or "SIN ÁREA")
                    sn_bio = str(row_a.get("sn") or "")
                    hac_nom = str(row_a.get("hacienda") or "")
                    tipo_cx = str(row_a.get("tipo_conexion") or "PUSH_ADMS")
                    ip_bio = str(row_a.get("ip_address") or "")
                    puerto_bio = row_a.get("puerto")

                    bio_txt, dt_bio = _formatear_dt_legible(row_a.get("hora_biometrico"))
                    _, dt_ult = _formatear_dt_legible(row_a.get("ultima_conexion"))
                    ref_dt = dt_ult or dt_bio

                    activa_reciente = False
                    if ref_dt is not None:
                        activa_reciente = (ahora_pc - ref_dt).total_seconds() <= umbral_seg

                    if activa_reciente:
                        pill_html = (
                            '<span class="bc-pill-ok" '
                            'style="background:#dcfce7;color:#15803d;border:1px solid #86efac;'
                            'padding:1px 8px;border-radius:999px;font-weight:600;font-size:0.74rem;">'
                            'En línea</span>'
                        )
                    else:
                        pill_html = (
                            '<span class="bc-pill-warn" '
                            'style="background:#fef3c7;color:#b45309;border:1px solid #fcd34d;'
                            'padding:1px 8px;border-radius:999px;font-weight:600;font-size:0.74rem;">'
                            'Sin reporte</span>'
                        )

                    sub_hac = f" · {hac_nom}" if hac_nom else ""
                    r_info, r_btn = st.columns([3.35, 1.35], vertical_alignment="center")
                    with r_info:
                        st.markdown(
                            f"""
                            <div class="bc-area-row">
                                <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
                                    <span style="font-size:0.83rem;"><strong>{area_nom}</strong> <small>({sn_bio}{sub_hac})</small></span>
                                    {pill_html}
                                </div>
                                <div class="bc-area-times">
                                    <strong>Biométrico:</strong> {bio_txt} &nbsp;|&nbsp; <strong>PC:</strong> {hora_pc_txt}
                                </div>
                            </div>
                            """,
                            unsafe_allow_html=True,
                        )
                    with r_btn:
                        if st.button(
                            "Sync hora PC",
                            key=f"btn_sync_hora_pc_{idx_a}_{sn_bio}",
                            use_container_width=True,
                            help="Actualiza la hora del biométrico con la hora actual del PC",
                        ):
                            ok_h, msg_h = _actualizar_hora_biometrico_con_pc(
                                sn=sn_bio,
                                area=area_nom,
                                tipo_conexion=tipo_cx,
                                ip_address=ip_bio,
                                puerto=puerto_bio,
                                hora_pc=datetime.now(),
                            )
                            _obtener_resumen_dashboard.clear()
                            if ok_h:
                                st.success(msg_h)
                            else:
                                st.warning(msg_h)
                            st.rerun()
            else:
                st.info("No hay áreas/biométricos activos registrados.")
            st.markdown("</div>", unsafe_allow_html=True)
    else:
        st.markdown(
            """
            <div class="bc-title-row">
                <h1>Panel de Control</h1>
                <span class="bc-help-badge" data-tooltip="Resumen operativo de compañías, sucursales, personal, dispositivos ZKTeco y marcaciones del día.">?</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
        st.warning("La base de datos no está conectada en este momento.")
        if db_detalle:
            st.caption(f"Detalle: {db_detalle}")
        if st.button("Reprobar conexión", use_container_width=True, key="btn_reprobar_conn_offline"):
            _obtener_resumen_dashboard.clear()
            st.session_state.db_status = verificar_conexion_db()
            st.rerun()