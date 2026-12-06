# -*- coding: utf-8 -*-
from configparser import ConfigParser
from datetime import date
from pathlib import Path
import sys
import pandas as pd
import streamlit as st

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from db import get_conn
from views.horarios import render_horarios
from views.horas_extras import render_horas_extras
from views.turno import render_turnos


def _run_query(sql: str, params=None, fetch: bool = False):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(sql, params or ())
        if fetch:
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
            return pd.DataFrame(rows, columns=cols)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


@st.cache_data(ttl=120, show_spinner=False)
def _leer_config_rrhh() -> dict:
    """Lee parámetros por defecto de RR. HH. desde config.ini sin pisar reglas ni horarios."""
    defaults = {
        "receso_minutos_defecto": 60,
        "descontar_receso_defecto": True,
    }
    rutas_posibles = [
        Path(_ROOT_DIR) / "config.ini",
        Path(__file__).resolve().parent / "config.ini",
    ]
    cfg = ConfigParser()
    for ruta in rutas_posibles:
        if ruta.exists() and ruta.is_file():
            cfg.read(ruta, encoding="utf-8")
            break

    if cfg.has_section("rrhh"):
        if cfg.has_option("rrhh", "receso_minutos_defecto"):
            try:
                val_rec = int(cfg.get("rrhh", "receso_minutos_defecto").strip())
                if val_rec >= 0:
                    defaults["receso_minutos_defecto"] = val_rec
            except ValueError:
                pass
        if cfg.has_option("rrhh", "descontar_receso_defecto"):
            raw_desc = cfg.get("rrhh", "descontar_receso_defecto").strip().lower()
            if raw_desc in {"1", "true", "si", "sí", "yes", "on"}:
                defaults["descontar_receso_defecto"] = True
            elif raw_desc in {"0", "false", "no", "off"}:
                defaults["descontar_receso_defecto"] = False

    return defaults


def _sincronizar_form_regla(edit_rid):
    cfg_rrhh = _leer_config_rrhh()
    if st.session_state.get("rrhh_regla_form_loaded_id") == edit_rid:
        return

    if edit_rid is not None:
        df_r_ed = _run_query("SELECT * FROM rrhh_reglas_jornada WHERE id = %s;", (edit_rid,), fetch=True)
        if not df_r_ed.empty:
            r_actual = df_r_ed.iloc[0]
            st.session_state["r_nom_input"] = str(r_actual["nombre"] or "")
            st.session_state["r_sem_select"] = int(r_actual.get("tipo_semana") or 5)
            st.session_state["r_hdia_input"] = float(r_actual.get("horas_diarias") or 8.0)
            st.session_state["r_hsem_input"] = float(r_actual.get("horas_semanales") or 40.0)
            st.session_state["r_gent_input"] = int(r_actual.get("tolerancia_entrada_min") or 10)
            st.session_state["r_gsal_input"] = int(r_actual.get("tolerancia_salida_min") or 10)
            st.session_state["r_max_he_dia"] = float(r_actual.get("max_horas_extras_dia") or 4.0)
            st.session_state["r_max_he_sem"] = float(r_actual.get("max_horas_extras_sem") or 12.0)
            st.session_state["r_max_he_qui"] = float(r_actual.get("max_horas_extras_qui") or 24.0)
            st.session_state["r_max_he_mes"] = float(r_actual.get("max_horas_extras_mes") or 48.0)
            st.session_state["r_desc_rec_chk"] = bool(
                r_actual.get("descontar_receso_defecto")
                if pd.notna(r_actual.get("descontar_receso_defecto"))
                else cfg_rrhh["descontar_receso_defecto"]
            )
    else:
        st.session_state["r_nom_input"] = ""
        st.session_state["r_sem_select"] = 5
        st.session_state["r_hdia_input"] = 8.0
        st.session_state["r_hsem_input"] = 40.0
        st.session_state["r_gent_input"] = 10
        st.session_state["r_gsal_input"] = 10
        st.session_state["r_max_he_dia"] = 4.0
        st.session_state["r_max_he_sem"] = 12.0
        st.session_state["r_max_he_qui"] = 24.0
        st.session_state["r_max_he_mes"] = 48.0
        st.session_state["r_desc_rec_chk"] = bool(cfg_rrhh["descontar_receso_defecto"])

    st.session_state["rrhh_regla_form_loaded_id"] = edit_rid


def _render_listado_reglas():
    st.markdown("#### Reglas Registradas")
    df_r = _run_query(
        """
        SELECT id, nombre, tipo_semana, horas_diarias, horas_semanales,
               tolerancia_entrada_min, tolerancia_salida_min,
               max_horas_extras_dia, max_horas_extras_sem,
               max_horas_extras_qui, max_horas_extras_mes,
               descontar_receso_defecto, activo
        FROM rrhh_reglas_jornada
        ORDER BY id DESC;
        """,
        fetch=True,
    )
    if df_r.empty:
        st.caption("No hay reglas registradas.")
        return

    for idx, r in df_r.iterrows():
        rid = int(r["id"])
        c1, c2, c3, c4, c5, c6 = st.columns([2.0, 1.0, 1.0, 1.0, 2.0, 0.9])
        c1.markdown(f"**{r['nombre']}**")
        c2.markdown(f"Semana: **{int(r['tipo_semana'])}d**")
        c3.markdown(f"Diarias: **{float(r['horas_diarias']):.1f}h**")
        c4.markdown(f"Semanal: **{float(r['horas_semanales']):.1f}h**")
        c5.markdown(
            f"Topes HE: **D {float(r.get('max_horas_extras_dia') or 4):g}h | "
            f"S {float(r.get('max_horas_extras_sem') or 12):g}h | "
            f"Q {float(r.get('max_horas_extras_qui') or 24):g}h | "
            f"M {float(r.get('max_horas_extras_mes') or 48):g}h**"
        )
        b_ed, b_del = c6.columns(2)
        if b_ed.button("✏️", key=f"reg_ed_{rid}_{idx}", help="Editar regla"):
            st.session_state.rrhh_edit_regla_id = rid
            st.session_state.rrhh_regla_form_loaded_id = None
            st.rerun()
        if b_del.button("🗑️", key=f"reg_del_{rid}_{idx}", help="Eliminar regla"):
            _run_query("DELETE FROM rrhh_reglas_jornada WHERE id = %s;", (rid,))
            if st.session_state.get("rrhh_edit_regla_id") == rid:
                st.session_state.rrhh_edit_regla_id = None
                st.session_state.rrhh_regla_form_loaded_id = None
            st.rerun()


def render():
    cfg_rrhh = _leer_config_rrhh()
    st.session_state.setdefault("rrhh_edit_regla_id", None)

    st.title("👔 Módulo de RR. HH. — Horarios, Turnos y Horas Extras")
    st.caption(
        f"Receso por defecto (`config.ini`): **{int(cfg_rrhh['receso_minutos_defecto'])} min** | "
        f"Descontar receso: **{'Sí' if cfg_rrhh['descontar_receso_defecto'] else 'No'}**"
    )

    tab_reglas, tab_horarios, tab_turnos, tab_asig, tab_calc_extras = st.tabs([
        "⚙️ Reglas y Parámetros",
        "🕒 Horarios",
        "🔄 Turnos",
        "📌 Asignaciones",
        "⏱️ Cálculo H. Extras",
    ])

    with tab_reglas:
        st.subheader("Mantenimiento de Parámetros / Reglas de Jornada")
        edit_rid = st.session_state.get("rrhh_edit_regla_id")
        _sincronizar_form_regla(edit_rid)

        opciones_sem = [5, 7, 4]
        if st.session_state.get("r_sem_select") not in opciones_sem:
            st.session_state["r_sem_select"] = 5

        with st.container(border=True):
            c1, c2, c3, c4 = st.columns(4)
            nombre_r = c1.text_input("Nombre de la regla *", key="r_nom_input")
            tipo_sem = c2.selectbox("Días de la semana", opciones_sem, key="r_sem_select")
            h_dia = c3.number_input("Horas diarias", min_value=1.0, max_value=24.0, step=0.5, key="r_hdia_input")
            h_sem = c4.number_input("Horas semanales", min_value=1.0, max_value=168.0, step=1.0, key="r_hsem_input")

            cg1, cg2, cg3 = st.columns([1.5, 1.5, 3.0])
            g_ent = cg1.number_input("Tiempo de gracia entrada (min)", min_value=0, max_value=180, step=1, key="r_gent_input")
            g_sal = cg2.number_input("Tiempo de gracia salida (min)", min_value=0, max_value=180, step=1, key="r_gsal_input")
            with cg3:
                st.markdown("<div style='padding-top:26px;'></div>", unsafe_allow_html=True)
                desc_rec_regla = st.checkbox("Descontar receso/almuerzo por defecto", key="r_desc_rec_chk")

            st.markdown("**Topes Máximos de Horas Extras (Cálculo al tope)**")
            t1, t2, t3, t4 = st.columns(4)
            max_he_d = t1.number_input("Máx. H. Extras diarias", min_value=0.0, max_value=24.0, step=0.5, key="r_max_he_dia")
            max_he_s = t2.number_input("Máx. H. Extras semanales", min_value=0.0, max_value=100.0, step=1.0, key="r_max_he_sem")
            max_he_q = t3.number_input("Máx. H. Extras quincenales", min_value=0.0, max_value=200.0, step=1.0, key="r_max_he_qui")
            max_he_m = t4.number_input("Máx. H. Extras mensuales", min_value=0.0, max_value=400.0, step=1.0, key="r_max_he_mes")

            b_save_r, b_cancel_r = st.columns([1.4, 1.0])
            if b_save_r.button(
                "Actualizar regla" if edit_rid is not None else "Guardar regla",
                type="primary",
                key="btn_guardar_regla",
            ):
                if nombre_r.strip():
                    if edit_rid is not None:
                        _run_query(
                            """
                            UPDATE rrhh_reglas_jornada
                            SET nombre = %s, tipo_semana = %s, horas_diarias = %s, horas_semanales = %s,
                                tolerancia_entrada_min = %s, tolerancia_salida_min = %s,
                                max_horas_extras_dia = %s, max_horas_extras_sem = %s,
                                max_horas_extras_qui = %s, max_horas_extras_mes = %s,
                                descontar_receso_defecto = %s
                            WHERE id = %s;
                            """,
                            (
                                nombre_r.strip(),
                                int(tipo_sem),
                                float(h_dia),
                                float(h_sem),
                                int(g_ent),
                                int(g_sal),
                                float(max_he_d),
                                float(max_he_s),
                                float(max_he_q),
                                float(max_he_m),
                                bool(desc_rec_regla),
                                int(edit_rid),
                            ),
                        )
                        st.session_state.rrhh_edit_regla_id = None
                    else:
                        _run_query(
                            """
                            INSERT INTO rrhh_reglas_jornada (
                                nombre, tipo_semana, horas_diarias, horas_semanales,
                                tolerancia_entrada_min, tolerancia_salida_min,
                                max_horas_extras_dia, max_horas_extras_sem,
                                max_horas_extras_qui, max_horas_extras_mes,
                                descontar_receso_defecto
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (
                                nombre_r.strip(),
                                int(tipo_sem),
                                float(h_dia),
                                float(h_sem),
                                int(g_ent),
                                int(g_sal),
                                float(max_he_d),
                                float(max_he_s),
                                float(max_he_q),
                                float(max_he_m),
                                bool(desc_rec_regla),
                            ),
                        )
                    st.session_state.rrhh_regla_form_loaded_id = None
                    st.success("Regla guardada correctamente.")
                    st.rerun()
                else:
                    st.error("Ingrese un nombre para la regla.")

            if edit_rid is not None and b_cancel_r.button("Cancelar edición", key="btn_cancel_regla"):
                st.session_state.rrhh_edit_regla_id = None
                st.session_state.rrhh_regla_form_loaded_id = None
                st.rerun()

        st.divider()
        _render_listado_reglas()

    with tab_horarios:
        render_horarios()

    with tab_turnos:
        render_turnos()

    with tab_asig:
        st.subheader("Asignar a Empleado, Cargo o Departamento")
        df_turnos = _run_query("SELECT id, codigo, nombre FROM rrhh_turnos WHERE activo = TRUE ORDER BY nombre;", fetch=True)
        df_emps = _run_query("SELECT pin, nombres FROM empleados WHERE activo = TRUE ORDER BY nombres;", fetch=True)
        df_deps = _run_query("SELECT id, nombre FROM departamentos WHERE activo = TRUE ORDER BY nombre;", fetch=True)
        df_cars = _run_query("SELECT id, nombre FROM cargos WHERE activo = TRUE ORDER BY nombre;", fetch=True)

        if df_turnos.empty:
            st.info("Crea primero al menos un turno en la pestaña 'Turnos'.")
        else:
            mapa_turno = {f"[{r['codigo']}] {r['nombre']}": int(r["id"]) for _, r in df_turnos.iterrows()}
            ambito = st.selectbox("Asignar por:", ["EMPLEADO", "CARGO", "DEPARTAMENTO"], key="asig_ambito_sel")
            turno_sel = st.selectbox("Turno", list(mapa_turno.keys()), key="asig_turno_sel")

            pin_val, cargo_val, dep_val = None, None, None
            if ambito == "EMPLEADO" and not df_emps.empty:
                m_emp = {f"{r['nombres']} ({r['pin']})": str(r["pin"]) for _, r in df_emps.iterrows()}
                pin_val = m_emp[st.selectbox("Colaborador", list(m_emp.keys()), key="asig_emp_sel")]
            elif ambito == "CARGO" and not df_cars.empty:
                m_car = {str(r["nombre"]): int(r["id"]) for _, r in df_cars.iterrows()}
                cargo_val = m_car[st.selectbox("Cargo", list(m_car.keys()), key="asig_car_sel")]
            elif ambito == "DEPARTAMENTO" and not df_deps.empty:
                m_dep = {str(r["nombre"]): int(r["id"]) for _, r in df_deps.iterrows()}
                dep_val = m_dep[st.selectbox("Departamento", list(m_dep.keys()), key="asig_dep_sel")]

            fv1, fv2, _ = st.columns([1.2, 1.2, 2.6])
            vig_desde = fv1.date_input("Vigente desde", value=date.today(), key="asig_vig_desde")
            tiene_hasta = fv2.checkbox("Definir fecha fin", value=False, key="asig_tiene_hasta")
            vig_hasta = st.date_input("Vigente hasta", value=date.today(), key="asig_vig_hasta") if tiene_hasta else None

            prioridad = 1 if ambito == "EMPLEADO" else (2 if ambito == "CARGO" else 3)
            if st.button("Guardar asignación", type="primary", key="btn_guardar_asig"):
                if vig_hasta is not None and vig_hasta < vig_desde:
                    st.error("La fecha 'Vigente hasta' no puede ser menor que 'Vigente desde'.")
                else:
                    _run_query(
                        """
                        INSERT INTO rrhh_asignaciones (
                            ambito, pin_empleado, cargo_id, departamento_id,
                            turno_id, prioridad, vigente_desde, vigente_hasta
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                        """,
                        (ambito, pin_val, cargo_val, dep_val, mapa_turno[turno_sel], prioridad, vig_desde, vig_hasta),
                    )
                    st.success("Asignación guardada.")
                    st.rerun()

        df_a_ver = _run_query(
            """
            SELECT a.id, a.ambito, a.pin_empleado, c.nombre AS cargo, d.nombre AS departamento,
                   t.nombre AS turno, a.prioridad, a.vigente_desde, a.vigente_hasta, a.activo
            FROM rrhh_asignaciones a
            LEFT JOIN cargos c ON a.cargo_id = c.id
            LEFT JOIN departamentos d ON a.departamento_id = d.id
            LEFT JOIN rrhh_turnos t ON a.turno_id = t.id
            ORDER BY a.id DESC;
            """,
            fetch=True,
        )
        if not df_a_ver.empty:
            for idx_a, ra in df_a_ver.iterrows():
                aid = int(ra["id"])
                obj_txt = ra["pin_empleado"] or ra["cargo"] or ra["departamento"] or "-"
                vig_txt = f"{ra['vigente_desde']}" + (f" → {ra['vigente_hasta']}" if pd.notna(ra.get("vigente_hasta")) else " → Indefinida")
                ca1, ca2, ca3, ca4 = st.columns([1.5, 2.3, 2.4, 0.8])
                ca1.markdown(f"**{ra['ambito']}** (P{int(ra['prioridad'])})")
                ca2.markdown(f"{obj_txt}  \n<small style='color:#64748b;'>{vig_txt}</small>", unsafe_allow_html=True)
                ca3.markdown(f"Turno: **{ra['turno'] or '-'}**")
                if ca4.button("🗑️", key=f"asig_del_{aid}_{idx_a}", help="Eliminar asignación"):
                    _run_query("DELETE FROM rrhh_asignaciones WHERE id = %s;", (aid,))
                    st.rerun()

    with tab_calc_extras:
        render_horas_extras()