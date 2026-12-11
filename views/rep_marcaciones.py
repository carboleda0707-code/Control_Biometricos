# -*- coding: utf-8 -*-
from datetime import date, datetime, time
import pandas as pd
import streamlit as st
from rep_common import (
    _a_time_seguro,
    cargar_reglas_horario_rango,
    consultar_df_cacheado,
    es_marca_unica_salida,
    formatear_horas_minutos,
    lbl,
    rango_excede_limite,
    render_bloque_listado_paginado,
    selector_area_hacienda,
    selector_hacienda,
)

ESTADO_FALTA_UNA = "por revisar"
ESTADO_FALTA_AMBAS = "Falta"
FILAS_POR_PAGINA = 10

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


def _aplicar_estilo_compacto_marcaciones() -> None:
    st.markdown(
        """
        <style>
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

        div[data-testid="stSelectbox"] label,
        div[data-testid="stTextInput"] label,
        div[data-testid="stDateInput"] label {
            font-family: "Segoe UI", Arial, sans-serif !important;
            font-size: 0.68rem !important;
            line-height: 1.05 !important;
            margin-bottom: 1px !important;
        }
        div[data-testid="stSelectbox"] div[data-baseweb="select"] > div,
        div[data-testid="stTextInput"] input,
        div[data-testid="stDateInput"] input {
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
    conds_m = [
        "m.fecha_hora >= (%s::date)::timestamp",
        "m.fecha_hora < ((%s::date + interval '1 day'))::timestamp",
    ]
    params: list = [f_desde, f_hasta]

    sql = """
        WITH marcas_base AS (
            SELECT DISTINCT
                m.fecha_hora,
                m.pin_empleado,
                m.sn_dispositivo,
                fn_resolver_empleado_pin(m.pin_empleado) AS pin_resuelto
            FROM marcaciones m
            WHERE
    """ + " AND ".join(conds_m) + """
        ),
        empleados_unicos AS (
            SELECT DISTINCT ON (pin)
                pin,
                cedula,
                nombres,
                departamento_id,
                cargo_id,
                empacadora_id
            FROM empleados
            ORDER BY pin, activo DESC NULLS LAST, nombres ASC NULLS LAST
        ),
        dispositivos_unicos AS (
            SELECT DISTINCT ON (sn)
                sn,
                rol,
                empacadora_id
            FROM dispositivos
            ORDER BY sn, rol ASC NULLS LAST
        )
        SELECT
            mb.fecha_hora,
            mb.pin_empleado AS cedula,
            COALESCE(e.nombres, '') AS empleado,
            COALESCE(emp_d.nombre, emp_e.nombre, '') AS hacienda_ubicacion,
            COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), '') AS area_biometrico,
            COALESCE(dept.nombre, '') AS departamento,
            COALESCE(cg.nombre, '') AS cargo,
            e.departamento_id,
            e.cargo_id
        FROM marcas_base mb
        INNER JOIN dispositivos_unicos d
            ON mb.sn_dispositivo = d.sn
        LEFT JOIN empleados_unicos e
            ON e.pin = mb.pin_resuelto
        LEFT JOIN departamentos dept
            ON e.departamento_id = dept.id
        LEFT JOIN cargos cg
            ON e.cargo_id = cg.id
        LEFT JOIN empacadoras emp_d
            ON d.empacadora_id = emp_d.id
        LEFT JOIN empacadoras emp_e
            ON e.empacadora_id = emp_e.id
    """

    conds_ext: list[str] = []

    if hac_id is not None:
        conds_ext.append(
            "(d.empacadora_id = %s::int OR (d.empacadora_id IS NULL AND e.empacadora_id = %s::int))"
        )
        params.extend([int(hac_id), int(hac_id)])

    area_limpia = str(area_filtro or "").strip()
    if area_limpia and area_limpia != todas_areas_label:
        conds_ext.append("UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))")
        params.append(area_limpia)

    if departamento and departamento.strip() and departamento != todos_deptos_label:
        conds_ext.append("UPPER(TRIM(COALESCE(dept.nombre, ''))) = UPPER(TRIM(%s::text))")
        params.append(str(departamento).strip())

    if cedula_pin and cedula_pin.strip():
        termino = f"%{cedula_pin.strip()}%"
        conds_ext.append("""
            (
                TRIM(COALESCE(mb.pin_empleado, '')) ILIKE %s::text
                OR TRIM(COALESCE(mb.pin_resuelto, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.pin, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.cedula, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.nombres, '')) ILIKE %s::text
            )
        """)
        params.extend([termino, termino, termino, termino, termino])

    if conds_ext:
        sql += " WHERE " + " AND ".join(conds_ext)

    dir_ord = "DESC" if str(orden).upper() == "DESC" else "ASC"
    sql += f" ORDER BY mb.fecha_hora {dir_ord}, mb.pin_empleado ASC;"
    return sql, tuple(params)


def _preparar_reglas_rapidas(df_reglas: pd.DataFrame | None) -> list[dict]:
    """Convierte df_reglas una sola vez en una lista ligera de dicts para resolver rápido."""
    if df_reglas is None or df_reglas.empty:
        return []

    orden_ambito = {"EMPLEADO": 1, "CARGO": 2, "DEPARTAMENTO": 3}
    reglas_prep: list[dict] = []

    for row in df_reglas.itertuples(index=False):
        h_ent = _a_time_seguro(getattr(row, "hora_entrada", None))
        h_sal = _a_time_seguro(getattr(row, "hora_salida", None))
        if h_ent is None and h_sal is None:
            continue

        v_desde_raw = getattr(row, "vigente_desde", None)
        v_hasta_raw = getattr(row, "vigente_hasta", None)
        v_desde = pd.Timestamp(v_desde_raw).date() if pd.notna(v_desde_raw) else None
        v_hasta = pd.Timestamp(v_hasta_raw).date() if pd.notna(v_hasta_raw) else None

        ambito = str(getattr(row, "ambito", "") or "").strip().upper()
        pin_emp = str(getattr(row, "pin_empleado", "") or "").strip()

        cargo_raw = getattr(row, "cargo_id", None)
        cargo_id = int(cargo_raw) if cargo_raw is not None and not pd.isna(cargo_raw) else None

        depto_raw = getattr(row, "departamento_id", None)
        depto_id = int(depto_raw) if depto_raw is not None and not pd.isna(depto_raw) else None

        prio_raw = getattr(row, "prioridad", None)
        prioridad = int(prio_raw) if prio_raw is not None and not pd.isna(prio_raw) else 999

        asig_raw = getattr(row, "asig_id", None)
        asig_id = int(asig_raw) if asig_raw is not None and not pd.isna(asig_raw) else 0

        reglas_prep.append({
            "ambito": ambito,
            "pin_empleado": pin_emp,
            "cargo_id": cargo_id,
            "depto_id": depto_id,
            "v_desde": v_desde,
            "v_hasta": v_hasta,
            "h_ent": h_ent,
            "h_sal": h_sal,
            "clave": (orden_ambito.get(ambito, 9), prioridad, -asig_id),
        })

    reglas_prep.sort(key=lambda x: x["clave"])
    return reglas_prep


def _resolver_regla_rapida(
    reglas_prep: list[dict],
    dia: date,
    pin: str,
    cargo_id=None,
    depto_id=None,
) -> tuple[time | None, time | None]:
    if not reglas_prep or dia is None:
        return None, None

    pin_str = str(pin or "").strip()
    c_id = int(cargo_id) if cargo_id is not None and not pd.isna(cargo_id) else None
    d_id = int(depto_id) if depto_id is not None and not pd.isna(depto_id) else None

    for r in reglas_prep:
        if r["v_desde"] is not None and dia < r["v_desde"]:
            continue
        if r["v_hasta"] is not None and dia > r["v_hasta"]:
            continue

        ambito = r["ambito"]
        if ambito == "EMPLEADO":
            if pin_str and r["pin_empleado"] == pin_str:
                return r["h_ent"], r["h_sal"]
        elif ambito == "CARGO":
            if c_id is not None and r["cargo_id"] == c_id:
                return r["h_ent"], r["h_sal"]
        elif ambito == "DEPARTAMENTO":
            if d_id is not None and r["depto_id"] == d_id:
                return r["h_ent"], r["h_sal"]

    return None, None


def enriquecer_marcaciones_entrada_salida(
    df_marc: pd.DataFrame,
    df_reglas: pd.DataFrame | None = None,
) -> pd.DataFrame:
    if df_marc is None or df_marc.empty:
        return pd.DataFrame()

    m = df_marc.copy().reset_index(drop=True)
    dt_serie = pd.to_datetime(m["fecha_hora"], errors="coerce")
    m["_dt_val"] = dt_serie
    m["fecha_hora"] = dt_serie.dt.strftime("%Y-%m-%d %H:%M:%S").where(
        dt_serie.notna(),
        m["fecha_hora"].astype(str),
    )

    m["_pin_clave"] = m["cedula"].fillna("").astype(str).str.strip()
    m["_area_clave"] = m["area_biometrico"].fillna("").astype(str).str.strip().str.upper()
    m["_fecha_dia"] = dt_serie.dt.strftime("%Y-%m-%d").fillna("")

    reglas_prep = _preparar_reglas_rapidas(df_reglas)
    cache_reglas: dict[tuple[date, str, object, object], tuple[time | None, time | None]] = {}

    resumen_dia: dict[tuple[str, str, str], tuple[str, str, str, str]] = {}
    for (pin_c, area_c, f_dia), grp in m.groupby(["_pin_clave", "_area_clave", "_fecha_dia"], sort=False):
        ordenados = grp.sort_values("_dt_val", na_position="last")
        valores_ordenados = ordenados["fecha_hora"].tolist()
        dt_ordenados = ordenados["_dt_val"].dropna()

        if len(valores_ordenados) == 0 or len(dt_ordenados) == 0:
            resumen_dia[(pin_c, area_c, f_dia)] = (
                valores_ordenados[0] if valores_ordenados else "",
                ESTADO_FALTA_AMBAS,
                ESTADO_FALTA_AMBAS,
                ESTADO_FALTA_AMBAS,
            )
        elif len(valores_ordenados) == 1:
            dt_unica = ordenados["_dt_val"].iloc[0]
            if pd.notna(dt_unica):
                dia_dt = dt_unica.date()
                c_id = ordenados["cargo_id"].iloc[0] if "cargo_id" in ordenados.columns else None
                d_id = ordenados["departamento_id"].iloc[0] if "departamento_id" in ordenados.columns else None
                c_key = None if c_id is None or pd.isna(c_id) else int(c_id)
                d_key = None if d_id is None or pd.isna(d_id) else int(d_id)
                clave_r = (dia_dt, pin_c, c_key, d_key)
                if clave_r not in cache_reglas:
                    cache_reglas[clave_r] = _resolver_regla_rapida(reglas_prep, dia_dt, pin_c, c_key, d_key)
                h_ent, h_sal = cache_reglas[clave_r]
                if es_marca_unica_salida(dt_unica.to_pydatetime(), h_ent, h_sal):
                    resumen_dia[(pin_c, area_c, f_dia)] = (
                        valores_ordenados[0],
                        ESTADO_FALTA_UNA,
                        valores_ordenados[0],
                        ESTADO_FALTA_UNA,
                    )
                else:
                    resumen_dia[(pin_c, area_c, f_dia)] = (
                        valores_ordenados[0],
                        valores_ordenados[0],
                        ESTADO_FALTA_UNA,
                        ESTADO_FALTA_UNA,
                    )
            else:
                resumen_dia[(pin_c, area_c, f_dia)] = (
                    valores_ordenados[0],
                    valores_ordenados[0],
                    ESTADO_FALTA_UNA,
                    ESTADO_FALTA_UNA,
                )
        else:
            primera_dt = dt_ordenados.iloc[0]
            ultima_dt = dt_ordenados.iloc[-1]
            tot_txt = formatear_horas_minutos(
                ultima_dt - primera_dt,
                texto_inconsistencia=ESTADO_FALTA_UNA,
            )
            resumen_dia[(pin_c, area_c, f_dia)] = (
                primera_dt.strftime("%Y-%m-%d %H:%M:%S"),
                primera_dt.strftime("%Y-%m-%d %H:%M:%S"),
                ultima_dt.strftime("%Y-%m-%d %H:%M:%S"),
                tot_txt,
            )

    # Conserva una sola fila consolidada por (empleado, área, día) para no repetir el resumen diario
    m_orden = m.sort_values(["_dt_val", "_pin_clave", "_area_clave"], na_position="last")
    m_unicos = m_orden.drop_duplicates(subset=["_pin_clave", "_area_clave", "_fecha_dia"], keep="first").copy()

    claves_fila = list(
        zip(
            m_unicos["_pin_clave"].tolist(),
            m_unicos["_area_clave"].tolist(),
            m_unicos["_fecha_dia"].tolist(),
        )
    )
    m_unicos["fecha_hora"] = [
        resumen_dia.get(k, (fh, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS))[0]
        for k, fh in zip(claves_fila, m_unicos["fecha_hora"].tolist())
    ]
    m_unicos["entrada"] = [
        resumen_dia.get(k, ("", ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS))[1]
        for k in claves_fila
    ]
    m_unicos["salida"] = [
        resumen_dia.get(k, ("", ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS))[2]
        for k in claves_fila
    ]
    m_unicos["total_horas"] = [
        resumen_dia.get(k, ("", ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS, ESTADO_FALTA_AMBAS))[3]
        for k in claves_fila
    ]

    m_unicos = m_unicos.sort_index()
    cols_finales = [c for c in COLUMNAS_VISIBLES_MARCACIONES if c in m_unicos.columns]
    return m_unicos[cols_finales].reset_index(drop=True)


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
    _aplicar_estilo_compacto_marcaciones()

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
        st.session_state["rep_marc_applied"] = filtros_actuales
        st.session_state["rep_marc_page"] = 1
        st.session_state["rep_marc_ejecutado"] = True

        if filtros_actuales["desde"] > filtros_actuales["hasta"] or rango_excede_limite(
            filtros_actuales["desde"], filtros_actuales["hasta"]
        ):
            st.session_state["rep_marc_df"] = pd.DataFrame()
            st.session_state["rep_marc_emp_count"] = 0
        else:
            with st.spinner("Consultando marcaciones..."):
                sql_marc, params_m = construir_sql_marcaciones(
                    f_desde=filtros_actuales["desde"],
                    f_hasta=filtros_actuales["hasta"],
                    hac_id=filtros_actuales["hac_id"],
                    area_filtro=filtros_actuales["area_biometrico"],
                    todas_areas_label=todas_areas_lbl,
                    cedula_pin=filtros_actuales["cedula_pin"],
                    departamento=filtros_actuales["departamento"],
                    todos_deptos_label=todos_deptos_lbl,
                    orden="ASC",
                )
                df_raw_marc = consultar_df_cacheado(sql_marc, params_m)
                df_reglas = cargar_reglas_horario_rango(
                    filtros_actuales["desde"], filtros_actuales["hasta"]
                )
                df_proc = enriquecer_marcaciones_entrada_salida(df_raw_marc, df_reglas=df_reglas)
                st.session_state["rep_marc_df"] = df_proc
                st.session_state["rep_marc_emp_count"] = _contar_empleados_unicos(df_proc)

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

    df_resultado_marc = st.session_state.get("rep_marc_df", pd.DataFrame())
    total_emp = int(st.session_state.get("rep_marc_emp_count", 0) or 0)

    if df_resultado_marc is not None and not df_resultado_marc.empty:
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
        render_bloque_listado_paginado(
            df=df_resultado_marc,
            state_key="rep_marc_page",
            column_config=cols_marc_cfg,
            page_size=FILAS_POR_PAGINA,
            etiqueta_total=lbl(lbls, "TOTAL_MARCACIONES"),
            nombre_base_excel=f"{lbl(lbls, 'ARCHIVO_MARCACIONES')}_{aplicados['desde']}_{aplicados['hasta']}",
            titulo_hoja_excel=lbl(lbls, "HOJA_MARCACIONES"),
            key_prefix_excel="rep_marc_xlsx",
            label_descargar_excel=lbl(lbls, "BTN_DL_MARCACIONES"),
            sugerencia_rango=sugerencia_rango_lbl,
            texto_extra_total=f"<strong>Empleados:</strong> {total_emp}",
        )
    else:
        st.info(lbl(lbls, "SIN_RESULTADOS_MARCACIONES"))

    return df_resultado_marc