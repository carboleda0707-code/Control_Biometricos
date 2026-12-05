# -*- coding: utf-8 -*-
from datetime import date
import importlib
from pathlib import Path
import sys

import pandas as pd
import streamlit as st

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
if str(_RAIZ_PROYECTO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_PROYECTO))

from db import get_conn
from views.empleados_servicios import (
    buscar_empleado_equivalente_bd,
    cargar_cargos_bd,
    eliminar_empleado_con_baja_adms,
    get_areas_biometricos,
    get_biometricos_area,
    guardar_conteo_biometria_manual,
    guardar_foto_empleado_archivo,
    guardar_permisos_empleado,
    leer_cfg_emp,
    limpiar_caches_empleados,
    limpiar_pin_raw,
    notificar_sincronizacion_biometricos,
    obtener_columnas_tabla,
    obtener_conteo_biometria,
    resolver_columna_cargo_empleados,
    resolver_columna_fecha_empleados,
    resolver_columna_fecha_ingreso_empleados,
    resolver_foto_empleado,
    run_query,
    validar_cambio_pin_empleado,
    validar_operacion_empleado,
)

try:
    from sync_biometricos import repartir_plantillas_empleado_a_permitidos
except ImportError:
    repartir_plantillas_empleado_a_permitidos = None  # type: ignore[assignment]

POR_PAGINA = 19


def _inyectar_css_diseno() -> None:
    for ruta_css in (
        _RAIZ_PROYECTO / "static" / "diseno_3.css",
        _RAIZ_PROYECTO / "static" / "diseno_2.css",
        _RAIZ_PROYECTO / "static" / "diseno.css",
    ):
        if ruta_css.exists():
            try:
                css_txt = ruta_css.read_text(encoding="utf-8")
                st.markdown(f"<style>{css_txt}</style>", unsafe_allow_html=True)
                break
            except Exception:
                continue


def _obtener_submodulo(nombres_modulo: tuple[str, ...]):
    for mod_name in nombres_modulo:
        try:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, "render"):
                return mod
        except ImportError:
            continue
    return None


def _repartir_plantillas_si_aplica(pin_empleado: str, activo: bool) -> str:
    """Reparte plantillas guardadas en BD hacia los relojes autorizados del empleado si está activo."""
    if not activo or not repartir_plantillas_empleado_a_permitidos:
        return ""
    try:
        rep = repartir_plantillas_empleado_a_permitidos(pin_empleado=pin_empleado)
        env_ok = int(rep.get("enviados_pull_ok") or 0)
        enc_push = int(rep.get("encolados_push") or 0)
        if env_ok > 0 or enc_push > 0:
            return f" · Plantillas repartidas (PULL: {env_ok}, PUSH: {enc_push})"
    except Exception as ex:
        return f" · Aviso plantillas: {ex}"
    return ""


def _norm_area_fisica(area_str: str | None) -> str:
    return " ".join(str(area_str or "").strip().upper().split())


def _extraer_areas_df(df_item: pd.DataFrame | None, col: str, destino: set[str]) -> None:
    if df_item is not None and not df_item.empty and col in df_item.columns:
        for val in df_item[col].dropna().astype(str):
            limpio = _norm_area_fisica(val)
            if limpio and limpio != "SIN ASIGNAR":
                destino.add(limpio)


def _cargar_areas_por_localidad(suc_filtro_id: int | None) -> list[str]:
    areas_set: set[str] = set()
    if suc_filtro_id is not None:
        consultas = [
            (
                "SELECT DISTINCT rol AS area_val FROM dispositivos WHERE empacadora_id = %s AND rol IS NOT NULL AND TRIM(rol) <> '';",
                (int(suc_filtro_id),),
            ),
            (
                "SELECT DISTINCT area_autorizada AS area_val FROM empleado_haciendas WHERE empacadora_id = %s AND area_autorizada IS NOT NULL AND TRIM(area_autorizada) <> '';",
                (int(suc_filtro_id),),
            ),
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


def _cargar_todas_areas_existentes() -> list[str]:
    """Obtiene todas las áreas físicas existentes en biométricos, áreas configuradas y permisos."""
    areas_set: set[str] = set(_cargar_areas_por_localidad(None))
    try:
        df_t = run_query(
            """
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'areas_biometricos';
            """,
            fetch=True,
        )
        if not df_t.empty:
            _extraer_areas_df(
                run_query(
                    """
                    SELECT DISTINCT nombre AS area_val
                    FROM areas_biometricos
                    WHERE COALESCE(activa, TRUE) = TRUE
                      AND nombre IS NOT NULL
                      AND TRIM(nombre) <> '';
                    """,
                    fetch=True,
                ),
                "area_val",
                areas_set,
            )
    except Exception:
        pass
    return sorted(areas_set)


def _obtener_mapa_areas_empleados(pins: list[str], suc_id: int | None = None) -> dict[str, list[str]]:
    """Devuelve las áreas físicas de biométricos asignadas a cada PIN (ordenadas)."""
    limpios = [limpiar_pin_raw(p) for p in pins if limpiar_pin_raw(p)]
    if not limpios:
        return {}

    resultado: dict[str, list[str]] = {p: [] for p in limpios}
    placeholders = ", ".join(["%s"] * len(limpios))

    try:
        if suc_id is not None:
            df_eh = run_query(
                f"""
                SELECT TRIM(pin_empleado) AS pin_ref, UPPER(TRIM(area_autorizada)) AS area_a
                FROM empleado_haciendas
                WHERE TRIM(pin_empleado) IN ({placeholders})
                  AND empacadora_id = %s
                  AND area_autorizada IS NOT NULL
                  AND TRIM(area_autorizada) <> '';
                """,
                tuple(limpios) + (int(suc_id),),
                fetch=True,
            )
        else:
            df_eh = run_query(
                f"""
                SELECT TRIM(pin_empleado) AS pin_ref, UPPER(TRIM(area_autorizada)) AS area_a
                FROM empleado_haciendas
                WHERE TRIM(pin_empleado) IN ({placeholders})
                  AND area_autorizada IS NOT NULL
                  AND TRIM(area_autorizada) <> '';
                """,
                tuple(limpios),
                fetch=True,
            )
        if not df_eh.empty:
            for _, r in df_eh.iterrows():
                p_ref = limpiar_pin_raw(r["pin_ref"])
                a_norm = _norm_area_fisica(r["area_a"])
                if p_ref in resultado and a_norm and a_norm not in resultado[p_ref]:
                    resultado[p_ref].append(a_norm)
    except Exception:
        pass

    try:
        if suc_id is not None:
            areas_loc_validas = set(_cargar_areas_por_localidad(suc_id))
            df_e = run_query(
                f"""
                SELECT TRIM(pin) AS pin_ref, UPPER(TRIM(area)) AS area_base
                FROM empleados
                WHERE TRIM(pin) IN ({placeholders})
                  AND empacadora_id = %s
                  AND area IS NOT NULL
                  AND TRIM(area) <> '';
                """,
                tuple(limpios) + (int(suc_id),),
                fetch=True,
            )
            if not df_e.empty:
                for _, r in df_e.iterrows():
                    p_ref = limpiar_pin_raw(r["pin_ref"])
                    a_norm = _norm_area_fisica(r["area_base"])
                    if (
                        p_ref in resultado
                        and not resultado[p_ref]
                        and a_norm
                        and a_norm in areas_loc_validas
                    ):
                        resultado[p_ref].append(a_norm)
        else:
            df_e = run_query(
                f"""
                SELECT TRIM(pin) AS pin_ref, UPPER(TRIM(area)) AS area_base
                FROM empleados
                WHERE TRIM(pin) IN ({placeholders})
                  AND area IS NOT NULL
                  AND TRIM(area) <> '';
                """,
                tuple(limpios),
                fetch=True,
            )
            if not df_e.empty:
                for _, r in df_e.iterrows():
                    p_ref = limpiar_pin_raw(r["pin_ref"])
                    a_norm = _norm_area_fisica(r["area_base"])
                    if p_ref in resultado and a_norm and not resultado[p_ref]:
                        resultado[p_ref].append(a_norm)
    except Exception:
        pass

    for p_k in resultado:
        resultado[p_k] = sorted(resultado[p_k])
    return resultado


def _construir_mapas_cargos(df_cargos: pd.DataFrame) -> tuple[dict[str, str], dict[str, list[str]], dict[str, int]]:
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


def _limpiar_keys_areas_huerfanas(key_prefix: str, suc_base_id: int, ids_activos: set[int]) -> None:
    pref = f"{key_prefix}_areas_{suc_base_id}_"
    for k_s in list(st.session_state.keys()):
        s_key = str(k_s)
        if s_key.startswith(pref):
            sufijo = s_key[len(pref):]
            try:
                if int(sufijo) not in ids_activos:
                    del st.session_state[k_s]
            except ValueError:
                pass


def _render_asignacion_area_biometricos_localidad(
    labels_suc: list[str],
    mapa_suc: dict[str, int],
    suc_base_id: int,
    suc_base_label: str,
    key_prefix: str,
    permisos_previos: dict[int, list[str]] | None = None,
    default_sucs: list[str] | None = None,
    area_base_inicial: str | None = None,
) -> list[tuple[int, str]]:
    st.markdown("#### Asignación de Área, Biométricos y Localidad")

    areas_base_bio = get_areas_biometricos(suc_base_id)
    area_base_init_norm = _norm_area_fisica(area_base_inicial)
    if areas_base_bio:
        idx_area = areas_base_bio.index(area_base_init_norm) if area_base_init_norm in areas_base_bio else 0
        area_base = st.selectbox(
            "Área Física del Biométrico (Localidad Principal) *",
            areas_base_bio,
            index=idx_area,
            key=f"{key_prefix}_area_bio_base_{suc_base_id}",
        )
        df_devs_base = get_biometricos_area(suc_base_id, area_base)
        if not df_devs_base.empty:
            resumen_devs = ", ".join(f"{r['nombre']} ({r['sn']})" for _, r in df_devs_base.iterrows())
            st.caption(f"Biométricos en **{area_base}** ({suc_base_label}): {resumen_devs}")
    else:
        area_base = None
        st.warning(f"**{suc_base_label}** no tiene relojes biométricos configurados.")

    sucs_sel = st.multiselect(
        "Localidades Adicionales Autorizadas (Opcional):" if key_prefix == "c" else "Localidades habilitadas:",
        labels_suc,
        default=default_sucs or [],
        key=f"{key_prefix}_sucs_{suc_base_id}",
    )

    ids_sel = {int(mapa_suc[lbl]) for lbl in sucs_sel if lbl in mapa_suc}
    _limpiar_keys_areas_huerfanas(key_prefix, int(suc_base_id), ids_sel)

    permisos_set: set[tuple[int, str]] = set()
    if area_base:
        permisos_set.add((int(suc_base_id), _norm_area_fisica(area_base)))

    for suc_lbl in sucs_sel:
        suc_id_iter = int(mapa_suc[suc_lbl])
        areas_disponibles = get_areas_biometricos(suc_id_iter)
        if not areas_disponibles:
            st.warning(f"**{suc_lbl}** no tiene relojes biométricos configurados en ningún área.")
            continue

        if permisos_previos is not None:
            prev_areas = [_norm_area_fisica(a) for a in permisos_previos.get(suc_id_iter, [])]
            default_areas = [a for a in prev_areas if a in areas_disponibles]
        else:
            default_areas = [area_base] if (suc_id_iter == int(suc_base_id) and area_base in areas_disponibles) else []

        areas_sel = st.multiselect(
            f"Áreas / Biométricos en **{suc_lbl}**:",
            areas_disponibles,
            default=default_areas,
            key=f"{key_prefix}_areas_{suc_base_id}_{suc_id_iter}",
        )
        for ar in areas_sel:
            permisos_set.add((suc_id_iter, _norm_area_fisica(ar)))

    return list(permisos_set)


def _ejecutar_baja_empleado(pin_target: str, nombres_emp: str, activo: bool) -> tuple[bool, str, str]:
    """Valida y elimina un empleado dando de baja en relojes. Devuelve (ok, nivel, mensaje)."""
    permitido, msg_no = validar_operacion_empleado(pin_target, activo=bool(activo), accion="eliminar")
    if not permitido:
        return False, "warn", msg_no
    try:
        eliminar_empleado_con_baja_adms(pin_target, nombres_emp)
        return True, "ok", f"Empleado '{nombres_emp}' eliminado y dado de baja en relojes."
    except Exception as ex_d:
        return False, "err", f"No se puede eliminar: {ex_d}"


def render():
    st.session_state.setdefault("emp_modo_vista", "listado")
    st.session_state.setdefault("emp_pagina", 1)
    st.session_state.setdefault("emp_editar_pin", None)
    st.session_state.setdefault("emp_ultima_loc_id", None)
    st.session_state.setdefault("emp_loc_inicializada", False)

    st.session_state.pop("emp_cambios_area_pendientes", None)
    for k_old in [k for k in st.session_state if str(k).startswith("fila_area_bio_")]:
        del st.session_state[k_old]

    _inyectar_css_diseno()

    for flash_key, fn_flash in (
        ("emp_flash_ok", st.success),
        ("emp_flash_warn", st.warning),
        ("emp_flash_err", st.error),
    ):
        if msg := st.session_state.pop(flash_key, None):
            fn_flash(msg)

    mod_dep = _obtener_submodulo(("views.departamentos", "departamentos"))
    mod_cg = _obtener_submodulo(("views.cargos", "cargos"))

    if st.session_state.emp_modo_vista == "departamentos" and mod_dep is not None:
        if st.button("← Volver a Empleados", key="btn_volver_empleados_desde_dep"):
            st.session_state.emp_modo_vista = "listado"
            st.rerun()
        mod_dep.render()
        return

    if st.session_state.emp_modo_vista == "cargos" and mod_cg is not None:
        if st.button("← Volver a Empleados", key="btn_volver_empleados_desde_cg"):
            st.session_state.emp_modo_vista = "listado"
            st.rerun()
        mod_cg.render()
        return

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

    df_cargos = cargar_cargos_bd()
    cols_emp = obtener_columnas_tabla("empleados")
    col_cargo_emp = resolver_columna_cargo_empleados(cols_emp)
    col_fecha_emp = resolver_columna_fecha_empleados(cols_emp)
    col_fecha_ing_emp = resolver_columna_fecha_ingreso_empleados(cols_emp)
    base_dir = Path(str(leer_cfg_emp("BASE_DIR", "") or _RAIZ_PROYECTO))

    h_left, h_dep, h_cg, h_right = st.columns([2.7, 1.25, 1.15, 1.4], vertical_alignment="center")
    with h_left:
        st.markdown(
            '<span class="bc-emp-top-bar"></span><div class="bc-emp-title">Gestión de Empleados</div>',
            unsafe_allow_html=True,
        )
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

    if st.session_state.emp_modo_vista == "departamentos":
        st.warning("No se encontró `departamentos.py` con función `render()`.")
        return

    if st.session_state.emp_modo_vista == "cargos":
        st.warning("No se encontró `cargos.py` con función `render()`.")
        return

    if st.session_state.emp_modo_vista == "listado":
        if df_sucursales.empty:
            st.info("No hay sucursales registradas en el sistema.")
            return

        suc_filtro_opts: dict[str, int | None] = {
            f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"])
            for _, r in df_sucursales.iterrows()
        }
        suc_filtro_opts["Todas las Localidades"] = None

        labels_filtro_loc = list(suc_filtro_opts.keys())
        if not st.session_state.emp_loc_inicializada and labels_filtro_loc:
            st.session_state.emp_filtro_loc = labels_filtro_loc[0]
            st.session_state.emp_loc_inicializada = True

        c_f1, c_f2, c_f3, c_f4, c_f5 = st.columns(
            [1.85, 1.45, 1.15, 1.25, 1.15],
            vertical_alignment="center",
        )
        with c_f1:
            busqueda_txt = st.text_input(
                "Buscar por nombre, cédula o PIN...",
                placeholder="Buscar por nombre, cédula o PIN...",
                label_visibility="collapsed",
                key="emp_filtro_txt",
            )
        with c_f2:
            filtro_sel = st.selectbox(
                "Localidad:",
                labels_filtro_loc,
                label_visibility="collapsed",
                key="emp_filtro_loc",
            )
            suc_filtro_id = suc_filtro_opts[filtro_sel]

        if st.session_state.emp_ultima_loc_id != suc_filtro_id:
            st.session_state.emp_ultima_loc_id = suc_filtro_id
            st.session_state.emp_pagina = 1
            for k_flt, val_def in (
                ("emp_filtro_area_bio", "Áreas"),
                ("emp_filtro_area", "Departamentos"),
                ("emp_filtro_cargo", "Cargos"),
            ):
                if k_flt in st.session_state:
                    st.session_state[k_flt] = val_def

        with c_f3:
            areas_loc_lista = _cargar_areas_por_localidad(suc_filtro_id) or (
                _cargar_todas_areas_existentes() if suc_filtro_id is None else []
            )
            area_bio_opts = ["Áreas"] + areas_loc_lista
            if st.session_state.get("emp_filtro_area_bio") not in area_bio_opts:
                st.session_state.emp_filtro_area_bio = "Áreas"
            area_bio_sel = st.selectbox(
                "Áreas:",
                area_bio_opts,
                label_visibility="collapsed",
                key="emp_filtro_area_bio",
            )

        with c_f4:
            if suc_filtro_id is not None:
                df_deptos_filtro = run_query(
                    """
                    SELECT DISTINCT nombre
                    FROM departamentos
                    WHERE activo = TRUE AND empacadora_id = %s
                    ORDER BY nombre ASC;
                    """,
                    (suc_filtro_id,),
                    fetch=True,
                )
            else:
                df_deptos_filtro = run_query(
                    """
                    SELECT DISTINCT nombre
                    FROM departamentos
                    WHERE activo = TRUE
                    ORDER BY nombre ASC;
                    """,
                    fetch=True,
                )
            areas_opts = ["Departamentos"]
            if not df_deptos_filtro.empty:
                areas_opts.extend(df_deptos_filtro["nombre"].dropna().astype(str).tolist())
            if st.session_state.get("emp_filtro_area") not in areas_opts:
                st.session_state.emp_filtro_area = "Departamentos"
            area_sel = st.selectbox(
                "Departamentos:",
                areas_opts,
                label_visibility="collapsed",
                key="emp_filtro_area",
            )

        mapa_cargo_nombre, mapa_cargo_ids_por_nombre, _ = _construir_mapas_cargos(df_cargos)

        with c_f5:
            cargos_filtro_opts = ["Cargos"]
            if not df_cargos.empty and "nombre" in df_cargos.columns:
                for cn in df_cargos["nombre"].dropna().astype(str).tolist():
                    c_limp = cn.strip()
                    if c_limp and c_limp not in cargos_filtro_opts:
                        cargos_filtro_opts.append(c_limp)
            if st.session_state.get("emp_filtro_cargo") not in cargos_filtro_opts:
                st.session_state.emp_filtro_cargo = "Cargos"
            cargo_filtro_sel = st.selectbox(
                "Cargos:",
                cargos_filtro_opts,
                label_visibility="collapsed",
                key="emp_filtro_cargo",
            )

        cargo_select_sql = "'Sin cargo' AS cargo_nombre"
        cargo_group_sql = ""
        cargo_join_sql = ""
        if col_cargo_emp:
            if col_cargo_emp == "cargo_id":
                cargo_select_sql = "COALESCE(cg.nombre, NULLIF(TRIM(emp.cargo_id::text), ''), 'Sin cargo') AS cargo_nombre"
                cargo_group_sql = ", cg.nombre, emp.cargo_id"
                cargo_join_sql = "LEFT JOIN cargos cg ON emp.cargo_id = cg.id"
            else:
                cargo_select_sql = f"COALESCE(NULLIF(TRIM(emp.{col_cargo_emp}::text), ''), 'Sin cargo') AS cargo_nombre"
                cargo_group_sql = f", emp.{col_cargo_emp}"

        area_bio_norm = (
            _norm_area_fisica(area_bio_sel)
            if (area_bio_sel and area_bio_sel != "Áreas")
            else None
        )

        area_expr_sql = """
            COALESCE(
                NULLIF(
                    STRING_AGG(
                        DISTINCT UPPER(TRIM(eh.area_autorizada)),
                        ', '
                        ORDER BY UPPER(TRIM(eh.area_autorizada))
                    ) FILTER (WHERE eh.area_autorizada IS NOT NULL AND TRIM(eh.area_autorizada) <> ''),
                    ''
                ),
                NULLIF(UPPER(TRIM(emp.area)), ''),
                'Sin asignar'
            )
        """
        area_expr_params: list = []

        base_sql = f"""
            SELECT emp.pin AS cedula_pin,
                   emp.nombres,
                   COALESCE(emp.empacadora_id, 0) AS empacadora_id,
                   COALESCE(d.nombre, 'Sin asignar') AS departamento_nombre,
                   {cargo_select_sql},
                   {area_expr_sql} AS area_biometrico,
                   emp.activo
            FROM empleados emp
            LEFT JOIN departamentos d ON emp.departamento_id = d.id
            {cargo_join_sql}
            LEFT JOIN empleado_haciendas eh ON emp.pin = eh.pin_empleado
        """
        condiciones = []
        params = list(area_expr_params)

        if suc_filtro_id is not None:
            condiciones.append(
                "(emp.empacadora_id = %s OR emp.pin IN ("
                "SELECT pin_empleado FROM empleado_haciendas WHERE empacadora_id = %s))"
            )
            params.extend([suc_filtro_id, suc_filtro_id])

        if area_bio_norm is not None:
            if suc_filtro_id is not None:
                condiciones.append(
                    "emp.pin IN ("
                    "SELECT pin_empleado FROM empleado_haciendas "
                    "WHERE empacadora_id = %s AND UPPER(TRIM(area_autorizada)) = %s)"
                )
                params.extend([suc_filtro_id, area_bio_norm])
            else:
                condiciones.append(
                    "(UPPER(TRIM(COALESCE(emp.area, ''))) = %s OR emp.pin IN ("
                    "SELECT pin_empleado FROM empleado_haciendas WHERE UPPER(TRIM(area_autorizada)) = %s))"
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
                condiciones.append(
                    f"(UPPER(TRIM(COALESCE(cg.nombre, ''))) = %s OR UPPER(TRIM(COALESCE(emp.cargo_id::text, ''))) IN ({ph_c}))"
                )
                params.extend([c_up] + vals_cargo)
            else:
                condiciones.append(f"UPPER(TRIM(COALESCE(emp.{col_cargo_emp}::text, ''))) IN ({ph_c})")
                params.extend(vals_cargo)

        if busqueda_txt.strip():
            condiciones.append(
                "(emp.pin ILIKE %s OR emp.nombres ILIKE %s "
                "OR COALESCE(d.nombre, '') ILIKE %s OR COALESCE(emp.area, '') ILIKE %s)"
            )
            like_val = f"%{busqueda_txt.strip()}%"
            params.extend([like_val, like_val, like_val, like_val])

        if condiciones:
            base_sql += " WHERE " + " AND ".join(condiciones)

        base_sql += (
            f" GROUP BY emp.pin, emp.nombres, emp.empacadora_id, d.nombre, emp.area, emp.activo{cargo_group_sql}"
            " ORDER BY emp.nombres ASC;"
        )
        df_empleados = run_query(base_sql, tuple(params) if params else None, fetch=True)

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
        mapa_areas_pag = _obtener_mapa_areas_empleados(pins_pag, suc_id=None)

        anchos_cols = [0.45, 1.2, 2.05, 1.1, 1.15, 1.95, 0.65, 1.35]
        hc0, hc1, hc2, hc3, hc4, hc5, hc6, hc7 = st.columns(anchos_cols)
        for col_h, titulo_h in (
            (hc0, "#"),
            (hc1, "Cédula / PIN"),
            (hc2, "Nombre"),
            (hc3, "Departamento"),
            (hc4, "Cargo"),
            (hc5, "Área"),
            (hc6, "H/R"),
            (hc7, "Acciones"),
        ):
            col_h.markdown(f'<span class="bc-th-cell">{titulo_h}</span>', unsafe_allow_html=True)

        for pos_rel, (_, row) in enumerate(df_pag.iterrows()):
            nro_fila = ini_idx + pos_rel + 1
            pin_val = str(row["cedula_pin"])
            nom_val = str(row["nombres"])
            dep_val = str(row["departamento_nombre"])
            cargo_raw = str(row["cargo_nombre"]).strip() if pd.notna(row["cargo_nombre"]) else "Sin cargo"
            cargo_val = mapa_cargo_nombre.get(cargo_raw.upper(), mapa_cargo_nombre.get(cargo_raw, cargo_raw)) or "Sin cargo"
            act_val = bool(row["activo"])
            h_cnt, r_cnt = mapa_bio.get(pin_val, (0, 0))

            areas_asignadas_fila = mapa_areas_pag.get(pin_val, [])
            if areas_asignadas_fila:
                area_texto_fila = ", ".join(areas_asignadas_fila)
            elif pd.notna(row["area_biometrico"]) and str(row["area_biometrico"]).strip():
                area_texto_fila = str(row["area_biometrico"]).strip()
            else:
                area_texto_fila = "Sin asignar"

            pin_clase = "bc-pin-activo" if act_val else "bc-pin-inactivo"
            pin_titulo = "Activo" if act_val else "Inactivo"

            rc0, rc1, rc2, rc3, rc4, rc5, rc6, rc7 = st.columns(anchos_cols, vertical_alignment="center")
            rc0.markdown(f'<span class="bc-td-cell bc-num-plain">{nro_fila}</span>', unsafe_allow_html=True)
            rc1.markdown(f'<span class="{pin_clase}" title="{pin_titulo}">{pin_val}</span>', unsafe_allow_html=True)
            rc2.markdown(nom_val)
            rc3.markdown(dep_val)
            rc4.markdown(cargo_val)
            rc5.markdown(f'<span class="bc-area-plain">{area_texto_fila}</span>', unsafe_allow_html=True)
            rc6.markdown(
                f'<span class="bc-bio-plain" title="Huellas: {h_cnt} | Rostro: {r_cnt}">{h_cnt}-{r_cnt}</span>',
                unsafe_allow_html=True,
            )

            with rc7:
                a_col1, a_col2, a_col3 = st.columns([0.44, 0.12, 0.44], gap="small", vertical_alignment="center")
                if a_col1.button("EDITAR", type="secondary", key=f"row_edit_{pin_val}_{nro_fila}"):
                    st.session_state.emp_editar_pin = pin_val
                    st.session_state.emp_modo_vista = "editar"
                    st.rerun()
                a_col2.markdown('<span class="bc-acc-sep-plain">-</span>', unsafe_allow_html=True)
                if a_col3.button("BORRAR", type="primary", key=f"row_del_{pin_val}_{nro_fila}"):
                    _, nivel_baja, msg_baja = _ejecutar_baja_empleado(pin_val, nom_val, act_val)
                    st.session_state[f"emp_flash_{nivel_baja}"] = msg_baja
                    st.rerun()

        p_info, p_nav = st.columns([2.5, 4.5])
        p_info.markdown(
            f'<div class="bc-emp-footer-info">Mostrando {ini_idx + 1} - {min(fin_idx, total_reg)} de {total_reg} registros</div>',
            unsafe_allow_html=True,
        )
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

    elif st.session_state.emp_modo_vista == "crear":
        st.subheader("Registrar Nuevo Colaborador")

        if df_sucursales.empty:
            st.warning("Debe registrar al menos una sucursal antes de añadir empleados.")
            return

        df_departamentos = run_query(
            """
            SELECT id, empacadora_id, nombre
            FROM departamentos
            WHERE activo = TRUE
            ORDER BY nombre ASC;
            """,
            fetch=True,
        )
        mapa_suc = {f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"]) for _, r in df_sucursales.iterrows()}
        labels_suc = list(mapa_suc.keys())

        e_suc_base_label = st.selectbox(
            "1. Sucursal Principal (Procedencia del Colaborador) *",
            labels_suc,
            key="crear_emp_hac_base",
        )
        suc_base_id = mapa_suc[e_suc_base_label]

        deptos_suc = (
            df_departamentos[df_departamentos["empacadora_id"] == suc_base_id]
            if not df_departamentos.empty
            else pd.DataFrame()
        )

        if deptos_suc.empty:
            st.warning("Esta sucursal aún no tiene Departamentos registrados. Créelos primero en su respectivo módulo.")
            return

        mapa_dep = {r["nombre"]: int(r["id"]) for _, r in deptos_suc.iterrows()}
        labels_dep = list(mapa_dep.keys())
        cargos_lista = df_cargos["nombre"].dropna().astype(str).tolist() if not df_cargos.empty else []
        _, _, mapa_cargo_id = _construir_mapas_cargos(df_cargos)

        c_p1, c_p2 = st.columns(2)
        with c_p1:
            e_cedula_pin = st.text_input(
                "Cédula / PIN en los Relojes *",
                max_chars=13,
                placeholder="Ej: 0912345678",
                key="c_pin",
            )
        with c_p2:
            e_nombres = st.text_input("Apellidos y Nombres *", placeholder="Ej: Zambrano Vera Carlos", key="c_nom")

        pin_preview = limpiar_pin_raw(e_cedula_pin)
        if pin_preview:
            pin_eq_prev, crit_prev = buscar_empleado_equivalente_bd(pin_preview)
            if pin_eq_prev and pin_eq_prev != pin_preview:
                st.info(
                    f"Se detectó un registro equivalente en la base: PIN **{pin_eq_prev}** "
                    f"(criterio: `{crit_prev}`). Se actualizará ese mismo registro sin duplicarlo."
                )
            elif crit_prev.startswith("ambiguo_"):
                st.warning(
                    f"Existen múltiples registros con coincidencia parcial ({crit_prev}) para '{pin_preview}'. "
                    "Verifique el PIN exacto antes de guardar."
                )

        c_d1, c_d2, c_d3 = st.columns([1.5, 1.5, 2.0])
        with c_d1:
            e_dep_label = st.selectbox("Departamento *", labels_dep, key="c_dep")
        with c_d2:
            if cargos_lista:
                e_cargo_val = st.selectbox("Cargo *", cargos_lista, key="c_cargo_sel")
            else:
                e_cargo_val = st.text_input("Cargo *", key="c_cargo_txt")
        with c_d3:
            e_fecha_contrato = st.date_input("Fecha de Contratación *", value=date.today(), key="c_fecha_contrato")
            if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
                e_fecha_ingreso = st.date_input("Fecha de Ingreso *", value=date.today(), key="c_fecha_ingreso")
            else:
                e_fecha_ingreso = e_fecha_contrato
            e_activo = st.checkbox("Empleado Activo", value=True, key="c_act")

        st.markdown("#### Foto y Biometría Inicial")
        cb1, cb2, cb3 = st.columns([2.0, 1.0, 1.0])
        with cb1:
            c_foto_file = st.file_uploader(
                "Foto del Colaborador (JPG / PNG / WEBP)",
                type=["jpg", "jpeg", "png", "webp"],
                key="c_foto_file",
            )
        with cb2:
            c_cant_huellas = st.number_input("Huellas", min_value=0, max_value=20, value=0, step=1, key="c_cant_huellas")
        with cb3:
            c_cant_rostros = st.number_input("Rostros", min_value=0, max_value=10, value=0, step=1, key="c_cant_rostros")

        st.divider()
        asignaciones_crear = _render_asignacion_area_biometricos_localidad(
            labels_suc=labels_suc,
            mapa_suc=mapa_suc,
            suc_base_id=suc_base_id,
            suc_base_label=e_suc_base_label,
            key_prefix="c",
        )

        st.divider()
        if st.button("Guardar Empleado y Permisos Granulares", type="primary", use_container_width=True):
            cargo_limpio = str(e_cargo_val or "").strip().upper()
            pin_ingresado = limpiar_pin_raw(e_cedula_pin)
            pin_eq_bd, crit_eq = buscar_empleado_equivalente_bd(pin_ingresado) if pin_ingresado else (None, "")

            if not pin_ingresado or not e_nombres.strip():
                st.error("La Cédula/PIN y los Apellidos y Nombres son obligatorios.")
            elif not cargo_limpio:
                st.error("Debe seleccionar o ingresar un Cargo.")
            elif not asignaciones_crear:
                st.error(
                    "La sucursal seleccionada no tiene áreas con biométrico configurado y no seleccionó ninguna área adicional válida."
                )
            elif crit_eq.startswith("ambiguo_"):
                st.error(
                    f"No se puede guardar automáticamente: existen varios empleados con coincidencia ({crit_eq}) "
                    f"para '{pin_ingresado}'. Revise o complete el PIN exacto."
                )
            else:
                conn = None
                try:
                    conn = get_conn()
                    cur = conn.cursor()

                    pin_limpio = pin_eq_bd if pin_eq_bd else pin_ingresado
                    nombre_limpio = e_nombres.strip().upper()
                    area_principal_guardada = asignaciones_crear[0][1]
                    foto_guardada = guardar_foto_empleado_archivo(c_foto_file, pin_limpio)

                    insert_cols = ["pin", "cedula", "nombres", "empacadora_id", "departamento_id", "area", "activo"]
                    insert_vals = [
                        pin_limpio,
                        pin_limpio,
                        nombre_limpio,
                        suc_base_id,
                        mapa_dep[e_dep_label],
                        area_principal_guardada,
                        e_activo,
                    ]
                    update_sets = [
                        "cedula = EXCLUDED.cedula",
                        "nombres = EXCLUDED.nombres",
                        "empacadora_id = EXCLUDED.empacadora_id",
                        "departamento_id = EXCLUDED.departamento_id",
                        "area = EXCLUDED.area",
                        "activo = EXCLUDED.activo",
                    ]

                    if "foto_url" in cols_emp and foto_guardada:
                        insert_cols.append("foto_url")
                        insert_vals.append(foto_guardada)
                        update_sets.append("foto_url = EXCLUDED.foto_url")

                    if col_cargo_emp:
                        valor_cargo_bd = (
                            mapa_cargo_id[cargo_limpio]
                            if col_cargo_emp == "cargo_id" and cargo_limpio in mapa_cargo_id
                            else cargo_limpio
                        )
                        insert_cols.append(col_cargo_emp)
                        insert_vals.append(valor_cargo_bd)
                        update_sets.append(f"{col_cargo_emp} = EXCLUDED.{col_cargo_emp}")

                    if col_fecha_emp:
                        insert_cols.append(col_fecha_emp)
                        insert_vals.append(e_fecha_contrato)
                        update_sets.append(f"{col_fecha_emp} = EXCLUDED.{col_fecha_emp}")

                    if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
                        insert_cols.append(col_fecha_ing_emp)
                        insert_vals.append(e_fecha_ingreso)
                        update_sets.append(f"{col_fecha_ing_emp} = EXCLUDED.{col_fecha_ing_emp}")

                    placeholders_sql = ", ".join(["%s"] * len(insert_vals))
                    cols_sql = ", ".join(insert_cols)
                    upd_sql = ", ".join(update_sets)

                    cur.execute(
                        f"""
                        INSERT INTO empleados ({cols_sql})
                        VALUES ({placeholders_sql})
                        ON CONFLICT (pin) DO UPDATE SET
                            {upd_sql};
                        """,
                        tuple(insert_vals),
                    )

                    guardar_conteo_biometria_manual(
                        cur=cur,
                        pin_limpio=pin_limpio,
                        cant_huellas=int(c_cant_huellas),
                        cant_rostros=int(c_cant_rostros),
                    )
                    guardar_permisos_empleado(cur, pin_limpio, asignaciones_crear)
                    conn.commit()
                    cur.close()
                    conn.close()
                    conn = None
                    limpiar_caches_empleados()

                    res_sync = notificar_sincronizacion_biometricos(
                        pin_limpio=pin_limpio,
                        nombre_limpio=nombre_limpio,
                        asignaciones=asignaciones_crear,
                        activo=bool(e_activo),
                    )
                    res_tpl = _repartir_plantillas_si_aplica(pin_limpio, bool(e_activo))

                    st.success(
                        f"¡Empleado '{nombre_limpio}' (PIN {pin_limpio}) guardado con éxito con "
                        f"{len(asignaciones_crear)} permiso(s) de Sucursal + Área!{res_sync}{res_tpl}"
                    )

                except Exception as ex:
                    if conn is not None:
                        try:
                            conn.rollback()
                            conn.close()
                        except Exception:
                            pass
                    st.error(f"Error al guardar el empleado: {ex}")

    else:
        top_ed_l, top_ed_r = st.columns([4, 1.3])
        top_ed_l.subheader("Modificar Datos Organizacionales y Permisos")
        if top_ed_r.button("← Volver al listado", use_container_width=True, key="btn_volver_listado_emp"):
            st.session_state.emp_modo_vista = "listado"
            st.session_state.emp_editar_pin = None
            st.rerun()

        df_departamentos = run_query(
            """
            SELECT id, empacadora_id, nombre
            FROM departamentos
            WHERE activo = TRUE
            ORDER BY nombre ASC;
            """,
            fetch=True,
        )

        pin_buscar = st.session_state.get("emp_editar_pin")
        col_foto_ed_sql = ", emp.foto_url AS foto_url_val" if "foto_url" in cols_emp else ""
        extra_sel_cols = []
        if col_cargo_emp:
            extra_sel_cols.append(f"emp.{col_cargo_emp} AS cargo_val")
        if col_fecha_emp:
            extra_sel_cols.append(f"emp.{col_fecha_emp} AS fecha_contrato_val")
        if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
            extra_sel_cols.append(f"emp.{col_fecha_ing_emp} AS fecha_ingreso_val")
        extra_sql = col_foto_ed_sql + (", " + ", ".join(extra_sel_cols) if extra_sel_cols else "")

        df_emp_ed = (
            run_query(
                f"""
                SELECT emp.pin, emp.nombres, emp.departamento_id, emp.area, emp.activo, emp.empacadora_id
                       {extra_sql}
                FROM empleados emp
                WHERE emp.pin = %s;
                """,
                (pin_buscar,),
                fetch=True,
            )
            if pin_buscar
            else pd.DataFrame()
        )

        if df_sucursales.empty or df_emp_ed.empty:
            st.info("Seleccione un empleado con la acción EDITAR del listado para editarlo.")
            return

        mapa_suc = {f"[{r['codigo']}] {r['nombre']}": int(r["id"]) for _, r in df_sucursales.iterrows()}
        labels_suc = list(mapa_suc.keys())

        emp_actual = df_emp_ed.iloc[0]
        pin_target = str(emp_actual["pin"])
        h_actual, r_actual = obtener_conteo_biometria([pin_target]).get(pin_target, (0, 0))
        foto_actual_ref = (
            str(emp_actual["foto_url_val"])
            if "foto_url_val" in emp_actual and pd.notna(emp_actual["foto_url_val"])
            else ""
        )

        df_auth = run_query(
            """
            SELECT empacadora_id, UPPER(TRIM(area_autorizada)) AS area_autorizada
            FROM empleado_haciendas
            WHERE pin_empleado = %s;
            """,
            (pin_target,),
            fetch=True,
        )

        permisos_por_suc: dict[int, list[str]] = {}
        permisos_anteriores_set: set[tuple[int, str]] = set()
        if not df_auth.empty:
            for _, row_a in df_auth.iterrows():
                sid = int(row_a["empacadora_id"])
                area_a = _norm_area_fisica(row_a["area_autorizada"])
                if area_a:
                    permisos_por_suc.setdefault(sid, []).append(area_a)
                    permisos_anteriores_set.add((sid, area_a))

        default_sucs_labels = [k for k, v in mapa_suc.items() if v in permisos_por_suc]
        if not default_sucs_labels and emp_actual["empacadora_id"] in mapa_suc.values():
            default_sucs_labels = [k for k, v in mapa_suc.items() if v == emp_actual["empacadora_id"]]

        idx_base = next((i for i, lbl in enumerate(labels_suc) if mapa_suc[lbl] == emp_actual["empacadora_id"]), 0)
        ee_suc_base_label = st.selectbox(
            "Sucursal Principal (Procedencia) *",
            labels_suc,
            index=idx_base,
            key="edit_emp_hac_base",
        )
        suc_edit_base_id = mapa_suc[ee_suc_base_label]

        deptos_edit = (
            df_departamentos[df_departamentos["empacadora_id"] == suc_edit_base_id]
            if not df_departamentos.empty
            else pd.DataFrame()
        )

        if deptos_edit.empty:
            st.warning("La sucursal seleccionada no tiene departamentos activos registrados.")
            return

        mapa_dep_ed = {r["nombre"]: int(r["id"]) for _, r in deptos_edit.iterrows()}
        labels_dep_ed = list(mapa_dep_ed.keys())
        idx_dep_actual = next(
            (i for i, lbl in enumerate(labels_dep_ed) if mapa_dep_ed[lbl] == emp_actual["departamento_id"]),
            0,
        )

        _, _, mapa_cargo_id_ed = _construir_mapas_cargos(df_cargos)
        id_a_nombre_cargo = {v: k for k, v in mapa_cargo_id_ed.items()}

        cargo_actual_str = ""
        if "cargo_val" in emp_actual and pd.notna(emp_actual["cargo_val"]):
            if col_cargo_emp == "cargo_id":
                try:
                    cargo_actual_str = id_a_nombre_cargo.get(int(emp_actual["cargo_val"]), "")
                except Exception:
                    cargo_actual_str = str(emp_actual["cargo_val"]).strip()
            else:
                cargo_actual_str = str(emp_actual["cargo_val"]).strip()

        cargos_lista_ed = df_cargos["nombre"].dropna().astype(str).tolist() if not df_cargos.empty else []
        if cargo_actual_str and cargo_actual_str not in cargos_lista_ed:
            cargos_lista_ed.insert(0, cargo_actual_str)

        fecha_actual_val = date.today()
        if "fecha_contrato_val" in emp_actual and pd.notna(emp_actual["fecha_contrato_val"]):
            try:
                fecha_actual_val = pd.to_datetime(emp_actual["fecha_contrato_val"]).date()
            except Exception:
                fecha_actual_val = date.today()

        fecha_ing_actual_val = fecha_actual_val
        if "fecha_ingreso_val" in emp_actual and pd.notna(emp_actual["fecha_ingreso_val"]):
            try:
                fecha_ing_actual_val = pd.to_datetime(emp_actual["fecha_ingreso_val"]).date()
            except Exception:
                fecha_ing_actual_val = fecha_actual_val

        ed_p1, ed_p2 = st.columns(2)
        with ed_p1:
            ee_cedula_pin = st.text_input("Cédula / PIN Biométrico *", value=pin_target, key=f"ed_pin_{pin_target}")
        with ed_p2:
            ee_nombres = st.text_input("Apellidos y Nombres *", value=emp_actual["nombres"], key=f"ed_nom_{pin_target}")

        ed_d1, ed_d2, ed_d3 = st.columns([1.5, 1.5, 2.0])
        with ed_d1:
            ee_dep_label = st.selectbox(
                "Departamento *",
                labels_dep_ed,
                index=idx_dep_actual,
                key=f"ed_dep_{pin_target}",
            )
        with ed_d2:
            if cargos_lista_ed:
                idx_cg = cargos_lista_ed.index(cargo_actual_str) if cargo_actual_str in cargos_lista_ed else 0
                ee_cargo_val = st.selectbox("Cargo *", cargos_lista_ed, index=idx_cg, key=f"ed_cargo_{pin_target}")
            else:
                ee_cargo_val = st.text_input("Cargo *", value=cargo_actual_str, key=f"ed_cargo_txt_{pin_target}")
        with ed_d3:
            ee_fecha_contrato = st.date_input("Fecha de Contratación *", value=fecha_actual_val, key=f"ed_fec_{pin_target}")
            if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
                ee_fecha_ingreso = st.date_input("Fecha de Ingreso *", value=fecha_ing_actual_val, key=f"ed_fec_ing_{pin_target}")
            else:
                ee_fecha_ingreso = ee_fecha_contrato
            ee_activo = st.checkbox("Empleado Activo", value=bool(emp_actual["activo"]), key=f"ed_act_{pin_target}")

        st.markdown("#### Foto y Biometría del Colaborador")
        edb1, edb2, edb3 = st.columns([2.0, 1.0, 1.0])
        with edb1:
            foto_prev_src = resolver_foto_empleado(foto_actual_ref, base_dir)
            if foto_prev_src:
                st.image(foto_prev_src, caption="Foto actual", width=72)
            ed_foto_file = st.file_uploader(
                "Actualizar Foto (JPG / PNG / WEBP)",
                type=["jpg", "jpeg", "png", "webp"],
                key=f"ed_foto_file_{pin_target}",
            )
        with edb2:
            ed_cant_huellas = st.number_input("Huellas", min_value=0, max_value=20, value=int(h_actual), step=1, key=f"ed_cant_huellas_{pin_target}")
        with edb3:
            ed_cant_rostros = st.number_input("Rostros", min_value=0, max_value=10, value=int(r_actual), step=1, key=f"ed_cant_rostros_{pin_target}")

        st.divider()
        asignaciones_editar = _render_asignacion_area_biometricos_localidad(
            labels_suc=labels_suc,
            mapa_suc=mapa_suc,
            suc_base_id=suc_edit_base_id,
            suc_base_label=ee_suc_base_label,
            key_prefix=f"ed_{pin_target}",
            permisos_previos=permisos_por_suc,
            default_sucs=default_sucs_labels,
            area_base_inicial=emp_actual.get("area"),
        )
        permisos_edit_set = set(asignaciones_editar)

        st.divider()
        eb1, eb2 = st.columns(2)
        btn_e_upd = eb1.button("Actualizar Cambios", type="primary", use_container_width=True, key=f"btn_upd_{pin_target}")
        btn_e_del = eb2.button("BORRAR", use_container_width=True, key=f"btn_del_{pin_target}")

        if btn_e_upd:
            cargo_ed_limpio = str(ee_cargo_val or "").strip().upper()
            pin_nuevo_limpio = limpiar_pin_raw(ee_cedula_pin)

            permitido_upd, msg_no_upd = validar_operacion_empleado(pin_target, activo=bool(ee_activo), accion="actualizar")
            permitido_pin, msg_no_pin = validar_cambio_pin_empleado(pin_target, pin_nuevo_limpio)

            pin_conflicto, crit_conflicto = (
                buscar_empleado_equivalente_bd(pin_nuevo_limpio, excluir_pin=pin_target)
                if pin_nuevo_limpio and pin_nuevo_limpio != pin_target
                else (None, "")
            )

            if not permitido_upd:
                st.warning(msg_no_upd)
            elif not permitido_pin:
                st.warning(msg_no_pin)
            elif not pin_nuevo_limpio or not ee_nombres.strip():
                st.error("La Cédula/PIN y los Apellidos y Nombres son obligatorios.")
            elif not asignaciones_editar:
                st.error("Debe seleccionar al menos un área con biométrico activo.")
            elif pin_conflicto or crit_conflicto.startswith("ambiguo_"):
                st.error(
                    f"El PIN '{pin_nuevo_limpio}' ya coincide con otro registro existente "
                    f"({pin_conflicto or 'múltiples candidatos'}, criterio: {crit_conflicto})."
                )
            else:
                conn = None
                try:
                    conn = get_conn()
                    cur = conn.cursor()

                    nombre_nuevo_limpio = ee_nombres.strip().upper()
                    area_prin_edit = asignaciones_editar[0][1]
                    foto_actualizada = guardar_foto_empleado_archivo(
                        ed_foto_file,
                        pin_nuevo_limpio,
                        foto_actual=foto_actual_ref or None,
                    )

                    upd_fields = [
                        "pin=%s",
                        "cedula=%s",
                        "nombres=%s",
                        "empacadora_id=%s",
                        "departamento_id=%s",
                        "area=%s",
                        "activo=%s",
                    ]
                    upd_params = [
                        pin_nuevo_limpio,
                        pin_nuevo_limpio,
                        nombre_nuevo_limpio,
                        suc_edit_base_id,
                        mapa_dep_ed[ee_dep_label],
                        area_prin_edit,
                        ee_activo,
                    ]

                    if "foto_url" in cols_emp and foto_actualizada:
                        upd_fields.append("foto_url=%s")
                        upd_params.append(foto_actualizada)

                    if col_cargo_emp:
                        valor_cargo_ed = (
                            mapa_cargo_id_ed[cargo_ed_limpio]
                            if col_cargo_emp == "cargo_id" and cargo_ed_limpio in mapa_cargo_id_ed
                            else cargo_ed_limpio
                        )
                        upd_fields.append(f"{col_cargo_emp}=%s")
                        upd_params.append(valor_cargo_ed)

                    if col_fecha_emp:
                        upd_fields.append(f"{col_fecha_emp}=%s")
                        upd_params.append(ee_fecha_contrato)

                    if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
                        upd_fields.append(f"{col_fecha_ing_emp}=%s")
                        upd_params.append(ee_fecha_ingreso)

                    upd_params.append(pin_target)

                    if pin_nuevo_limpio != pin_target:
                        cur.execute("DELETE FROM empleado_haciendas WHERE pin_empleado = %s;", (pin_target,))

                    cur.execute(
                        f"UPDATE empleados SET {', '.join(upd_fields)} WHERE pin=%s;",
                        tuple(upd_params),
                    )

                    guardar_conteo_biometria_manual(
                        cur=cur,
                        pin_limpio=pin_nuevo_limpio,
                        cant_huellas=int(ed_cant_huellas),
                        cant_rostros=int(ed_cant_rostros),
                    )
                    guardar_permisos_empleado(cur, pin_nuevo_limpio, asignaciones_editar)
                    conn.commit()
                    cur.close()
                    conn.close()
                    conn = None
                    limpiar_caches_empleados()

                    if pin_nuevo_limpio != pin_target and permisos_anteriores_set:
                        notificar_sincronizacion_biometricos(
                            pin_limpio=pin_target,
                            nombre_limpio=nombre_nuevo_limpio,
                            asignaciones=list(permisos_anteriores_set),
                            activo=False,
                        )

                    permisos_revocados = (
                        list(permisos_anteriores_set - permisos_edit_set)
                        if pin_nuevo_limpio == pin_target
                        else []
                    )

                    res_sync_upd = notificar_sincronizacion_biometricos(
                        pin_limpio=pin_nuevo_limpio,
                        nombre_limpio=nombre_nuevo_limpio,
                        asignaciones=asignaciones_editar,
                        activo=bool(ee_activo),
                        permisos_baja=permisos_revocados,
                    )
                    res_tpl_upd = _repartir_plantillas_si_aplica(pin_nuevo_limpio, bool(ee_activo))

                    st.session_state.emp_editar_pin = pin_nuevo_limpio
                    st.success(f"¡Colaborador y permisos actualizados correctamente!{res_sync_upd}{res_tpl_upd}")
                    st.rerun()

                except Exception as ex:
                    if conn is not None:
                        try:
                            conn.rollback()
                            conn.close()
                        except Exception:
                            pass
                    st.error(f"Error al actualizar: {ex}")

        if btn_e_del:
            ok_baja, nivel_baja, msg_baja = _ejecutar_baja_empleado(
                pin_target,
                str(emp_actual["nombres"]),
                bool(emp_actual["activo"]),
            )
            if ok_baja:
                st.session_state.emp_editar_pin = None
                st.session_state.emp_modo_vista = "listado"
                st.session_state["emp_flash_ok"] = msg_baja
                st.rerun()
            elif nivel_baja == "warn":
                st.warning(msg_baja)
            else:
                st.error(msg_baja)
