# -*- coding: utf-8 -*-
from pathlib import Path
import sys
import pandas as pd
import streamlit as st

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from db import get_conn


def _run_query(sql: str, params=None, fetch: bool = False):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(sql, params or ())
        if fetch:
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = cur.fetchall()
            conn.commit()
            return pd.DataFrame(rows, columns=cols)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def _guardar_turno_con_horarios(
    edit_tid: int | None,
    reg_id_val: int | None,
    cod_limpio: str,
    nom_limpio: str,
    horario_ids_ordenados: list[int],
) -> None:
    """Guarda o actualiza un turno y sus horarios en una única transacción atómica."""
    conn = get_conn()
    cur = conn.cursor()
    try:
        if edit_tid is not None:
            cur.execute(
                "UPDATE rrhh_turnos SET codigo = %s, nombre = %s, regla_id = %s WHERE id = %s RETURNING id;",
                (cod_limpio, nom_limpio, reg_id_val, int(edit_tid)),
            )
            row = cur.fetchone()
            if not row:
                raise RuntimeError(f"No se encontró el turno con id={edit_tid} para actualizar.")
            turno_id_final = int(row[0])
        else:
            cur.execute(
                """
                INSERT INTO rrhh_turnos (regla_id, codigo, nombre)
                VALUES (%s, %s, %s)
                RETURNING id;
                """,
                (reg_id_val, cod_limpio, nom_limpio),
            )
            row = cur.fetchone()
            if not row:
                raise RuntimeError("No se obtuvo el ID generado al insertar el turno.")
            turno_id_final = int(row[0])

        cur.execute("DELETE FROM rrhh_turno_horarios WHERE turno_id = %s;", (turno_id_final,))
        for orden_idx, hid_val in enumerate(horario_ids_ordenados, start=1):
            cur.execute(
                """
                INSERT INTO rrhh_turno_horarios (turno_id, horario_id, orden)
                VALUES (%s, %s, %s)
                ON CONFLICT (turno_id, horario_id)
                DO UPDATE SET orden = EXCLUDED.orden;
                """,
                (turno_id_final, int(hid_val), int(orden_idx)),
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def _sincronizar_form_turno(edit_tid, mapa_reg: dict[str, int], mapa_hor: dict[str, int]):
    """Carga o limpia los campos de edición de turno en st.session_state cuando cambia el ID."""
    if st.session_state.get("rrhh_turno_form_loaded_id") == edit_tid:
        return

    reg_keys = list(mapa_reg.keys())
    if edit_tid is not None:
        df_t_ed = _run_query("SELECT * FROM rrhh_turnos WHERE id = %s;", (edit_tid,), fetch=True)
        if not df_t_ed.empty:
            t_actual = df_t_ed.iloc[0]
            df_th_ed = _run_query(
                "SELECT horario_id FROM rrhh_turno_horarios WHERE turno_id = %s ORDER BY orden ASC;",
                (edit_tid,),
                fetch=True,
            )
            hor_ids = [int(x) for x in df_th_ed["horario_id"].tolist()] if not df_th_ed.empty else []

            reg_sel_val = reg_keys[0] if reg_keys else ""
            if pd.notna(t_actual.get("regla_id")):
                for k, v in mapa_reg.items():
                    if v == int(t_actual["regla_id"]):
                        reg_sel_val = k
                        break

            st.session_state["t_cod_input"] = str(t_actual["codigo"] or "")
            st.session_state["t_nom_input"] = str(t_actual["nombre"] or "")
            st.session_state["t_reg_select"] = reg_sel_val
            st.session_state["t_hor_multiselect"] = [k for k, v in mapa_hor.items() if v in hor_ids]
    else:
        st.session_state["t_cod_input"] = ""
        st.session_state["t_nom_input"] = ""
        st.session_state["t_reg_select"] = reg_keys[0] if reg_keys else ""
        st.session_state["t_hor_multiselect"] = []

    st.session_state["rrhh_turno_form_loaded_id"] = edit_tid


def _render_listado_turnos():
    st.markdown("#### Turnos Registrados")
    df_t = _run_query(
        """
        SELECT t.id, t.codigo, t.nombre, t.regla_id,
               COALESCE(r.nombre || ' (' || r.tipo_semana || 'd / ' || r.horas_semanales || 'h)', '-') AS regla_txt,
               COALESCE(STRING_AGG(h.codigo, ', ' ORDER BY th.orden ASC), '-') AS horarios_txt
        FROM rrhh_turnos t
        LEFT JOIN rrhh_reglas_jornada r ON t.regla_id = r.id
        LEFT JOIN rrhh_turno_horarios th ON t.id = th.turno_id
        LEFT JOIN rrhh_horarios h ON th.horario_id = h.id
        GROUP BY t.id, t.codigo, t.nombre, t.regla_id, r.nombre, r.tipo_semana, r.horas_semanales
        ORDER BY t.id DESC;
        """,
        fetch=True,
    )
    if df_t.empty:
        st.caption("No hay turnos registrados.")
        return

    with st.container():
        st.markdown('<span class="bc-emp-thead-anchor"></span>', unsafe_allow_html=True)
        hc1, hc2, hc3, hc4, hc5 = st.columns([1.3, 1.8, 2.2, 1.7, 1.0])
        hc1.markdown("**Código**")
        hc2.markdown("**Nombre**")
        hc3.markdown("**Regla Asociada**")
        hc4.markdown("**Horarios**")
        hc5.markdown("**Acciones**")

    for idx, t in df_t.iterrows():
        tid = int(t["id"])
        c1, c2, c3, c4, c5 = st.columns([1.3, 1.8, 2.2, 1.7, 1.0])
        c1.markdown(f"**{t['codigo']}**")
        c2.markdown(str(t["nombre"]))
        c3.markdown(f"**{t['regla_txt']}**")
        c4.markdown(str(t["horarios_txt"]))
        b_ed, b_del = c5.columns(2)
        if b_ed.button("✏️", key=f"tur_ed_{tid}_{idx}", help="Editar turno"):
            st.session_state.rrhh_edit_turno_id = tid
            st.session_state.rrhh_turno_form_loaded_id = None
            st.rerun()
        if b_del.button("🗑️", key=f"tur_del_{tid}_{idx}", help="Eliminar turno"):
            _run_query("DELETE FROM rrhh_turnos WHERE id = %s;", (tid,))
            if st.session_state.get("rrhh_edit_turno_id") == tid:
                st.session_state.rrhh_edit_turno_id = None
                st.session_state.rrhh_turno_form_loaded_id = None
            st.rerun()


def render_turnos():
    st.session_state.setdefault("rrhh_edit_turno_id", None)
    st.subheader("Creación de Turnos")

    df_reg_sel = _run_query(
        "SELECT id, nombre, tipo_semana, horas_semanales FROM rrhh_reglas_jornada WHERE activo = TRUE ORDER BY id;",
        fetch=True,
    )
    mapa_reg = {
        f"{r['nombre']} (#{r['id']})": int(r["id"])
        for _, r in df_reg_sel.iterrows()
    } if not df_reg_sel.empty else {}

    df_hor_sel = _run_query(
        "SELECT id, codigo, nombre, hora_entrada, hora_salida FROM rrhh_horarios WHERE activo = TRUE ORDER BY codigo;",
        fetch=True,
    )
    mapa_hor = {
        f"[{r['codigo']}] {r['nombre']} ({str(r['hora_entrada'])[:5]}-{str(r['hora_salida'])[:5]})": int(r["id"])
        for _, r in df_hor_sel.iterrows()
    } if not df_hor_sel.empty else {}

    edit_tid = st.session_state.get("rrhh_edit_turno_id")
    _sincronizar_form_turno(edit_tid, mapa_reg, mapa_hor)

    reg_keys = list(mapa_reg.keys()) if mapa_reg else [""]
    if st.session_state.get("t_reg_select") not in reg_keys:
        st.session_state["t_reg_select"] = reg_keys[0]

    hor_keys = list(mapa_hor.keys())
    st.session_state["t_hor_multiselect"] = [
        x for x in st.session_state.get("t_hor_multiselect", []) if x in hor_keys
    ]

    with st.container(border=True):
        c1, c2, c3 = st.columns(3)
        cod_t = c1.text_input("Código turno *", key="t_cod_input")
        nom_t = c2.text_input("Nombre turno *", key="t_nom_input")
        reg_lbl = c3.selectbox("Regla asociada", reg_keys, key="t_reg_select")

        hor_sel_labels = st.multiselect(
            "Horarios del turno (uno o varios, en orden)",
            hor_keys,
            key="t_hor_multiselect",
        )

        b_save, b_cancel = st.columns([1.4, 1.0])
        label_btn_t = "Actualizar turno" if edit_tid is not None else "Guardar turno"
        if b_save.button(label_btn_t, type="primary", key="btn_guardar_turno"):
            if not cod_t.strip() or not nom_t.strip():
                st.error("Código y nombre del turno son obligatorios.")
            else:
                reg_id_val = mapa_reg.get(reg_lbl)
                cod_limpio = cod_t.strip().upper()
                nom_limpio = nom_t.strip()
                horario_ids = [int(mapa_hor[h_lbl]) for h_lbl in hor_sel_labels if h_lbl in mapa_hor]

                try:
                    _guardar_turno_con_horarios(
                        edit_tid=int(edit_tid) if edit_tid is not None else None,
                        reg_id_val=int(reg_id_val) if reg_id_val is not None else None,
                        cod_limpio=cod_limpio,
                        nom_limpio=nom_limpio,
                        horario_ids_ordenados=horario_ids,
                    )
                    st.session_state.rrhh_edit_turno_id = None
                    st.session_state.rrhh_turno_form_loaded_id = None
                    st.success("Turno guardado correctamente.")
                    st.rerun()
                except Exception as exc:
                    msg = str(exc).lower()
                    if "23505" in msg or "rrhh_turnos_codigo_key" in msg or "duplicate key" in msg:
                        st.error(
                            f"Ya existe un turno con el código '{cod_limpio}'. "
                            "Usa otro código o edita el turno desde el listado inferior."
                        )
                    else:
                        raise

        if edit_tid is not None and b_cancel.button("Cancelar edición", key="btn_cancel_turno"):
            st.session_state.rrhh_edit_turno_id = None
            st.session_state.rrhh_turno_form_loaded_id = None
            st.rerun()

    st.divider()
    _render_listado_turnos()