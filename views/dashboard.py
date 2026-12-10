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
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s;
        """,
        (tabla_cmd,),
    )
    cols_cmd = {str(r[0]).lower() for r in cur.fetchall()}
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


@st.cache_data(ttl=15, show_spinner=False)
def _obtener_resumen_dashboard() -> dict:
    """Obtiene conteos del dashboard, comandos PUSH/ADMS pendientes y estado por sucursal."""
    resumen = {
        "companias": 0,
        "sucursales": 0,
        "empleados": 0,
        "dispositivos": 0,
        "marcaciones_hoy": 0,
        "comandos_pendientes": 0,
        "df_comandos_pendientes": pd.DataFrame(),
        "tabla_comandos": None,
        "df_sucursales_estado": pd.DataFrame(
            columns=["codigo", "sucursal", "dispositivos", "ultima_conexion"]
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
            cur.execute(
                """
                SELECT e.codigo,
                       e.nombre AS sucursal,
                       COUNT(d.sn)::int AS dispositivos,
                       MAX(d.ultima_conexion) AS ultima_conexion
                FROM empacadoras e
                LEFT JOIN dispositivos d ON d.empacadora_id = e.id
                WHERE e.activa = TRUE
                GROUP BY e.id, e.codigo, e.nombre
                ORDER BY e.codigo ASC, e.nombre ASC;
                """
            )
            filas_s = cur.fetchall()
            if filas_s:
                resumen["df_sucursales_estado"] = pd.DataFrame(
                    filas_s, columns=["codigo", "sucursal", "dispositivos", "ultima_conexion"]
                )
        except Exception as exc_s:
            try:
                conn.rollback()
            except Exception:
                pass
            resumen["errores"].append(f"sucursales_estado: {exc_s}")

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


def _reactivar_comandos_pendientes_dash() -> tuple[bool, str]:
    """Marca como PENDIENTE los comandos encolados/con error/timeout para su envío PUSH/ADMS."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        tabla_cmd, cols_cmd = _obtener_tabla_y_columnas_comandos(cur)
        if not tabla_cmd:
            return False, "No se encontró tabla de cola de comandos PUSH/ADMS en la base de datos."

        if "estado" in cols_cmd:
            set_extra = ", actualizado_en = NOW()" if "actualizado_en" in cols_cmd else ""
            intentos_sql = ", intentos = COALESCE(intentos, 0) + 1" if "intentos" in cols_cmd else ""
            cur.execute(
                f"""
                UPDATE {tabla_cmd}
                SET estado = 'PENDIENTE'{intentos_sql}{set_extra}
                WHERE UPPER(COALESCE(estado::text, '')) IN ('ENCOLADO', 'ERROR', 'TIMEOUT', 'FAILED', 'REINTENTAR');
                """
            )
        conn.commit()
        cur.close()
        return True, f"Comandos pendientes reactivados en `{tabla_cmd}`."
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return False, f"Error al reactivar comandos pendientes: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _ejecutar_comandos_pendientes_dash(excluir_sin_dispositivo: bool = True) -> tuple[bool, str]:
    """Prepara comandos válidos de dispositivos activos en PENDIENTE y notifica al servicio ADMS si aplica."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        tabla_cmd, cols_cmd = _obtener_tabla_y_columnas_comandos(cur)
        if not tabla_cmd:
            return False, "No se encontró tabla de cola de comandos PUSH/ADMS en la base de datos."

        if "estado" not in cols_cmd:
            return False, f"La tabla `{tabla_cmd}` no tiene columna `estado`."

        set_extra = ", actualizado_en = NOW()" if "actualizado_en" in cols_cmd else ""
        intentos_sql = ", intentos = COALESCE(intentos, 0) + 1" if "intentos" in cols_cmd else ""
        filtro_sn = ""
        if excluir_sin_dispositivo and "sn" in cols_cmd:
            filtro_sn = " AND sn IN (SELECT sn FROM dispositivos WHERE sn IS NOT NULL)"

        cur.execute(
            f"""
            UPDATE {tabla_cmd}
            SET estado = 'PENDIENTE'{intentos_sql}{set_extra}
            WHERE UPPER(COALESCE(estado::text, '')) IN ('ENCOLADO', 'ERROR', 'TIMEOUT', 'FAILED', 'REINTENTAR', 'PENDIENTE')
            {filtro_sn};
            """
        )
        afectados = cur.rowcount
        conn.commit()
        cur.close()

        aviso_adms = _notificar_servicio_adms()
        msg = f"{afectados} comando(s) listos para envío en `{tabla_cmd}`."
        if aviso_adms:
            msg = f"{msg} {aviso_adms}"
        return True, msg
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return False, f"Error al ejecutar comandos pendientes: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def render(base_dir: Path | None = None) -> None:
    """Renderiza la vista del Dashboard General."""
    st.markdown(
        """
        <div class="bc-title-row">
            <h1>Panel de Control</h1>
            <span class="bc-help-badge" data-tooltip="Resumen operativo de compañías, sucursales, personal, dispositivos ZKTeco y marcaciones del día.">?</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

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
        _, col_m1, col_m2, col_m3, col_m4, col_m5, col_m6, _ = st.columns([0.08, 1, 1, 1, 1, 1, 1.1, 0.08])
        col_m1.metric("Compañías", datos_dash["companias"])
        col_m2.metric("Sucursales Activas", datos_dash["sucursales"])
        col_m3.metric("Empleados Activos", datos_dash["empleados"])
        col_m4.metric("Biométricos", datos_dash["dispositivos"])
        col_m5.metric("Marcaciones Hoy", datos_dash["marcaciones_hoy"])
        col_m6.metric("Cmds Pendientes", datos_dash["comandos_pendientes"])

        if datos_dash["errores"]:
            errores_txt = "\n".join(datos_dash["errores"])
            st.error(f"Errores en consultas del dashboard:\n{errores_txt}")

        st.markdown('<div class="bc-panel-card">', unsafe_allow_html=True)
        h_cmd1, h_cmd2, h_cmd3 = st.columns([3.0, 1.2, 1.8], vertical_alignment="center")
        tabla_cmd = datos_dash.get("tabla_comandos")
        total_cmd = int(datos_dash.get("comandos_pendientes", 0))
        with h_cmd1:
            if tabla_cmd:
                st.markdown(
                    f"**Comandos PUSH / ADMS Pendientes** (`{tabla_cmd}`): **{total_cmd}** en cola",
                )
            else:
                st.markdown(
                    "**Comandos PUSH / ADMS Pendientes:** Sin tabla de cola detectada en la BD",
                )
        with h_cmd2:
            st.session_state.setdefault("dash_mostrar_cmds", True)
            lbl_cmd = "Ocultar cola" if st.session_state.dash_mostrar_cmds else f"Ver cola ({total_cmd})"
            if st.button(lbl_cmd, use_container_width=True, key="btn_toggle_cmds_dash"):
                st.session_state.dash_mostrar_cmds = not st.session_state.dash_mostrar_cmds
                st.rerun()
        with h_cmd3:
            b_col1, b_col2 = st.columns(2)
            with b_col1:
                if st.button("Reactivar", use_container_width=True, key="btn_reactivar_cmds_dash"):
                    ok_r, msg_r = _reactivar_comandos_pendientes_dash()
                    _obtener_resumen_dashboard.clear()
                    if ok_r:
                        st.success(msg_r)
                    else:
                        st.warning(msg_r)
                    st.rerun()
            with b_col2:
                if st.button("Ejecutar cola", use_container_width=True, key="btn_ejecutar_cmds_dash"):
                    ok_e, msg_e = _ejecutar_comandos_pendientes_dash(excluir_sin_dispositivo=True)
                    _obtener_resumen_dashboard.clear()
                    if ok_e:
                        st.success(msg_e)
                    else:
                        st.warning(msg_e)
                    st.rerun()

        if st.session_state.dash_mostrar_cmds:
            df_cmds = datos_dash.get("df_comandos_pendientes")
            if df_cmds is not None and not df_cmds.empty:
                st.dataframe(df_cmds, use_container_width=True, hide_index=True)
            elif tabla_cmd:
                st.caption("No hay comandos pendientes en este momento.")
            else:
                st.caption("Se revisan automáticamente las tablas `comandos_biometricos`, `cola_comandos_adms`, `comandos_adms` y `comandos_push`.")
        st.markdown("</div>", unsafe_allow_html=True)

        col_conn, col_suc = st.columns([3, 2])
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

        with col_suc:
            st.markdown('<div class="bc-panel-card">', unsafe_allow_html=True)
            st.markdown(
                '<div class="bc-panel-header"><span>Sucursales</span><span>Estado</span></div>',
                unsafe_allow_html=True,
            )
            df_s = datos_dash.get("df_sucursales_estado")
            if df_s is not None and not df_s.empty:
                ahora_dt = datetime.now()
                for _, row_s in df_s.iterrows():
                    cod_s = str(row_s["codigo"] or "")
                    nom_s = str(row_s["sucursal"] or "")
                    num_d = int(row_s["dispositivos"] or 0)
                    ult_c = row_s["ultima_conexion"]

                    activa_reciente = False
                    if ult_c is not None and not pd.isna(ult_c):
                        dt_u = ult_c.to_pydatetime() if isinstance(ult_c, pd.Timestamp) else ult_c
                        if getattr(dt_u, "tzinfo", None) is not None:
                            dt_u = dt_u.replace(tzinfo=None)
                        activa_reciente = (ahora_dt - dt_u).total_seconds() <= umbral_seg

                    if activa_reciente:
                        pill_html = (
                            '<span class="bc-pill-ok" '
                            'style="background:#dcfce7;color:#15803d;border:1px solid #86efac;'
                            'padding:2px 10px;border-radius:999px;font-weight:600;font-size:0.82rem;">'
                            'En línea</span>'
                        )
                    elif num_d > 0:
                        pill_html = '<span class="bc-pill-warn">Con relojes</span>'
                    else:
                        pill_html = '<span class="bc-pill-warn">Sin reloj</span>'

                    st.markdown(
                        f'<div class="bc-hacienda-row"><span><strong>[{cod_s}]</strong> {nom_s} <small>({num_d})</small></span>{pill_html}</div>',
                        unsafe_allow_html=True,
                    )
            else:
                st.info("No hay sucursales activas registradas.")
            st.markdown("</div>", unsafe_allow_html=True)

        st.divider()
        st.caption("Seleccione una opción del menú lateral para gestionar catálogos, sincronizar relojes o auditar reportes.")
    else:
        st.warning("La base de datos no está conectada en este momento.")
        if db_detalle:
            st.caption(f"Detalle: {db_detalle}")
        if st.button("Reprobar conexión", use_container_width=True, key="btn_reprobar_conn_offline"):
            _obtener_resumen_dashboard.clear()
            st.session_state.db_status = verificar_conexion_db()
            st.rerun()