# -*- coding: utf-8 -*-
import importlib
from pathlib import Path
import sys

import pandas as pd
import streamlit as st

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
if str(_RAIZ_PROYECTO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_PROYECTO))

from views.empleados_biometria import limpiar_caches_empleados, obtener_conteo_biometria
from views.empleados_db import (
    cargar_cargos_bd,
    leer_cfg_emp,
    obtener_columnas_tabla,
    resolver_columna_cargo_empleados,
    resolver_columna_fecha_empleados,
    resolver_columna_fecha_ingreso_empleados,
    run_query,
)
from views.empleados_filtros import (
    cargar_areas_por_localidad,
    cargar_todas_areas_existentes,
    construir_mapas_cargos,
    ejecutar_baja_empleado,
    guardar_snapshot_filtros_actuales,
    inicializar_estado_filtros,
    norm_area_fisica,
    obtener_mapa_areas_empleados,
    restaurar_filtros_si_aplica,
)
from views.empleados_form import render_crear, render_editar

POR_PAGINA = 19


def _inyectar_css_diseno() -> None:
    for ruta_css in (
        _RAIZ_PROYECTO / "static" / "diseno_3.css",
        _RAIZ_PROYECTO / "static" / "diseno_2.css",
        _RAIZ_PROYECTO / "static" / "diseno.css",
    ):
        if ruta_css.exists():
            try:
                st.markdown(f"<style>{ruta_css.read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)
                break
            except Exception:
                continue

    st.markdown(
        """
        <style>
        .bc-bio-readonly-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; min-height: 38px; }
        .bc-bio-pill {
            display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px;
            border-radius: 6px; border: 1px solid #cbd5e1; background-color: #f8fafc;
            color: #0f172a; font-size: 0.84rem; line-height: 1.2; white-space: nowrap;
        }
        .bc-bio-pill strong { font-weight: 700; color: #0f172a; }
        .bc-bio-pill span.bc-bio-lbl { font-size: 0.72rem; font-weight: 600; letter-spacing: 0.04em; color: #475569; text-transform: uppercase; }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _obtener_submodulo(nombres_modulo: tuple[str, ...]):
    for mod_name in nombres_modulo:
        try:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, "render"):
                return mod
        except ImportError:
            continue
    return None


@st.cache_data(ttl=30, show_spinner=False)
def _cargar_sucursales_activas() -> pd.DataFrame:
    return run_query(
        """
        SELECT e.id, e.codigo, e.nombre, c.nombre AS compania
        FROM empacadoras e
        JOIN companias c ON e.compania_id = c.id
        WHERE e.activa = TRUE
        ORDER BY c.nombre ASC, e.codigo ASC;
        """,
        fetch=True,
    )


@st.cache_data(ttl=30, show_spinner=False)
def _cargar_deptos_filtro(suc_filtro_id: int | None) -> list[str]:
    sql_dep = (
        "SELECT DISTINCT nombre FROM departamentos WHERE activo = TRUE AND empacadora_id = %s ORDER BY nombre ASC;"
        if suc_filtro_id is not None
        else "SELECT DISTINCT nombre FROM departamentos WHERE activo = TRUE ORDER BY nombre ASC;"
    )
    df_d = run_query(sql_dep, (int(suc_filtro_id),) if suc_filtro_id is not None else None, fetch=True)
    if df_d.empty or "nombre" not in df_d.columns:
        return []
    return [str(x).strip() for x in df_d["nombre"].dropna().tolist() if str(x).strip()]


@st.cache_data(ttl=20, show_spinner=False)
def _consultar_listado_empleados_cached(sql: str, params_tuple: tuple | None) -> pd.DataFrame:
    return run_query(sql, params_tuple, fetch=True)


def render() -> None:
    st.session_state.setdefault("emp_modo_vista", "listado")
    st.session_state.setdefault("emp_pagina", 1)
    st.session_state.setdefault("emp_editar_pin", None)
    st.session_state.setdefault("emp_ultima_loc_id", None)
    st.session_state.setdefault("emp_loc_inicializada", False)
    inicializar_estado_filtros()

    _inyectar_css_diseno()

    for flash_key, fn_flash in (
        ("emp_flash_ok", st.success),
        ("emp_flash_warn", st.warning),
        ("emp_flash_err", st.error),
    ):
        if msg := st.session_state.pop(flash_key, None):
            fn_flash(msg)

    for sub_key, mod_names in (
        ("departamentos", ("views.departamentos", "departamentos")),
        ("cargos", ("views.cargos", "cargos")),
    ):
        if st.session_state.emp_modo_vista == sub_key:
            mod = _obtener_submodulo(mod_names)
            if mod is not None:
                if st.button("← Volver a Empleados", key=f"btn_volver_desde_{sub_key}"):
                    st.session_state.emp_modo_vista = "listado"
                    st.rerun()
                mod.render()
            else:
                st.warning(f"No se encontró `{sub_key}.py` con función `render()`.")
            return

    df_sucursales = _cargar_sucursales_activas()
    df_cargos = cargar_cargos_bd()
    cols_emp = obtener_columnas_tabla("empleados")
    col_cargo_emp = resolver_columna_cargo_empleados(cols_emp)
    col_fecha_emp = resolver_columna_fecha_empleados(cols_emp)
    col_fecha_ing_emp = resolver_columna_fecha_ingreso_empleados(cols_emp)
    base_dir = Path(str(leer_cfg_emp("BASE_DIR", "") or _RAIZ_PROYECTO))

    h_left, h_dep, h_cg, h_right = st.columns([2.7, 1.25, 1.15, 1.4], vertical_alignment="center")
    with h_left:
        st.markdown('<span class="bc-emp-top-bar"></span><div class="bc-emp-title">Gestión de Empleados</div>', unsafe_allow_html=True)
    with h_dep:
        if st.button("Departamento", use_container_width=True, key="btn_ir_departamentos_emp"):
            st.session_state.emp_modo_vista = "departamentos"
            st.session_state.emp_editar_pin = None
            st.rerun()
    with h_cg:
        if st.button("Cargo", use_container_width=True, key="btn_ir_cargos_emp"):
            st.session_state.emp_modo_vista = "cargos"
            st.session_state.emp_editar_pin = None
            st.rerun()
    with h_right:
        if st.session_state.emp_modo_vista == "crear":
            if st.button("← Volver al listado", use_container_width=True, key="btn_volver_desde_crear"):
                st.session_state.emp_modo_vista = "listado"
                st.session_state.emp_editar_pin = None
                st.rerun()
        elif st.button("+ Nuevo Empleado", type="primary", use_container_width=True, key="btn_nuevo_empleado_top"):
            st.session_state.emp_modo_vista = "crear"
            st.session_state.emp_editar_pin = None
            st.rerun()

    if st.session_state.emp_modo_vista == "crear":
        render_crear(df_sucursales, df_cargos, cols_emp, col_cargo_emp, col_fecha_emp, col_fecha_ing_emp)
        return

    if st.session_state.emp_modo_vista == "editar":
        render_editar(df_sucursales, df_cargos, cols_emp, col_cargo_emp, col_fecha_emp, col_fecha_ing_emp, base_dir)
        return

    if df_sucursales.empty:
        st.info("No hay sucursales registradas en el sistema.")
        return

    suc_filtro_opts: dict[str, int | None] = {
        f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"])
        for r in df_sucursales.to_dict(orient="records")
    }
    suc_filtro_opts["Todas las Localidades"] = None
    labels_filtro_loc = list(suc_filtro_opts.keys())

    if not st.session_state.emp_loc_inicializada and labels_filtro_loc:
        st.session_state.emp_filtro_loc = labels_filtro_loc[0]
        st.session_state.emp_loc_inicializada = True

    restaurando_filtros = restaurar_filtros_si_aplica(labels_filtro_loc, suc_filtro_opts)

    c_f1, c_f2, c_f3, c_f4, c_f5 = st.columns([1.85, 1.45, 1.15, 1.25, 1.15], vertical_alignment="center")
    with c_f1:
        busqueda_txt = st.text_input(
            "Buscar por nombre, cédula o PIN...",
            placeholder="Buscar por nombre, cédula o PIN...",
            label_visibility="collapsed",
            key="emp_filtro_txt",
        )
    with c_f2:
        filtro_sel = st.selectbox("Localidad:", labels_filtro_loc, label_visibility="collapsed", key="emp_filtro_loc")
        suc_filtro_id = suc_filtro_opts[filtro_sel]

    if not restaurando_filtros and st.session_state.emp_ultima_loc_id != suc_filtro_id:
        st.session_state.emp_ultima_loc_id = suc_filtro_id
        st.session_state.emp_pagina = 1
        for k_flt, val_def in (("emp_filtro_area_bio", "Áreas"), ("emp_filtro_area", "Departamentos"), ("emp_filtro_cargo", "Cargos")):
            if k_flt in st.session_state:
                st.session_state[k_flt] = val_def
    else:
        st.session_state.emp_ultima_loc_id = suc_filtro_id

    with c_f3:
        areas_loc_lista = cargar_areas_por_localidad(suc_filtro_id) or (cargar_todas_areas_existentes() if suc_filtro_id is None else [])
        area_bio_opts = ["Áreas"] + areas_loc_lista
        if st.session_state.get("emp_filtro_area_bio") not in area_bio_opts:
            st.session_state.emp_filtro_area_bio = "Áreas"
        area_bio_sel = st.selectbox("Áreas:", area_bio_opts, label_visibility="collapsed", key="emp_filtro_area_bio")

    with c_f4:
        deptos_lista = _cargar_deptos_filtro(suc_filtro_id)
        areas_opts = ["Departamentos"] + deptos_lista
        if st.session_state.get("emp_filtro_area") not in areas_opts:
            st.session_state.emp_filtro_area = "Departamentos"
        area_sel = st.selectbox("Departamentos:", areas_opts, label_visibility="collapsed", key="emp_filtro_area")

    mapa_cargo_nombre, mapa_cargo_ids_por_nombre, _ = construir_mapas_cargos(df_cargos)

    with c_f5:
        cargos_filtro_opts = ["Cargos"]
        if not df_cargos.empty and "nombre" in df_cargos.columns:
            for cn in df_cargos["nombre"].dropna().astype(str).tolist():
                c_limp = cn.strip()
                if c_limp and c_limp not in cargos_filtro_opts:
                    cargos_filtro_opts.append(c_limp)
        if st.session_state.get("emp_filtro_cargo") not in cargos_filtro_opts:
            st.session_state.emp_filtro_cargo = "Cargos"
        cargo_filtro_sel = st.selectbox("Cargos:", cargos_filtro_opts, label_visibility="collapsed", key="emp_filtro_cargo")

    cargo_select_sql, cargo_group_sql, cargo_join_sql = "'Sin cargo' AS cargo_nombre", "", ""
    if col_cargo_emp:
        if col_cargo_emp == "cargo_id":
            cargo_select_sql = "COALESCE(cg.nombre, NULLIF(TRIM(emp.cargo_id::text), ''), 'Sin cargo') AS cargo_nombre"
            cargo_group_sql = ", cg.nombre, emp.cargo_id"
            cargo_join_sql = "LEFT JOIN cargos cg ON emp.cargo_id = cg.id"
        else:
            cargo_select_sql = f"COALESCE(NULLIF(TRIM(emp.{col_cargo_emp}::text), ''), 'Sin cargo') AS cargo_nombre"
            cargo_group_sql = f", emp.{col_cargo_emp}"

    area_bio_norm = norm_area_fisica(area_bio_sel) if (area_bio_sel and area_bio_sel != "Áreas") else None
    area_expr_sql = """
        COALESCE(
            NULLIF(STRING_AGG(DISTINCT UPPER(TRIM(eh.area_autorizada)), ', ' ORDER BY UPPER(TRIM(eh.area_autorizada)))
                   FILTER (WHERE eh.area_autorizada IS NOT NULL AND TRIM(eh.area_autorizada) <> ''), ''),
            NULLIF(UPPER(TRIM(emp.area)), ''),
            'Sin asignar'
        )
    """

    base_sql = f"""
        SELECT emp.pin AS cedula_pin, emp.nombres, COALESCE(emp.empacadora_id, 0) AS empacadora_id,
               COALESCE(d.nombre, 'Sin asignar') AS departamento_nombre, {cargo_select_sql},
               {area_expr_sql} AS area_biometrico, emp.activo
        FROM empleados emp
        LEFT JOIN departamentos d ON emp.departamento_id = d.id
        {cargo_join_sql}
        LEFT JOIN empleado_haciendas eh ON emp.pin = eh.pin_empleado
    """
    condiciones, params = [], []

    if suc_filtro_id is not None:
        condiciones.append(
            "(emp.empacadora_id = %s OR EXISTS (SELECT 1 FROM empleado_haciendas eh_s WHERE eh_s.pin_empleado = emp.pin AND eh_s.empacadora_id = %s))"
        )
        params.extend([suc_filtro_id, suc_filtro_id])

    if area_bio_norm is not None:
        if suc_filtro_id is not None:
            condiciones.append(
                "EXISTS (SELECT 1 FROM empleado_haciendas eh_a WHERE eh_a.pin_empleado = emp.pin AND eh_a.empacadora_id = %s AND UPPER(TRIM(eh_a.area_autorizada)) = %s)"
            )
            params.extend([suc_filtro_id, area_bio_norm])
        else:
            condiciones.append(
                "(UPPER(TRIM(COALESCE(emp.area, ''))) = %s OR EXISTS (SELECT 1 FROM empleado_haciendas eh_a WHERE eh_a.pin_empleado = emp.pin AND UPPER(TRIM(eh_a.area_autorizada)) = %s))"
            )
            params.extend([area_bio_norm, area_bio_norm])

    if area_sel and area_sel != "Departamentos":
        condiciones.append("COALESCE(d.nombre, '') = %s")
        params.append(area_sel)

    if cargo_filtro_sel and cargo_filtro_sel != "Cargos" and col_cargo_emp:
        c_up = cargo_filtro_sel.strip().upper()
        vals_cargo = list(dict.fromkeys([c_up] + mapa_cargo_ids_por_nombre.get(c_up, [])))
        ph_c = ", ".join(["%s"] * len(vals_cargo))
        if col_cargo_emp == "cargo_id":
            condiciones.append(f"(UPPER(TRIM(COALESCE(cg.nombre, ''))) = %s OR UPPER(TRIM(COALESCE(emp.cargo_id::text, ''))) IN ({ph_c}))")
            params.extend([c_up] + vals_cargo)
        else:
            condiciones.append(f"UPPER(TRIM(COALESCE(emp.{col_cargo_emp}::text, ''))) IN ({ph_c})")
            params.extend(vals_cargo)

    if busqueda_txt.strip():
        like_val = f"%{busqueda_txt.strip()}%"
        condiciones.append("(emp.pin ILIKE %s OR emp.nombres ILIKE %s OR COALESCE(d.nombre, '') ILIKE %s OR COALESCE(emp.area, '') ILIKE %s)")
        params.extend([like_val, like_val, like_val, like_val])

    if condiciones:
        base_sql += " WHERE " + " AND ".join(condiciones)

    base_sql += f" GROUP BY emp.pin, emp.nombres, emp.empacadora_id, d.nombre, emp.area, emp.activo{cargo_group_sql} ORDER BY emp.nombres ASC;"
    df_empleados = _consultar_listado_empleados_cached(base_sql, tuple(params) if params else None)

    if df_empleados.empty:
        st.info("No hay empleados registrados para los criterios seleccionados.")
        return

    total_reg = len(df_empleados)
    total_pags = max(1, (total_reg + POR_PAGINA - 1) // POR_PAGINA)
    if st.session_state.emp_pagina > total_pags:
        st.session_state.emp_pagina = 1
    pag_actual = st.session_state.emp_pagina

    ini_idx = (pag_actual - 1) * POR_PAGINA
    fin_idx = ini_idx + POR_PAGINA
    df_pag = df_empleados.iloc[ini_idx:fin_idx].copy()

    pins_pag = df_pag["cedula_pin"].astype(str).tolist()
    mapa_bio = obtener_conteo_biometria(pins_pag)
    mapa_areas_pag = obtener_mapa_areas_empleados(pins_pag, suc_id=None)

    anchos_cols = [0.45, 1.2, 2.05, 1.1, 1.15, 1.95, 0.65, 1.35]
    hc0, hc1, hc2, hc3, hc4, hc5, hc6, hc7 = st.columns(anchos_cols)
    for col_h, titulo_h in ((hc0, "#"), (hc1, "Cédula / PIN"), (hc2, "Nombre"), (hc3, "Departamento"), (hc4, "Cargo"), (hc5, "Área"), (hc6, "H/R"), (hc7, "Acciones")):
        col_h.markdown(f'<span class="bc-th-cell">{titulo_h}</span>', unsafe_allow_html=True)

    for pos_rel, row in enumerate(df_pag.to_dict(orient="records")):
        nro_fila = ini_idx + pos_rel + 1
        pin_val = str(row["cedula_pin"])
        nom_val = str(row["nombres"])
        dep_val = str(row["departamento_nombre"])
        cargo_raw = str(row["cargo_nombre"]).strip() if pd.notna(row["cargo_nombre"]) else "Sin cargo"
        cargo_val = mapa_cargo_nombre.get(cargo_raw.upper(), mapa_cargo_nombre.get(cargo_raw, cargo_raw)) or "Sin cargo"
        act_val = bool(row["activo"])
        h_cnt, r_cnt = mapa_bio.get(pin_val, (0, 0))

        areas_asignadas_fila = mapa_areas_pag.get(pin_val, [])
        area_texto_fila = (
            ", ".join(areas_asignadas_fila)
            if areas_asignadas_fila
            else (str(row["area_biometrico"]).strip() if pd.notna(row["area_biometrico"]) and str(row["area_biometrico"]).strip() else "Sin asignar")
        )

        pin_clase = "bc-pin-activo" if act_val else "bc-pin-inactivo"
        pin_titulo = "Activo" if act_val else "Inactivo"

        rc0, rc1, rc2, rc3, rc4, rc5, rc6, rc7 = st.columns(anchos_cols, vertical_alignment="center")
        rc0.markdown(f'<span class="bc-td-cell bc-num-plain">{nro_fila}</span>', unsafe_allow_html=True)
        rc1.markdown(f'<span class="{pin_clase}" title="{pin_titulo}">{pin_val}</span>', unsafe_allow_html=True)
        rc2.markdown(nom_val)
        rc3.markdown(dep_val)
        rc4.markdown(cargo_val)
        rc5.markdown(f'<span class="bc-area-plain">{area_texto_fila}</span>', unsafe_allow_html=True)
        rc6.markdown(f'<span class="bc-bio-plain" title="Huellas: {h_cnt} | Rostro: {r_cnt}">{h_cnt}-{r_cnt}</span>', unsafe_allow_html=True)

        with rc7:
            a_col1, a_col2, a_col3 = st.columns([0.44, 0.12, 0.44], gap="small", vertical_alignment="center")
            if a_col1.button("EDITAR", type="secondary", key=f"row_edit_{pin_val}_{nro_fila}"):
                guardar_snapshot_filtros_actuales()
                st.session_state.emp_editar_pin = pin_val
                st.session_state.emp_modo_vista = "editar"
                st.rerun()
            a_col2.markdown('<span class="bc-acc-sep-plain">-</span>', unsafe_allow_html=True)
            if a_col3.button("BORRAR", type="primary", key=f"row_del_{pin_val}_{nro_fila}"):
                _, nivel_baja, msg_baja = ejecutar_baja_empleado(pin_val, nom_val, act_val)
                if nivel_baja == "ok":
                    _consultar_listado_empleados_cached.clear()
                    _cargar_sucursales_activas.clear()
                    _cargar_deptos_filtro.clear()
                    limpiar_caches_empleados()
                st.session_state[f"emp_flash_{nivel_baja}"] = msg_baja
                st.rerun()

    p_info, p_nav = st.columns([2.5, 4.5])
    p_info.markdown(f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>', unsafe_allow_html=True)
    with p_nav:
        cols_pag = st.columns(total_pags + 1)
        for idx_p, num_p in enumerate(range(1, total_pags + 1)):
            tipo_btn = "primary" if num_p == pag_actual else "secondary"
            marcador = '<span class="bc-pag-btn"></span>' if idx_p == 0 else ""
            if cols_pag[idx_p].button(f"{num_p}", type=tipo_btn, key=f"emp_pag_{num_p}"):
                st.session_state.emp_pagina = num_p
                st.rerun()
            if marcador:
                cols_pag[idx_p].markdown(marcador, unsafe_allow_html=True)
        if cols_pag[-1].button("→", key="emp_pag_next", disabled=(pag_actual >= total_pags), help="Siguiente página"):
            st.session_state.emp_pagina = min(total_pags, pag_actual + 1)
            st.rerun()