# -*- coding: utf-8 -*-
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sys
import pandas as pd
import streamlit as st

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from db import get_conn

DIAS_SEMANA_OPCIONES = [
    ("1", "Lun"),
    ("2", "Mar"),
    ("3", "Mié"),
    ("4", "Jue"),
    ("5", "Vie"),
    ("6", "Sáb"),
    ("7", "Dom"),
]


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


def _es_codigo_duplicado(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "23505" in msg or "rrhh_horarios_codigo_key" in msg or "duplicate key" in msg


def calcular_horas_dia_horario(h_ent: time, h_sal: time, rec_min: int, desc_rec: bool) -> float:
    """Calcula horas netas diarias de un horario descontando receso si aplica."""
    cruza = h_sal <= h_ent
    f_base = date.today()
    dt_ini = datetime.combine(f_base, h_ent)
    dt_fin = datetime.combine(f_base + timedelta(days=1 if cruza else 0), h_sal)
    horas = max(0.0, (dt_fin - dt_ini).total_seconds() / 3600.0)
    if desc_rec:
        horas = max(0.0, horas - (max(0, int(rec_min)) / 60.0))
    return round(horas, 2)


def duracion_programada_horario(hr: pd.Series) -> float:
    """Calcula horas programadas de un horario a partir de una fila de rrhh_horarios."""
    h_ent = hr["hora_entrada"]
    h_sal = hr["hora_salida"]
    if isinstance(h_ent, str):
        h_ent = pd.to_datetime(h_ent).time()
    if isinstance(h_sal, str):
        h_sal = pd.to_datetime(h_sal).time()
    rec_min = int(hr.get("receso_minutos") or 0)
    desc_rec = bool(hr.get("descontar_receso", True))
    return calcular_horas_dia_horario(h_ent, h_sal, rec_min, desc_rec)


def _parse_time_val(val, defecto: time) -> time:
    if val is None or pd.isna(val):
        return defecto
    if isinstance(val, time):
        return val
    try:
        return pd.to_datetime(str(val)).time()
    except Exception:
        return defecto


def _sincronizar_form_horario(edit_hid):
    """Carga o limpia los campos de edición de horario en st.session_state cuando cambia el ID."""
    if st.session_state.get("rrhh_horario_form_loaded_id") == edit_hid:
        return

    if edit_hid is not None:
        df_h_ed = _run_query("SELECT * FROM rrhh_horarios WHERE id = %s;", (edit_hid,), fetch=True)
        if not df_h_ed.empty:
            h_actual = df_h_ed.iloc[0]
            dias_set = {
                x.strip()
                for x in str(h_actual.get("dias_semana") or "").split(",")
                if x.strip()
            }
            st.session_state["h_cod_input"] = str(h_actual["codigo"] or "")
            st.session_state["h_nom_input"] = str(h_actual["nombre"] or "")
            st.session_state["h_ent_input"] = _parse_time_val(h_actual.get("hora_entrada"), time(8, 0))
            st.session_state["h_sal_input"] = _parse_time_val(h_actual.get("hora_salida"), time(17, 0))
            st.session_state["h_rec_input"] = int(h_actual.get("receso_minutos") or 0)
            st.session_state["h_desc_chk"] = bool(h_actual.get("descontar_receso", False))
            for cod_dia, _ in DIAS_SEMANA_OPCIONES:
                st.session_state[f"h_dia_chk_{cod_dia}"] = cod_dia in dias_set
    else:
        st.session_state["h_cod_input"] = ""
        st.session_state["h_nom_input"] = ""
        st.session_state["h_ent_input"] = time(8, 0)
        st.session_state["h_sal_input"] = time(17, 0)
        st.session_state["h_rec_input"] = 0
        st.session_state["h_desc_chk"] = False
        for cod_dia, _ in DIAS_SEMANA_OPCIONES:
            st.session_state[f"h_dia_chk_{cod_dia}"] = False

    st.session_state["rrhh_horario_form_loaded_id"] = edit_hid


def _render_listado_horarios():
    st.markdown("#### Horarios Registrados")
    df_h = _run_query(
        "SELECT id, codigo, nombre, hora_entrada, hora_salida, receso_minutos, descontar_receso, dias_semana, cruza_medianoche FROM rrhh_horarios ORDER BY id DESC;",
        fetch=True,
    )
    if df_h.empty:
        st.caption("No hay horarios registrados.")
        return

    for idx, h in df_h.iterrows():
        hid = int(h["id"])
        h_dia = duracion_programada_horario(h)
        dias_lista = [d.strip() for d in str(h.get("dias_semana") or "").split(",") if d.strip()]
        h_sem = round(h_dia * len(dias_lista), 2)

        c1, c2, c3, c4, c5 = st.columns([1.3, 1.9, 1.8, 2.0, 1.0])
        c1.markdown(f"**{h['codigo']}**")
        c2.markdown(str(h["nombre"]))
        c3.markdown(f"{str(h['hora_entrada'])[:5]} - {str(h['hora_salida'])[:5]} ({h_dia:.2f}h/d)")
        rec_txt = f"Receso {int(h['receso_minutos'] or 0)}m" + (" (desc.)" if h["descontar_receso"] else "")
        c4.markdown(f"{rec_txt} · **{h_sem:.2f}h/sem** ({len(dias_lista)}d)")
        b_ed, b_del = c5.columns(2)
        if b_ed.button("✏️", key=f"hor_ed_{hid}_{idx}", help="Editar horario"):
            st.session_state.rrhh_edit_horario_id = hid
            st.session_state.rrhh_horario_form_loaded_id = None
            st.rerun()
        if b_del.button("🗑️", key=f"hor_del_{hid}_{idx}", help="Eliminar horario"):
            _run_query("DELETE FROM rrhh_horarios WHERE id = %s;", (hid,))
            if st.session_state.get("rrhh_edit_horario_id") == hid:
                st.session_state.rrhh_edit_horario_id = None
                st.session_state.rrhh_horario_form_loaded_id = None
            st.rerun()


def render_horarios():
    st.session_state.setdefault("rrhh_edit_horario_id", None)
    st.subheader("Creación y Mantenimiento de Horarios")

    edit_hid = st.session_state.get("rrhh_edit_horario_id")
    _sincronizar_form_horario(edit_hid)

    with st.container(border=True):
        c1, c2, c3, c4 = st.columns(4)
        cod_h = c1.text_input("Código *", key="h_cod_input")
        nom_h = c2.text_input("Nombre *", key="h_nom_input")
        h_ent = c3.time_input("Hora entrada", key="h_ent_input")
        h_sal = c4.time_input("Hora salida", key="h_sal_input")

        d1, d2 = st.columns([1.2, 1.8])
        rec_min = d1.number_input("Minutos de receso", min_value=0, max_value=240, step=5, key="h_rec_input")
        desc_rec = d2.checkbox("Descontar receso de horas trabajadas", key="h_desc_chk")

        st.markdown("**Días de la semana**")
        cols_dias = st.columns(len(DIAS_SEMANA_OPCIONES))
        dias_seleccionados: list[str] = []
        for idx_d, (cod_dia, lbl_dia) in enumerate(DIAS_SEMANA_OPCIONES):
            if cols_dias[idx_d].checkbox(lbl_dia, key=f"h_dia_chk_{cod_dia}"):
                dias_seleccionados.append(cod_dia)

        horas_dia_calc = calcular_horas_dia_horario(h_ent, h_sal, int(rec_min), bool(desc_rec))
        cant_dias_sel = len(dias_seleccionados)
        horas_semana_calc = round(horas_dia_calc * cant_dias_sel, 2)

        st.caption(
            f"Estimación del horario: **{horas_dia_calc:.2f} h/día** × **{cant_dias_sel} día(s)** = **{horas_semana_calc:.2f} h/semana**"
        )

        b_save_h, b_cancel_h = st.columns([1.4, 1.0])
        if b_save_h.button(
            "Actualizar horario" if edit_hid is not None else "Guardar horario",
            type="primary",
            key="btn_guardar_horario",
        ):
            if not cod_h.strip() or not nom_h.strip():
                st.error("Código y nombre son obligatorios.")
            elif not dias_seleccionados:
                st.error("Selecciona al menos un día de la semana.")
            else:
                cruza = h_sal <= h_ent
                dias_csv = ",".join(dias_seleccionados)
                cod_limpio = cod_h.strip().upper()
                try:
                    if edit_hid is not None:
                        _run_query(
                            """
                            UPDATE rrhh_horarios
                            SET codigo = %s, nombre = %s, hora_entrada = %s, hora_salida = %s,
                                cruza_medianoche = %s, receso_minutos = %s, descontar_receso = %s, dias_semana = %s
                            WHERE id = %s;
                            """,
                            (
                                cod_limpio,
                                nom_h.strip(),
                                h_ent,
                                h_sal,
                                cruza,
                                int(rec_min),
                                bool(desc_rec),
                                dias_csv,
                                int(edit_hid),
                            ),
                        )
                        st.session_state.rrhh_edit_horario_id = None
                    else:
                        _run_query(
                            """
                            INSERT INTO rrhh_horarios
                                (codigo, nombre, hora_entrada, hora_salida, cruza_medianoche, receso_minutos, descontar_receso, dias_semana)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (
                                cod_limpio,
                                nom_h.strip(),
                                h_ent,
                                h_sal,
                                cruza,
                                int(rec_min),
                                bool(desc_rec),
                                dias_csv,
                            ),
                        )
                    st.session_state.rrhh_horario_form_loaded_id = None
                    st.success("Horario guardado correctamente.")
                    st.rerun()
                except Exception as exc:
                    if _es_codigo_duplicado(exc):
                        st.error(
                            f"Ya existe un horario con el código '{cod_limpio}'. "
                            "Usa otro código o edita el horario existente desde el listado inferior."
                        )
                    else:
                        raise

        if edit_hid is not None and b_cancel_h.button("Cancelar edición", key="btn_cancel_horario"):
            st.session_state.rrhh_edit_horario_id = None
            st.session_state.rrhh_horario_form_loaded_id = None
            st.rerun()

    st.divider()
    _render_listado_horarios()