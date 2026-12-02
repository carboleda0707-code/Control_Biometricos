# -*- coding: utf-8 -*-
from datetime import datetime
import os
from pathlib import Path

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


@st.cache_data(ttl=15, show_spinner=False)
def _obtener_resumen_dashboard() -> dict:
    """Obtiene conteos del dashboard y estado por sucursal con caché breve."""
    resumen = {
        "companias": 0,
        "sucursales": 0,
        "empleados": 0,
        "dispositivos": 0,
        "marcaciones_hoy": 0,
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
        _, col_m1, col_m2, col_m3, col_m4, col_m5, _ = st.columns([0.12, 1, 1, 1, 1, 1, 0.12])
        col_m1.metric("Compañías", datos_dash["companias"])
        col_m2.metric("Sucursales Activas", datos_dash["sucursales"])
        col_m3.metric("Empleados Activos", datos_dash["empleados"])
        col_m4.metric("Biométricos", datos_dash["dispositivos"])
        col_m5.metric("Marcaciones Hoy", datos_dash["marcaciones_hoy"])

        if datos_dash["errores"]:
            st.error("Errores en consultas del dashboard:\n" + "\n".join(datos_dash["errores"]))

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