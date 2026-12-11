# -*- coding: utf-8 -*-
from datetime import date
from pathlib import Path
import sys

import pandas as pd
import streamlit as st

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
if str(_RAIZ_PROYECTO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_PROYECTO))

from db import get_conn
from views.empleados_biometria import (
    get_areas_biometricos,
    get_biometricos_area,
    guardar_conteo_biometria_manual,
    guardar_permisos_empleado,
    limpiar_caches_empleados,
    notificar_sincronizacion_biometricos,
    obtener_conteo_biometria,
)
from views.empleados_db import (
    guardar_foto_empleado_archivo,
    resolver_foto_empleado,
    run_query,
)
from views.empleados_filtros import (
    cargar_todas_areas_existentes,
    construir_mapas_cargos,
    ejecutar_baja_empleado,
    norm_area_fisica,
    resolver_asignaciones_desde_areas,
)
from views.empleados_pin_validaciones import (
    buscar_empleado_equivalente_bd,
    limpiar_pin_raw,
    validar_cambio_pin_empleado,
    validar_operacion_empleado,
)

try:
    from sync_biometricos import repartir_plantillas_empleado_a_permitidos
except ImportError:
    repartir_plantillas_empleado_a_permitidos = None  # type: ignore[assignment]


def _limpiar_caches_listado_y_filtros() -> None:
    try:
        from views.empleados import (
            _cargar_deptos_filtro,
            _cargar_sucursales_activas,
            _consultar_listado_empleados_cached,
        )

        _consultar_listado_empleados_cached.clear()
        _cargar_sucursales_activas.clear()
        _cargar_deptos_filtro.clear()
    except Exception:
        pass


def _repartir_plantillas_si_aplica(pin_empleado: str, activo: bool) -> str:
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


def _render_fila_estado_y_biometria(
    activo_inicial: bool,
    cant_huellas: int,
    cant_rostros: int,
    key_activo: str,
) -> bool:
    h_num = max(0, int(cant_huellas or 0))
    r_num = max(0, int(cant_rostros or 0))
    estado_rostro = "Registrado" if r_num > 0 else "No registrado"

    col_act, col_bio = st.columns([1.25, 2.75], vertical_alignment="center")
    with col_act:
        activo_val = st.checkbox("EMPLEADO ACTIVO", value=bool(activo_inicial), key=key_activo)
    with col_bio:
        st.markdown(
            f"""
            <div class="bc-bio-readonly-row">
                <div class="bc-bio-pill" title="Huellas registradas en el sistema">
                    <strong>{h_num}</strong>
                    <span class="bc-bio-lbl">HUELLAS</span>
                </div>
                <div class="bc-bio-pill" title="Estado de registro facial">
                    <span class="bc-bio-lbl">ROSTRO:</span>
                    <strong>{estado_rostro}</strong>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    return bool(activo_val)


def _render_selector_areas_derecha_foto(
    suc_base_id: int,
    suc_base_label: str,
    todas_suc_ids: list[int],
    key_prefix: str,
    areas_previas: list[str] | None = None,
    area_principal_sugerida: str | None = None,
) -> list[tuple[int, str]]:
    areas_base = get_areas_biometricos(int(suc_base_id))
    areas_todas = cargar_todas_areas_existentes()

    opciones_areas: list[str] = []
    for a in areas_base + areas_todas:
        a_n = norm_area_fisica(a)
        if a_n and a_n not in opciones_areas:
            opciones_areas.append(a_n)

    if not opciones_areas:
        st.warning(f"**{suc_base_label}** no tiene áreas ni biométricos configurados.")
        return []

    defaults: list[str] = []
    if areas_previas:
        for ap in areas_previas:
            ap_n = norm_area_fisica(ap)
            if ap_n in opciones_areas and ap_n not in defaults:
                defaults.append(ap_n)
    if not defaults:
        sug_n = norm_area_fisica(area_principal_sugerida)
        if sug_n and sug_n in opciones_areas:
            defaults.append(sug_n)
        elif areas_base:
            b0 = norm_area_fisica(areas_base[0])
            if b0 in opciones_areas:
                defaults.append(b0)

    areas_sel = st.multiselect(
        "Áreas del Biométrico (una o más) *",
        options=opciones_areas,
        default=defaults,
        placeholder="Selecciona una o más áreas...",
        key=f"{key_prefix}_areas_multisel_{suc_base_id}",
    )

    asignaciones = resolver_asignaciones_desde_areas(
        areas_elegidas=areas_sel,
        suc_base_id=int(suc_base_id),
        todas_suc_ids=todas_suc_ids,
    )

    if asignaciones:
        area_ref = asignaciones[0][1]
        df_devs = get_biometricos_area(int(asignaciones[0][0]), area_ref)
        if not df_devs.empty:
            devs_txt = ", ".join(f"{r['nombre']} ({r['sn']})" for r in df_devs.to_dict(orient="records"))
            st.caption(f"Biométricos en **{area_ref}**: {devs_txt}")

    return asignaciones


def render_crear(
    df_sucursales: pd.DataFrame,
    df_cargos: pd.DataFrame,
    cols_emp: set[str],
    col_cargo_emp: str | None,
    col_fecha_emp: str | None,
    col_fecha_ing_emp: str | None,
) -> None:
    st.subheader("Registrar Nuevo Colaborador")

    if df_sucursales.empty:
        st.warning("Debe registrar al menos una sucursal antes de añadir empleados.")
        return

    df_departamentos = run_query(
        "SELECT id, empacadora_id, nombre FROM departamentos WHERE activo = TRUE ORDER BY nombre ASC;",
        fetch=True,
    )
    mapa_suc = {
        f"[{r['codigo']}] {r['nombre']} ({r['compania']})": int(r["id"])
        for r in df_sucursales.to_dict(orient="records")
    }
    labels_suc = list(mapa_suc.keys())
    todas_suc_ids = list(mapa_suc.values())

    e_suc_base_label = st.selectbox(
        "Sucursal Principal (Procedencia del Colaborador) *",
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

    mapa_dep = {r["nombre"]: int(r["id"]) for r in deptos_suc.to_dict(orient="records")}
    labels_dep = list(mapa_dep.keys())
    cargos_lista = df_cargos["nombre"].dropna().astype(str).tolist() if not df_cargos.empty else []
    _, _, mapa_cargo_id = construir_mapas_cargos(df_cargos)

    c_p1, c_p2 = st.columns(2)
    with c_p1:
        e_cedula_pin = st.text_input(
            "Cédula / PIN en los Relojes *",
            max_chars=13,
            placeholder="Ej: 0912345678",
            key="c_pin",
        )
    with c_p2:
        e_nombres = st.text_input(
            "Apellidos y Nombres *",
            placeholder="Ej: Zambrano Vera Carlos",
            key="c_nom",
        )

    pin_preview = limpiar_pin_raw(e_cedula_pin)
    if pin_preview:
        pin_eq_prev, crit_prev = buscar_empleado_equivalente_bd(pin_preview)
        if pin_eq_prev and pin_eq_prev != pin_preview:
            st.info(f"Se detectó un registro equivalente en la base: PIN **{pin_eq_prev}** (criterio: `{crit_prev}`).")
        elif crit_prev.startswith("ambiguo_"):
            st.warning(f"Existen múltiples registros con coincidencia parcial ({crit_prev}) para '{pin_preview}'.")

    c_d1, c_d2, c_d3 = st.columns([1.5, 1.5, 2.0])
    with c_d1:
        e_dep_label = st.selectbox("Departamento *", labels_dep, key="c_dep")
    with c_d2:
        e_cargo_val = (
            st.selectbox("Cargo *", cargos_lista, key="c_cargo_sel")
            if cargos_lista
            else st.text_input("Cargo *", key="c_cargo_txt")
        )
    with c_d3:
        e_fecha_contrato = st.date_input("Fecha de Contratación *", value=date.today(), key="c_fecha_contrato")
        if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
            e_fecha_ingreso = st.date_input("Fecha de Ingreso *", value=date.today(), key="c_fecha_ingreso")
        else:
            e_fecha_ingreso = e_fecha_contrato

    h_prev, r_prev = obtener_conteo_biometria([pin_preview]).get(pin_preview, (0, 0)) if pin_preview else (0, 0)
    e_activo = _render_fila_estado_y_biometria(True, h_prev, r_prev, "c_act")

    st.markdown("#### Foto y Áreas Autorizadas")
    col_foto_c, col_area_c = st.columns([1.25, 1.75], vertical_alignment="top")
    with col_foto_c:
        c_foto_file = st.file_uploader(
            "Foto del Colaborador (JPG / PNG / WEBP)",
            type=["jpg", "jpeg", "png", "webp"],
            key="c_foto_file",
        )
    with col_area_c:
        asignaciones_crear = _render_selector_areas_derecha_foto(
            suc_base_id,
            e_suc_base_label,
            todas_suc_ids,
            "c",
        )

    st.divider()
    if st.button("Guardar Empleado y Áreas", type="primary", use_container_width=True):
        cargo_limpio = str(e_cargo_val or "").strip().upper()
        pin_ingresado = limpiar_pin_raw(e_cedula_pin)
        pin_eq_bd, crit_eq = buscar_empleado_equivalente_bd(pin_ingresado) if pin_ingresado else (None, "")

        if not pin_ingresado or not e_nombres.strip():
            st.error("La Cédula/PIN y los Apellidos y Nombres son obligatorios.")
        elif not cargo_limpio:
            st.error("Debe seleccionar o ingresar un Cargo.")
        elif not asignaciones_crear:
            st.error("Seleccione al menos un área para el colaborador.")
        elif crit_eq.startswith("ambiguo_"):
            st.error(f"Existen varios empleados con coincidencia ({crit_eq}) para '{pin_ingresado}'.")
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
                    val_cg = (
                        mapa_cargo_id[cargo_limpio]
                        if col_cargo_emp == "cargo_id" and cargo_limpio in mapa_cargo_id
                        else cargo_limpio
                    )
                    insert_cols.append(col_cargo_emp)
                    insert_vals.append(val_cg)
                    update_sets.append(f"{col_cargo_emp} = EXCLUDED.{col_cargo_emp}")
                if col_fecha_emp:
                    insert_cols.append(col_fecha_emp)
                    insert_vals.append(e_fecha_contrato)
                    update_sets.append(f"{col_fecha_emp} = EXCLUDED.{col_fecha_emp}")
                if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
                    insert_cols.append(col_fecha_ing_emp)
                    insert_vals.append(e_fecha_ingreso)
                    update_sets.append(f"{col_fecha_ing_emp} = EXCLUDED.{col_fecha_ing_emp}")

                cur.execute(
                    f"INSERT INTO empleados ({', '.join(insert_cols)}) VALUES ({', '.join(['%s'] * len(insert_vals))}) "
                    f"ON CONFLICT (pin) DO UPDATE SET {', '.join(update_sets)};",
                    tuple(insert_vals),
                )

                h_bd, r_bd = obtener_conteo_biometria([pin_limpio]).get(pin_limpio, (0, 0))
                guardar_conteo_biometria_manual(cur, pin_limpio, int(h_bd), int(r_bd))
                guardar_permisos_empleado(cur, pin_limpio, asignaciones_crear)
                conn.commit()
                cur.close()
                conn.close()
                conn = None
                limpiar_caches_empleados()
                _limpiar_caches_listado_y_filtros()

                res_sync = notificar_sincronizacion_biometricos(
                    pin_limpio,
                    nombre_limpio,
                    asignaciones_crear,
                    bool(e_activo),
                )
                res_tpl = _repartir_plantillas_si_aplica(pin_limpio, bool(e_activo))
                st.session_state["emp_flash_ok"] = (
                    f"¡Empleado '{nombre_limpio}' (PIN {pin_limpio}) guardado con éxito con "
                    f"{len(asignaciones_crear)} área(s) asignada(s)!{res_sync}{res_tpl}"
                )
                st.rerun()
            except Exception as ex:
                if conn is not None:
                    try:
                        conn.rollback()
                        conn.close()
                    except Exception:
                        pass
                st.error(f"Error al guardar el empleado: {ex}")


def render_editar(
    df_sucursales: pd.DataFrame,
    df_cargos: pd.DataFrame,
    cols_emp: set[str],
    col_cargo_emp: str | None,
    col_fecha_emp: str | None,
    col_fecha_ing_emp: str | None,
    base_dir: Path,
) -> None:
    top_ed_l, top_ed_r = st.columns([4, 1.3])
    top_ed_l.subheader("Modificar Datos Organizacionales y Áreas")
    if top_ed_r.button("← Volver al listado", use_container_width=True, key="btn_volver_listado_emp"):
        st.session_state.emp_modo_vista = "listado"
        st.session_state.emp_editar_pin = None
        st.session_state.emp_restaurar_filtros_pendiente = True
        st.rerun()

    df_departamentos = run_query(
        "SELECT id, empacadora_id, nombre FROM departamentos WHERE activo = TRUE ORDER BY nombre ASC;",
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
            f"SELECT emp.pin, emp.nombres, emp.departamento_id, emp.area, emp.activo, emp.empacadora_id {extra_sql} "
            "FROM empleados emp WHERE emp.pin = %s;",
            (pin_buscar,),
            fetch=True,
        )
        if pin_buscar
        else pd.DataFrame()
    )

    if df_sucursales.empty or df_emp_ed.empty:
        st.info("Seleccione un empleado con la acción EDITAR del listado para editarlo.")
        return

    mapa_suc = {f"[{r['codigo']}] {r['nombre']}": int(r["id"]) for r in df_sucursales.to_dict(orient="records")}
    labels_suc = list(mapa_suc.keys())
    todas_suc_ids = list(mapa_suc.values())

    emp_actual = df_emp_ed.iloc[0]
    pin_target = str(emp_actual["pin"])
    h_actual, r_actual = obtener_conteo_biometria([pin_target]).get(pin_target, (0, 0))
    foto_actual_ref = (
        str(emp_actual["foto_url_val"])
        if "foto_url_val" in emp_actual and pd.notna(emp_actual["foto_url_val"])
        else ""
    )

    df_auth = run_query(
        "SELECT empacadora_id, UPPER(TRIM(area_autorizada)) AS area_autorizada FROM empleado_haciendas WHERE pin_empleado = %s;",
        (pin_target,),
        fetch=True,
    )
    areas_previas_lista: list[str] = []
    permisos_anteriores_set: set[tuple[int, str]] = set()
    if not df_auth.empty:
        for row_a in df_auth.to_dict(orient="records"):
            sid = int(row_a["empacadora_id"])
            area_a = norm_area_fisica(row_a["area_autorizada"])
            if area_a:
                permisos_anteriores_set.add((sid, area_a))
                if area_a not in areas_previas_lista:
                    areas_previas_lista.append(area_a)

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

    mapa_dep_ed = {r["nombre"]: int(r["id"]) for r in deptos_edit.to_dict(orient="records")}
    labels_dep_ed = list(mapa_dep_ed.keys())
    idx_dep_actual = next((i for i, lbl in enumerate(labels_dep_ed) if mapa_dep_ed[lbl] == emp_actual["departamento_id"]), 0)

    _, _, mapa_cargo_id_ed = construir_mapas_cargos(df_cargos)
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
        ee_dep_label = st.selectbox("Departamento *", labels_dep_ed, index=idx_dep_actual, key=f"ed_dep_{pin_target}")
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

    ee_activo = _render_fila_estado_y_biometria(
        bool(emp_actual["activo"]),
        int(h_actual),
        int(r_actual),
        f"ed_act_{pin_target}",
    )

    st.markdown("#### Foto y Áreas Autorizadas")
    col_foto_e, col_area_e = st.columns([1.25, 1.75], vertical_alignment="top")
    with col_foto_e:
        foto_prev_src = resolver_foto_empleado(foto_actual_ref, base_dir)
        if foto_prev_src:
            st.image(foto_prev_src, caption="Foto actual", width=72)
        ed_foto_file = st.file_uploader(
            "Actualizar Foto (JPG / PNG / WEBP)",
            type=["jpg", "jpeg", "png", "webp"],
            key=f"ed_foto_file_{pin_target}",
        )
    with col_area_e:
        asignaciones_editar = _render_selector_areas_derecha_foto(
            suc_edit_base_id,
            ee_suc_base_label,
            todas_suc_ids,
            f"ed_{pin_target}",
            areas_previas=areas_previas_lista,
            area_principal_sugerida=emp_actual.get("area"),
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
            st.error("Debe seleccionar al menos un área.")
        elif pin_conflicto or crit_conflicto.startswith("ambiguo_"):
            st.error(f"El PIN '{pin_nuevo_limpio}' ya coincide con otro registro existente ({crit_conflicto}).")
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
                    val_cg = (
                        mapa_cargo_id_ed[cargo_ed_limpio]
                        if col_cargo_emp == "cargo_id" and cargo_ed_limpio in mapa_cargo_id_ed
                        else cargo_ed_limpio
                    )
                    upd_fields.append(f"{col_cargo_emp}=%s")
                    upd_params.append(val_cg)
                if col_fecha_emp:
                    upd_fields.append(f"{col_fecha_emp}=%s")
                    upd_params.append(ee_fecha_contrato)
                if col_fecha_ing_emp and col_fecha_ing_emp != col_fecha_emp:
                    upd_fields.append(f"{col_fecha_ing_emp}=%s")
                    upd_params.append(ee_fecha_ingreso)

                upd_params.append(pin_target)
                if pin_nuevo_limpio != pin_target:
                    cur.execute("DELETE FROM empleado_haciendas WHERE pin_empleado = %s;", (pin_target,))

                cur.execute(f"UPDATE empleados SET {', '.join(upd_fields)} WHERE pin=%s;", tuple(upd_params))
                guardar_conteo_biometria_manual(cur, pin_nuevo_limpio, int(h_actual), int(r_actual))
                guardar_permisos_empleado(cur, pin_nuevo_limpio, asignaciones_editar)
                conn.commit()
                cur.close()
                conn.close()
                conn = None
                limpiar_caches_empleados()
                _limpiar_caches_listado_y_filtros()

                if pin_nuevo_limpio != pin_target and permisos_anteriores_set:
                    notificar_sincronizacion_biometricos(
                        pin_target,
                        nombre_nuevo_limpio,
                        list(permisos_anteriores_set),
                        activo=False,
                    )

                permisos_revocados = (
                    list(permisos_anteriores_set - permisos_edit_set)
                    if pin_nuevo_limpio == pin_target
                    else []
                )
                res_sync_upd = notificar_sincronizacion_biometricos(
                    pin_nuevo_limpio,
                    nombre_nuevo_limpio,
                    asignaciones_editar,
                    bool(ee_activo),
                    permisos_baja=permisos_revocados,
                )
                res_tpl_upd = _repartir_plantillas_si_aplica(pin_nuevo_limpio, bool(ee_activo))

                st.session_state.emp_editar_pin = None
                st.session_state.emp_modo_vista = "listado"
                st.session_state.emp_restaurar_filtros_pendiente = True
                st.session_state["emp_flash_ok"] = f"¡Colaborador y áreas actualizados correctamente!{res_sync_upd}{res_tpl_upd}"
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
        ok_baja, nivel_baja, msg_baja = ejecutar_baja_empleado(
            pin_target,
            str(emp_actual["nombres"]),
            bool(emp_actual["activo"]),
        )
        if ok_baja:
            _limpiar_caches_listado_y_filtros()
            st.session_state.emp_editar_pin = None
            st.session_state.emp_modo_vista = "listado"
            st.session_state.emp_restaurar_filtros_pendiente = True
            st.session_state["emp_flash_ok"] = msg_baja
            st.rerun()
        elif nivel_baja == "warn":
            st.warning(msg_baja)
        else:
            st.error(msg_baja)
