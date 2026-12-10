# -*- coding: utf-8 -*-
import pandas as pd
import streamlit as st

from views.empleados_biometria import eliminar_empleado_con_baja_adms, get_areas_biometricos
from views.empleados_db import obtener_tablas_publicas, run_query
from views.empleados_pin_validaciones import limpiar_pin_raw, validar_operacion_empleado


def norm_area_fisica(area_str: str | None) -> str:
    return " ".join(str(area_str or "").strip().upper().split())


def _extraer_areas_df(df_item: pd.DataFrame | None, col: str, destino: set[str]) -> None:
    if df_item is not None and not df_item.empty and col in df_item.columns:
        for val in df_item[col].dropna().astype(str):
            limpio = norm_area_fisica(val)
            if limpio and limpio != "SIN ASIGNAR":
                destino.add(limpio)


def cargar_areas_por_localidad(suc_filtro_id: int | None) -> list[str]:
    areas_set: set[str] = set()
    if suc_filtro_id is not None:
        consultas = [
            ("SELECT DISTINCT rol AS area_val FROM dispositivos WHERE empacadora_id = %s AND rol IS NOT NULL AND TRIM(rol) <> '';", (int(suc_filtro_id),)),
            ("SELECT DISTINCT area_autorizada AS area_val FROM empleado_haciendas WHERE empacadora_id = %s AND area_autorizada IS NOT NULL AND TRIM(area_autorizada) <> '';", (int(suc_filtro_id),)),
        ]
    else:
        consultas = [
            ("SELECT DISTINCT rol AS area_val FROM dispositivos WHERE rol IS NOT NULL AND TRIM(rol) <> '';", None),
            ("SELECT DISTINCT area_autorizada AS area_val FROM empleado_haciendas WHERE area_autorizada IS NOT NULL AND TRIM(area_autorizada) <> '';", None),
            ("SELECT DISTINCT area AS area_val FROM empleados WHERE area IS NOT NULL AND TRIM(area) <> '';", None),
        ]
    try:
        for sql, params in consultas:
            _extraer_areas_df(run_query(sql, params, fetch=True), "area_val", areas_set)
    except Exception:
        pass
    return sorted(areas_set)


def cargar_todas_areas_existentes() -> list[str]:
    areas_set: set[str] = set(cargar_areas_por_localidad(None))
    if "areas_biometricos" in obtener_tablas_publicas():
        try:
            _extraer_areas_df(
                run_query(
                    "SELECT DISTINCT nombre AS area_val FROM areas_biometricos WHERE COALESCE(activa, TRUE) = TRUE AND nombre IS NOT NULL AND TRIM(nombre) <> '';",
                    fetch=True,
                ),
                "area_val",
                areas_set,
            )
        except Exception:
            pass
    return sorted(areas_set)


def obtener_mapa_areas_empleados(pins: list[str], suc_id: int | None = None) -> dict[str, list[str]]:
    limpios = [limpiar_pin_raw(p) for p in pins if limpiar_pin_raw(p)]
    if not limpios:
        return {}

    resultado: dict[str, list[str]] = {p: [] for p in limpios}
    ph = ", ".join(["%s"] * len(limpios))

    try:
        if suc_id is not None:
            df_eh = run_query(
                f"SELECT TRIM(pin_empleado) AS pin_ref, UPPER(TRIM(area_autorizada)) AS area_a FROM empleado_haciendas WHERE TRIM(pin_empleado) IN ({ph}) AND empacadora_id = %s AND area_autorizada IS NOT NULL AND TRIM(area_autorizada) <> '';",
                tuple(limpios) + (int(suc_id),),
                fetch=True,
            )
        else:
            df_eh = run_query(
                f"SELECT TRIM(pin_empleado) AS pin_ref, UPPER(TRIM(area_autorizada)) AS area_a FROM empleado_haciendas WHERE TRIM(pin_empleado) IN ({ph}) AND area_autorizada IS NOT NULL AND TRIM(area_autorizada) <> '';",
                tuple(limpios),
                fetch=True,
            )
        if not df_eh.empty:
            for _, r in df_eh.iterrows():
                p_ref = limpiar_pin_raw(r["pin_ref"])
                a_norm = norm_area_fisica(r["area_a"])
                if p_ref in resultado and a_norm and a_norm not in resultado[p_ref]:
                    resultado[p_ref].append(a_norm)
    except Exception:
        pass

    try:
        areas_loc_validas = set(cargar_areas_por_localidad(suc_id)) if suc_id is not None else None
        sql_e = (
            f"SELECT TRIM(pin) AS pin_ref, UPPER(TRIM(area)) AS area_base FROM empleados WHERE TRIM(pin) IN ({ph}) AND empacadora_id = %s AND area IS NOT NULL AND TRIM(area) <> '';"
            if suc_id is not None
            else f"SELECT TRIM(pin) AS pin_ref, UPPER(TRIM(area)) AS area_base FROM empleados WHERE TRIM(pin) IN ({ph}) AND area IS NOT NULL AND TRIM(area) <> '';"
        )
        params_e = tuple(limpios) + ((int(suc_id),) if suc_id is not None else ())
        df_e = run_query(sql_e, params_e, fetch=True)
        if not df_e.empty:
            for _, r in df_e.iterrows():
                p_ref = limpiar_pin_raw(r["pin_ref"])
                a_norm = norm_area_fisica(r["area_base"])
                valido = (a_norm in areas_loc_validas) if areas_loc_validas is not None else True
                if p_ref in resultado and not resultado[p_ref] and a_norm and valido:
                    resultado[p_ref].append(a_norm)
    except Exception:
        pass

    for p_k in resultado:
        resultado[p_k] = sorted(resultado[p_k])
    return resultado


def construir_mapas_cargos(df_cargos: pd.DataFrame) -> tuple[dict[str, str], dict[str, list[str]], dict[str, int]]:
    mapa_nombre: dict[str, str] = {}
    mapa_ids_por_nombre: dict[str, list[str]] = {}
    mapa_id: dict[str, int] = {}

    if df_cargos.empty or "nombre" not in df_cargos.columns:
        return mapa_nombre, mapa_ids_por_nombre, mapa_id

    for _, rc in df_cargos.iterrows():
        c_nom_str = str(rc["nombre"]).strip()
        if not c_nom_str:
            continue
        mapa_nombre[c_nom_str.upper()] = c_nom_str
        if "id" in df_cargos.columns and pd.notna(rc["id"]):
            c_id_int = int(rc["id"])
            c_id_str = str(c_id_int)
            mapa_id[c_nom_str] = c_id_int
            mapa_nombre[c_id_str] = c_nom_str
            mapa_ids_por_nombre.setdefault(c_nom_str.upper(), []).extend([c_id_str, c_nom_str.upper()])

    return mapa_nombre, mapa_ids_por_nombre, mapa_id


def resolver_asignaciones_desde_areas(areas_elegidas: list[str], suc_base_id: int, todas_suc_ids: list[int]) -> list[tuple[int, str]]:
    areas_limpias: list[str] = []
    for a in areas_elegidas or []:
        a_n = norm_area_fisica(a)
        if a_n and a_n not in areas_limpias:
            areas_limpias.append(a_n)
    if not areas_limpias:
        return []

    areas_base_set = {norm_area_fisica(x) for x in get_areas_biometricos(int(suc_base_id))}
    areas_por_suc = {
        int(sid): {norm_area_fisica(x) for x in get_areas_biometricos(int(sid))}
        for sid in todas_suc_ids
        if int(sid) != int(suc_base_id)
    }

    asignaciones: list[tuple[int, str]] = []
    vistas: set[tuple[int, str]] = set()

    for area_n in areas_limpias:
        if area_n in areas_base_set:
            par = (int(suc_base_id), area_n)
            if par not in vistas:
                vistas.add(par)
                asignaciones.append(par)
            continue

        encontrada_en_otra = False
        for sid_int, set_a in areas_por_suc.items():
            if area_n in set_a:
                encontrada_en_otra = True
                par = (sid_int, area_n)
                if par not in vistas:
                    vistas.add(par)
                    asignaciones.append(par)

        if not encontrada_en_otra:
            par_fb = (int(suc_base_id), area_n)
            if par_fb not in vistas:
                vistas.add(par_fb)
                asignaciones.append(par_fb)

    return asignaciones


def ejecutar_baja_empleado(pin_target: str, nombres_emp: str, activo: bool) -> tuple[bool, str, str]:
    permitido, msg_no = validar_operacion_empleado(pin_target, activo=bool(activo), accion="eliminar")
    if not permitido:
        return False, "warn", msg_no
    try:
        eliminar_empleado_con_baja_adms(pin_target, nombres_emp)
        return True, "ok", f"Empleado '{nombres_emp}' eliminado y dado de baja en relojes."
    except Exception as ex_d:
        return False, "err", f"No se puede eliminar: {ex_d}"


def inicializar_estado_filtros() -> None:
    st.session_state.setdefault("emp_filtro_loc_prev", None)
    st.session_state.setdefault("emp_filtro_area_bio_prev", "Áreas")
    st.session_state.setdefault("emp_filtro_area_prev", "Departamentos")
    st.session_state.setdefault("emp_filtro_cargo_prev", "Cargos")
    st.session_state.setdefault("emp_filtro_txt_prev", "")
    st.session_state.setdefault("emp_pagina_prev", 1)
    st.session_state.setdefault("emp_restaurar_filtros_pendiente", False)


def guardar_snapshot_filtros_actuales() -> None:
    st.session_state.emp_filtro_loc_prev = st.session_state.get("emp_filtro_loc")
    st.session_state.emp_filtro_area_bio_prev = st.session_state.get("emp_filtro_area_bio", "Áreas")
    st.session_state.emp_filtro_area_prev = st.session_state.get("emp_filtro_area", "Departamentos")
    st.session_state.emp_filtro_cargo_prev = st.session_state.get("emp_filtro_cargo", "Cargos")
    st.session_state.emp_filtro_txt_prev = st.session_state.get("emp_filtro_txt", "")
    st.session_state.emp_pagina_prev = int(st.session_state.get("emp_pagina") or 1)
    st.session_state.emp_restaurar_filtros_pendiente = True


def restaurar_filtros_si_aplica(labels_filtro_loc: list[str], suc_filtro_opts: dict[str, int | None]) -> bool:
    if not st.session_state.get("emp_restaurar_filtros_pendiente"):
        return False
    loc_prev = st.session_state.get("emp_filtro_loc_prev")
    if loc_prev in labels_filtro_loc:
        st.session_state["emp_filtro_loc"] = loc_prev
        st.session_state["emp_ultima_loc_id"] = suc_filtro_opts[loc_prev]
    st.session_state["emp_filtro_area_bio"] = st.session_state.get("emp_filtro_area_bio_prev", "Áreas")
    st.session_state["emp_filtro_area"] = st.session_state.get("emp_filtro_area_prev", "Departamentos")
    st.session_state["emp_filtro_cargo"] = st.session_state.get("emp_filtro_cargo_prev", "Cargos")
    st.session_state["emp_filtro_txt"] = st.session_state.get("emp_filtro_txt_prev", "")
    st.session_state["emp_pagina"] = int(st.session_state.get("emp_pagina_prev") or 1)
    st.session_state["emp_restaurar_filtros_pendiente"] = False
    return True