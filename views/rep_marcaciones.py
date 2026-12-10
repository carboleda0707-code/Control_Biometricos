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

ESTADO_FALTA_UNA = "por revisar"
ESTADO_FALTA_AMBAS = "Falta"

COLUMNAS_VISIBLES_MARCACIONES = [
    "fecha_hora",
    "cedula",
    "empleado",
    "hacienda_ubicacion",
    "area_biometrico",
    "departamento",
    "cargo",
    "entrada",
    "salida",
    "total_horas",
]


def construir_sql_marcaciones(
    f_desde: date,
    f_hasta: date,
    hac_id: int | None,
    area_filtro: str | None,
    todas_areas_label: str,
    cedula_pin: str,
    departamento: str,
    todos_deptos_label: str,
    orden: str = "ASC",
) -> tuple[str, tuple]:
    sql = """
        SELECT
            m.fecha_hora,
            m.pin_empleado AS cedula,
            COALESCE(e.nombres, '') AS empleado,
            COALESCE(emp_d.nombre, emp_e.nombre, '') AS hacienda_ubicacion,
            COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), '') AS area_biometrico,
            COALESCE(dept.nombre, '') AS departamento,
            COALESCE(cg.nombre, '') AS cargo,
            e.departamento_id,
            e.cargo_id
        FROM marcaciones m
        INNER JOIN dispositivos d
            ON m.sn_dispositivo = d.sn
        LEFT JOIN empleados e
            ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
        LEFT JOIN departamentos dept
            ON e.departamento_id = dept.id
        LEFT JOIN cargos cg
            ON e.cargo_id = cg.id
        LEFT JOIN empacadoras emp_d
            ON d.empacadora_id = emp_d.id
        LEFT JOIN empacadoras emp_e
            ON e.empacadora_id = emp_e.id
    """
    conds = [
        "m.fecha_hora >= (%s::date)::timestamp",
        "m.fecha_hora < ((%s::date + interval '1 day'))::timestamp",
    ]
    params: list = [f_desde, f_hasta]

    if hac_id is not None:
        conds.append(
            "(d.empacadora_id = %s::int OR (d.empacadora_id IS NULL AND e.empacadora_id = %s::int))"
        )
        params.extend([int(hac_id), int(hac_id)])

    area_limpia = str(area_filtro or "").strip()
    if area_limpia and area_limpia != todas_areas_label:
        conds.append("UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))")
        params.append(area_limpia)

    if departamento and departamento.strip() and departamento != todos_deptos_label:
        conds.append("UPPER(TRIM(COALESCE(dept.nombre, ''))) = UPPER(%s::text)")
        params.append(str(departamento).strip())

    if cedula_pin and cedula_pin.strip():
        termino = f"%{cedula_pin.strip()}%"
        conds.append("""
            (
                TRIM(COALESCE(m.pin_empleado, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.pin, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.cedula, '')) ILIKE %s::text
                OR TRIM(COALESCE(fn_resolver_empleado_pin(m.pin_empleado), '')) ILIKE %s::text
            )
        """)
        params.extend([termino, termino, termino, termino])

    sql += " WHERE " + " AND ".join(conds)
    dir_ord = "DESC" if str(orden).upper() == "DESC" else "ASC"
    sql += f" ORDER BY m.fecha_hora {dir_ord}, m.pin_empleado ASC;"
    return sql, tuple(params)


@st.cache_data(ttl=60, show_spinner=False)
def enriquecer_marcaciones_entrada_salida(
    df_marc: pd.DataFrame,
    df_reglas: pd.DataFrame | None = None,
) -> pd.DataFrame:
    if df_marc is None or df_marc.empty:
        return pd.DataFrame()

    m = df_marc.copy().reset_index(drop=True)
    dt_serie = pd.to_datetime(m["fecha_hora"], errors="coerce")
    m["fecha_hora"] = dt_serie.dt.strftime("%Y-%m-%d %H:%M:%S").where(
        dt_serie.notna(),
        m["fecha_hora"].astype(str),
    )

    pin_clave = m["cedula"].fillna("").astype(str).str.strip()
    area_clave = m["area_biometrico"].fillna("").astype(str).str.strip().str.upper()
    fecha_dia = dt_serie.dt.strftime("%Y-%m-%d").fillna("")

    aux = pd.DataFrame({
        "pin_clave": pin_clave,
        "area_clave": area_clave,
        "fecha_dia": fecha_dia,
        "dt_val": dt_serie,
        "fh_fmt": m["fecha_hora"],
        "cargo_id": m["cargo_id"] if "cargo_id" in m.columns else None,
        "departamento_id": m["departamento_id"] if "departamento_id" in m.columns else None,
    })

    extremos: dict[tuple[str, str, str], tuple[str, str, str]] = {}
    for (pin_c, area_c, f_dia), grp in aux.groupby(["pin_clave", "area_clave", "fecha_dia"], sort=False):
        ordenados = grp.sort_values("dt_val", na_position="last")
        valores_ordenados = ordenados["fh_fmt"].tolist()
        dt_ordenados = ordenados["dt_val"].dropna()

        if len(valores_ordenados) == 0 or len(dt_ordenados) == 0:
            extremos[(pin_c, area_c, f_dia)] = (ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS)
        elif len(valores_ordenados) == 1:
            dt_unica = ordenados["dt_val"].iloc[0]
            if pd.notna(dt_unica):
                c_id = ordenados["cargo_id"].iloc[0]
                d_id = ordenados["departamento_id"].iloc[0]
                h_ent, h_sal = resolver_regla_dia(df_reglas, dt_unica.date(), pin_c, c_id, d_id)
                if es_marca_unica_salida(dt_unica.to_pydatetime(), h_ent, h_sal):
                    extremos[(pin_c, area_c, f_dia)] = (ESTADO_FALTA_UNA, valores_ordenados[0], ESTADO_FALTA_UNA)
                else:
                    extremos[(pin_c, area_c, f_dia)] = (valores_ordenados[0], ESTADO_FALTA_UNA, ESTADO_FALTA_UNA)
            else:
                extremos[(pin_c, area_c, f_dia)] = (valores_ordenados[0], ESTADO_FALTA_UNA, ESTADO_FALTA_UNA)
        else:
            primera_dt = dt_ordenados.iloc[0]
            ultima_dt = dt_ordenados.iloc[-1]
            tot_txt = formatear_horas_minutos(
                ultima_dt - primera_dt,
                texto_inconsistencia=ESTADO_FALTA_UNA,
            )
            extremos[(pin_c, area_c, f_dia)] = (
                primera_dt.strftime("%Y-%m-%d %H:%M:%S"),
                ultima_dt.strftime("%Y-%m-%d %H:%M:%S"),
                tot_txt,
            )

    claves_fila = list(zip(pin_clave.tolist(), area_clave.tolist(), fecha_dia.tolist()))
    m["entrada"] = [extremos.get(k, (ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS))[0] for k in claves_fila]
    m["salida"] = [extremos.get(k, (ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS))[1] for k in claves_fila]
    m["total_horas"] = [extremos.get(k, (ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS))[2] for k in claves_fila]

    cols_finales = [c for c in COLUMNAS_VISIBLES_MARCACIONES if c in m.columns]
    return m[cols_finales]


def _contar_empleados_unicos(df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    if "cedula" in df.columns:
        limpios = df["cedula"].fillna("").astype(str).str.strip()
        no_vacios = limpios[limpios != ""]
        if not no_vacios.empty:
            return int(no_vacios.nunique())
    if "empleado" in df.columns:
        nombres = df["empleado"].fillna("").astype(str).str.strip()
        no_vacios_nom = nombres[nombres != ""]
        return int(no_vacios_nom.nunique())
    return 0


def render(cat: dict) -> pd.DataFrame:
    df_haciendas = cat["haciendas"]
    mapa_areas_hac = cat["mapa_areas_hac"]
    areas_fisicas = cat["areas_fisicas"]
    departamentos_disponibles = cat["departamentos"]
    lbls = cat["etiquetas"]

    todas_areas_lbl = lbl(lbls, "TODAS_AREAS")
    todos_deptos_lbl = lbl(lbls, "TODOS_DEPTOS")
    btn_buscar_lbl = lbl(lbls, "BTN_BUSCAR")
    sugerencia_rango_lbl = lbl(lbls, "SUGERENCIA_RANGO_MES")
    warn_limite_rango_lbl = lbl(lbls, "WARN_LIMITE_RANGO_MES")

    df_resultado_marc = pd.DataFrame()

    if df_haciendas.empty:
        st.caption(lbl(lbls, "SIN_HACIENDAS"))
        return df_resultado_marc

    primer_dia_mes = date.today().replace(day=1)

    f_m1, f_m2, f_m3, f_m4, f_m5, f_m6, f_m_btn = st.columns([1.45, 1.15, 1.05, 1.05, 1.20, 1.10, 0.90])
    with f_m1:
        sel_hac_m_lbl, hac_m_id = selector_hacienda(
            lbl(lbls, "FILTRO_HACIENDA"),
            key="rep_marc_hac",
            df_haciendas=df_haciendas,
            todas_label=lbl(lbls, "TODAS_HACIENDAS"),
        )
    with f_m2:
        sel_area_m = selector_area_hacienda(
            lbl(lbls, "FILTRO_AREA"),
            key="rep_marc_area",
            hac_id=hac_m_id,
            mapa_areas_hac=mapa_areas_hac,
            todas_areas_global=areas_fisicas,
            todas_areas_label=todas_areas_lbl,
        )
    with f_m3:
        f_ini = st.date_input(lbl(lbls, "FILTRO_FECHA_DESDE"), value=primer_dia_mes, key="rep_f_ini")
    with f_m4:
        f_fin = st.date_input(lbl(lbls, "FILTRO_FECHA_HASTA"), value=primer_dia_mes, key="rep_f_fin")
    with f_m5:
        depto_marc_opts = [todos_deptos_lbl] + departamentos_disponibles
        sel_depto_m = st.selectbox(lbl(lbls, "FILTRO_DEPTO"), depto_marc_opts, key="rep_marc_depto")
    with f_m6:
        filtro_cedula_marc = st.text_input(lbl(lbls, "FILTRO_CEDULA"), key="rep_marc_cedula")
    with f_m_btn:
        st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
        btn_buscar_marc = st.button(btn_buscar_lbl, key="btn_rep_marc_buscar", type="primary", use_container_width=True)

    filtros_actuales = {
        "desde": f_ini,
        "hasta": f_fin,
        "hacienda_lbl": sel_hac_m_lbl,
        "hac_id": hac_m_id,
        "area_biometrico": sel_area_m,
        "departamento": sel_depto_m,
        "cedula_pin": filtro_cedula_marc.strip(),
    }

    if btn_buscar_marc:
        consultar_df_cacheado.clear()
        enriquecer_marcaciones_entrada_salida.clear()
        st.session_state["rep_marc_applied"] = filtros_actuales
        st.session_state["rep_marc_page"] = 1
        st.session_state["rep_marc_ejecutado"] = True

    if not st.session_state.get("rep_marc_ejecutado"):
        st.caption(f"Seleccione los filtros y pulse **{btn_buscar_lbl}** para consultar marcaciones.")
        return df_resultado_marc

    aplicados = st.session_state.get("rep_marc_applied", filtros_actuales)

    if aplicados["desde"] > aplicados["hasta"]:
        st.warning(lbl(lbls, "WARN_RANGO_FECHAS"))
        return df_resultado_marc

    if rango_excede_limite(aplicados["desde"], aplicados["hasta"]):
        st.warning(warn_limite_rango_lbl)
        return df_resultado_marc

    with st.spinner("Consultando marcaciones..."):
        sql_marc, params_m = construir_sql_marcaciones(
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
        df_raw_marc = consultar_df_cacheado(sql_marc, params_m)
        df_reglas = cargar_reglas_horario_rango(aplicados["desde"], aplicados["hasta"])
        df_resultado_marc = enriquecer_marcaciones_entrada_salida(
            df_raw_marc,
            df_reglas=df_reglas,
        )

    total_emp = _contar_empleados_unicos(df_resultado_marc)

    if not df_resultado_marc.empty:
        extra_emp_txt = f"<strong>Empleados:</strong> {total_emp}"

        cols_marc_cfg = {
            "fecha_hora": lbl(lbls, "COL_FECHA_HORA"),
            "cedula": lbl(lbls, "COL_CEDULA"),
            "empleado": lbl(lbls, "COL_COLABORADOR"),
            "hacienda_ubicacion": lbl(lbls, "COL_HACIENDA"),
            "area_biometrico": lbl(lbls, "COL_AREA"),
            "departamento": lbl(lbls, "COL_DEPTO"),
            "cargo": lbl(lbls, "COL_CARGO"),
            "entrada": lbl(lbls, "COL_ENTRADA"),
            "salida": lbl(lbls, "COL_SALIDA"),
            "total_horas": lbl(lbls, "COL_TOTAL_HORAS"),
        }
        render_paginacion(
            df_resultado_marc,
            state_key="rep_marc_page",
            column_config=cols_marc_cfg,
            page_size=PAGE_SIZE,
            etiqueta_total=lbl(lbls, "TOTAL_MARCACIONES"),
            texto_extra_total=extra_emp_txt,
        )
        render_descarga_excel_directa(
            df_resultado_marc,
            nombre_base=f"{lbl(lbls, 'ARCHIVO_MARCACIONES')}_{aplicados['desde']}_{aplicados['hasta']}",
            titulo_hoja=lbl(lbls, "HOJA_MARCACIONES"),
            column_labels=cols_marc_cfg,
            key_prefix="rep_marc_xlsx",
            label_descargar=lbl(lbls, "BTN_DL_MARCACIONES"),
            label_total=lbl(lbls, "TOTAL_MARCACIONES"),
            sugerencia_rango=sugerencia_rango_lbl,
            texto_extra_total=extra_emp_txt,
        )
    else:
        st.info(lbl(lbls, "SIN_RESULTADOS_MARCACIONES"))

    return df_resultado_marc