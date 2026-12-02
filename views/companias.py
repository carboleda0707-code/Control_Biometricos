# -*- coding: utf-8 -*-
import math
import pandas as pd
import streamlit as st
from db import get_conn

POR_PAGINA = 10


def run_query(query, params=None, fetch=False):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(query, params) if params else cur.execute(query)
        if fetch:
            cols = [desc[0] for desc in cur.description]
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


def _eliminar_compania(comp_id: int) -> None:
    run_query("DELETE FROM companias WHERE id=%s;", (int(comp_id),))


def _render_header():
    with st.container():
        st.markdown('<span class="bc-emp-header-anchor"></span>', unsafe_allow_html=True)
        h_left, h_right = st.columns([4.2, 1.6])
        with h_left:
            st.markdown('<div class="bc-emp-title">Gestión de Compañías (Matriz)</div>', unsafe_allow_html=True)
        with h_right:
            if st.session_state.comp_modo_vista in ("crear", "editar"):
                if st.button("Volver al listado", use_container_width=True, key="btn_volver_listado_comp"):
                    st.session_state.comp_modo_vista = "listado"
                    st.session_state.comp_editar_id = None
                    st.rerun()
            else:
                if st.button("+ Registrar Nueva", type="primary", use_container_width=True, key="btn_nueva_comp_top"):
                    st.session_state.comp_modo_vista = "crear"
                    st.session_state.comp_editar_id = None
                    st.rerun()


def _render_listado():
    df_companias = run_query(
        """
        SELECT id, ruc, nombre, direccion, telefono, correo_principal, activa
        FROM companias
        ORDER BY id ASC;
        """,
        fetch=True,
    )

    if df_companias.empty:
        st.info("No hay compañías registradas en el sistema.")
        return

    total_reg = len(df_companias)
    total_pags = max(1, math.ceil(total_reg / POR_PAGINA))
    if st.session_state.comp_pagina > total_pags:
        st.session_state.comp_pagina = 1
    pag_actual = st.session_state.comp_pagina

    ini_idx = (pag_actual - 1) * POR_PAGINA
    fin_idx = ini_idx + POR_PAGINA
    df_pag = df_companias.iloc[ini_idx:fin_idx].copy()

    # Fila de títulos limpia sin marco blanco envolvente
    hc0, hc1, hc2, hc3, hc4, hc5, hc6, hc7 = st.columns([0.65, 1.45, 2.0, 2.0, 1.25, 1.9, 1.0, 1.15])
    hc0.markdown('<span class="bc-emp-thead-anchor"></span>**ID**', unsafe_allow_html=True)
    hc1.markdown("**RUC**")
    hc2.markdown("**Razón Social / Nombre**")
    hc3.markdown("**Dirección Matriz**")
    hc4.markdown("**Teléfono**")
    hc5.markdown("**Correo Principal**")
    hc6.markdown("**Estado**")
    hc7.markdown("**Acciones**")

    for idx_row, row in df_pag.iterrows():
        comp_id = int(row["id"])
        ruc_val = str(row["ruc"] or "")
        nom_val = str(row["nombre"] or "")
        dir_val = str(row["direccion"] or "—")
        tel_val = str(row["telefono"] or "—")
        mail_val = str(row["correo_principal"] or "—")
        act_val = bool(row["activa"])

        estado_html = (
            '<span class="bc-emp-pill-activo">Activa</span>'
            if act_val
            else '<span class="bc-emp-pill-inactivo">Inactiva</span>'
        )

        rc0, rc1, rc2, rc3, rc4, rc5, rc6, rc7 = st.columns([0.65, 1.45, 2.0, 2.0, 1.25, 1.9, 1.0, 1.15])
        rc0.markdown(f"**{comp_id}**")
        rc1.markdown(ruc_val)
        rc2.markdown(f"**{nom_val}**")
        rc3.markdown(dir_val)
        rc4.markdown(tel_val)
        rc5.markdown(mail_val)
        rc6.markdown(estado_html, unsafe_allow_html=True)

        b_edit, b_del = rc7.columns(2)
        if b_edit.button("✏️", key=f"comp_edit_{comp_id}_{idx_row}", help="Modificar o eliminar compañía"):
            st.session_state.comp_editar_id = comp_id
            st.session_state.comp_modo_vista = "editar"
            st.rerun()
        if b_del.button("🗑️", key=f"comp_del_{comp_id}_{idx_row}", help="Eliminar compañía"):
            try:
                _eliminar_compania(comp_id)
                st.success(f"Compañía '{nom_val}' eliminada correctamente.")
                st.rerun()
            except Exception:
                st.error("No se puede eliminar esta compañía porque tiene haciendas empacadoras asociadas.")

    st.divider()
    p_info, p_nav = st.columns([2.5, 3.5])
    p_info.markdown(
        f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>',
        unsafe_allow_html=True,
    )
    with p_nav:
        cols_pag = st.columns(total_pags + 2)
        if cols_pag[0].button("Anterior", key="comp_pag_prev", disabled=(pag_actual <= 1), help="Página anterior"):
            st.session_state.comp_pagina = max(1, pag_actual - 1)
            st.rerun()
        for num_p in range(1, total_pags + 1):
            tipo_btn = "primary" if num_p == pag_actual else "secondary"
            if cols_pag[num_p].button(str(num_p), type=tipo_btn, key=f"comp_pag_{num_p}"):
                st.session_state.comp_pagina = num_p
                st.rerun()
        if cols_pag[-1].button("Siguiente", key="comp_pag_next", disabled=(pag_actual >= total_pags), help="Siguiente página"):
            st.session_state.comp_pagina = min(total_pags, pag_actual + 1)
            st.rerun()


def _render_crear():
    st.subheader("Registrar Nueva Compañía Matriz")
    with st.form("form_crear_compania_clean", clear_on_submit=True):
        col1, col2 = st.columns(2)
        with col1:
            c_ruc = st.text_input("RUC *", max_chars=13, placeholder="Ej: 0991234567001")
            c_nombre = st.text_input("Nombre / Razón Social *", placeholder="Ej: Exportadora Bananera S.A.")
            c_dir = st.text_input("Dirección Principal", placeholder="Ej: Av. Principal y Calle 10")
        with col2:
            c_tel = st.text_input("Teléfono", placeholder="Ej: 04-2555555")
            c_mail = st.text_input("Correo Principal", placeholder="Ej: gerencia@empresa.com")
            c_act = st.checkbox("Compañía Activa", value=True)

        st.divider()
        if st.form_submit_button("Guardar Compañía", type="primary", use_container_width=True):
            if not c_ruc.strip() or not c_nombre.strip():
                st.error("El RUC y el Nombre son obligatorios.")
                return
            try:
                run_query(
                    """
                    INSERT INTO companias (ruc, nombre, direccion, telefono, correo_principal, activa)
                    VALUES (%s, %s, %s, %s, %s, %s);
                    """,
                    (c_ruc.strip(), c_nombre.strip(), c_dir.strip(), c_tel.strip(), c_mail.strip(), c_act),
                )
                st.success(f"¡Compañía '{c_nombre}' creada correctamente!")
            except Exception as e:
                st.error(f"Error al guardar (verifique que el RUC no esté duplicado): {e}")


def _render_editar():
    st.subheader("Modificar o Eliminar Compañía Existente")
    comp_id_target = st.session_state.get("comp_editar_id")
    df_comp_ed = (
        run_query(
            "SELECT id, ruc, nombre, direccion, telefono, correo_principal, activa FROM companias WHERE id = %s;",
            (comp_id_target,),
            fetch=True,
        )
        if comp_id_target
        else pd.DataFrame()
    )

    if df_comp_ed.empty:
        st.info("Seleccione una compañía con el botón ✏️ del listado para gestionarla.")
        return

    comp_actual = df_comp_ed.iloc[0]
    comp_id = int(comp_actual["id"])

    with st.form(f"form_editar_compania_{comp_id}"):
        col1, col2 = st.columns(2)
        with col1:
            e_ruc = st.text_input("RUC *", value=comp_actual["ruc"], max_chars=13)
            e_nombre = st.text_input("Nombre / Razón Social *", value=comp_actual["nombre"])
            e_dir = st.text_input("Dirección", value=comp_actual["direccion"] or "")
        with col2:
            e_tel = st.text_input("Teléfono", value=comp_actual["telefono"] or "")
            e_mail = st.text_input("Correo Principal", value=comp_actual["correo_principal"] or "")
            e_act = st.checkbox("Compañía Activa", value=bool(comp_actual["activa"]))

        st.divider()
        b1, b2 = st.columns(2)
        btn_upd = b1.form_submit_button("Actualizar Cambios", type="primary", use_container_width=True)
        btn_del = b2.form_submit_button("🗑️ Eliminar Compañía", use_container_width=True)

        if btn_upd:
            if not e_ruc.strip() or not e_nombre.strip():
                st.error("RUC y Nombre son obligatorios.")
                return
            try:
                run_query(
                    """
                    UPDATE companias
                    SET ruc=%s, nombre=%s, direccion=%s, telefono=%s, correo_principal=%s, activa=%s
                    WHERE id=%s;
                    """,
                    (e_ruc.strip(), e_nombre.strip(), e_dir.strip(), e_tel.strip(), e_mail.strip(), e_act, comp_id),
                )
                st.success("¡Compañía actualizada con éxito!")
                st.rerun()
            except Exception as e:
                st.error(f"Error al actualizar: {e}")

        if btn_del:
            try:
                _eliminar_compania(comp_id)
                st.session_state.comp_editar_id = None
                st.session_state.comp_modo_vista = "listado"
                st.success("¡Compañía eliminada correctamente!")
                st.rerun()
            except Exception:
                st.error("No se puede eliminar esta compañía porque tiene haciendas empacadoras asociadas.")


def render():
    st.session_state.setdefault("comp_modo_vista", "listado")
    st.session_state.setdefault("comp_editar_id", None)
    st.session_state.setdefault("comp_pagina", 1)

    _render_header()

    if st.session_state.comp_modo_vista == "listado":
        _render_listado()
    elif st.session_state.comp_modo_vista == "crear":
        _render_crear()
    else:
        _render_editar()