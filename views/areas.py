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


def _asegurar_tabla_areas() -> None:
    """Crea la tabla maestra de áreas físicas por sucursal si no existe y sincroniza áreas existentes en dispositivos."""
    run_query(
        """
        CREATE TABLE IF NOT EXISTS areas_biometricos (
            id SERIAL PRIMARY KEY,
            empacadora_id INTEGER NOT NULL REFERENCES empacadoras(id) ON DELETE CASCADE,
            nombre VARCHAR(120) NOT NULL,
            activa BOOLEAN NOT NULL DEFAULT TRUE,
            creado_en TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (empacadora_id, nombre)
        );
        """
    )
    run_query(
        """
        INSERT INTO areas_biometricos (empacadora_id, nombre, activa)
        SELECT DISTINCT d.empacadora_id, UPPER(TRIM(d.rol)), TRUE
        FROM dispositivos d
        WHERE d.empacadora_id IS NOT NULL
          AND d.rol IS NOT NULL
          AND TRIM(d.rol) <> ''
        ON CONFLICT (empacadora_id, nombre) DO NOTHING;
        """
    )


def _obtener_columnas_dispositivos() -> set[str]:
    try:
        df_c = run_query(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'dispositivos';
            """,
            fetch=True,
        )
        if not df_c.empty:
            return set(df_c["column_name"].astype(str).str.lower().tolist())
    except Exception:
        pass
    return set()


def _cargar_areas_fisicas(suc_filtro_id=None) -> pd.DataFrame:
    """Obtiene todas las áreas físicas registradas por sucursal, con el conteo de biométricos asignados."""
    where_suc = "WHERE a.empacadora_id = %s" if suc_filtro_id is not None else ""
    params = (int(suc_filtro_id),) if suc_filtro_id is not None else None

    df_areas = run_query(
        f"""
        SELECT a.id,
               a.empacadora_id,
               c.nombre AS compania,
               e.codigo AS cod_empacadora,
               e.nombre AS empacadora,
               UPPER(TRIM(a.nombre)) AS area_fisica,
               COALESCE(bio.cant_biometricos, 0)::int AS cant_biometricos,
               a.activa
        FROM areas_biometricos a
        JOIN empacadoras e ON a.empacadora_id = e.id
        JOIN companias c ON e.compania_id = c.id
        LEFT JOIN (
            SELECT d.empacadora_id,
                   UPPER(TRIM(d.rol)) AS rol_norm,
                   COUNT(*)::int AS cant_biometricos
            FROM dispositivos d
            WHERE d.rol IS NOT NULL AND TRIM(d.rol) <> ''
            GROUP BY d.empacadora_id, UPPER(TRIM(d.rol))
        ) bio ON bio.empacadora_id = a.empacadora_id AND bio.rol_norm = UPPER(TRIM(a.nombre))
        {where_suc}
        ORDER BY c.nombre ASC, e.nombre ASC, UPPER(TRIM(a.nombre)) ASC;
        """,
        params,
        fetch=True,
    )

    if df_areas.empty:
        return pd.DataFrame(
            columns=[
                "id",
                "empacadora_id",
                "compania",
                "cod_empacadora",
                "empacadora",
                "area_fisica",
                "cant_biometricos",
                "activa",
            ]
        )

    return df_areas.reset_index(drop=True)


def _crear_area_fisica(empacadora_id: int, nombre_area: str, activa: bool) -> str:
    area_norm = str(nombre_area or "").strip().upper()
    if not area_norm:
        raise ValueError("El nombre del área física es obligatorio.")

    existente = run_query(
        """
        SELECT id FROM areas_biometricos
        WHERE empacadora_id = %s AND UPPER(TRIM(nombre)) = %s;
        """,
        (int(empacadora_id), area_norm),
        fetch=True,
    )
    if not existente.empty:
        raise ValueError(f"El área '{area_norm}' ya existe en esta sucursal.")

    run_query(
        """
        INSERT INTO areas_biometricos (empacadora_id, nombre, activa)
        VALUES (%s, %s, %s);
        """,
        (int(empacadora_id), area_norm, bool(activa)),
    )
    return area_norm


def _renombrar_area_fisica(area_id: int, empacadora_id: int, area_anterior: str, area_nueva: str, activa: bool) -> str:
    area_ant_norm = area_anterior.strip().upper()
    area_nue_norm = area_nueva.strip().upper()
    if not area_nue_norm:
        raise ValueError("El nombre del área física es obligatorio.")

    duplicada = run_query(
        """
        SELECT id FROM areas_biometricos
        WHERE empacadora_id = %s AND UPPER(TRIM(nombre)) = %s AND id <> %s;
        """,
        (int(empacadora_id), area_nue_norm, int(area_id)),
        fetch=True,
    )
    if not duplicada.empty:
        raise ValueError(f"Ya existe otra área llamada '{area_nue_norm}' en esta sucursal.")

    run_query(
        """
        UPDATE areas_biometricos
        SET nombre = %s, activa = %s
        WHERE id = %s;
        """,
        (area_nue_norm, bool(activa), int(area_id)),
    )

    run_query(
        """
        UPDATE dispositivos
        SET rol = %s
        WHERE empacadora_id = %s
          AND UPPER(TRIM(rol)) = %s;
        """,
        (area_nue_norm, int(empacadora_id), area_ant_norm),
    )

    for tabla_perm in ("empleado_haciendas", "empleado_sucursales"):
        try:
            run_query(
                f"""
                UPDATE {tabla_perm}
                SET area_autorizada = %s
                WHERE empacadora_id = %s
                  AND UPPER(TRIM(area_autorizada)) = %s;
                """,
                (area_nue_norm, int(empacadora_id), area_ant_norm),
            )
        except Exception:
            continue

    return area_nue_norm


def _eliminar_area_fisica(area_id: int, empacadora_id: int, area_nombre: str) -> None:
    area_norm = area_nombre.strip().upper()

    df_bio = run_query(
        """
        SELECT COUNT(*)::int AS cnt
        FROM dispositivos
        WHERE empacadora_id = %s
          AND UPPER(TRIM(rol)) = %s;
        """,
        (int(empacadora_id), area_norm),
        fetch=True,
    )
    cant_bio = int(df_bio.iloc[0]["cnt"] or 0) if not df_bio.empty else 0
    if cant_bio > 0:
        raise ValueError(
            f"No se puede eliminar el área '{area_norm}' porque tiene {cant_bio} biométrico(s) asignado(s). "
            "Reasigne o retire primero los biométricos de esta área."
        )

    run_query("DELETE FROM areas_biometricos WHERE id = %s;", (int(area_id),))


def render():
    _asegurar_tabla_areas()

    if "area_modo_vista" not in st.session_state:
        st.session_state.area_modo_vista = "listado"
    if "area_editar_key" not in st.session_state:
        st.session_state.area_editar_key = None
    if "area_pagina" not in st.session_state:
        st.session_state.area_pagina = 1
    if "area_filtro_id" not in st.session_state:
        st.session_state.area_filtro_id = None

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

    suc_filtro_opts = {"Todas las sucursales": None}
    for _, r in df_sucursales.iterrows():
        suc_filtro_opts[f"[{r['codigo']}] {r['nombre']} ({r['compania']})"] = int(r["id"])

    with st.container():
        st.markdown('<span class="bc-emp-header-anchor"></span>', unsafe_allow_html=True)
        if st.session_state.area_modo_vista == "listado":
            h_left, h_mid, h_right = st.columns([3.1, 2.4, 1.5])
            with h_left:
                st.markdown('<div class="bc-emp-title">📍 Gestión de Áreas (Ubicación Biométricos)</div>', unsafe_allow_html=True)
            with h_mid:
                filtro_sel = st.selectbox(
                    "Sucursal",
                    list(suc_filtro_opts.keys()),
                    label_visibility="collapsed",
                    disabled=df_sucursales.empty,
                    key="area_filtro_suc",
                )
                st.session_state.area_filtro_id = suc_filtro_opts.get(filtro_sel)
            with h_right:
                if st.button("+ Registrar Nueva", type="primary", use_container_width=True, key="btn_nueva_area_top"):
                    st.session_state.area_modo_vista = "crear"
                    st.session_state.area_editar_key = None
                    st.rerun()
        else:
            h_left, h_right = st.columns([4.2, 1.6])
            with h_left:
                st.markdown('<div class="bc-emp-title">📍 Gestión de Áreas (Ubicación Biométricos)</div>', unsafe_allow_html=True)
            with h_right:
                if st.button("← Volver al listado", use_container_width=True, key="btn_volver_listado_area"):
                    st.session_state.area_modo_vista = "listado"
                    st.session_state.area_editar_key = None
                    st.rerun()

    # --------------------------------------------------------------------------
    # VISTA 1: LISTADO Y FILTROS
    # --------------------------------------------------------------------------
    if st.session_state.area_modo_vista == "listado":
        if df_sucursales.empty:
            st.info("No hay sucursales activas registradas.")
        else:
            suc_filtro_id = st.session_state.get("area_filtro_id")

            if st.session_state.get("area_ultimo_filtro") != suc_filtro_id:
                st.session_state.area_ultimo_filtro = suc_filtro_id
                st.session_state.area_pagina = 1

            df_areas = _cargar_areas_fisicas(suc_filtro_id)

            if df_areas.empty:
                st.info("No hay áreas físicas registradas para el filtro seleccionado.")
            else:
                total_reg = len(df_areas)
                total_pags = max(1, math.ceil(total_reg / POR_PAGINA))
                if st.session_state.area_pagina > total_pags:
                    st.session_state.area_pagina = 1
                pag_actual = st.session_state.area_pagina

                ini_idx = (pag_actual - 1) * POR_PAGINA
                fin_idx = ini_idx + POR_PAGINA
                df_pag = df_areas.iloc[ini_idx:fin_idx].copy()

                hc0, hc1, hc2, hc3, hc4, hc5, hc6 = st.columns([0.6, 1.7, 1.9, 2.0, 1.35, 1.0, 1.15])
                hc0.markdown('<span class="bc-area-thead-anchor"></span>**#**', unsafe_allow_html=True)
                hc1.markdown("**Compañía Matriz**")
                hc2.markdown("**Sucursal**")
                hc3.markdown("**Área Física (Biométrico)**")
                hc4.markdown("**Biométricos**")
                hc5.markdown("**Estado**")
                hc6.markdown("**Acciones**")

                for idx_row, row in df_pag.iterrows():
                    area_id = int(row["id"])
                    num_fila = ini_idx + idx_row + 1
                    suc_id = int(row["empacadora_id"])
                    comp_val = str(row["compania"] or "—")
                    suc_val = f"[{row['cod_empacadora']}] {row['empacadora']}"
                    area_nom = str(row["area_fisica"] or "")
                    cant_bio = int(row["cant_biometricos"] or 0)
                    act_val = bool(row["activa"])

                    estado_html = (
                        '<span class="bc-emp-pill-activo">Activa</span>'
                        if act_val
                        else '<span class="bc-emp-pill-inactivo">Inactiva</span>'
                    )

                    rc0, rc1, rc2, rc3, rc4, rc5, rc6 = st.columns([0.6, 1.7, 1.9, 2.0, 1.35, 1.0, 1.15])
                    rc0.markdown(f"**{num_fila}**")
                    rc1.markdown(comp_val)
                    rc2.markdown(suc_val)
                    rc3.markdown(f"**{area_nom}**")
                    rc4.markdown(f'<span class="bc-bio-badge">🕒 {cant_bio} reloj(es)</span>', unsafe_allow_html=True)
                    rc5.markdown(estado_html, unsafe_allow_html=True)

                    b_edit, b_del = rc6.columns(2)
                    if b_edit.button("✏️", key=f"area_edit_{area_id}_{idx_row}", help="Modificar área física"):
                        st.session_state.area_editar_key = (area_id, suc_id, area_nom)
                        st.session_state.area_modo_vista = "editar"
                        st.rerun()
                    if b_del.button("🗑️", key=f"area_del_{area_id}_{idx_row}", help="Eliminar área física"):
                        try:
                            _eliminar_area_fisica(area_id, suc_id, area_nom)
                            st.success(f"Área '{area_nom}' eliminada correctamente.")
                            st.rerun()
                        except ValueError as ve:
                            st.error(str(ve))
                        except Exception as e:
                            st.error(f"Error al eliminar el área: {e}")

                st.divider()
                p_info, p_nav = st.columns([2.5, 3.5])
                p_info.markdown(
                    f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>',
                    unsafe_allow_html=True,
                )
                with p_nav:
                    cols_pag = st.columns(total_pags + 2)
                    if cols_pag[0].button("←", key="area_pag_prev", disabled=(pag_actual <= 1), help="Página anterior"):
                        st.session_state.area_pagina = max(1, pag_actual - 1)
                        st.rerun()
                    for num_p in range(1, total_pags + 1):
                        tipo_btn = "primary" if num_p == pag_actual else "secondary"
                        if cols_pag[num_p].button(str(num_p), type=tipo_btn, key=f"area_pag_{num_p}"):
                            st.session_state.area_pagina = num_p
                            st.rerun()
                    if cols_pag[-1].button("→", key="area_pag_next", disabled=(pag_actual >= total_pags), help="Siguiente página"):
                        st.session_state.area_pagina = min(total_pags, pag_actual + 1)
                        st.rerun()

    # --------------------------------------------------------------------------
    # VISTA 2: REGISTRAR NUEVA ÁREA FÍSICA (PRIMERO SE CREA EL ÁREA)
    # --------------------------------------------------------------------------
    elif st.session_state.area_modo_vista == "crear":
        st.subheader("Registrar Nueva Área Física de Biométrico")

        if df_sucursales.empty:
            st.warning("⚠️ Debe registrar al menos una sucursal antes de crear áreas.")
            return

        mapa_suc = {f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"]) for _, r in df_sucursales.iterrows()}
        labels_suc = list(mapa_suc.keys())

        with st.form("form_crear_area_fisica_clean", clear_on_submit=True):
            col1, col2 = st.columns(2)
            with col1:
                a_suc_label = st.selectbox("Sucursal *", labels_suc, key="crear_area_suc")
                a_nombre = st.text_input(
                    "Nombre del Área Física *",
                    placeholder="Ej: Portería Principal, Empaque, Comedor",
                )
            with col2:
                a_activa = st.checkbox("Área Activa", value=True)
                btn_guardar_area = st.form_submit_button("Guardar Área Física", type="primary", use_container_width=True)

                if btn_guardar_area:
                    try:
                        suc_id_sel = mapa_suc[a_suc_label]
                        area_creada = _crear_area_fisica(suc_id_sel, a_nombre, bool(a_activa))
                        st.success(f"¡Área física '{area_creada}' creada con éxito! Ya puede asignarla a biométricos.")
                    except ValueError as ve:
                        st.error(str(ve))
                    except Exception as e:
                        st.error(f"Error al guardar el área física: {e}")

    # --------------------------------------------------------------------------
    # VISTA 3: MODIFICAR ÁREA FÍSICA
    # --------------------------------------------------------------------------
    else:
        st.subheader("Modificar Área Física Existente")

        editar_key = st.session_state.get("area_editar_key")
        if not editar_key or not isinstance(editar_key, (tuple, list)) or len(editar_key) != 3:
            st.info("Seleccione un área con el botón ✏️ del listado para editarla.")
            return

        area_id_target, suc_target, area_actual_nom = int(editar_key[0]), int(editar_key[1]), str(editar_key[2])
        df_area_ed = _cargar_areas_fisicas(suc_target)
        df_area_ed = df_area_ed[df_area_ed["id"] == area_id_target]

        if df_area_ed.empty:
            st.info("Seleccione un área con el botón ✏️ del listado para editarla.")
            return

        fila_ed = df_area_ed.iloc[0]
        suc_label_ed = f"[{fila_ed['cod_empacadora']}] {fila_ed['empacadora']} ({fila_ed['compania']})"

        with st.form(f"form_editar_area_{area_id_target}"):
            col1, col2 = st.columns(2)
            with col1:
                st.text_input("Sucursal", value=suc_label_ed, disabled=True)
                ea_nombre = st.text_input("Nombre del Área Física *", value=area_actual_nom)
            with col2:
                st.text_input("Biométricos en esta área", value=f"{int(fila_ed['cant_biometricos'])} reloj(es)", disabled=True)
                ea_activa = st.checkbox("Área Activa", value=bool(fila_ed["activa"]))
                btn_a_upd = st.form_submit_button("Actualizar Cambios", type="primary", use_container_width=True)

                if btn_a_upd:
                    try:
                        ea_norm = _renombrar_area_fisica(
                            area_id_target,
                            suc_target,
                            area_actual_nom,
                            ea_nombre,
                            bool(ea_activa),
                        )
                        st.session_state.area_editar_key = (area_id_target, suc_target, ea_norm)
                        st.success("¡Área física actualizada correctamente!")
                    except ValueError as ve:
                        st.error(str(ve))
                    except Exception as e:
                        st.error(f"Error al actualizar el área: {e}")
