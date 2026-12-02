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


def _eliminar_departamento(depto_id: int) -> None:
    run_query("DELETE FROM departamentos WHERE id=%s;", (int(depto_id),))


def render():
    if "dep_modo_vista" not in st.session_state:
        st.session_state.dep_modo_vista = "listado"
    if "dep_editar_id" not in st.session_state:
        st.session_state.dep_editar_id = None
    if "dep_pagina" not in st.session_state:
        st.session_state.dep_pagina = 1

    df_sucursales = run_query('''
        SELECT e.id, e.codigo, e.nombre, c.nombre AS compania
        FROM empacadoras e
        JOIN companias c ON e.compania_id = c.id
        WHERE e.activa = TRUE
        ORDER BY c.nombre ASC, e.codigo ASC;
    ''', fetch=True)

    with st.container():
        st.markdown('<span class="bc-emp-header-anchor"></span>', unsafe_allow_html=True)
        h_left, h_right = st.columns([4.2, 1.6])
        with h_left:
            st.markdown('<div class="bc-emp-title">🗂️ Gestión de Departamentos</div>', unsafe_allow_html=True)
        with h_right:
            if st.session_state.dep_modo_vista in ("crear", "editar"):
                if st.button("← Volver al listado", use_container_width=True, key="btn_volver_listado_dep"):
                    st.session_state.dep_modo_vista = "listado"
                    st.session_state.dep_editar_id = None
                    st.rerun()
            else:
                if st.button("+ Registrar Nuevo", type="primary", use_container_width=True, key="btn_nuevo_dep_top"):
                    st.session_state.dep_modo_vista = "crear"
                    st.session_state.dep_editar_id = None
                    st.rerun()

    # --------------------------------------------------------------------------
    # VISTA 1: LISTADO Y FILTROS (10 LÍNEAS POR PÁGINA + ACCIONES + FLECHAS)
    # --------------------------------------------------------------------------
    if st.session_state.dep_modo_vista == "listado":
        if df_sucursales.empty:
            st.info("No hay sucursales activas registradas.")
        else:
            filtro_suc_opts = {"Todas las sucursales": None}
            for _, r in df_sucursales.iterrows():
                filtro_suc_opts[f"[{r['codigo']}] {r['nombre']} ({r['compania']})"] = int(r["id"])

            with st.container():
                st.markdown('<span class="bc-emp-filter-anchor"></span>', unsafe_allow_html=True)
                filtro_sel = st.selectbox(
                    "Filtrar por Sucursal:",
                    list(filtro_suc_opts.keys()),
                    key="dep_filtro_hac",
                )
            suc_filtro_id = filtro_suc_opts[filtro_sel]

            if suc_filtro_id:
                df_deptos = run_query('''
                    SELECT d.id, c.nombre AS compania, e.codigo AS cod_empacadora, e.nombre AS empacadora,
                           d.empacadora_id, d.nombre AS departamento, d.descripcion, d.activo
                    FROM departamentos d
                    JOIN empacadoras e ON d.empacadora_id = e.id
                    JOIN companias c ON e.compania_id = c.id
                    WHERE d.empacadora_id = %s
                    ORDER BY d.nombre ASC;
                ''', (suc_filtro_id,), fetch=True)
            else:
                df_deptos = run_query('''
                    SELECT d.id, c.nombre AS compania, e.codigo AS cod_empacadora, e.nombre AS empacadora,
                           d.empacadora_id, d.nombre AS departamento, d.descripcion, d.activo
                    FROM departamentos d
                    JOIN empacadoras e ON d.empacadora_id = e.id
                    JOIN companias c ON e.compania_id = c.id
                    ORDER BY c.nombre ASC, e.nombre ASC, d.nombre ASC;
                ''', fetch=True)

            if df_deptos.empty:
                st.info("No hay departamentos registrados para el filtro seleccionado.")
            else:
                total_reg = len(df_deptos)
                total_pags = max(1, math.ceil(total_reg / POR_PAGINA))
                if st.session_state.dep_pagina > total_pags:
                    st.session_state.dep_pagina = 1
                pag_actual = st.session_state.dep_pagina

                ini_idx = (pag_actual - 1) * POR_PAGINA
                fin_idx = ini_idx + POR_PAGINA
                df_pag = df_deptos.iloc[ini_idx:fin_idx].copy()

                hc0, hc1, hc2, hc3, hc4, hc5, hc6 = st.columns([0.6, 1.7, 1.7, 1.8, 2.1, 0.95, 1.15])
                hc0.markdown('<span class="bc-emp-thead-anchor"></span>**ID**', unsafe_allow_html=True)
                hc1.markdown("**Compañía Matriz**")
                hc2.markdown("**Sucursal**")
                hc3.markdown("**Departamento**")
                hc4.markdown("**Descripción**")
                hc5.markdown("**Estado**")
                hc6.markdown("**Acciones**")

                for idx_row, row in df_pag.iterrows():
                    dep_id = int(row["id"])
                    comp_val = str(row["compania"] or "—")
                    suc_val = f"[{row['cod_empacadora']}] {row['empacadora']}"
                    nom_val = str(row["departamento"] or "")
                    desc_val = str(row["descripcion"] or "—")
                    act_val = bool(row["activo"])

                    estado_html = (
                        '<span class="bc-emp-pill-activo">Activo</span>'
                        if act_val
                        else '<span class="bc-emp-pill-inactivo">Inactivo</span>'
                    )

                    rc0, rc1, rc2, rc3, rc4, rc5, rc6 = st.columns([0.6, 1.7, 1.7, 1.8, 2.1, 0.95, 1.15])
                    rc0.markdown(f"**{dep_id}**")
                    rc1.markdown(comp_val)
                    rc2.markdown(suc_val)
                    rc3.markdown(f"**{nom_val}**")
                    rc4.markdown(desc_val)
                    rc5.markdown(estado_html, unsafe_allow_html=True)

                    b_edit, b_del = rc6.columns(2)
                    if b_edit.button("✏️", key=f"dep_edit_{dep_id}_{idx_row}", help="Modificar o eliminar departamento"):
                        st.session_state.dep_editar_id = dep_id
                        st.session_state.dep_modo_vista = "editar"
                        st.rerun()
                    if b_del.button("🗑️", key=f"dep_del_{dep_id}_{idx_row}", help="Eliminar departamento"):
                        try:
                            _eliminar_departamento(dep_id)
                            st.success(f"Departamento '{nom_val}' eliminado correctamente.")
                            st.rerun()
                        except Exception:
                            st.error("No se puede eliminar este departamento porque tiene empleados asignados.")

                st.divider()
                p_info, p_nav = st.columns([2.5, 3.5])
                p_info.markdown(
                    f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>',
                    unsafe_allow_html=True,
                )
                with p_nav:
                    cols_pag = st.columns(total_pags + 2)
                    if cols_pag[0].button("←", key="dep_pag_prev", disabled=(pag_actual <= 1), help="Página anterior"):
                        st.session_state.dep_pagina = max(1, pag_actual - 1)
                        st.rerun()
                    for num_p in range(1, total_pags + 1):
                        tipo_btn = "primary" if num_p == pag_actual else "secondary"
                        if cols_pag[num_p].button(str(num_p), type=tipo_btn, key=f"dep_pag_{num_p}"):
                            st.session_state.dep_pagina = num_p
                            st.rerun()
                    if cols_pag[-1].button("→", key="dep_pag_next", disabled=(pag_actual >= total_pags), help="Siguiente página"):
                        st.session_state.dep_pagina = min(total_pags, pag_actual + 1)
                        st.rerun()

    # --------------------------------------------------------------------------
    # VISTA 2: REGISTRAR NUEVO DEPARTAMENTO
    # --------------------------------------------------------------------------
    elif st.session_state.dep_modo_vista == "crear":
        st.subheader("Registrar Nuevo Departamento")

        if df_sucursales.empty:
            st.warning("⚠️ Debe registrar al menos una sucursal antes de crear departamentos.")
        else:
            mapa_suc = {f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"]) for _, r in df_sucursales.iterrows()}
            labels_suc = list(mapa_suc.keys())

            with st.form("form_crear_depto_clean", clear_on_submit=True):
                col1, col2 = st.columns(2)
                with col1:
                    d_suc_label = st.selectbox("Sucursal *", labels_suc)
                    d_nombre = st.text_input("Nombre del Departamento *", placeholder="Ej: Administración, Seguridad, Comedor")
                with col2:
                    d_desc = st.text_input("Descripción", placeholder="Ej: Personal administrativo y de gestión")
                    d_activo = st.checkbox("Departamento Activo", value=True)

                st.divider()
                if st.form_submit_button("Guardar Departamento", type="primary", use_container_width=True):
                    if not d_nombre.strip():
                        st.error("El nombre del departamento es obligatorio.")
                    else:
                        try:
                            run_query('''
                                INSERT INTO departamentos (empacadora_id, nombre, descripcion, activo)
                                VALUES (%s, %s, %s, %s);
                            ''', (
                                mapa_suc[d_suc_label],
                                d_nombre.strip(),
                                d_desc.strip(),
                                d_activo,
                            ))
                            st.success(f"¡Departamento '{d_nombre}' registrado con éxito!")
                        except Exception as e:
                            st.error(f"Error al guardar (el departamento ya puede existir en esta sucursal): {e}")

    # --------------------------------------------------------------------------
    # VISTA 3: MODIFICAR / ELIMINAR DEPARTAMENTO
    # --------------------------------------------------------------------------
    else:
        st.subheader("Modificar o Eliminar Departamento Existente")

        dep_id_target = st.session_state.get("dep_editar_id")
        df_depto_ed = run_query('''
            SELECT d.id, d.empacadora_id, d.nombre AS departamento, d.descripcion, d.activo
            FROM departamentos d
            WHERE d.id = %s;
        ''', (dep_id_target,), fetch=True) if dep_id_target else pd.DataFrame()

        if df_sucursales.empty or df_depto_ed.empty:
            st.info("Seleccione un departamento con el botón ✏️ del listado para gestionarlo.")
        else:
            mapa_suc = {f"[{r['codigo']}] {r['nombre']}": int(r["id"]) for _, r in df_sucursales.iterrows()}
            labels_suc = list(mapa_suc.keys())
            depto_actual = df_depto_ed.iloc[0]
            dep_id = int(depto_actual["id"])

            idx_suc_actual = next((i for i, lbl in enumerate(labels_suc) if mapa_suc[lbl] == depto_actual["empacadora_id"]), 0)

            with st.form(f"form_editar_depto_{dep_id}"):
                col1, col2 = st.columns(2)
                with col1:
                    ed_suc_label = st.selectbox("Sucursal *", labels_suc, index=idx_suc_actual)
                    ed_nombre = st.text_input("Nombre del Departamento *", value=depto_actual["departamento"])
                with col2:
                    ed_desc = st.text_input("Descripción", value=depto_actual["descripcion"] or "")
                    ed_activo = st.checkbox("Departamento Activo", value=bool(depto_actual["activo"]))

                st.divider()
                db1, db2 = st.columns(2)
                btn_d_upd = db1.form_submit_button("Actualizar Cambios", type="primary", use_container_width=True)
                btn_d_del = db2.form_submit_button("🗑️ Eliminar Departamento", use_container_width=True)

                if btn_d_upd:
                    if not ed_nombre.strip():
                        st.error("El nombre del departamento es obligatorio.")
                    else:
                        try:
                            run_query('''
                                UPDATE departamentos
                                SET empacadora_id=%s, nombre=%s, descripcion=%s, activo=%s
                                WHERE id=%s;
                            ''', (
                                mapa_suc[ed_suc_label],
                                ed_nombre.strip(),
                                ed_desc.strip(),
                                ed_activo,
                                dep_id,
                            ))
                            st.success("¡Departamento actualizado correctamente!")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Error al actualizar: {e}")

                if btn_d_del:
                    try:
                        _eliminar_departamento(dep_id)
                        st.session_state.dep_editar_id = None
                        st.session_state.dep_modo_vista = "listado"
                        st.success("¡Departamento eliminado correctamente!")
                        st.rerun()
                    except Exception:
                        st.error("No se puede eliminar este departamento porque tiene empleados asignados.")