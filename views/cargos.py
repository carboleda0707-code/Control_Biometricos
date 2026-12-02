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


def _obtener_columnas_cargos() -> set[str]:
    try:
        df_c = run_query(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'cargos';
            """,
            fetch=True,
        )
        if not df_c.empty:
            return set(df_c["column_name"].astype(str).str.lower().tolist())
    except Exception:
        pass
    return set()


def render():
    if "cg_modo_vista" not in st.session_state:
        st.session_state.cg_modo_vista = "listado"
    if "cg_editar_id" not in st.session_state:
        st.session_state.cg_editar_id = None
    if "cg_pagina" not in st.session_state:
        st.session_state.cg_pagina = 1

    cols_cg = _obtener_columnas_cargos()
    if not cols_cg:
        st.warning("La tabla 'cargos' aún no está disponible. Ejecute `init_db()` en `db.py`.")
        return

    tiene_desc = "descripcion" in cols_cg
    tiene_activo = "activo" in cols_cg
    tiene_hac = "empacadora_id" in cols_cg
    tiene_dep = "departamento_id" in cols_cg

    df_sucursales = run_query(
        """
        SELECT e.id, e.codigo, e.nombre, c.nombre AS compania
        FROM empacadoras e
        JOIN companias c ON e.compania_id = c.id
        WHERE e.activa = TRUE
        ORDER BY c.nombre ASC, e.codigo ASC;
        """,
        fetch=True,
    )

    df_departamentos = run_query(
        """
        SELECT id, empacadora_id, nombre
        FROM departamentos
        WHERE activo = TRUE
        ORDER BY nombre ASC;
        """,
        fetch=True,
    )

    with st.container():
        st.markdown('<span class="bc-emp-header-anchor"></span>', unsafe_allow_html=True)
        h_left, h_right = st.columns([4.4, 1.5])
        with h_left:
            st.markdown('<div class="bc-emp-title">💼 Gestión de Cargos</div>', unsafe_allow_html=True)
        with h_right:
            if st.session_state.cg_modo_vista == "listado":
                if st.button("+ Registrar Nuevo", type="primary", use_container_width=True, key="btn_cg_nuevo_top"):
                    st.session_state.cg_modo_vista = "crear"
                    st.session_state.cg_editar_id = None
                    st.rerun()
            else:
                if st.button("← Volver al listado", use_container_width=True, key="btn_cg_volver_lista"):
                    st.session_state.cg_modo_vista = "listado"
                    st.session_state.cg_editar_id = None
                    st.rerun()

    # ----------------------------------------------------------------------
    # VISTA 1: LISTADO
    # ----------------------------------------------------------------------
    if st.session_state.cg_modo_vista == "listado":
        sel_cols = ["c.id", "c.nombre"]
        joins_sql = "FROM cargos c"
        condiciones = []
        params = []

        suc_filtro_id = None
        if tiene_hac and not df_sucursales.empty:
            filtro_suc_opts = {"Todas las sucursales": None}
            for _, r in df_sucursales.iterrows():
                filtro_suc_opts[f"[{r['codigo']}] {r['nombre']} ({r['compania']})"] = int(r["id"])

            with st.container():
                st.markdown('<span class="bc-emp-filter-anchor"></span>', unsafe_allow_html=True)
                filtro_sel = st.selectbox(
                    "Filtrar por Sucursal:",
                    list(filtro_suc_opts.keys()),
                    key="cg_filtro_hac",
                )
            suc_filtro_id = filtro_suc_opts[filtro_sel]

            if st.session_state.get("cg_ultimo_filtro") != suc_filtro_id:
                st.session_state.cg_ultimo_filtro = suc_filtro_id
                st.session_state.cg_pagina = 1

            joins_sql += (
                " LEFT JOIN empacadoras e ON c.empacadora_id = e.id"
                " LEFT JOIN companias comp ON e.compania_id = comp.id"
            )
            sel_cols.extend(["comp.nombre AS compania", "e.codigo AS cod_emp", "e.nombre AS empacadora"])
            if suc_filtro_id:
                condiciones.append("c.empacadora_id = %s")
                params.append(suc_filtro_id)

        if tiene_dep:
            joins_sql += " LEFT JOIN departamentos d ON c.departamento_id = d.id"
            sel_cols.append("d.nombre AS departamento")

        sel_cols.append("c.descripcion" if tiene_desc else "'' AS descripcion")
        sel_cols.append("c.activo" if tiene_activo else "TRUE AS activo")

        where_sql = (" WHERE " + " AND ".join(condiciones)) if condiciones else ""
        sql_list = f"SELECT {', '.join(sel_cols)} {joins_sql}{where_sql} ORDER BY c.id DESC;"
        df_cargos = run_query(sql_list, tuple(params) if params else None, fetch=True)

        if df_cargos.empty:
            st.info("No hay cargos registrados para el filtro seleccionado.")
        else:
            total_reg = len(df_cargos)
            total_pags = max(1, math.ceil(total_reg / POR_PAGINA))
            if st.session_state.cg_pagina > total_pags:
                st.session_state.cg_pagina = 1
            pag_actual = st.session_state.cg_pagina

            ini_idx = (pag_actual - 1) * POR_PAGINA
            fin_idx = ini_idx + POR_PAGINA
            df_pag = df_cargos.iloc[ini_idx:fin_idx].copy()

            hc0, hc1, hc2, hc3, hc4 = st.columns([0.75, 2.1, 2.3, 1.15, 1.05])
            hc0.markdown('<span class="bc-emp-thead-anchor"></span>**ID**', unsafe_allow_html=True)
            hc1.markdown("**Cargo**")
            hc2.markdown("**Descripción**")
            hc3.markdown("**Estado**")
            hc4.markdown("**Acciones**")

            for idx_row, row in df_pag.iterrows():
                id_val = int(row["id"])
                nom_val = str(row["nombre"] or "")
                desc_val = str(row["descripcion"] or "").strip() or "—"
                act_val = bool(row["activo"])

                estado_html = (
                    '<span class="bc-emp-pill-activo">Activo</span>'
                    if act_val
                    else '<span class="bc-emp-pill-inactivo">Inactivo</span>'
                )

                rc0, rc1, rc2, rc3, rc4 = st.columns([0.75, 2.1, 2.3, 1.15, 1.05])
                rc0.markdown(f"**{id_val}**")
                rc1.markdown(f"**{nom_val}**")
                rc2.markdown(desc_val)
                rc3.markdown(estado_html, unsafe_allow_html=True)

                b_edit, b_del = rc4.columns(2)
                if b_edit.button("✏️", key=f"cg_edit_{id_val}_{idx_row}", help="Modificar cargo"):
                    st.session_state.cg_editar_id = id_val
                    st.session_state.cg_modo_vista = "editar"
                    st.rerun()
                if b_del.button("🗑️", key=f"cg_del_{id_val}_{idx_row}", help="Eliminar cargo"):
                    try:
                        run_query("DELETE FROM cargos WHERE id=%s;", (id_val,))
                        st.success(f"¡Cargo '{nom_val}' eliminado correctamente!")
                        st.rerun()
                    except Exception as ex:
                        st.error(f"No se puede eliminar este cargo porque está en uso: {ex}")

            p_info, p_nav = st.columns([2.5, 3.5])
            p_info.markdown(
                f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>',
                unsafe_allow_html=True,
            )
            with p_nav:
                cols_pag = st.columns(total_pags + 2)
                if cols_pag[0].button("←", key="cg_pag_prev", disabled=(pag_actual <= 1)):
                    st.session_state.cg_pagina = max(1, pag_actual - 1)
                    st.rerun()
                for num_p in range(1, total_pags + 1):
                    tipo_btn = "primary" if num_p == pag_actual else "secondary"
                    if cols_pag[num_p].button(str(num_p), type=tipo_btn, key=f"cg_pag_{num_p}"):
                        st.session_state.cg_pagina = num_p
                        st.rerun()
                if cols_pag[-1].button("→", key="cg_pag_next", disabled=(pag_actual >= total_pags)):
                    st.session_state.cg_pagina = min(total_pags, pag_actual + 1)
                    st.rerun()

    # ----------------------------------------------------------------------
    # VISTA 2: REGISTRAR NUEVO CARGO
    # ----------------------------------------------------------------------
    elif st.session_state.cg_modo_vista == "crear":
        st.subheader("Registrar Nuevo Cargo")

        suc_sel_id = None
        dep_sel_id = None
        if tiene_hac and not df_sucursales.empty:
            mapa_suc = {
                f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"])
                for _, r in df_sucursales.iterrows()
            }
            suc_lbl = st.selectbox("Sucursal", list(mapa_suc.keys()), key="cg_crear_hac")
            suc_sel_id = mapa_suc[suc_lbl]

        if tiene_dep and not df_departamentos.empty:
            df_d_fil = (
                df_departamentos[df_departamentos["empacadora_id"] == suc_sel_id]
                if suc_sel_id is not None
                else df_departamentos
            )
            if not df_d_fil.empty:
                mapa_dep = {str(r["nombre"]): int(r["id"]) for _, r in df_d_fil.iterrows()}
                dep_lbl = st.selectbox("Departamento", list(mapa_dep.keys()), key="cg_crear_dep")
                dep_sel_id = mapa_dep[dep_lbl]

        with st.form("form_crear_cargo", clear_on_submit=True):
            c_nombre = st.text_input("Nombre del Cargo *")
            c_desc = st.text_input("Descripción") if tiene_desc else ""
            c_activo = st.checkbox("Cargo Activo", value=True) if tiene_activo else True

            if st.form_submit_button("Guardar Cargo", type="primary", use_container_width=True):
                nom_limpio = str(c_nombre or "").strip().upper()
                if not nom_limpio:
                    st.error("El nombre del cargo es obligatorio.")
                else:
                    ins_cols = ["nombre"]
                    ins_vals = [nom_limpio]
                    if tiene_desc:
                        ins_cols.append("descripcion")
                        ins_vals.append(str(c_desc or "").strip())
                    if tiene_activo:
                        ins_cols.append("activo")
                        ins_vals.append(bool(c_activo))
                    if tiene_hac and suc_sel_id is not None:
                        ins_cols.append("empacadora_id")
                        ins_vals.append(int(suc_sel_id))
                    if tiene_dep and dep_sel_id is not None:
                        ins_cols.append("departamento_id")
                        ins_vals.append(int(dep_sel_id))

                    placeholders = ", ".join(["%s"] * len(ins_vals))
                    try:
                        run_query(
                            f"INSERT INTO cargos ({', '.join(ins_cols)}) VALUES ({placeholders});",
                            tuple(ins_vals),
                        )
                        st.success(f"¡Cargo '{nom_limpio}' registrado con éxito!")
                    except Exception as ex:
                        st.error(f"Error al guardar el cargo: {ex}")

    # ----------------------------------------------------------------------
    # VISTA 3: EDITAR CARGO
    # ----------------------------------------------------------------------
    else:
        st.subheader("Modificar Cargo Existente")
        id_target = st.session_state.get("cg_editar_id")
        if id_target is None:
            st.info("Seleccione un cargo con el botón ✏️ del listado para editarlo.")
            return

        sel_ed = ["id", "nombre"]
        if tiene_desc:
            sel_ed.append("descripcion")
        if tiene_activo:
            sel_ed.append("activo")
        if tiene_hac:
            sel_ed.append("empacadora_id")
        if tiene_dep:
            sel_ed.append("departamento_id")

        df_ed = run_query(
            f"SELECT {', '.join(sel_ed)} FROM cargos WHERE id = %s;",
            (int(id_target),),
            fetch=True,
        )
        if df_ed.empty:
            st.info("No se encontró el cargo seleccionado.")
            return

        actual = df_ed.iloc[0]
        with st.form(f"form_editar_cargo_{id_target}"):
            ed_nombre = st.text_input("Nombre del Cargo *", value=str(actual["nombre"] or ""))
            ed_desc = (
                st.text_input("Descripción", value=str(actual["descripcion"] or ""))
                if tiene_desc and "descripcion" in actual
                else ""
            )
            ed_activo = (
                st.checkbox("Cargo Activo", value=bool(actual["activo"]))
                if tiene_activo and "activo" in actual
                else True
            )

            eb1, eb2 = st.columns(2)
            btn_upd = eb1.form_submit_button("Actualizar Cambios", type="primary", use_container_width=True)
            btn_del = eb2.form_submit_button("🗑️ Eliminar Cargo", use_container_width=True)

            if btn_upd:
                nom_ed = str(ed_nombre or "").strip().upper()
                if not nom_ed:
                    st.error("El nombre del cargo es obligatorio.")
                else:
                    upd_cols = ["nombre=%s"]
                    upd_vals = [nom_ed]
                    if tiene_desc:
                        upd_cols.append("descripcion=%s")
                        upd_vals.append(str(ed_desc or "").strip())
                    if tiene_activo:
                        upd_cols.append("activo=%s")
                        upd_vals.append(bool(ed_activo))
                    upd_vals.append(int(id_target))
                    try:
                        run_query(
                            f"UPDATE cargos SET {', '.join(upd_cols)} WHERE id=%s;",
                            tuple(upd_vals),
                        )
                        st.success("¡Cargo actualizado correctamente!")
                        st.rerun()
                    except Exception as ex:
                        st.error(f"Error al actualizar el cargo: {ex}")

            if btn_del:
                try:
                    run_query("DELETE FROM cargos WHERE id=%s;", (int(id_target),))
                    st.session_state.cg_editar_id = None
                    st.session_state.cg_modo_vista = "listado"
                    st.success("¡Cargo eliminado correctamente!")
                    st.rerun()
                except Exception as ex:
                    st.error(f"No se puede eliminar este cargo: {ex}")