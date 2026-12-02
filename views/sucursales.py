# -*- coding: utf-8 -*-
import math
import pandas as pd
import streamlit as st

try:
    from db import get_conn
except ImportError:
    from ..db import get_conn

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


def _contar_empleados_sucursal(suc_id: int) -> int:
    total = 0
    try:
        df_emp = run_query(
            "SELECT COUNT(*)::int AS total FROM empleados WHERE empacadora_id = %s;",
            (int(suc_id),),
            fetch=True,
        )
        if not df_emp.empty:
            total += int(df_emp.iloc[0]["total"] or 0)
    except Exception:
        pass

    try:
        df_eh = run_query(
            "SELECT COUNT(DISTINCT pin_empleado)::int AS total FROM empleado_haciendas WHERE empacadora_id = %s;",
            (int(suc_id),),
            fetch=True,
        )
        if not df_eh.empty:
            total = max(total, int(df_eh.iloc[0]["total"] or 0))
    except Exception:
        pass

    return total


def _eliminar_sucursal(suc_id: int) -> None:
    cant_emp = _contar_empleados_sucursal(suc_id)
    if cant_emp > 0:
        raise ValueError(
            f"No se puede eliminar esta sucursal porque tiene {cant_emp} empleado(s) registrado(s)."
        )
    run_query("DELETE FROM empacadoras WHERE id=%s;", (int(suc_id),))


def _obtener_filtro_compania_id(df_comp_activas: pd.DataFrame) -> int | None:
    if st.session_state.suc_modo_vista != "listado":
        return st.session_state.get("suc_filtro_id")
    return st.session_state.get("suc_filtro_id")


def _render_header(df_comp_activas: pd.DataFrame):
    filtro_opts = {"Todas las compañías": None}
    for _, r in df_comp_activas.iterrows():
        filtro_opts[f"{r['nombre']} ({r['ruc']})"] = int(r["id"])

    with st.container():
        st.markdown('<span class="bc-emp-header-anchor"></span>', unsafe_allow_html=True)
        if st.session_state.suc_modo_vista == "listado":
            h_left, h_mid, h_right = st.columns([3.2, 2.3, 1.5])
            with h_left:
                st.markdown('<div class="bc-emp-title">🏢 Gestión de Sucursales</div>', unsafe_allow_html=True)
            with h_mid:
                filtro_sel = st.selectbox(
                    "Compañía Matriz",
                    list(filtro_opts.keys()),
                    label_visibility="collapsed",
                    key="suc_filtro_comp",
                )
                st.session_state.suc_filtro_id = filtro_opts[filtro_sel]
            with h_right:
                if st.button("+ Registrar Nueva", type="primary", use_container_width=True, key="btn_nueva_suc_top"):
                    st.session_state.suc_modo_vista = "crear"
                    st.session_state.suc_editar_id = None
                    st.rerun()
        else:
            h_left, h_right = st.columns([4.2, 1.6])
            with h_left:
                st.markdown('<div class="bc-emp-title">🏢 Gestión de Sucursales</div>', unsafe_allow_html=True)
            with h_right:
                if st.button("← Volver al listado", use_container_width=True, key="btn_volver_listado_suc"):
                    st.session_state.suc_modo_vista = "listado"
                    st.session_state.suc_editar_id = None
                    st.rerun()


def _render_listado():
    filtro_id = st.session_state.get("suc_filtro_id")

    if filtro_id:
        df_sucursales = run_query(
            """
            SELECT e.id, c.nombre AS compania, e.compania_id, e.codigo, e.nombre,
                   e.ubicacion, e.correo, e.encargado, e.activa
            FROM empacadoras e
            LEFT JOIN companias c ON e.compania_id = c.id
            WHERE e.compania_id = %s
            ORDER BY e.codigo ASC;
            """,
            (filtro_id,),
            fetch=True,
        )
    else:
        df_sucursales = run_query(
            """
            SELECT e.id, c.nombre AS compania, e.compania_id, e.codigo, e.nombre,
                   e.ubicacion, e.correo, e.encargado, e.activa
            FROM empacadoras e
            LEFT JOIN companias c ON e.compania_id = c.id
            ORDER BY c.nombre ASC, e.codigo ASC;
            """,
            fetch=True,
        )

    if df_sucursales.empty:
        st.info("No hay sucursales registradas.")
        return

    total_reg = len(df_sucursales)
    total_pags = max(1, math.ceil(total_reg / POR_PAGINA))
    if st.session_state.suc_pagina > total_pags:
        st.session_state.suc_pagina = 1
    pag_actual = st.session_state.suc_pagina

    ini_idx = (pag_actual - 1) * POR_PAGINA
    fin_idx = ini_idx + POR_PAGINA
    df_pag = df_sucursales.iloc[ini_idx:fin_idx].copy()

    hc0, hc1, hc2, hc3, hc4, hc5, hc6, hc7 = st.columns([0.6, 1.05, 1.8, 1.9, 1.5, 1.5, 0.95, 1.15])
    hc0.markdown('<span class="bc-suc-thead-anchor"></span>**ID**', unsafe_allow_html=True)
    hc1.markdown("**Código**")
    hc2.markdown("**Compañía Matriz**")
    hc3.markdown("**Sucursal**")
    hc4.markdown("**Ubicación**")
    hc5.markdown("**Encargado**")
    hc6.markdown("**Estado**")
    hc7.markdown("**Acciones**")

    for idx_row, row in df_pag.iterrows():
        suc_id = int(row["id"])
        cod_val = str(row["codigo"] or "")
        comp_val = str(row["compania"] or "—")
        nom_val = str(row["nombre"] or "")
        ubi_val = str(row["ubicacion"] or "—")
        enc_val = str(row["encargado"] or "—")
        act_val = bool(row["activa"])

        estado_html = (
            '<span class="bc-emp-pill-activo">Activa</span>'
            if act_val
            else '<span class="bc-emp-pill-inactivo">Inactiva</span>'
        )

        rc0, rc1, rc2, rc3, rc4, rc5, rc6, rc7 = st.columns([0.6, 1.05, 1.8, 1.9, 1.5, 1.5, 0.95, 1.15])
        rc0.markdown(f"**{suc_id}**")
        rc1.markdown(f"**{cod_val}**")
        rc2.markdown(comp_val)
        rc3.markdown(f"**{nom_val}**")
        rc4.markdown(ubi_val)
        rc5.markdown(enc_val)
        rc6.markdown(estado_html, unsafe_allow_html=True)

        b_edit, b_del = rc7.columns(2)
        if b_edit.button("✏️", key=f"suc_edit_{suc_id}_{idx_row}", help="Modificar sucursal"):
            st.session_state.suc_editar_id = suc_id
            st.session_state.suc_modo_vista = "editar"
            st.rerun()
        if b_del.button("🗑️", key=f"suc_del_{suc_id}_{idx_row}", help="Eliminar sucursal"):
            try:
                _eliminar_sucursal(suc_id)
                st.success(f"Sucursal '{nom_val}' eliminada correctamente.")
                st.rerun()
            except ValueError as ve:
                st.error(str(ve))
            except Exception:
                st.error("No se puede eliminar esta sucursal porque tiene empleados, dispositivos o registros asociados.")

    st.divider()
    p_info, p_nav = st.columns([2.5, 3.5])
    p_info.markdown(
        f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>',
        unsafe_allow_html=True,
    )
    with p_nav:
        cols_pag = st.columns(total_pags + 2)
        if cols_pag[0].button("←", key="suc_pag_prev", disabled=(pag_actual <= 1), help="Página anterior"):
            st.session_state.suc_pagina = max(1, pag_actual - 1)
            st.rerun()
        for num_p in range(1, total_pags + 1):
            tipo_btn = "primary" if num_p == pag_actual else "secondary"
            if cols_pag[num_p].button(str(num_p), type=tipo_btn, key=f"suc_pag_{num_p}"):
                st.session_state.suc_pagina = num_p
                st.rerun()
        if cols_pag[-1].button("→", key="suc_pag_next", disabled=(pag_actual >= total_pags), help="Siguiente página"):
            st.session_state.suc_pagina = min(total_pags, pag_actual + 1)
            st.rerun()


def _render_crear(df_comp_activas: pd.DataFrame):
    st.subheader("Registrar Nueva Sucursal")

    if df_comp_activas.empty:
        st.warning("⚠️ Primero debe registrar al menos una Compañía en el módulo de Compañías.")
        return

    mapa_comp_id = {f"{r['nombre']} ({r['ruc']})": int(r["id"]) for _, r in df_comp_activas.iterrows()}
    labels_comp = list(mapa_comp_id.keys())

    with st.form("form_crear_sucursal_clean", clear_on_submit=True):
        col1, col2 = st.columns(2)
        with col1:
            s_comp_label = st.selectbox("Compañía Matriz *", labels_comp)
            s_cod = st.text_input("Código Único *", max_chars=20, placeholder="Ej: SUC06")
            s_nom = st.text_input("Nombre de la Sucursal *", placeholder="Ej: Sucursal Norte")
            s_ubi = st.text_input("Ubicación", placeholder="Ej: Av. Principal Km 5")
        with col2:
            s_cor = st.text_input("Correo de la Sucursal", placeholder="Ej: sucursal@empresa.com")
            s_enc = st.text_input("Encargado / Administrador", placeholder="Ej: Ing. Juan Pérez")
            s_act = st.checkbox("Sucursal Activa", value=True)
            btn_guardar = st.form_submit_button("Guardar Sucursal", type="primary", use_container_width=True)

            if btn_guardar:
                if not s_cod.strip() or not s_nom.strip():
                    st.error("El Código y el Nombre de la sucursal son obligatorios.")
                else:
                    try:
                        run_query(
                            """
                            INSERT INTO empacadoras (compania_id, codigo, nombre, ubicacion, correo, encargado, activa)
                            VALUES (%s, %s, %s, %s, %s, %s, %s);
                            """,
                            (
                                mapa_comp_id[s_comp_label],
                                s_cod.strip().upper(),
                                s_nom.strip(),
                                s_ubi.strip(),
                                s_cor.strip(),
                                s_enc.strip(),
                                s_act,
                            ),
                        )
                        st.success(f"¡Sucursal '{s_nom}' registrada con éxito!")
                    except Exception as e:
                        st.error(f"Error al guardar (verifique que el código '{s_cod}' no exista ya): {e}")


def _render_editar(df_comp_activas: pd.DataFrame):
    st.subheader("Modificar Sucursal Existente")

    suc_id_target = st.session_state.get("suc_editar_id")
    df_suc_ed = (
        run_query(
            """
            SELECT e.id, c.nombre AS compania, e.compania_id, e.codigo, e.nombre,
                   e.ubicacion, e.correo, e.encargado, e.activa
            FROM empacadoras e
            LEFT JOIN companias c ON e.compania_id = c.id
            WHERE e.id = %s;
            """,
            (suc_id_target,),
            fetch=True,
        )
        if suc_id_target
        else pd.DataFrame()
    )

    if df_comp_activas.empty or df_suc_ed.empty:
        st.info("Seleccione una sucursal con el botón ✏️ del listado para editarla.")
        return

    mapa_comp_id = {f"{r['nombre']} ({r['ruc']})": int(r["id"]) for _, r in df_comp_activas.iterrows()}
    labels_comp = list(mapa_comp_id.keys())
    suc_actual = df_suc_ed.iloc[0]
    suc_id = int(suc_actual["id"])

    idx_comp_actual = next((i for i, lbl in enumerate(labels_comp) if mapa_comp_id[lbl] == suc_actual["compania_id"]), 0)

    with st.form(f"form_editar_sucursal_{suc_id}"):
        col1, col2 = st.columns(2)
        with col1:
            es_comp_label = st.selectbox("Compañía Matriz *", labels_comp, index=idx_comp_actual)
            es_cod = st.text_input("Código Único *", value=suc_actual["codigo"], max_chars=20)
            es_nom = st.text_input("Nombre Sucursal *", value=suc_actual["nombre"])
            es_ubi = st.text_input("Ubicación", value=suc_actual["ubicacion"] or "")
        with col2:
            es_cor = st.text_input("Correo Sucursal", value=suc_actual["correo"] or "")
            es_enc = st.text_input("Encargado", value=suc_actual["encargado"] or "")
            es_act = st.checkbox("Sucursal Activa", value=bool(suc_actual["activa"]))
            btn_s_upd = st.form_submit_button("Actualizar Cambios", type="primary", use_container_width=True)

            if btn_s_upd:
                if not es_cod.strip() or not es_nom.strip():
                    st.error("Código y Nombre son obligatorios.")
                else:
                    try:
                        run_query(
                            """
                            UPDATE empacadoras
                            SET compania_id=%s, codigo=%s, nombre=%s, ubicacion=%s, correo=%s, encargado=%s, activa=%s
                            WHERE id=%s;
                            """,
                            (
                                mapa_comp_id[es_comp_label],
                                es_cod.strip().upper(),
                                es_nom.strip(),
                                es_ubi.strip(),
                                es_cor.strip(),
                                es_enc.strip(),
                                es_act,
                                suc_id,
                            ),
                        )
                        st.success("¡Sucursal actualizada correctamente!")
                    except Exception as e:
                        st.error(f"Error al actualizar: {e}")


def _render_contenido():
    st.session_state.setdefault("suc_modo_vista", "listado")
    st.session_state.setdefault("suc_editar_id", None)
    st.session_state.setdefault("suc_pagina", 1)
    st.session_state.setdefault("suc_filtro_id", None)

    df_comp_activas = run_query("SELECT id, ruc, nombre FROM companias ORDER BY nombre ASC;", fetch=True)

    _render_header(df_comp_activas)

    if st.session_state.suc_modo_vista == "listado":
        _render_listado()
    elif st.session_state.suc_modo_vista == "crear":
        _render_crear(df_comp_activas)
    else:
        _render_editar(df_comp_activas)


def render():
    _render_contenido()
