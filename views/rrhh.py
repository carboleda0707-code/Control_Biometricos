from datetime import date, timedelta
from pathlib import Path
import sys
import pandas as pd
import streamlit as st

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from db import get_conn
from views.horarios import duracion_programada_horario, render_horarios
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


def _asegurar_tablas_rrhh():
    _run_query("""
        CREATE TABLE IF NOT EXISTS rrhh_reglas_jornada (
            id SERIAL PRIMARY KEY,
            compania_id INT REFERENCES companias(id) ON DELETE CASCADE,
            nombre VARCHAR(120) NOT NULL,
            tipo_semana SMALLINT NOT NULL DEFAULT 5 CHECK (tipo_semana IN (4, 5, 7)),
            horas_diarias NUMERIC(5, 2) NOT NULL DEFAULT 8.00 CHECK (horas_diarias > 0),
            horas_semanales NUMERIC(5, 2) NOT NULL DEFAULT 40.00 CHECK (horas_semanales > 0),
            tolerancia_entrada_min INT NOT NULL DEFAULT 10 CHECK (tolerancia_entrada_min >= 0),
            tolerancia_salida_min INT NOT NULL DEFAULT 10 CHECK (tolerancia_salida_min >= 0),
            descontar_receso_defecto BOOLEAN NOT NULL DEFAULT TRUE,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW()
        );
    """)
    _run_query("ALTER TABLE rrhh_reglas_jornada DROP CONSTRAINT IF EXISTS rrhh_reglas_jornada_tipo_semana_check;")
    _run_query("ALTER TABLE rrhh_reglas_jornada ADD CONSTRAINT rrhh_reglas_jornada_tipo_semana_check CHECK (tipo_semana IN (4, 5, 7));")
    _run_query("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS tolerancia_entrada_min INT NOT NULL DEFAULT 10;")
    _run_query("ALTER TABLE rrhh_reglas_jornada ADD COLUMN IF NOT EXISTS tolerancia_salida_min INT NOT NULL DEFAULT 10;")

    _run_query("""
        CREATE TABLE IF NOT EXISTS rrhh_horarios (
            id SERIAL PRIMARY KEY,
            empacadora_id INT REFERENCES empacadoras(id) ON DELETE SET NULL,
            codigo VARCHAR(30) UNIQUE NOT NULL,
            nombre VARCHAR(120) NOT NULL,
            hora_entrada TIME NOT NULL,
            hora_salida TIME NOT NULL,
            cruza_medianoche BOOLEAN NOT NULL DEFAULT FALSE,
            receso_minutos INT NOT NULL DEFAULT 60 CHECK (receso_minutos >= 0),
            descontar_receso BOOLEAN NOT NULL DEFAULT TRUE,
            dias_semana VARCHAR(30) NOT NULL DEFAULT '1,2,3,4,5',
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW()
        );
    """)
    _run_query("""
        CREATE TABLE IF NOT EXISTS rrhh_turnos (
            id SERIAL PRIMARY KEY,
            regla_id INT REFERENCES rrhh_reglas_jornada(id) ON DELETE SET NULL,
            codigo VARCHAR(30) UNIQUE NOT NULL,
            nombre VARCHAR(120) NOT NULL,
            descripcion VARCHAR(255) DEFAULT '',
            es_rotativo BOOLEAN NOT NULL DEFAULT FALSE,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW()
        );
    """)
    _run_query("""
        CREATE TABLE IF NOT EXISTS rrhh_turno_horarios (
            turno_id INT NOT NULL REFERENCES rrhh_turnos(id) ON DELETE CASCADE,
            horario_id INT NOT NULL REFERENCES rrhh_horarios(id) ON DELETE CASCADE,
            orden SMALLINT NOT NULL DEFAULT 1,
            PRIMARY KEY (turno_id, horario_id)
        );
    """)
    _run_query("""
        CREATE TABLE IF NOT EXISTS rrhh_asignaciones (
            id SERIAL PRIMARY KEY,
            ambito VARCHAR(20) NOT NULL CHECK (ambito IN ('EMPLEADO', 'CARGO', 'DEPARTAMENTO')),
            pin_empleado VARCHAR(30) REFERENCES empleados(pin) ON DELETE CASCADE,
            cargo_id INT REFERENCES cargos(id) ON DELETE CASCADE,
            departamento_id INT REFERENCES departamentos(id) ON DELETE CASCADE,
            turno_id INT REFERENCES rrhh_turnos(id) ON DELETE SET NULL,
            horario_id INT REFERENCES rrhh_horarios(id) ON DELETE SET NULL,
            regla_id INT REFERENCES rrhh_reglas_jornada(id) ON DELETE SET NULL,
            prioridad SMALLINT NOT NULL DEFAULT 10,
            vigente_desde DATE NOT NULL DEFAULT CURRENT_DATE,
            vigente_hasta DATE,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT NOW()
        );
    """)


def _seleccionar_horario_para_fecha(horarios_turno: list[pd.Series], f_dia: date) -> pd.Series | None:
    if not horarios_turno:
        return None
    iso_dow = str(f_dia.isoweekday())
    for hr in horarios_turno:
        dias_raw = str(hr.get("dias_semana") or "")
        dias_set = {d.strip() for d in dias_raw.split(",") if d.strip()}
        if iso_dow in dias_set:
            return hr
    return horarios_turno[0]


def _calcular_horas_extras_rango(fecha_ini: date, fecha_fin: date) -> pd.DataFrame:
    df_marc = _run_query(
        """
        SELECT pin_empleado, fecha_hora
        FROM marcaciones
        WHERE fecha_hora::date BETWEEN %s AND %s
        ORDER BY pin_empleado, fecha_hora;
        """,
        (fecha_ini, fecha_fin),
        fetch=True,
    )
    if df_marc.empty:
        return pd.DataFrame()

    df_emp = _run_query(
        """
        SELECT e.pin, e.nombres, e.departamento_id, e.cargo_id, e.empacadora_id,
               d.nombre AS departamento, c.nombre AS cargo
        FROM empleados e
        LEFT JOIN departamentos d ON e.departamento_id = d.id
        LEFT JOIN cargos c ON e.cargo_id = c.id;
        """,
        fetch=True,
    )
    df_asig = _run_query(
        """
        SELECT a.*,
               r.nombre AS regla_nombre,
               r.tipo_semana,
               r.horas_diarias,
               r.horas_semanales,
               r.tolerancia_entrada_min,
               r.tolerancia_salida_min,
               t.nombre AS turno_nombre
        FROM rrhh_asignaciones a
        LEFT JOIN rrhh_turnos t ON a.turno_id = t.id
        LEFT JOIN rrhh_reglas_jornada r ON COALESCE(a.regla_id, t.regla_id) = r.id
        WHERE a.activo = TRUE;
        """,
        fetch=True,
    )
    df_reg_tabla = _run_query(
        """
        SELECT id, nombre, tipo_semana, horas_diarias, horas_semanales,
               tolerancia_entrada_min, tolerancia_salida_min
        FROM rrhh_reglas_jornada
        WHERE activo = TRUE
        ORDER BY id ASC
        LIMIT 1;
        """,
        fetch=True,
    )
    df_th = _run_query(
        """
        SELECT th.turno_id, th.orden, h.*
        FROM rrhh_turno_horarios th
        JOIN rrhh_horarios h ON th.horario_id = h.id
        WHERE h.activo = TRUE
        ORDER BY th.turno_id, th.orden ASC, h.id ASC;
        """,
        fetch=True,
    )
    df_hor_all = _run_query(
        "SELECT * FROM rrhh_horarios WHERE activo = TRUE;",
        fetch=True,
    )

    if not df_reg_tabla.empty:
        rt = df_reg_tabla.iloc[0]
        base_tipo_sem = int(rt["tipo_semana"])
        base_h_dia = float(rt["horas_diarias"])
        base_h_sem = float(rt["horas_semanales"])
        base_gracia_ent = int(rt.get("tolerancia_entrada_min") or 0)
        base_gracia_sal = int(rt.get("tolerancia_salida_min") or 0)
        base_label = f"{rt['nombre']} ({base_tipo_sem}d / {base_h_sem:g}h)"
    else:
        base_tipo_sem = 5
        base_h_dia = 8.0
        base_h_sem = 40.0
        base_gracia_ent = 0
        base_gracia_sal = 0
        base_label = f"{base_tipo_sem}d / {base_h_sem:g}h"

    horarios_por_turno: dict[int, list[pd.Series]] = {}
    if not df_th.empty:
        for _, r_th in df_th.iterrows():
            horarios_por_turno.setdefault(int(r_th["turno_id"]), []).append(r_th)

    horarios_por_id: dict[int, pd.Series] = {}
    if not df_hor_all.empty:
        for _, r_h in df_hor_all.iterrows():
            horarios_por_id[int(r_h["id"])] = r_h

    def _canon_pin(p: str) -> str:
        s = str(p or "").strip()
        return s.lstrip("0") or "0" if s.isdigit() else s

    emp_por_canon = {}
    for _, er in df_emp.iterrows():
        emp_por_canon[_canon_pin(er["pin"])] = er

    def _resolver_esquema_empleado(er, f_dia: date):
        pin_e = str(er["pin"])
        dep_e = er.get("departamento_id")
        car_e = er.get("cargo_id")
        if not df_asig.empty:
            for ambito_col, val_col, target in [
                ("EMPLEADO", "pin_empleado", pin_e),
                ("CARGO", "cargo_id", car_e),
                ("DEPARTAMENTO", "departamento_id", dep_e),
            ]:
                if pd.notna(target):
                    sub = df_asig[(df_asig["ambito"] == ambito_col) & (df_asig[val_col] == target)]
                    if not sub.empty:
                        r0 = sub.sort_values("prioridad").iloc[0]
                        t_id = r0.get("turno_id")
                        h_id = r0.get("horario_id")
                        hr_sel = None
                        if pd.notna(t_id):
                            hr_sel = _seleccionar_horario_para_fecha(horarios_por_turno.get(int(t_id), []), f_dia)
                        elif pd.notna(h_id) and int(h_id) in horarios_por_id:
                            hr_sel = horarios_por_id[int(h_id)]

                        t_sem = int(r0["tipo_semana"]) if pd.notna(r0.get("tipo_semana")) else base_tipo_sem
                        h_d = float(r0["horas_diarias"]) if pd.notna(r0.get("horas_diarias")) else base_h_dia
                        h_s = float(r0["horas_semanales"]) if pd.notna(r0.get("horas_semanales")) else base_h_sem
                        g_ent = int(r0["tolerancia_entrada_min"]) if pd.notna(r0.get("tolerancia_entrada_min")) else base_gracia_ent
                        g_sal = int(r0["tolerancia_salida_min"]) if pd.notna(r0.get("tolerancia_salida_min")) else base_gracia_sal
                        h_prog = duracion_programada_horario(hr_sel) if hr_sel is not None else h_d
                        nom_hr = f" [{hr_sel['codigo']}]" if hr_sel is not None and "codigo" in hr_sel else ""
                        nom_esq = r0.get("turno_nombre") or r0.get("regla_nombre") or base_label
                        esq = f"{str(nom_esq)}{nom_hr}"
                        return (t_sem, h_d, h_s, h_prog, g_ent, g_sal, esq)
        return (base_tipo_sem, base_h_dia, base_h_sem, base_h_dia, base_gracia_ent, base_gracia_sal, base_label)

    df_marc["fecha"] = pd.to_datetime(df_marc["fecha_hora"]).dt.date
    df_marc["canon"] = df_marc["pin_empleado"].apply(_canon_pin)

    diarios = []
    for (canon_p, f_dia), grp in df_marc.groupby(["canon", "fecha"]):
        if canon_p not in emp_por_canon:
            continue
        er = emp_por_canon[canon_p]
        horas_brutas = 0.0
        novedad = "OK"
        t_min_str = None
        t_max_str = None
        if len(grp) >= 2:
            t_min = pd.to_datetime(grp["fecha_hora"]).min()
            t_max = pd.to_datetime(grp["fecha_hora"]).max()
            t_min_str = str(t_min)
            t_max_str = str(t_max)
            horas_brutas = round((t_max - t_min).total_seconds() / 3600.0, 2)
        else:
            t_unica = pd.to_datetime(grp["fecha_hora"]).min()
            t_min_str = str(t_unica)
            novedad = "Marcación incompleta (1 registro)"

        tipo_sem, h_dia_lim, h_sem_lim, h_prog, g_ent, g_sal, esq_txt = _resolver_esquema_empleado(er, f_dia)
        diarios.append({
            "pin": er["pin"],
            "colaborador": er["nombres"],
            "departamento": er.get("departamento") or "-",
            "cargo": er.get("cargo") or "-",
            "esquema": esq_txt,
            "fecha": f_dia,
            "primera_marca": t_min_str,
            "ultima_marca": t_max_str,
            "gracia_entrada_min": g_ent,
            "gracia_salida_min": g_sal,
            "semana_iso": f"{f_dia.isocalendar().year}-W{f_dia.isocalendar().week:02d}",
            "tipo_semana": tipo_sem,
            "horas_programadas": h_prog,
            "horas_diarias_regla": h_dia_lim,
            "horas_semanales_regla": h_sem_lim,
            "horas_trabajadas": horas_brutas,
            "novedad": novedad,
        })

    if not diarios:
        return pd.DataFrame()

    df_res = pd.DataFrame(diarios).sort_values(["pin", "fecha"]).reset_index(drop=True)
    horas_ord = []
    horas_ext = []

    for (_, _), g_sem in df_res.groupby(["pin", "semana_iso"], sort=False):
        acum_sem = 0.0
        for _, row in g_sem.iterrows():
            h_trab = float(row["horas_trabajadas"])
            h_dia_lim = min(float(row["horas_diarias_regla"]), float(row["horas_programadas"] or row["horas_diarias_regla"]))
            h_sem_lim = float(row["horas_semanales_regla"])

            restante_sem = max(0.0, h_sem_lim - acum_sem)
            ord_dia = round(max(0.0, min(h_trab, h_dia_lim, restante_sem)), 2)
            ext_dia = round(max(0.0, h_trab - ord_dia), 2)

            acum_sem += ord_dia
            horas_ord.append(ord_dia)
            horas_ext.append(ext_dia)

    df_res["horas_ordinarias"] = horas_ord
    df_res["horas_extras"] = horas_ext
    return df_res


def _sincronizar_form_regla(edit_rid):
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
    else:
        st.session_state["r_nom_input"] = ""
        st.session_state["r_sem_select"] = 5
        st.session_state["r_hdia_input"] = 8.0
        st.session_state["r_hsem_input"] = 40.0
        st.session_state["r_gent_input"] = 10
        st.session_state["r_gsal_input"] = 10

    st.session_state["rrhh_regla_form_loaded_id"] = edit_rid


def _render_listado_reglas():
    st.markdown("#### Reglas Registradas")
    df_r = _run_query(
        """
        SELECT id, nombre, tipo_semana, horas_diarias, horas_semanales,
               tolerancia_entrada_min, tolerancia_salida_min, activo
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
        c1, c2, c3, c4, c5, c6 = st.columns([2.3, 1.1, 1.1, 1.1, 1.4, 0.9])
        c1.markdown(f"**{r['nombre']}**")
        c2.markdown(f"Semana: **{int(r['tipo_semana'])}d**")
        c3.markdown(f"Diarias: **{float(r['horas_diarias']):.1f}h**")
        c4.markdown(f"Semanal: **{float(r['horas_semanales']):.1f}h**")
        c5.markdown(
            f"Gracia: **{int(r.get('tolerancia_entrada_min') or 0)}m / {int(r.get('tolerancia_salida_min') or 0)}m**"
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
    _asegurar_tablas_rrhh()
    st.session_state.setdefault("rrhh_edit_regla_id", None)

    st.title("👔 Módulo de RR. HH. — Horarios, Turnos y Horas Extras")

    tab_turnos, tab_reglas, tab_horarios, tab_asig, tab_extras = st.tabs([
        "🔄 Turnos",
        "⚙️ Reglas y Parámetros",
        "🕒 Horarios",
        "📌 Asignaciones",
        "⏱️ Horas Extras",
    ])

    with tab_turnos:
        render_turnos()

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

            cg1, cg2, _ = st.columns([1.5, 1.5, 3.0])
            g_ent = cg1.number_input("Tiempo de gracia entrada (min)", min_value=0, max_value=180, step=1, key="r_gent_input")
            g_sal = cg2.number_input("Tiempo de gracia salida (min)", min_value=0, max_value=180, step=1, key="r_gsal_input")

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
                                tolerancia_entrada_min = %s, tolerancia_salida_min = %s
                            WHERE id = %s;
                            """,
                            (nombre_r.strip(), int(tipo_sem), float(h_dia), float(h_sem), int(g_ent), int(g_sal), int(edit_rid)),
                        )
                        st.session_state.rrhh_edit_regla_id = None
                    else:
                        _run_query(
                            """
                            INSERT INTO rrhh_reglas_jornada (
                                nombre, tipo_semana, horas_diarias, horas_semanales,
                                tolerancia_entrada_min, tolerancia_salida_min
                            )
                            VALUES (%s, %s, %s, %s, %s, %s);
                            """,
                            (nombre_r.strip(), int(tipo_sem), float(h_dia), float(h_sem), int(g_ent), int(g_sal)),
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

            prioridad = 1 if ambito == "EMPLEADO" else (2 if ambito == "CARGO" else 3)
            if st.button("Guardar asignación", type="primary", key="btn_guardar_asig"):
                _run_query(
                    """
                    INSERT INTO rrhh_asignaciones (ambito, pin_empleado, cargo_id, departamento_id, turno_id, prioridad)
                    VALUES (%s, %s, %s, %s, %s, %s);
                    """,
                    (ambito, pin_val, cargo_val, dep_val, mapa_turno[turno_sel], prioridad),
                )
                st.success("Asignación guardada.")
                st.rerun()

        df_a_ver = _run_query(
            """
            SELECT a.id, a.ambito, a.pin_empleado, c.nombre AS cargo, d.nombre AS departamento,
                   t.nombre AS turno, a.prioridad, a.activo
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
                ca1, ca2, ca3, ca4 = st.columns([1.4, 2.5, 2.2, 0.8])
                ca1.markdown(f"**{ra['ambito']}** (P{int(ra['prioridad'])})")
                ca2.markdown(str(obj_txt))
                ca3.markdown(f"Turno: **{ra['turno'] or '-'}**")
                if ca4.button("🗑️", key=f"asig_del_{aid}_{idx_a}", help="Eliminar asignación"):
                    _run_query("DELETE FROM rrhh_asignaciones WHERE id = %s;", (aid,))
                    st.rerun()

    with tab_extras:
        st.subheader("Cálculo de Horas Extras Trabajadas")
        c1, c2 = st.columns(2)
        f_ini = c1.date_input("Desde", value=date.today() - timedelta(days=7), key="rrhh_f_ini")
        f_fin = c2.date_input("Hasta", value=date.today(), key="rrhh_f_fin")

        if f_ini > f_fin:
            st.error("La fecha 'Desde' no puede ser mayor que 'Hasta'.")
        else:
            df_calc = _calcular_horas_extras_rango(f_ini, f_fin)
            if df_calc.empty:
                st.info("No hay marcaciones en el rango seleccionado.")
            else:
                st.dataframe(df_calc, use_container_width=True, hide_index=True)
                resumen_emp = (
                    df_calc.groupby(["pin", "colaborador", "departamento", "cargo"], as_index=False)[
                        ["horas_programadas", "horas_trabajadas", "horas_ordinarias", "horas_extras"]
                    ]
                    .sum()
                    .round(2)
                )
                st.markdown("#### Resumen por Colaborador")
                st.dataframe(resumen_emp, use_container_width=True, hide_index=True)
