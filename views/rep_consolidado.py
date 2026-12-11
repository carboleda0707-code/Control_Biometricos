# -*- coding: utf-8 -*-
from datetime import date, time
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
from rep_marcaciones import construir_sql_marcaciones

FILAS_POR_PAGINA = 10


def _aplicar_estilo_compacto_consolidado() -> None:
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


def _preparar_reglas_rapidas(df_reglas: pd.DataFrame | None) -> list[dict]:
    """Convierte df_reglas una sola vez en una lista ligera ordenada por prioridad."""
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


def preparar_consolidado_empleados(
    df_marc: pd.DataFrame,
    sin_area_lbl: str,
    sin_emp_lbl: str,
    texto_inconsistencia: str = "Inconsistencia",
    df_reglas: pd.DataFrame | None = None,
) -> pd.DataFrame:
    if df_marc is None or df_marc.empty:
        return pd.DataFrame()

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

    reglas_prep = _preparar_reglas_rapidas(df_reglas)
    cache_reglas: dict[tuple[date, str, object, object], tuple[time | None, time | None]] = {}

    filas_consolidado: list[dict] = []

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
        c_key = None if cargo_id_val is None or pd.isna(cargo_id_val) else int(cargo_id_val)
        d_key = None if depto_id_val is None or pd.isna(depto_id_val) else int(depto_id_val)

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
                dia_dt = dt_unica.date()
                clave_r = (dia_dt, pin_emp, c_key, d_key)
                if clave_r not in cache_reglas:
                    cache_reglas[clave_r] = _resolver_regla_rapida(
                        reglas_prep, dia_dt, pin_emp, cargo_id=c_key, depto_id=d_key
                    )
                h_ent, h_sal = cache_reglas[clave_r]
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

            filas_consolidado.append({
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
            })

    return pd.DataFrame(filas_consolidado)


def _filtrar_df_por_texto(df: pd.DataFrame, texto_busqueda: str) -> pd.DataFrame:
    termino = str(texto_busqueda or "").strip().lower()
    if not termino or df is None or df.empty:
        return df

    mascara = pd.Series(False, index=df.index)
    for col in ("cedula", "empleado"):
        if col in df.columns:
            mascara = mascara | df[col].fillna("").astype(str).str.lower().str.contains(termino, regex=False)
    return df[mascara].reset_index(drop=True)


def _contar_empleados_consolidado(df: pd.DataFrame) -> int:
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
    _aplicar_estilo_compacto_consolidado()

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

        if filtros_actuales["desde"] > filtros_actuales["hasta"]:
            st.session_state["rep_cons_df"] = pd.DataFrame()
            st.session_state["rep_cons_emp_count"] = 0
        elif rango_excede_limite(filtros_actuales["desde"], filtros_actuales["hasta"]):
            st.session_state["rep_cons_df"] = pd.DataFrame()
            st.session_state["rep_cons_emp_count"] = 0
        else:
            with st.spinner("Consolidando marcaciones..."):
                sql_cons, params_c = construir_sql_marcaciones(
                    f_desde=filtros_actuales["desde"],
                    f_hasta=filtros_actuales["hasta"],
                    hac_id=filtros_actuales["hac_id"],
                    area_filtro=filtros_actuales["area_biometrico"],
                    todas_areas_label=todas_areas_lbl,
                    cedula_pin="",
                    departamento=filtros_actuales["departamento"],
                    todos_deptos_label=todos_deptos_lbl,
                    orden="ASC",
                )
                df_raw_cons = consultar_df_cacheado(sql_cons, params_c)
                df_reglas = cargar_reglas_horario_rango(
                    filtros_actuales["desde"],
                    filtros_actuales["hasta"],
                )
                df_cons = preparar_consolidado_empleados(
                    df_raw_cons,
                    sin_area_lbl=sin_area_lbl,
                    sin_emp_lbl=sin_emp_lbl,
                    texto_inconsistencia=inconsistencia_marca_lbl,
                    df_reglas=df_reglas,
                )
                df_cons = _filtrar_df_por_texto(df_cons, filtros_actuales["cedula_pin"])
                st.session_state["rep_cons_df"] = df_cons
                st.session_state["rep_cons_emp_count"] = _contar_empleados_consolidado(df_cons)

    if not st.session_state.get("rep_cons_ejecutado"):
        st.caption(f"Seleccione los filtros y pulse **{btn_buscar_lbl}** para generar el consolidado.")
        return df_resultado_cons

    aplicados = st.session_state.get("rep_cons_applied", filtros_actuales)

    if aplicados["desde"] > aplicados["hasta"]:
        st.warning(lbl(lbls, "WARN_RANGO_FECHAS"))
        return df_resultado_cons

    if rango_excede_limite(aplicados["desde"], aplicados["hasta"]):
        st.warning(warn_limite_rango_lbl)
        return df_resultado_cons

    df_resultado_cons = st.session_state.get("rep_cons_df", pd.DataFrame())
    total_emp = int(st.session_state.get("rep_cons_emp_count", 0) or 0)

    if df_resultado_cons is not None and not df_resultado_cons.empty:
        extra_emp_txt = f"<strong>Empleados:</strong> {total_emp}"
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
        render_bloque_listado_paginado(
            df=df_resultado_cons,
            state_key="rep_cons_page",
            column_config=cols_cons_excel,
            page_size=FILAS_POR_PAGINA,
            etiqueta_total=lbl(lbls, "TOTAL_MARCACIONES"),
            nombre_base_excel=f"{lbl(lbls, 'ARCHIVO_CONSOLIDADO')}_{aplicados['desde']}_{aplicados['hasta']}",
            titulo_hoja_excel=lbl(lbls, "HOJA_CONSOLIDADO"),
            key_prefix_excel="rep_cons_xlsx",
            label_descargar_excel=lbl(lbls, "BTN_DL_CONSOLIDADO"),
            sugerencia_rango=sugerencia_rango_lbl,
            texto_extra_total=extra_emp_txt,
        )
    else:
        st.info(lbl(lbls, "SIN_RESULTADOS_CONSOLIDADO"))

    return df_resultado_cons