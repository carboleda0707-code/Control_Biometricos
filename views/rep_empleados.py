# -*- coding: utf-8 -*-
import pandas as pd
import streamlit as st
from rep_common import (
    consultar_df_cacheado,
    lbl,
    render_bloque_listado_paginado,
    selector_area_hacienda,
    selector_empresa,
    selector_hacienda,
)

FILAS_POR_PAGINA = 10


def _aplicar_estilo_compacto_empleados() -> None:
    st.markdown(
        """
        <style>
        /* Cierra el espacio vertical entre barra de filtros y tabla */
        div[data-testid="stVerticalBlock"] {
            gap: 0.25rem !important;
        }
        div[data-testid="element-container"]:has(div[data-testid="stDataFrame"]),
        div[data-testid="stDataFrame"],
        div[data-testid="stDataFrame"] > div {
            margin-top: 0px !important;
            margin-bottom: 2px !important;
            padding-top: 0px !important;
        }
        .rep-toolbar-spacer {
            height: 0.95rem !important;
            margin: 0 !important;
            padding: 0 !important;
        }

        /* Tipografía limpia y más pequeña en filtros y tabla */
        div[data-testid="stSelectbox"] label,
        div[data-testid="stTextInput"] label {
            font-family: "Segoe UI", Arial, sans-serif !important;
            font-size: 0.68rem !important;
            line-height: 1.05 !important;
            margin-bottom: 1px !important;
        }
        div[data-testid="stSelectbox"] div[data-baseweb="select"] > div,
        div[data-testid="stTextInput"] input {
            font-family: "Segoe UI", Arial, sans-serif !important;
            min-height: 27px !important;
            height: 27px !important;
            font-size: 0.72rem !important;
            padding-top: 1px !important;
            padding-bottom: 1px !important;
        }

        div[data-testid="stDataFrame"] [role="gridcell"],
        div[data-testid="stDataFrame"] [role="columnheader"],
        table, th, td {
            font-family: "Segoe UI", Arial, sans-serif !important;
            font-size: 0.72rem !important;
            line-height: 1.08 !important;
        }
        th {
            padding: 3px 6px !important;
        }
        td {
            padding: 2px 6px !important;
        }

        div[data-testid="stButton"] > button,
        div[data-testid="stDownloadButton"] > button {
            font-family: "Segoe UI", Arial, sans-serif !important;
            min-height: 27px !important;
            height: 27px !important;
            font-size: 0.72rem !important;
            padding: 1px 8px !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def construir_sql_empleados(
    comp_id: int | None,
    hac_id: int | None,
    area_filtro: str | None,
    todas_areas_label: str,
    departamento: str,
    todos_deptos_label: str,
    cedula_pin: str,
) -> tuple[str, tuple]:
    sql = """
        SELECT
            emp.pin AS cedula,
            emp.nombres,
            COALESCE(
                STRING_AGG(DISTINCT CONCAT('[', e_hac.codigo, '] ', e_hac.nombre), ', ' ORDER BY CONCAT('[', e_hac.codigo, '] ', e_hac.nombre)),
                ''
            ) AS haciendas_autorizadas,
            COALESCE(
                STRING_AGG(DISTINCT NULLIF(UPPER(TRIM(eh.area_autorizada)), ''), ', ' ORDER BY NULLIF(UPPER(TRIM(eh.area_autorizada)), '')),
                ''
            ) AS area,
            COALESCE(dept.nombre, '') AS departamento,
            COALESCE(cg.nombre, '') AS cargo,
            emp.fecha_contratacion,
            emp.activo
        FROM empleados emp
        JOIN empleado_haciendas eh
            ON emp.pin = eh.pin_empleado
        JOIN empacadoras e_hac
            ON eh.empacadora_id = e_hac.id
        JOIN companias c_hac
            ON e_hac.compania_id = c_hac.id
        LEFT JOIN departamentos dept
            ON emp.departamento_id = dept.id
        LEFT JOIN cargos cg
            ON emp.cargo_id = cg.id
    """
    conds = []
    params: list = []

    if comp_id is not None:
        conds.append("c_hac.id = %s::int")
        params.append(int(comp_id))

    if hac_id is not None:
        conds.append("eh.empacadora_id = %s::int")
        params.append(int(hac_id))

    if area_filtro and area_filtro != todas_areas_label:
        conds.append("UPPER(TRIM(COALESCE(eh.area_autorizada, ''))) = UPPER(TRIM(%s::text))")
        params.append(str(area_filtro))

    if departamento and departamento != todos_deptos_label:
        conds.append("UPPER(TRIM(COALESCE(dept.nombre, ''))) = UPPER(TRIM(%s::text))")
        params.append(str(departamento).strip())

    if cedula_pin and cedula_pin.strip():
        termino = f"%{cedula_pin.strip()}%"
        conds.append("""
            (
                TRIM(COALESCE(emp.pin, '')) ILIKE %s::text
                OR TRIM(COALESCE(emp.cedula, '')) ILIKE %s::text
                OR TRIM(COALESCE(emp.nombres, '')) ILIKE %s::text
            )
        """)
        params.extend([termino, termino, termino])

    if conds:
        sql += " WHERE " + " AND ".join(conds)

    sql += """
        GROUP BY
            emp.pin,
            emp.nombres,
            dept.nombre,
            cg.nombre,
            emp.fecha_contratacion,
            emp.activo
        ORDER BY emp.nombres ASC, emp.pin ASC;
    """
    return sql, tuple(params)


def render(cat: dict) -> pd.DataFrame:
    _aplicar_estilo_compacto_empleados()

    df_companias = cat["companias"]
    df_haciendas = cat["haciendas"]
    mapa_areas_hac = cat["mapa_areas_hac"]
    areas_fisicas = cat["areas_fisicas"]
    departamentos_disponibles = cat["departamentos"]
    lbls = cat["etiquetas"]

    todas_areas_lbl = lbl(lbls, "TODAS_AREAS")
    todos_deptos_lbl = lbl(lbls, "TODOS_DEPTOS")
    btn_buscar_lbl = lbl(lbls, "BTN_BUSCAR")

    df_resultado_emps = pd.DataFrame()

    if df_haciendas.empty:
        st.caption(lbl(lbls, "SIN_HACIENDAS"))
        return df_resultado_emps

    f_e1, f_e2, f_e3, f_e4, f_e5, f_e_btn = st.columns([1.35, 1.55, 1.25, 1.35, 1.25, 0.95])
    with f_e1:
        sel_comp_lbl, comp_id_filtro = selector_empresa(
            lbl(lbls, "FILTRO_EMPRESA"),
            key="rep_emp_comp",
            df_companias=df_companias,
            todas_label=lbl(lbls, "TODAS_EMPRESAS"),
        )
    with f_e2:
        sel_hac_lbl, hac_id_filtro = selector_hacienda(
            lbl(lbls, "FILTRO_HACIENDA"),
            key="rep_emp_hac",
            df_haciendas=df_haciendas,
            todas_label=lbl(lbls, "TODAS_HACIENDAS"),
            comp_id=comp_id_filtro,
        )
    with f_e3:
        sel_area_emp = selector_area_hacienda(
            lbl(lbls, "FILTRO_AREA"),
            key="rep_emp_area",
            hac_id=hac_id_filtro,
            mapa_areas_hac=mapa_areas_hac,
            todas_areas_global=areas_fisicas,
            todas_areas_label=todas_areas_lbl,
        )
    with f_e4:
        depto_opts = [todos_deptos_lbl] + departamentos_disponibles
        sel_depto_emp = st.selectbox(lbl(lbls, "FILTRO_DEPTO"), depto_opts, key="rep_emp_depto")
    with f_e5:
        busqueda_cedula = st.text_input(lbl(lbls, "FILTRO_CEDULA"), key="rep_emp_cedula")
    with f_e_btn:
        st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
        btn_buscar_emp = st.button(btn_buscar_lbl, key="btn_rep_emp_buscar", type="primary", use_container_width=True)

    filtros_actuales = {
        "empresa_lbl": sel_comp_lbl,
        "comp_id": comp_id_filtro,
        "hacienda_lbl": sel_hac_lbl,
        "hac_id": hac_id_filtro,
        "area_biometrico": sel_area_emp,
        "departamento": sel_depto_emp,
        "cedula_pin": busqueda_cedula.strip(),
    }
    if btn_buscar_emp:
        consultar_df_cacheado.clear()
        st.session_state["rep_emp_applied"] = filtros_actuales
        st.session_state["rep_emp_page"] = 1
        st.session_state["rep_emp_ejecutado"] = True

    if not st.session_state.get("rep_emp_ejecutado"):
        st.caption(f"Seleccione los filtros y pulse **{btn_buscar_lbl}** para consultar empleados.")
        return df_resultado_emps

    aplicados = st.session_state.get("rep_emp_applied", filtros_actuales)
    sql_emp, params_emp = construir_sql_empleados(
        comp_id=aplicados["comp_id"],
        hac_id=aplicados["hac_id"],
        area_filtro=aplicados["area_biometrico"],
        todas_areas_label=todas_areas_lbl,
        departamento=aplicados["departamento"],
        todos_deptos_label=todos_deptos_lbl,
        cedula_pin=aplicados["cedula_pin"],
    )
    with st.spinner("Consultando empleados..."):
        df_resultado_emps = consultar_df_cacheado(sql_emp, params_emp if params_emp else None)

    if not df_resultado_emps.empty:
        cols_emp_cfg = {
            "cedula": lbl(lbls, "COL_CEDULA"),
            "nombres": lbl(lbls, "COL_NOMBRES"),
            "haciendas_autorizadas": lbl(lbls, "COL_HACIENDAS"),
            "area": lbl(lbls, "COL_AREA"),
            "departamento": lbl(lbls, "COL_DEPTO"),
            "cargo": lbl(lbls, "COL_CARGO"),
            "fecha_contratacion": lbl(lbls, "COL_FECHA_CONTRATACION"),
            "activo": lbl(lbls, "COL_ACTIVO"),
        }
        render_bloque_listado_paginado(
            df=df_resultado_emps,
            state_key="rep_emp_page",
            column_config=cols_emp_cfg,
            page_size=FILAS_POR_PAGINA,
            etiqueta_total=lbl(lbls, "TOTAL_EMPLEADOS"),
            nombre_base_excel=lbl(lbls, "ARCHIVO_EMPLEADOS"),
            titulo_hoja_excel=lbl(lbls, "HOJA_EMPLEADOS"),
            key_prefix_excel="rep_emp_xlsx",
            label_descargar_excel=lbl(lbls, "BTN_DL_EMPLEADOS"),
        )
    else:
        st.info(lbl(lbls, "SIN_RESULTADOS_EMPLEADOS"))

    return df_resultado_emps