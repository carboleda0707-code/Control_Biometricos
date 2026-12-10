# -*- coding: utf-8 -*-
from datetime import date
import pandas as pd
import streamlit as st
from rep_common import (
    PAGE_SIZE,
    cargar_reglas_horario_rango,
    consultar_df_cacheado,
    es_marca_unica_salida,
    formatear_horas_minutos,
    lbl,
    rango_excede_limite,
    render_descarga_excel_directa,
    render_paginacion,
    resolver_regla_dia,
    selector_area_hacienda,
    selector_hacienda,
)
from rep_marcaciones import construir_sql_marcaciones


@st.cache_data(ttl=60, show_spinner=False)
def preparar_consolidado_empleados(
    df_marc: pd.DataFrame,
    sin_area_lbl: str,
    sin_emp_lbl: str,
    texto_inconsistencia: str = "Inconsistencia",
    df_reglas: pd.DataFrame | None = None,
) -> tuple[list[dict], pd.DataFrame]:
    if df_marc is None or df_marc.empty:
        return [], pd.DataFrame()

    m = df_marc.copy()
    m["fecha_hora_dt"] = pd.to_datetime(m["fecha_hora"], errors="coerce")
    m["fecha_str"] = m["fecha_hora_dt"].dt.strftime("%Y-%m-%d").fillna("")
    m["pin_limpio"] = m["cedula"].fillna("").astype(str).str.strip()
    m["nombre_limpio"] = m["empleado"].fillna(sin_emp_lbl).astype(str).str.strip()
    m["hacienda_limpia"] = m["hacienda_ubicacion"].fillna("").astype(str).str.strip()
    m["area_grp"] = (
        m["area_biometrico"]
        .where(
            m["area_biometrico"].notna()
            & (m["area_biometrico"].astype(str).str.strip() != ""),
            sin_area_lbl,
        )
        .fillna(sin_area_lbl)
        .astype(str)
        .str.strip()
    )
    m.loc[m["area_grp"] == "", "area_grp"] = sin_area_lbl

    m = m.sort_values(
        by=["nombre_limpio", "pin_limpio", "area_grp", "fecha_hora_dt"],
        ascending=[True, True, True, True],
        na_position="last",
    )

    grupos_empleados: list[dict] = []
    filas_excel: list[dict] = []

    for (nombre_emp, pin_emp), emp_df in m.groupby(["nombre_limpio", "pin_limpio"], sort=False):
        depto_val = (
            str(emp_df["departamento"].dropna().iloc[0])
            if not emp_df["departamento"].dropna().empty
            else ""
        )
        cargo_val = str(emp_df["cargo"].dropna().iloc[0]) if not emp_df["cargo"].dropna().empty else ""
        depto_id_val = (
            emp_df["departamento_id"].dropna().iloc[0]
            if "departamento_id" in emp_df.columns and not emp_df["departamento_id"].dropna().empty
            else None
        )
        cargo_id_val = (
            emp_df["cargo_id"].dropna().iloc[0]
            if "cargo_id" in emp_df.columns and not emp_df["cargo_id"].dropna().empty
            else None
        )

        filas_resumen_emp: list[dict] = []
        for (area_nom, fecha_dia), sub_df in emp_df.groupby(["area_grp", "fecha_str"], sort=False):
            marcas_validas = sub_df["fecha_hora_dt"].dropna().sort_values()
            cant_marcas = len(sub_df)
            hacienda_val = (
                str(sub_df["hacienda_limpia"].loc[sub_df["hacienda_limpia"] != ""].iloc[0])
                if not sub_df["hacienda_limpia"].loc[sub_df["hacienda_limpia"] != ""].empty
                else ""
            )

            if cant_marcas == 0 or len(marcas_validas) == 0:
                hora_entrada = ""
                hora_salida = ""
                total_horas_txt = texto_inconsistencia
            elif cant_marcas == 1 or len(marcas_validas) == 1:
                dt_unica = marcas_validas.iloc[0]
                hora_fmt = dt_unica.strftime("%H:%M:%S")
                h_ent, h_sal = resolver_regla_dia(
                    df_reglas,
                    dt_unica.date(),
                    pin_emp,
                    cargo_id=cargo_id_val,
                    depto_id=depto_id_val,
                )
                if es_marca_unica_salida(dt_unica.to_pydatetime(), h_ent, h_sal):
                    hora_entrada = ""
                    hora_salida = hora_fmt
                else:
                    hora_entrada = hora_fmt
                    hora_salida = ""
                total_horas_txt = texto_inconsistencia
            else:
                primera_dt = marcas_validas.iloc[0]
                ultima_dt = marcas_validas.iloc[-1]
                hora_entrada = primera_dt.strftime("%H:%M:%S")
                hora_salida = ultima_dt.strftime("%H:%M:%S")
                total_horas_txt = formatear_horas_minutos(
                    ultima_dt - primera_dt,
                    texto_inconsistencia=texto_inconsistencia,
                )

            fila_dia = {
                "empleado": nombre_emp,
                "cedula": pin_emp,
                "hacienda_ubicacion": hacienda_val,
                "area_consolidada": area_nom,
                "departamento": depto_val,
                "cargo": cargo_val,
                "fecha": fecha_dia,
                "entrada": hora_entrada,
                "salida": hora_salida,
                "total_horas": total_horas_txt,
            }
            filas_excel.append(fila_dia)
            filas_resumen_emp.append({
                "fecha": fecha_dia,
                "area_consolidada": area_nom,
                "hacienda_ubicacion": hacienda_val,
                "entrada": hora_entrada,
                "salida": hora_salida,
                "total_horas": total_horas_txt,
            })

        grupos_empleados.append({
            "nombre": nombre_emp,
            "pin": pin_emp,
            "departamento": depto_val,
            "cargo": cargo_val,
            "total_dias": len(filas_resumen_emp),
            "df_dias": pd.DataFrame(filas_resumen_emp),
        })

    return grupos_empleados, pd.DataFrame(filas_excel)


def _render_consolidado_vista(
    grupos_empleados: list[dict],
    cols_cfg_detalle: dict,
    df_consolidado_plano: pd.DataFrame,
    cols_plano_cfg: dict,
    etiqueta_total: str = "",
    state_key: str = "rep_cons_page",
    page_size: int = PAGE_SIZE,
):
    if not grupos_empleados or df_consolidado_plano.empty:
        return

    render_paginacion(
        df_consolidado_plano,
        state_key=state_key,
        column_config=cols_plano_cfg,
        page_size=page_size,
        etiqueta_total=etiqueta_total,
    )

    opciones_emp = {
        f"{emp['nombre']} — {emp['pin']} ({emp['total_dias']} d)": idx
        for idx, emp in enumerate(grupos_empleados)
    }
    labels_emp = list(opciones_emp.keys())
    if labels_emp:
        sel_emp_lbl = st.selectbox(
            "Detalle diario por colaborador (opcional)",
            labels_emp,
            key=f"{state_key}_sel_emp",
        )
        emp_sel = grupos_empleados[opciones_emp[sel_emp_lbl]]
        partes_sub = [p.strip() for p in (emp_sel["departamento"], emp_sel["cargo"]) if p and p.strip()]
        sub_txt = f" — {' • '.join(partes_sub)}" if partes_sub else ""
        st.caption(f"Detalle de **{emp_sel['nombre']}** (`{emp_sel['pin']}`){sub_txt}")
        st.dataframe(
            emp_sel["df_dias"],
            use_container_width=True,
            hide_index=True,
            column_config=cols_cfg_detalle,
        )


def render(cat: dict) -> pd.DataFrame:
    df_haciendas = cat["haciendas"]
    mapa_areas_hac = cat["mapa_areas_hac"]
    areas_fisicas = cat["areas_fisicas"]
    departamentos_disponibles = cat["departamentos"]
    lbls = cat["etiquetas"]

    todas_areas_lbl = lbl(lbls, "TODAS_AREAS")
    todos_deptos_lbl = lbl(lbls, "TODOS_DEPTOS")
    sin_area_lbl = lbl(lbls, "SIN_AREA")
    sin_emp_lbl = lbl(lbls, "SIN_EMPLEADO")
    btn_buscar_lbl = lbl(lbls, "BTN_BUSCAR")
    sugerencia_rango_lbl = lbl(lbls, "SUGERENCIA_RANGO_MES")
    warn_limite_rango_lbl = lbl(lbls, "WARN_LIMITE_RANGO_MES")
    inconsistencia_marca_lbl = lbl(lbls, "INCONSISTENCIA_MARCA_UNICA")

    df_resultado_cons = pd.DataFrame()

    if df_haciendas.empty:
        st.caption(lbl(lbls, "SIN_HACIENDAS"))
        return df_resultado_cons

    f_c1, f_c2, f_c3, f_c4, f_c5, f_c6, f_c_btn = st.columns([1.45, 1.15, 1.05, 1.05, 1.20, 1.10, 0.90])
    with f_c1:
        sel_hac_c_lbl, hac_c_id = selector_hacienda(
            lbl(lbls, "FILTRO_HACIENDA"),
            key="rep_c_hac",
            df_haciendas=df_haciendas,
            todas_label=lbl(lbls, "TODAS_HACIENDAS"),
        )
    with f_c2:
        sel_c_area = selector_area_hacienda(
            lbl(lbls, "FILTRO_AREA"),
            key="rep_c_area",
            hac_id=hac_c_id,
            mapa_areas_hac=mapa_areas_hac,
            todas_areas_global=areas_fisicas,
            todas_areas_label=todas_areas_lbl,
        )
    with f_c3:
        f_c_ini = st.date_input(lbl(lbls, "FILTRO_FECHA_DESDE"), value=date.today(), key="rep_c_f_ini")
    with f_c4:
        f_c_fin = st.date_input(lbl(lbls, "FILTRO_FECHA_HASTA"), value=date.today(), key="rep_c_f_fin")
    with f_c5:
        depto_c_opts = [todos_deptos_lbl] + departamentos_disponibles
        sel_depto_c = st.selectbox(lbl(lbls, "FILTRO_DEPTO"), depto_c_opts, key="rep_c_depto")
    with f_c6:
        filtro_cedula_c = st.text_input(lbl(lbls, "FILTRO_CEDULA"), key="rep_c_cedula")
    with f_c_btn:
        st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
        btn_buscar_cons = st.button(btn_buscar_lbl, key="btn_rep_cons_buscar", type="primary", use_container_width=True)

    filtros_actuales = {
        "desde": f_c_ini,
        "hasta": f_c_fin,
        "hacienda_lbl": sel_hac_c_lbl,
        "hac_id": hac_c_id,
        "area_biometrico": sel_c_area,
        "departamento": sel_depto_c,
        "cedula_pin": filtro_cedula_c.strip(),
    }
    if btn_buscar_cons:
        consultar_df_cacheado.clear()
        st.session_state["rep_cons_applied"] = filtros_actuales
        st.session_state["rep_cons_page"] = 1
        st.session_state["rep_cons_ejecutado"] = True

    if not st.session_state.get("rep_cons_ejecutado"):
        st.caption(f"Seleccione los filtros y pulse **{btn_buscar_lbl}** para generar el consolidado.")
        return df_resultado_cons

    aplicados = st.session_state.get("rep_cons_applied", filtros_actuales)

    if aplicados["desde"] > aplicados["hasta"]:
        st.warning(lbl(lbls, "WARN_RANGO_FECHAS"))
    elif rango_excede_limite(aplicados["desde"], aplicados["hasta"]):
        st.warning(warn_limite_rango_lbl)
    else:
        sql_cons, params_c = construir_sql_marcaciones(
            f_desde=aplicados["desde"],
            f_hasta=aplicados["hasta"],
            hac_id=aplicados["hac_id"],
            area_filtro=aplicados["area_biometrico"],
            todas_areas_label=todas_areas_lbl,
            cedula_pin=aplicados["cedula_pin"],
            departamento=aplicados["departamento"],
            todos_deptos_label=todos_deptos_lbl,
            orden="ASC",
        )
        df_raw_cons = consultar_df_cacheado(sql_cons, params_c)
        df_reglas = cargar_reglas_horario_rango(aplicados["desde"], aplicados["hasta"])

        grupos_emp, df_resultado_cons = preparar_consolidado_empleados(
            df_raw_cons,
            sin_area_lbl=sin_area_lbl,
            sin_emp_lbl=sin_emp_lbl,
            texto_inconsistencia=inconsistencia_marca_lbl,
            df_reglas=df_reglas,
        )

        if grupos_emp:
            cols_cfg_detalle = {
                "fecha": lbl(lbls, "COL_FECHA"),
                "area_consolidada": lbl(lbls, "COL_AREA"),
                "hacienda_ubicacion": lbl(lbls, "COL_HACIENDA"),
                "entrada": lbl(lbls, "COL_ENTRADA"),
                "salida": lbl(lbls, "COL_SALIDA"),
                "total_horas": lbl(lbls, "COL_TOTAL_HORAS"),
            }
            cols_cons_excel = {
                "empleado": lbl(lbls, "COL_NOMBRES"),
                "cedula": lbl(lbls, "COL_CEDULA"),
                "hacienda_ubicacion": lbl(lbls, "COL_HACIENDA"),
                "area_consolidada": lbl(lbls, "COL_AREA"),
                "departamento": lbl(lbls, "COL_DEPTO"),
                "cargo": lbl(lbls, "COL_CARGO"),
                "fecha": lbl(lbls, "COL_FECHA"),
                "entrada": lbl(lbls, "COL_ENTRADA"),
                "salida": lbl(lbls, "COL_SALIDA"),
                "total_horas": lbl(lbls, "COL_TOTAL_HORAS"),
            }
            _render_consolidado_vista(
                grupos_emp,
                cols_cfg_detalle=cols_cfg_detalle,
                df_consolidado_plano=df_resultado_cons,
                cols_plano_cfg=cols_cons_excel,
                etiqueta_total=lbl(lbls, "TOTAL_MARCACIONES"),
                state_key="rep_cons_page",
                page_size=PAGE_SIZE,
            )
            render_descarga_excel_directa(
                df_resultado_cons,
                nombre_base=f"{lbl(lbls, 'ARCHIVO_CONSOLIDADO')}_{aplicados['desde']}_{aplicados['hasta']}",
                titulo_hoja=lbl(lbls, "HOJA_CONSOLIDADO"),
                column_labels=cols_cons_excel,
                key_prefix="rep_cons_xlsx",
                label_descargar=lbl(lbls, "BTN_DL_CONSOLIDADO"),
                label_total=lbl(lbls, "TOTAL_MARCACIONES"),
                sugerencia_rango=sugerencia_rango_lbl,
            )
        else:
            st.info(lbl(lbls, "SIN_RESULTADOS_CONSOLIDADO"))

    return df_resultado_cons