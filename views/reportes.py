# -*- coding: utf-8 -*-
from datetime import date
from io import BytesIO
import math
import pandas as pd
import streamlit as st
from services.asistente_ollama import render_asistente_ollama
from excel_engine import generar_excel_reporte_df
from db import get_conn
from reporterrhh import render as render_reporte_rrhh

PAGE_SIZE = 20
MAX_DIAS_RANGO = 31

ETIQUETAS_UNIVERSALES = {
    "ARCHIVO": "Archivo",
    "CONSULTA": "Consulta",
    "REPORTE": "Reporte",
    "GRABAR": "Grabar",
    "GUARDAR": "Guardar",
    "VISUALIZAR": "Visualizar",
    "VISTA": "Vista",
    "CONSOLIDADO": "Consolidado",
    "TAB_RRHH": "Reporte RRHH",
    "BTN_DL_EMPLEADOS": "Descargar Excel",
    "BTN_DL_MARCACIONES": "Descargar Excel",
    "BTN_DL_CONSOLIDADO": "Descargar Excel",
    "BTN_DL_INCONSISTENCIAS": "Descargar Excel",
    "COL_ENTRADA": "Entrada",
    "COL_SALIDA": "Salida",
    "COL_TOTAL_HORAS": "Total Horas",
    "INCONSISTENCIA_MARCA_UNICA": "Inconsistencia",
    "SUGERENCIA_RANGO_MES": "Se sugiere periodos semanales, quincenales y mensuales siempre que no pase de un mes",
    "WARN_LIMITE_RANGO_MES": "El rango supera un mes (máximo 31 días). Reduzca las fechas a un período semanal, quincenal o mensual.",
    "SIN_RESULTADOS_EMPLEADOS": "No se encontraron empleados para los filtros seleccionados.",
    "SIN_RESULTADOS_MARCACIONES": "No se encontraron marcaciones para los filtros y fechas seleccionados.",
    "SIN_RESULTADOS_CONSOLIDADO": "No se encontraron registros consolidados para los filtros y fechas seleccionados.",
    "SIN_RESULTADOS_INCIDENCIAS": "No se encontraron inconsistencias ni ausencias para los filtros y fechas seleccionados.",
}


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


@st.cache_resource(show_spinner=False)
def _asegurar_indices_reportes() -> bool:
    """Crea una sola vez por arranque los índices clave en PostgreSQL para acelerar consultas y paginación."""
    sentencias_indices = [
        """
        CREATE INDEX IF NOT EXISTS idx_marcaciones_fecha_hora
        ON marcaciones (fecha_hora ASC);
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_marcaciones_sn_fecha_hora
        ON marcaciones (sn_dispositivo, fecha_hora ASC);
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_marcaciones_pin_empleado
        ON marcaciones (pin_empleado);
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_dispositivos_empacadora_rol
        ON dispositivos (empacadora_id, UPPER(TRIM(rol)));
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_empleado_haciendas_emp_pin
        ON empleado_haciendas (empacadora_id, pin_empleado);
        """,
    ]
    conn = get_conn()
    cur = conn.cursor()
    try:
        for ddl in sentencias_indices:
            try:
                cur.execute(ddl)
                conn.commit()
            except Exception:
                conn.rollback()
    finally:
        cur.close()
        conn.close()
    return True


@st.cache_data(ttl=60, show_spinner=False)
def _consultar_df_cacheado(sql: str, params_tuple: tuple | None) -> pd.DataFrame:
    """Ejecuta una consulta de lectura contra la base de datos SQL del sistema y la cachea brevemente."""
    return run_query(sql, params_tuple if params_tuple else None, fetch=True)


def _registrar_area_en_mapa(
    mapa_hac: dict[int, set[str]],
    todas_set: set[str],
    emp_id_raw,
    area_raw,
    excluidos_upper: set[str] | None = None,
) -> None:
    area_limpia = " ".join(str(area_raw or "").strip().upper().split())
    if not area_limpia:
        return
    if excluidos_upper and area_limpia in excluidos_upper:
        return
    todas_set.add(area_limpia)
    if emp_id_raw is not None and not pd.isna(emp_id_raw):
        try:
            mapa_hac.setdefault(int(emp_id_raw), set()).add(area_limpia)
        except (TypeError, ValueError):
            pass


@st.cache_data(ttl=60, show_spinner=False)
def _cargar_catalogos_reportes() -> dict:
    """Carga empresas, haciendas, áreas, departamentos, etiquetas y tipos de incidencia desde la BD."""
    df_companias = run_query(
        """
        SELECT id, nombre
        FROM companias
        WHERE activa = TRUE
        ORDER BY nombre ASC;
        """,
        fetch=True,
    )

    df_haciendas = run_query(
        """
        SELECT e.id, e.compania_id, e.codigo, e.nombre, c.nombre AS compania
        FROM empacadoras e
        JOIN companias c ON e.compania_id = c.id
        WHERE e.activa = TRUE
        ORDER BY c.nombre ASC, e.codigo ASC;
        """,
        fetch=True,
    )

    excluidos_areas: set[str] = set()
    etiquetas_sistema: dict[str, str] = {}
    tipos_incidencia: list[dict] = []

    try:
        df_cfg_excl = run_query(
            """
            SELECT UPPER(TRIM(codigo)) AS codigo, UPPER(TRIM(valor)) AS valor
            FROM configuracion_reportes
            WHERE activo = TRUE AND categoria = 'AREA_EXCLUIDA';
            """,
            fetch=True,
        )
        if not df_cfg_excl.empty:
            for _, r in df_cfg_excl.iterrows():
                val = str(r.get("valor") or "").strip().upper()
                if val:
                    excluidos_areas.add(val)
    except Exception:
        pass

    try:
        df_cfg_lbl = run_query(
            """
            SELECT codigo, valor
            FROM configuracion_reportes
            WHERE activo = TRUE AND categoria = 'ETIQUETA_UI';
            """,
            fetch=True,
        )
        if not df_cfg_lbl.empty:
            for _, r in df_cfg_lbl.iterrows():
                cod = str(r.get("codigo") or "").strip()
                val = str(r.get("valor") or "").strip()
                if cod and val:
                    etiquetas_sistema[cod] = val
    except Exception:
        pass

    try:
        df_inc_cat = run_query(
            """
            SELECT codigo, nombre, orden
            FROM tipos_incidencia
            WHERE activo = TRUE
            ORDER BY COALESCE(orden, 999) ASC, nombre ASC;
            """,
            fetch=True,
        )
        if not df_inc_cat.empty:
            for _, r in df_inc_cat.iterrows():
                tipos_incidencia.append({
                    "codigo": str(r.get("codigo") or "").strip(),
                    "nombre": str(r.get("nombre") or "").strip(),
                })
    except Exception:
        pass

    mapa_hac: dict[int, set[str]] = {}
    todas_set: set[str] = set()

    for tabla, col_area in (
        ("dispositivos", "rol"),
        ("empleado_haciendas", "area_autorizada"),
    ):
        try:
            df_t = run_query(
                f"""
                SELECT empacadora_id, UPPER(TRIM({col_area})) AS area
                FROM {tabla}
                WHERE {col_area} IS NOT NULL
                  AND TRIM({col_area}) <> '';
                """,
                fetch=True,
            )
            if not df_t.empty:
                for _, r in df_t.iterrows():
                    _registrar_area_en_mapa(
                        mapa_hac,
                        todas_set,
                        r.get("empacadora_id"),
                        r.get("area"),
                        excluidos_areas,
                    )
        except Exception:
            pass

    try:
        df_ab = run_query(
            """
            SELECT empacadora_id, UPPER(TRIM(nombre)) AS area
            FROM areas_biometricos
            WHERE COALESCE(activa, TRUE) = TRUE
              AND nombre IS NOT NULL
              AND TRIM(nombre) <> '';
            """,
            fetch=True,
        )
        if not df_ab.empty:
            for _, r in df_ab.iterrows():
                _registrar_area_en_mapa(
                    mapa_hac,
                    todas_set,
                    r.get("empacadora_id"),
                    r.get("area"),
                    excluidos_areas,
                )
    except Exception:
        try:
            df_ab_sin_hac = run_query(
                """
                SELECT UPPER(TRIM(nombre)) AS area
                FROM areas_biometricos
                WHERE COALESCE(activa, TRUE) = TRUE
                  AND nombre IS NOT NULL
                  AND TRIM(nombre) <> '';
                """,
                fetch=True,
            )
            if not df_ab_sin_hac.empty:
                for ar in df_ab_sin_hac["area"].dropna().astype(str):
                    _registrar_area_en_mapa(mapa_hac, todas_set, None, ar, excluidos_areas)
        except Exception:
            pass

    df_departamentos = run_query(
        """
        SELECT DISTINCT TRIM(nombre) AS departamento
        FROM departamentos
        WHERE activo = TRUE AND nombre IS NOT NULL AND TRIM(nombre) <> ''
        ORDER BY departamento ASC;
        """,
        fetch=True,
    )
    departamentos_disponibles = (
        df_departamentos["departamento"].tolist() if not df_departamentos.empty else []
    )

    return {
        "companias": df_companias,
        "haciendas": df_haciendas,
        "mapa_areas_hac": {k: sorted(v) for k, v in mapa_hac.items()},
        "areas_fisicas": sorted(todas_set),
        "departamentos": departamentos_disponibles,
        "excluidos_areas": excluidos_areas,
        "etiquetas": etiquetas_sistema,
        "tipos_incidencia": tipos_incidencia,
    }


def _lbl(etiquetas: dict[str, str], codigo: str) -> str:
    val = etiquetas.get(codigo)
    if val:
        return val
    if codigo in ETIQUETAS_UNIVERSALES:
        return ETIQUETAS_UNIVERSALES[codigo]
    limpio = codigo
    for prefijo in ("FILTRO_", "COL_", "BTN_", "ARCHIVO_", "HOJA_", "TAB_", "TOTAL_", "WARN_", "SIN_", "AYUDA_"):
        if limpio.startswith(prefijo):
            limpio = limpio[len(prefijo):]
            break
    return limpio.replace("_", " ").capitalize()


def _rango_excede_limite(f_desde: date, f_hasta: date, max_dias: int = MAX_DIAS_RANGO) -> bool:
    if f_desde is None or f_hasta is None or f_desde > f_hasta:
        return False
    return (f_hasta - f_desde).days > max_dias


def _formatear_horas_minutos(delta_td, texto_inconsistencia: str) -> str:
    if delta_td is None or pd.isna(delta_td):
        return texto_inconsistencia
    total_segundos = int(delta_td.total_seconds())
    if total_segundos < 0:
        return texto_inconsistencia
    total_minutos = total_segundos // 60
    horas = total_minutos // 60
    minutos = total_minutos % 60
    return f"{horas:02d}:{minutos:02d}"


@st.cache_data(ttl=60, show_spinner=False)
def _enriquecer_marcaciones_entrada_salida(df_marc: pd.DataFrame) -> pd.DataFrame:
    """Agrega columnas entrada y salida (primera y última fecha-hora del día por colaborador) conservando el orden."""
    if df_marc is None or df_marc.empty:
        return pd.DataFrame()

    m = df_marc.copy().reset_index(drop=True)
    dt_serie = pd.to_datetime(m["fecha_hora"], errors="coerce")
    pin_clave = m["cedula"].fillna("").astype(str).str.strip()
    fecha_dia = dt_serie.dt.strftime("%Y-%m-%d").fillna("")
    fh_fmt = dt_serie.dt.strftime("%Y-%m-%d %H:%M:%S").where(
        dt_serie.notna(),
        m["fecha_hora"].astype(str),
    )

    aux = pd.DataFrame({
        "pin_clave": pin_clave,
        "fecha_dia": fecha_dia,
        "dt_val": dt_serie,
        "fh_fmt": fh_fmt,
    })

    extremos: dict[tuple[str, str], tuple[str, str]] = {}
    for (pin_c, f_dia), grp in aux.groupby(["pin_clave", "fecha_dia"], sort=False):
        valores_ordenados = grp.sort_values("dt_val", na_position="last")["fh_fmt"].tolist()
        if len(valores_ordenados) <= 1:
            extremos[(pin_c, f_dia)] = (valores_ordenados[0] if valores_ordenados else "", "")
        else:
            extremos[(pin_c, f_dia)] = (valores_ordenados[0], valores_ordenados[-1])

    claves_fila = list(zip(pin_clave.tolist(), fecha_dia.tolist()))
    m["entrada"] = [extremos.get(k, ("", ""))[0] for k in claves_fila]
    m["salida"] = [extremos.get(k, ("", ""))[1] for k in claves_fila]
    return m


def _preparar_df_para_excel(df: pd.DataFrame, column_labels: dict) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()

    cols_existentes = [c for c in column_labels.keys() if c in df.columns]
    df_limpio = df[cols_existentes].copy().reset_index(drop=True)

    for col in df_limpio.columns:
        if pd.api.types.is_datetime64_any_dtype(df_limpio[col]):
            df_limpio[col] = df_limpio[col].dt.strftime("%Y-%m-%d %H:%M:%S").fillna("")
        elif pd.api.types.is_bool_dtype(df_limpio[col]):
            df_limpio[col] = df_limpio[col].fillna(False)
        elif pd.api.types.is_numeric_dtype(df_limpio[col]):
            df_limpio[col] = df_limpio[col].fillna(0)
        else:
            df_limpio[col] = (
                df_limpio[col]
                .where(df_limpio[col].notna(), "")
                .astype(str)
                .str.replace(r"[\r\n]+", " ", regex=True)
                .str.strip()
            )

    return df_limpio.rename(columns=column_labels)


def _selector_empresa(label: str, key: str, df_companias: pd.DataFrame, todas_label: str) -> tuple[str, int | None]:
    if df_companias is None or df_companias.empty:
        return "", None

    opts: dict[str, int | None] = {}
    for _, r in df_companias.iterrows():
        opts[str(r["nombre"])] = int(r["id"])
    opts[todas_label] = None

    labels = list(opts.keys())
    init_key = f"{key}__init"
    if not st.session_state.get(init_key):
        st.session_state[key] = labels[0]
        st.session_state[init_key] = True
    elif st.session_state.get(key) not in opts:
        st.session_state[key] = labels[0]

    sel_lbl = st.selectbox(label, labels, key=key)
    return sel_lbl, opts[sel_lbl]


def _selector_hacienda(
    label: str,
    key: str,
    df_haciendas: pd.DataFrame,
    todas_label: str,
    comp_id: int | None = None,
) -> tuple[str, int | None]:
    df_h = df_haciendas
    if comp_id is not None and df_h is not None and not df_h.empty:
        df_h = df_h[df_h["compania_id"] == int(comp_id)]

    if df_h is None or df_h.empty:
        return "", None

    opts: dict[str, int | None] = {}
    for _, r in df_h.iterrows():
        opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
    opts[todas_label] = None

    labels = list(opts.keys())
    init_key = f"{key}__init"
    comp_prev_key = f"{key}__comp_prev"

    if not st.session_state.get(init_key):
        st.session_state[key] = labels[0]
        st.session_state[comp_prev_key] = comp_id
        st.session_state[init_key] = True
    else:
        if st.session_state.get(comp_prev_key) != comp_id:
            st.session_state[comp_prev_key] = comp_id
            st.session_state[key] = labels[0]
        elif st.session_state.get(key) not in opts:
            st.session_state[key] = labels[0]

    sel_lbl = st.selectbox(label, labels, key=key)
    return sel_lbl, opts[sel_lbl]


def _selector_area_hacienda(
    label: str,
    key: str,
    hac_id: int | None,
    mapa_areas_hac: dict[int, list[str]],
    todas_areas_global: list[str],
    todas_areas_label: str,
) -> str:
    if hac_id is None:
        areas_disponibles = list(todas_areas_global or [])
    else:
        areas_disponibles = list(mapa_areas_hac.get(int(hac_id), []))

    opciones = (areas_disponibles + [todas_areas_label]) if areas_disponibles else [todas_areas_label]

    init_key = f"{key}__init"
    hac_prev_key = f"{key}__hac_prev"

    if not st.session_state.get(init_key):
        st.session_state[key] = opciones[0]
        st.session_state[hac_prev_key] = hac_id
        st.session_state[init_key] = True
    else:
        if st.session_state.get(hac_prev_key) != hac_id:
            st.session_state[hac_prev_key] = hac_id
            st.session_state[key] = opciones[0]
        elif st.session_state.get(key) not in opciones:
            st.session_state[key] = opciones[0]

    return st.selectbox(label, opciones, key=key)


def _render_descarga_excel_directa(
    df_export: pd.DataFrame,
    nombre_base: str,
    titulo_hoja: str,
    column_labels: dict,
    key_prefix: str,
    label_descargar: str,
    label_total: str = "",
    sugerencia_rango: str = "",
):
    if df_export is None or df_export.empty:
        return

    df_para_xlsx = _preparar_df_para_excel(df_export, column_labels)
    if df_para_xlsx.empty:
        return

    firma_actual = (
        nombre_base,
        titulo_hoja,
        len(df_para_xlsx),
        tuple(df_para_xlsx.columns),
        tuple(df_para_xlsx.iloc[0].tolist()),
        tuple(df_para_xlsx.iloc[-1].tolist()),
    )
    cache_key = f"excel_directo_{key_prefix}"
    guardado = st.session_state.get(cache_key)

    if not guardado or guardado.get("firma") != firma_actual:
        labels_ya_aplicados = {col: col for col in df_para_xlsx.columns}
        excel_buf, excel_name = generar_excel_reporte_df(
            df_para_xlsx,
            nombre_base=nombre_base,
            titulo_hoja=titulo_hoja,
            column_labels=labels_ya_aplicados,
        )
        raw_bytes = excel_buf.getvalue() if hasattr(excel_buf, "getvalue") else bytes(excel_buf)
        guardado = {
            "firma": firma_actual,
            "bytes": raw_bytes,
            "filename": excel_name,
        }
        st.session_state[cache_key] = guardado

    total_filas = len(df_para_xlsx)
    if label_total or sugerencia_rango:
        c_btn, c_info, _ = st.columns([1.25, 3.35, 1.4])
        with c_btn:
            st.download_button(
                label=label_descargar,
                data=BytesIO(guardado["bytes"]),
                file_name=guardado["filename"],
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"dl_{key_prefix}",
                use_container_width=True,
            )
        with c_info:
            partes = []
            if label_total:
                partes.append(f"<strong>{label_total}:</strong> {total_filas}")
            if sugerencia_rango:
                partes.append(f"<span style='color:#475569;'>{sugerencia_rango}</span>")
            st.markdown(
                f"<div style='padding-top:6px; font-size:0.82rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;'>"
                f"{' &nbsp;|&nbsp; '.join(partes)}</div>",
                unsafe_allow_html=True,
            )
    else:
        c_btn, _ = st.columns([1.25, 4.75])
        with c_btn:
            st.download_button(
                label=label_descargar,
                data=BytesIO(guardado["bytes"]),
                file_name=guardado["filename"],
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"dl_{key_prefix}",
                use_container_width=True,
            )


def _render_paginacion(
    df: pd.DataFrame,
    state_key: str,
    column_config: dict | None = None,
    page_size: int = PAGE_SIZE,
    etiqueta_total: str = "",
):
    total_filas = len(df)
    if total_filas == 0:
        return

    total_paginas = max(1, math.ceil(total_filas / page_size))
    if state_key not in st.session_state:
        st.session_state[state_key] = 1

    if st.session_state[state_key] > total_paginas:
        st.session_state[state_key] = total_paginas
    if st.session_state[state_key] < 1:
        st.session_state[state_key] = 1

    pagina_actual = st.session_state[state_key]
    inicio = (pagina_actual - 1) * page_size
    fin = inicio + page_size

    st.dataframe(
        df.iloc[inicio:fin],
        use_container_width=True,
        hide_index=True,
        column_config=column_config,
    )

    c_prev, c_info, c_next, c_total, _ = st.columns([0.42, 1.85, 0.42, 1.55, 1.76])
    with c_prev:
        if st.button("◀", key=f"{state_key}_prev", disabled=(pagina_actual <= 1), use_container_width=True):
            st.session_state[state_key] = pagina_actual - 1
            st.rerun()
    with c_info:
        st.markdown(
            f"<div style='padding-top:6px; font-size:0.82rem; color:#475569;'>"
            f"{inicio + 1}–{min(fin, total_filas)} / {total_filas} | {pagina_actual} / {total_paginas}</div>",
            unsafe_allow_html=True,
        )
    with c_next:
        if st.button("▶", key=f"{state_key}_next", disabled=(pagina_actual >= total_paginas), use_container_width=True):
            st.session_state[state_key] = pagina_actual + 1
            st.rerun()
    with c_total:
        txt_tot = f"<strong>{etiqueta_total}:</strong> {total_filas}" if etiqueta_total else f"<strong>{total_filas}</strong>"
        st.markdown(
            f"<div style='padding-top:6px; font-size:0.82rem;'>{txt_tot}</div>",
            unsafe_allow_html=True,
        )


@st.cache_data(ttl=60, show_spinner=False)
def _preparar_consolidado_empleados(
    df_marc: pd.DataFrame,
    sin_area_lbl: str,
    sin_emp_lbl: str,
    texto_inconsistencia: str = "Inconsistencia",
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

        filas_resumen_emp: list[dict] = []
        for (area_nom, fecha_dia), sub_df in emp_df.groupby(["area_grp", "fecha_str"], sort=False):
            marcas_validas = sub_df["fecha_hora_dt"].dropna().sort_values()
            cant_marcas = len(sub_df)
            hacienda_val = (
                str(sub_df["hacienda_limpia"].loc[sub_df["hacienda_limpia"] != ""].iloc[0])
                if not sub_df["hacienda_limpia"].loc[sub_df["hacienda_limpia"] != ""].empty
                else ""
            )

            if cant_marcas <= 1 or len(marcas_validas) <= 1:
                hora_entrada = (
                    marcas_validas.iloc[0].strftime("%H:%M:%S")
                    if len(marcas_validas) == 1
                    else ""
                )
                hora_salida = ""
                total_horas_txt = texto_inconsistencia
            else:
                primera_dt = marcas_validas.iloc[0]
                ultima_dt = marcas_validas.iloc[-1]
                hora_entrada = primera_dt.strftime("%H:%M:%S")
                hora_salida = ultima_dt.strftime("%H:%M:%S")
                total_horas_txt = _formatear_horas_minutos(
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


def _render_consolidado_por_empleado(
    grupos_empleados: list[dict],
    cols_cfg_detalle: dict,
    state_key: str = "rep_cons_page",
    page_size: int = PAGE_SIZE,
):
    total_emps = len(grupos_empleados)
    if total_emps == 0:
        return

    total_paginas = max(1, math.ceil(total_emps / page_size))
    if state_key not in st.session_state:
        st.session_state[state_key] = 1

    if st.session_state[state_key] > total_paginas:
        st.session_state[state_key] = total_paginas
    if st.session_state[state_key] < 1:
        st.session_state[state_key] = 1

    pagina_actual = st.session_state[state_key]
    inicio = (pagina_actual - 1) * page_size
    fin = inicio + page_size

    for emp in grupos_empleados[inicio:fin]:
        titulo_emp = f"**{emp['nombre']}** — `{emp['pin']}` | **{emp['total_dias']}**"
        with st.expander(titulo_emp, expanded=True):
            partes_sub = [p.strip() for p in (emp["departamento"], emp["cargo"]) if p and p.strip()]
            if partes_sub:
                st.caption(" • ".join(partes_sub))
            st.dataframe(
                emp["df_dias"],
                use_container_width=True,
                hide_index=True,
                column_config=cols_cfg_detalle,
            )

    c_prev, c_info, c_next, c_total, _ = st.columns([0.42, 1.85, 0.42, 1.55, 1.76])
    with c_prev:
        if st.button("◀", key=f"{state_key}_prev", disabled=(pagina_actual <= 1), use_container_width=True):
            st.session_state[state_key] = pagina_actual - 1
            st.rerun()
    with c_info:
        st.markdown(
            f"<div style='padding-top:6px; font-size:0.82rem; color:#475569;'>"
            f"{inicio + 1}–{min(fin, total_emps)} / {total_emps} | {pagina_actual} / {total_paginas}</div>",
            unsafe_allow_html=True,
        )
    with c_next:
        if st.button("▶", key=f"{state_key}_next", disabled=(pagina_actual >= total_paginas), use_container_width=True):
            st.session_state[state_key] = pagina_actual + 1
            st.rerun()
    with c_total:
        st.markdown(
            f"<div style='padding-top:6px; font-size:0.82rem;'><strong>{total_emps}</strong></div>",
            unsafe_allow_html=True,
        )


def _construir_sql_empleados(
    comp_id: int | None,
    hac_id: int | None,
    area_filtro: str | None,
    todas_areas_label: str,
    departamento: str,
    todos_deptos_label: str,
    cedula_pin: str,
) -> tuple[str, tuple]:
    """Filtra empleados estrictamente por sus asignaciones vigentes en empleado_haciendas."""
    sql = """
        SELECT
            emp.pin AS cedula,
            emp.nombres,
            COALESCE(
                STRING_AGG(DISTINCT CONCAT('[', e_hac.codigo, '] ', e_hac.nombre), ', '),
                ''
            ) AS haciendas_autorizadas,
            COALESCE(
                STRING_AGG(DISTINCT NULLIF(UPPER(TRIM(eh.area_autorizada)), ''), ', '),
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
        conds.append("UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)")
        params.append(str(departamento))

    if cedula_pin and cedula_pin.strip():
        termino = f"%{cedula_pin.strip()}%"
        conds.append("""
            (
                TRIM(COALESCE(emp.pin, '')) ILIKE %s::text
                OR TRIM(COALESCE(emp.cedula, '')) ILIKE %s::text
            )
        """)
        params.extend([termino, termino])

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
        ORDER BY emp.nombres ASC;
    """
    return sql, tuple(params)


def _construir_sql_marcaciones(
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
    """
    Consulta marcaciones en orden cronológico ascendente filtrando por asignación vigente en
    empleado_haciendas para empleados registrados (y por dispositivo cuando el PIN no existe).
    """
    sql = """
        SELECT
            m.fecha_hora,
            m.pin_empleado AS cedula,
            COALESCE(e.nombres, '') AS empleado,
            COALESCE(emp.nombre, '') AS hacienda_ubicacion,
            COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), '') AS area_biometrico,
            COALESCE(dept.nombre, '') AS departamento,
            COALESCE(cg.nombre, '') AS cargo
        FROM marcaciones m
        LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
        LEFT JOIN departamentos dept ON e.departamento_id = dept.id
        LEFT JOIN cargos cg ON e.cargo_id = cg.id
        LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
        LEFT JOIN empacadoras emp ON COALESCE(d.empacadora_id, e.empacadora_id) = emp.id
    """
    conds = [
        "m.fecha_hora >= (%s::date)::timestamp",
        "m.fecha_hora < ((%s::date + interval '1 day'))::timestamp",
    ]
    params: list = [f_desde, f_hasta]

    if hac_id is not None:
        conds.append("""
            (
                (e.pin IS NOT NULL AND EXISTS (
                    SELECT 1
                    FROM empleado_haciendas eh_f
                    WHERE eh_f.pin_empleado = e.pin
                      AND eh_f.empacadora_id = %s::int
                ))
                OR (e.pin IS NULL AND d.empacadora_id = %s::int)
            )
        """)
        params.extend([int(hac_id), int(hac_id)])

    if area_filtro and area_filtro != todas_areas_label:
        if hac_id is not None:
            conds.append("""
                (
                    (e.pin IS NOT NULL AND EXISTS (
                        SELECT 1
                        FROM empleado_haciendas eh_a
                        WHERE eh_a.pin_empleado = e.pin
                          AND eh_a.empacadora_id = %s::int
                          AND UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                    ))
                    OR (e.pin IS NULL AND d.empacadora_id = %s::int AND UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text)))
                )
            """)
            params.extend([int(hac_id), str(area_filtro), int(hac_id), str(area_filtro)])
        else:
            conds.append("""
                (
                    (e.pin IS NOT NULL AND EXISTS (
                        SELECT 1
                        FROM empleado_haciendas eh_a
                        WHERE eh_a.pin_empleado = e.pin
                          AND UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                    ))
                    OR (e.pin IS NULL AND UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text)))
                )
            """)
            params.extend([str(area_filtro), str(area_filtro)])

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

    if departamento and departamento != todos_deptos_label:
        conds.append("UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)")
        params.append(str(departamento))

    sql += " WHERE " + " AND ".join(conds)
    dir_ord = "DESC" if str(orden).upper() == "DESC" else "ASC"
    sql += f" ORDER BY m.fecha_hora {dir_ord}, m.pin_empleado ASC;"
    return sql, tuple(params)


def construir_sql_inconsistencias(
    hac_id=None,
    area_filtro=None,
    todas_areas_label="",
    tipo_inc_codigo=None,
    excluidos_areas=None,
):
    """Audita inconsistencias (PIN desconocido, marca en área no autorizada, marca impar) y ausencias."""
    excl_list = sorted(excluidos_areas) if excluidos_areas else []
    filtros_inc_marcas = [
        "(sin_registro_maestro OR tiene_marca_no_autorizada OR MOD(total_marcas, 2) <> 0)"
    ]
    params_inc_marcas = []

    if hac_id is not None:
        filtros_inc_marcas.append("hacienda_id = %s::int")
        params_inc_marcas.append(int(hac_id))

    if area_filtro and area_filtro != todas_areas_label:
        filtros_inc_marcas.append("UPPER(TRIM(area)) = UPPER(TRIM(%s::text))")
        params_inc_marcas.append(str(area_filtro))

    if tipo_inc_codigo == "PIN_DESCONOCIDO":
        filtros_inc_marcas.append("sin_registro_maestro = TRUE")
    elif tipo_inc_codigo == "AREA_NO_AUTORIZADA":
        filtros_inc_marcas.append("(sin_registro_maestro = FALSE AND tiene_marca_no_autorizada = TRUE)")
    elif tipo_inc_codigo == "MARCA_IMPAR":
        filtros_inc_marcas.append("(sin_registro_maestro = FALSE AND MOD(total_marcas, 2) <> 0)")

    filtros_ausencias = ["e.activo = TRUE"]
    params_ausencias = []

    if hac_id is not None:
        filtros_ausencias.append("eh.empacadora_id = %s::int")
        params_ausencias.append(int(hac_id))

    if area_filtro and area_filtro != todas_areas_label:
        filtros_ausencias.append("UPPER(TRIM(COALESCE(eh.area_autorizada, ''))) = UPPER(TRIM(%s::text))")
        params_ausencias.append(str(area_filtro))

    incluir_marcas = tipo_inc_codigo in (
        None,
        "",
        "TODAS",
        "PIN_DESCONOCIDO",
        "AREA_NO_AUTORIZADA",
        "MARCA_IMPAR",
    )
    incluir_ausencias = tipo_inc_codigo in (
        None,
        "",
        "TODAS",
        "ACTIVO_SIN_MARCA",
    )

    uniones = []
    params_finales = []

    if incluir_marcas:
        uniones.append(f"""
            SELECT
                fecha,
                pin,
                colaborador,
                hacienda,
                area,
                departamento,
                cargo,
                total_marcas,
                primera_marca::text AS primera_marca,
                ultima_marca::text AS ultima_marca,
                gracia_entrada_min,
                gracia_salida_min,
                codigo_incidencia
            FROM marcas_por_dia
            WHERE {" AND ".join(filtros_inc_marcas)}
        """)
        params_finales.extend(params_inc_marcas)

    if incluir_ausencias:
        uniones.append(f"""
            SELECT
                f.fecha,
                e.pin,
                e.nombres AS colaborador,
                emp.nombre AS hacienda,
                COALESCE(eh.area_autorizada, '') AS area,
                COALESCE(dept.nombre, '') AS departamento,
                COALESCE(cg.nombre, '') AS cargo,
                0::bigint AS total_marcas,
                NULL::text AS primera_marca,
                NULL::text AS ultima_marca,
                COALESCE(reg.tolerancia_entrada_min, 0) AS gracia_entrada_min,
                COALESCE(reg.tolerancia_salida_min, 0) AS gracia_salida_min,
                'ACTIVO_SIN_MARCA'::text AS codigo_incidencia
            FROM fechas f
            CROSS JOIN empleados e
            JOIN empleado_haciendas eh
                ON e.pin = eh.pin_empleado
            JOIN empacadoras emp
                ON eh.empacadora_id = emp.id
            LEFT JOIN departamentos dept
                ON e.departamento_id = dept.id
            LEFT JOIN cargos cg
                ON e.cargo_id = cg.id
            LEFT JOIN LATERAL (
                SELECT rj.tolerancia_entrada_min, rj.tolerancia_salida_min
                FROM rrhh_asignaciones asig
                LEFT JOIN rrhh_turnos tur ON asig.turno_id = tur.id
                LEFT JOIN rrhh_reglas_jornada rj
                    ON COALESCE(asig.regla_id, tur.regla_id) = rj.id
                WHERE asig.activo = TRUE
                  AND f.fecha >= asig.vigente_desde
                  AND (asig.vigente_hasta IS NULL OR f.fecha <= asig.vigente_hasta)
                  AND (
                      (asig.ambito = 'EMPLEADO' AND asig.pin_empleado = e.pin)
                      OR (asig.ambito = 'CARGO' AND asig.cargo_id = e.cargo_id)
                      OR (asig.ambito = 'DEPARTAMENTO' AND asig.departamento_id = e.departamento_id)
                  )
                ORDER BY
                    CASE asig.ambito
                        WHEN 'EMPLEADO' THEN 1
                        WHEN 'CARGO' THEN 2
                        WHEN 'DEPARTAMENTO' THEN 3
                        ELSE 9
                    END ASC,
                    asig.prioridad ASC,
                    asig.id DESC
                LIMIT 1
            ) reg ON TRUE
            WHERE {" AND ".join(filtros_ausencias)}
              AND NOT EXISTS (
                  SELECT 1
                  FROM marcaciones m
                  WHERE m.fecha_hora >= f.fecha::timestamp
                    AND m.fecha_hora < (f.fecha + interval '1 day')::timestamp
                    AND fn_resolver_empleado_pin(m.pin_empleado) = e.pin
              )
        """)
        params_finales.extend(params_ausencias)

    if not uniones:
        return None, []

    cond_excl_sql = ""
    if excl_list:
        placeholders = ", ".join(["UPPER(TRIM(%s::text))"] * len(excl_list))
        cond_excl_sql = f" AND UPPER(TRIM(COALESCE(eh_ok.area_autorizada, ''))) NOT IN ({placeholders})"

    sql = f"""
        WITH fechas AS (
            SELECT generate_series(%s::date, %s::date, interval '1 day')::date AS fecha
        ),
        marcas_por_dia AS (
            SELECT
                m.fecha_hora::date AS fecha,
                COALESCE(e.pin, m.pin_empleado) AS pin,
                COALESCE(e.nombres, '') AS colaborador,
                COALESCE(emp.nombre, '') AS hacienda,
                COALESCE(d.empacadora_id, e.empacadora_id) AS hacienda_id,
                COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), '') AS area,
                COALESCE(dept.nombre, '') AS departamento,
                COALESCE(cg.nombre, '') AS cargo,
                COUNT(*) AS total_marcas,
                MIN(m.fecha_hora) AS primera_marca,
                MAX(m.fecha_hora) AS ultima_marca,
                COALESCE(reg.tolerancia_entrada_min, 0) AS gracia_entrada_min,
                COALESCE(reg.tolerancia_salida_min, 0) AS gracia_salida_min,
                (e.pin IS NULL) AS sin_registro_maestro,
                BOOL_OR(
                    e.pin IS NOT NULL
                    AND d.sn IS NOT NULL
                    AND NOT EXISTS (
                        SELECT 1
                        FROM empleado_haciendas eh_ok
                        WHERE eh_ok.pin_empleado = e.pin
                          AND eh_ok.empacadora_id = d.empacadora_id
                          AND UPPER(TRIM(COALESCE(eh_ok.area_autorizada, ''))) = UPPER(TRIM(COALESCE(d.rol, '')))
                          {cond_excl_sql}
                    )
                ) AS tiene_marca_no_autorizada,
                CASE
                    WHEN e.pin IS NULL THEN 'PIN_DESCONOCIDO'
                    WHEN BOOL_OR(
                        e.pin IS NOT NULL
                        AND d.sn IS NOT NULL
                        AND NOT EXISTS (
                            SELECT 1
                            FROM empleado_haciendas eh_ok
                            WHERE eh_ok.pin_empleado = e.pin
                              AND eh_ok.empacadora_id = d.empacadora_id
                              AND UPPER(TRIM(COALESCE(eh_ok.area_autorizada, ''))) = UPPER(TRIM(COALESCE(d.rol, '')))
                              {cond_excl_sql}
                        )
                    ) AND MOD(COUNT(*), 2) <> 0 THEN 'AREA_NO_AUTORIZADA+MARCA_IMPAR'
                    WHEN BOOL_OR(
                        e.pin IS NOT NULL
                        AND d.sn IS NOT NULL
                        AND NOT EXISTS (
                            SELECT 1
                            FROM empleado_haciendas eh_ok
                            WHERE eh_ok.pin_empleado = e.pin
                              AND eh_ok.empacadora_id = d.empacadora_id
                              AND UPPER(TRIM(COALESCE(eh_ok.area_autorizada, ''))) = UPPER(TRIM(COALESCE(d.rol, '')))
                              {cond_excl_sql}
                        )
                    ) THEN 'AREA_NO_AUTORIZADA'
                    ELSE 'MARCA_IMPAR'
                END AS codigo_incidencia
            FROM marcaciones m
            LEFT JOIN empleados e
                ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
            LEFT JOIN departamentos dept
                ON e.departamento_id = dept.id
            LEFT JOIN cargos cg
                ON e.cargo_id = cg.id
            LEFT JOIN dispositivos d
                ON m.sn_dispositivo = d.sn
            LEFT JOIN empacadoras emp
                ON COALESCE(d.empacadora_id, e.empacadora_id) = emp.id
            LEFT JOIN LATERAL (
                SELECT rj.tolerancia_entrada_min, rj.tolerancia_salida_min
                FROM rrhh_asignaciones asig
                LEFT JOIN rrhh_turnos tur ON asig.turno_id = tur.id
                LEFT JOIN rrhh_reglas_jornada rj
                    ON COALESCE(asig.regla_id, tur.regla_id) = rj.id
                WHERE e.pin IS NOT NULL
                  AND asig.activo = TRUE
                  AND m.fecha_hora::date >= asig.vigente_desde
                  AND (asig.vigente_hasta IS NULL OR m.fecha_hora::date <= asig.vigente_hasta)
                  AND (
                      (asig.ambito = 'EMPLEADO' AND asig.pin_empleado = e.pin)
                      OR (asig.ambito = 'CARGO' AND asig.cargo_id = e.cargo_id)
                      OR (asig.ambito = 'DEPARTAMENTO' AND asig.departamento_id = e.departamento_id)
                  )
                ORDER BY
                    CASE asig.ambito
                        WHEN 'EMPLEADO' THEN 1
                        WHEN 'CARGO' THEN 2
                        WHEN 'DEPARTAMENTO' THEN 3
                        ELSE 9
                    END ASC,
                    asig.prioridad ASC,
                    asig.id DESC
                LIMIT 1
            ) reg ON TRUE
            WHERE m.fecha_hora >= (%s::date)::timestamp
              AND m.fecha_hora < ((%s::date + interval '1 day'))::timestamp
            GROUP BY
                m.fecha_hora::date,
                COALESCE(e.pin, m.pin_empleado),
                COALESCE(e.nombres, ''),
                COALESCE(emp.nombre, ''),
                COALESCE(d.empacadora_id, e.empacadora_id),
                COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), ''),
                COALESCE(dept.nombre, ''),
                COALESCE(cg.nombre, ''),
                COALESCE(reg.tolerancia_entrada_min, 0),
                COALESCE(reg.tolerancia_salida_min, 0),
                (e.pin IS NULL)
        )
        SELECT *
        FROM (
            {" UNION ALL ".join(uniones)}
        ) reporte_incidencias
        ORDER BY fecha ASC, codigo_incidencia ASC, colaborador ASC;
    """

    excl_params_x3 = excl_list * 3
    todos_params = [None, None] + excl_params_x3 + [None, None] + params_finales
    return sql, todos_params


def render():
    _asegurar_indices_reportes()

    cat = _cargar_catalogos_reportes()
    df_companias = cat["companias"]
    df_haciendas = cat["haciendas"]
    mapa_areas_hac = cat["mapa_areas_hac"]
    areas_fisicas = cat["areas_fisicas"]
    departamentos_disponibles = cat["departamentos"]
    excluidos_areas = cat["excluidos_areas"]
    lbls = cat["etiquetas"]
    tipos_inc_bd = cat["tipos_incidencia"]

    todas_areas_lbl = _lbl(lbls, "TODAS_AREAS")
    todos_deptos_lbl = _lbl(lbls, "TODOS_DEPTOS")
    sin_area_lbl = _lbl(lbls, "SIN_AREA")
    sin_emp_lbl = _lbl(lbls, "SIN_EMPLEADO")
    btn_buscar_lbl = _lbl(lbls, "BTN_BUSCAR")
    sugerencia_rango_lbl = _lbl(lbls, "SUGERENCIA_RANGO_MES")
    warn_limite_rango_lbl = _lbl(lbls, "WARN_LIMITE_RANGO_MES")
    inconsistencia_marca_lbl = _lbl(lbls, "INCONSISTENCIA_MARCA_UNICA")

    tab_rep_emps, tab_rep_marc, tab_rep_cons, tab_rep_inc, tab_rep_rrhh = st.tabs([
        _lbl(lbls, "TAB_EMPLEADOS"),
        _lbl(lbls, "TAB_MARCACIONES"),
        _lbl(lbls, "TAB_CONSOLIDADO"),
        _lbl(lbls, "TAB_INCONSISTENCIAS"),
        _lbl(lbls, "TAB_RRHH"),
    ])

    # --------------------------------------------------------------------------
    # PESTAÑA 1: EMPLEADOS POR ÁREA / HACIENDA
    # --------------------------------------------------------------------------
    with tab_rep_emps:
        df_resultado_emps = pd.DataFrame()

        if df_haciendas.empty:
            st.caption(_lbl(lbls, "SIN_HACIENDAS"))
        else:
            f_e1, f_e2, f_e3, f_e4, f_e5, f_e_btn = st.columns([1.35, 1.55, 1.25, 1.35, 1.25, 0.95])
            with f_e1:
                sel_comp_lbl, comp_id_filtro = _selector_empresa(
                    _lbl(lbls, "FILTRO_EMPRESA"),
                    key="rep_emp_comp",
                    df_companias=df_companias,
                    todas_label=_lbl(lbls, "TODAS_EMPRESAS"),
                )
            with f_e2:
                sel_hac_lbl, hac_id_filtro = _selector_hacienda(
                    _lbl(lbls, "FILTRO_HACIENDA"),
                    key="rep_emp_hac",
                    df_haciendas=df_haciendas,
                    todas_label=_lbl(lbls, "TODAS_HACIENDAS"),
                    comp_id=comp_id_filtro,
                )
            with f_e3:
                sel_area_emp = _selector_area_hacienda(
                    _lbl(lbls, "FILTRO_AREA"),
                    key="rep_emp_area",
                    hac_id=hac_id_filtro,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                    todas_areas_label=todas_areas_lbl,
                )
            with f_e4:
                depto_opts = [todos_deptos_lbl] + departamentos_disponibles
                sel_depto_emp = st.selectbox(_lbl(lbls, "FILTRO_DEPTO"), depto_opts, key="rep_emp_depto")
            with f_e5:
                busqueda_cedula = st.text_input(
                    _lbl(lbls, "FILTRO_CEDULA"),
                    key="rep_emp_cedula",
                )
            with f_e_btn:
                st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
                btn_buscar_emp = st.button(btn_buscar_lbl, key="btn_rep_emp_buscar", type="primary", use_container_width=True)

            filtros_actuales_emps = {
                "empresa_lbl": sel_comp_lbl,
                "comp_id": comp_id_filtro,
                "hacienda_lbl": sel_hac_lbl,
                "hac_id": hac_id_filtro,
                "area_biometrico": sel_area_emp,
                "departamento": sel_depto_emp,
                "cedula_pin": busqueda_cedula.strip(),
            }
            if "rep_emp_applied" not in st.session_state or btn_buscar_emp:
                if btn_buscar_emp:
                    _consultar_df_cacheado.clear()
                st.session_state["rep_emp_applied"] = filtros_actuales_emps
                st.session_state["rep_emp_page"] = 1

            aplicados_emps = st.session_state["rep_emp_applied"]

            sql_emp, params_emp = _construir_sql_empleados(
                comp_id=aplicados_emps["comp_id"],
                hac_id=aplicados_emps["hac_id"],
                area_filtro=aplicados_emps["area_biometrico"],
                todas_areas_label=todas_areas_lbl,
                departamento=aplicados_emps["departamento"],
                todos_deptos_label=todos_deptos_lbl,
                cedula_pin=aplicados_emps["cedula_pin"],
            )
            df_resultado_emps = _consultar_df_cacheado(sql_emp, params_emp if params_emp else None)

            if not df_resultado_emps.empty:
                cols_emp_cfg = {
                    "cedula": _lbl(lbls, "COL_CEDULA"),
                    "nombres": _lbl(lbls, "COL_NOMBRES"),
                    "haciendas_autorizadas": _lbl(lbls, "COL_HACIENDAS"),
                    "area": _lbl(lbls, "COL_AREA"),
                    "departamento": _lbl(lbls, "COL_DEPTO"),
                    "cargo": _lbl(lbls, "COL_CARGO"),
                    "fecha_contratacion": _lbl(lbls, "COL_FECHA_CONTRATACION"),
                    "activo": _lbl(lbls, "COL_ACTIVO"),
                }
                _render_paginacion(
                    df_resultado_emps,
                    state_key="rep_emp_page",
                    column_config=cols_emp_cfg,
                    page_size=PAGE_SIZE,
                    etiqueta_total=_lbl(lbls, "TOTAL_EMPLEADOS"),
                )
                _render_descarga_excel_directa(
                    df_resultado_emps,
                    nombre_base=_lbl(lbls, "ARCHIVO_EMPLEADOS"),
                    titulo_hoja=_lbl(lbls, "HOJA_EMPLEADOS"),
                    column_labels=cols_emp_cfg,
                    key_prefix="rep_emp_xlsx",
                    label_descargar=_lbl(lbls, "BTN_DL_EMPLEADOS"),
                    label_total=_lbl(lbls, "TOTAL_EMPLEADOS"),
                )
            else:
                st.info(_lbl(lbls, "SIN_RESULTADOS_EMPLEADOS"))

    # --------------------------------------------------------------------------
    # PESTAÑA 2: MARCACIONES (ORDEN ASCENDENTE + ENTRADA / SALIDA DEL DÍA)
    # --------------------------------------------------------------------------
    with tab_rep_marc:
        df_resultado_marc = pd.DataFrame()

        if df_haciendas.empty:
            st.caption(_lbl(lbls, "SIN_HACIENDAS"))
        else:
            f_m1, f_m2, f_m3, f_m4, f_m5, f_m6, f_m_btn = st.columns([1.45, 1.15, 1.05, 1.05, 1.20, 1.10, 0.90])
            with f_m1:
                sel_hac_m_lbl, hac_m_id = _selector_hacienda(
                    _lbl(lbls, "FILTRO_HACIENDA"),
                    key="rep_marc_hac",
                    df_haciendas=df_haciendas,
                    todas_label=_lbl(lbls, "TODAS_HACIENDAS"),
                )
            with f_m2:
                sel_area_m = _selector_area_hacienda(
                    _lbl(lbls, "FILTRO_AREA"),
                    key="rep_marc_area",
                    hac_id=hac_m_id,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                    todas_areas_label=todas_areas_lbl,
                )
            with f_m3:
                f_ini = st.date_input(_lbl(lbls, "FILTRO_FECHA_DESDE"), value=date.today(), key="rep_f_ini")
            with f_m4:
                f_fin = st.date_input(_lbl(lbls, "FILTRO_FECHA_HASTA"), value=date.today(), key="rep_f_fin")
            with f_m5:
                depto_marc_opts = [todos_deptos_lbl] + departamentos_disponibles
                sel_depto_m = st.selectbox(_lbl(lbls, "FILTRO_DEPTO"), depto_marc_opts, key="rep_marc_depto")
            with f_m6:
                filtro_cedula_marc = st.text_input(
                    _lbl(lbls, "FILTRO_CEDULA"),
                    key="rep_marc_cedula",
                )
            with f_m_btn:
                st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
                btn_buscar_marc = st.button(btn_buscar_lbl, key="btn_rep_marc_buscar", type="primary", use_container_width=True)

            filtros_actuales_marc = {
                "desde": f_ini,
                "hasta": f_fin,
                "hacienda_lbl": sel_hac_m_lbl,
                "hac_id": hac_m_id,
                "area_biometrico": sel_area_m,
                "departamento": sel_depto_m,
                "cedula_pin": filtro_cedula_marc.strip(),
            }
            if "rep_marc_applied" not in st.session_state or btn_buscar_marc:
                if btn_buscar_marc:
                    _consultar_df_cacheado.clear()
                st.session_state["rep_marc_applied"] = filtros_actuales_marc
                st.session_state["rep_marc_page"] = 1

            aplicados_marc = st.session_state["rep_marc_applied"]

            if aplicados_marc["desde"] > aplicados_marc["hasta"]:
                st.warning(_lbl(lbls, "WARN_RANGO_FECHAS"))
            elif _rango_excede_limite(aplicados_marc["desde"], aplicados_marc["hasta"]):
                st.warning(warn_limite_rango_lbl)
            else:
                sql_marc, params_m = _construir_sql_marcaciones(
                    f_desde=aplicados_marc["desde"],
                    f_hasta=aplicados_marc["hasta"],
                    hac_id=aplicados_marc["hac_id"],
                    area_filtro=aplicados_marc["area_biometrico"],
                    todas_areas_label=todas_areas_lbl,
                    cedula_pin=aplicados_marc["cedula_pin"],
                    departamento=aplicados_marc["departamento"],
                    todos_deptos_label=todos_deptos_lbl,
                    orden="ASC",
                )
                df_raw_marc = _consultar_df_cacheado(sql_marc, params_m)
                df_resultado_marc = _enriquecer_marcaciones_entrada_salida(df_raw_marc)

                if not df_resultado_marc.empty:
                    cols_marc_cfg = {
                        "fecha_hora": _lbl(lbls, "COL_FECHA_HORA"),
                        "cedula": _lbl(lbls, "COL_CEDULA"),
                        "empleado": _lbl(lbls, "COL_COLABORADOR"),
                        "hacienda_ubicacion": _lbl(lbls, "COL_HACIENDA"),
                        "area_biometrico": _lbl(lbls, "COL_AREA"),
                        "departamento": _lbl(lbls, "COL_DEPTO"),
                        "cargo": _lbl(lbls, "COL_CARGO"),
                        "entrada": _lbl(lbls, "COL_ENTRADA"),
                        "salida": _lbl(lbls, "COL_SALIDA"),
                    }
                    _render_paginacion(
                        df_resultado_marc,
                        state_key="rep_marc_page",
                        column_config=cols_marc_cfg,
                        page_size=PAGE_SIZE,
                        etiqueta_total=_lbl(lbls, "TOTAL_MARCACIONES"),
                    )
                    _render_descarga_excel_directa(
                        df_resultado_marc,
                        nombre_base=f"{_lbl(lbls, 'ARCHIVO_MARCACIONES')}_{aplicados_marc['desde']}_{aplicados_marc['hasta']}",
                        titulo_hoja=_lbl(lbls, "HOJA_MARCACIONES"),
                        column_labels=cols_marc_cfg,
                        key_prefix="rep_marc_xlsx",
                        label_descargar=_lbl(lbls, "BTN_DL_MARCACIONES"),
                        label_total=_lbl(lbls, "TOTAL_MARCACIONES"),
                        sugerencia_rango=sugerencia_rango_lbl,
                    )
                else:
                    st.info(_lbl(lbls, "SIN_RESULTADOS_MARCACIONES"))

    # --------------------------------------------------------------------------
    # PESTAÑA 3: CONSOLIDADO POR EMPLEADO (ENTRADA, SALIDA Y TOTAL HORAS)
    # --------------------------------------------------------------------------
    with tab_rep_cons:
        df_resultado_cons = pd.DataFrame()

        if df_haciendas.empty:
            st.caption(_lbl(lbls, "SIN_HACIENDAS"))
        else:
            f_c1, f_c2, f_c3, f_c4, f_c5, f_c6, f_c_btn = st.columns([1.45, 1.15, 1.05, 1.05, 1.20, 1.10, 0.90])
            with f_c1:
                sel_hac_c_lbl, hac_c_id = _selector_hacienda(
                    _lbl(lbls, "FILTRO_HACIENDA"),
                    key="rep_c_hac",
                    df_haciendas=df_haciendas,
                    todas_label=_lbl(lbls, "TODAS_HACIENDAS"),
                )
            with f_c2:
                sel_c_area = _selector_area_hacienda(
                    _lbl(lbls, "FILTRO_AREA"),
                    key="rep_c_area",
                    hac_id=hac_c_id,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                    todas_areas_label=todas_areas_lbl,
                )
            with f_c3:
                f_c_ini = st.date_input(_lbl(lbls, "FILTRO_FECHA_DESDE"), value=date.today(), key="rep_c_f_ini")
            with f_c4:
                f_c_fin = st.date_input(_lbl(lbls, "FILTRO_FECHA_HASTA"), value=date.today(), key="rep_c_f_fin")
            with f_c5:
                depto_c_opts = [todos_deptos_lbl] + departamentos_disponibles
                sel_depto_c = st.selectbox(_lbl(lbls, "FILTRO_DEPTO"), depto_c_opts, key="rep_c_depto")
            with f_c6:
                filtro_cedula_c = st.text_input(
                    _lbl(lbls, "FILTRO_CEDULA"),
                    key="rep_c_cedula",
                )
            with f_c_btn:
                st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
                btn_buscar_cons = st.button(btn_buscar_lbl, key="btn_rep_cons_buscar", type="primary", use_container_width=True)

            filtros_actuales_cons = {
                "desde": f_c_ini,
                "hasta": f_c_fin,
                "hacienda_lbl": sel_hac_c_lbl,
                "hac_id": hac_c_id,
                "area_biometrico": sel_c_area,
                "departamento": sel_depto_c,
                "cedula_pin": filtro_cedula_c.strip(),
            }
            if "rep_cons_applied" not in st.session_state or btn_buscar_cons:
                if btn_buscar_cons:
                    _consultar_df_cacheado.clear()
                st.session_state["rep_cons_applied"] = filtros_actuales_cons
                st.session_state["rep_cons_page"] = 1

            aplicados_cons = st.session_state["rep_cons_applied"]

            if aplicados_cons["desde"] > aplicados_cons["hasta"]:
                st.warning(_lbl(lbls, "WARN_RANGO_FECHAS"))
            elif _rango_excede_limite(aplicados_cons["desde"], aplicados_cons["hasta"]):
                st.warning(warn_limite_rango_lbl)
            else:
                sql_cons, params_c = _construir_sql_marcaciones(
                    f_desde=aplicados_cons["desde"],
                    f_hasta=aplicados_cons["hasta"],
                    hac_id=aplicados_cons["hac_id"],
                    area_filtro=aplicados_cons["area_biometrico"],
                    todas_areas_label=todas_areas_lbl,
                    cedula_pin=aplicados_cons["cedula_pin"],
                    departamento=aplicados_cons["departamento"],
                    todos_deptos_label=todos_deptos_lbl,
                    orden="ASC",
                )
                df_raw_cons = _consultar_df_cacheado(sql_cons, params_c)

                grupos_emp, df_resultado_cons = _preparar_consolidado_empleados(
                    df_raw_cons,
                    sin_area_lbl=sin_area_lbl,
                    sin_emp_lbl=sin_emp_lbl,
                    texto_inconsistencia=inconsistencia_marca_lbl,
                )

                if grupos_emp:
                    cols_cfg_detalle = {
                        "fecha": _lbl(lbls, "COL_FECHA"),
                        "area_consolidada": _lbl(lbls, "COL_AREA"),
                        "hacienda_ubicacion": _lbl(lbls, "COL_HACIENDA"),
                        "entrada": _lbl(lbls, "COL_ENTRADA"),
                        "salida": _lbl(lbls, "COL_SALIDA"),
                        "total_horas": _lbl(lbls, "COL_TOTAL_HORAS"),
                    }
                    _render_consolidado_por_empleado(
                        grupos_emp,
                        cols_cfg_detalle=cols_cfg_detalle,
                        state_key="rep_cons_page",
                        page_size=PAGE_SIZE,
                    )

                    cols_cons_excel = {
                        "empleado": _lbl(lbls, "COL_NOMBRES"),
                        "cedula": _lbl(lbls, "COL_CEDULA"),
                        "hacienda_ubicacion": _lbl(lbls, "COL_HACIENDA"),
                        "area_consolidada": _lbl(lbls, "COL_AREA"),
                        "departamento": _lbl(lbls, "COL_DEPTO"),
                        "cargo": _lbl(lbls, "COL_CARGO"),
                        "fecha": _lbl(lbls, "COL_FECHA"),
                        "entrada": _lbl(lbls, "COL_ENTRADA"),
                        "salida": _lbl(lbls, "COL_SALIDA"),
                        "total_horas": _lbl(lbls, "COL_TOTAL_HORAS"),
                    }
                    _render_descarga_excel_directa(
                        df_resultado_cons,
                        nombre_base=f"{_lbl(lbls, 'ARCHIVO_CONSOLIDADO')}_{aplicados_cons['desde']}_{aplicados_cons['hasta']}",
                        titulo_hoja=_lbl(lbls, "HOJA_CONSOLIDADO"),
                        column_labels=cols_cons_excel,
                        key_prefix="rep_cons_xlsx",
                        label_descargar=_lbl(lbls, "BTN_DL_CONSOLIDADO"),
                        label_total=_lbl(lbls, "TOTAL_MARCACIONES"),
                        sugerencia_rango=sugerencia_rango_lbl,
                    )
                else:
                    st.info(_lbl(lbls, "SIN_RESULTADOS_CONSOLIDADO"))

    # --------------------------------------------------------------------------
    # PESTAÑA 4: INCONSISTENCIAS, MARCACIONES SIN REGISTRO Y AUSENCIAS
    # --------------------------------------------------------------------------
    with tab_rep_inc:
        df_inc = pd.DataFrame()
        filtros_inc = {}

        if df_haciendas.empty:
            st.caption(_lbl(lbls, "SIN_HACIENDAS"))
        else:
            inc_opts_map: dict[str, str] = {
                _lbl(lbls, "TODAS_INCIDENCIAS"): "TODAS",
            }
            for item in tipos_inc_bd:
                if item["nombre"] and item["codigo"]:
                    inc_opts_map[item["nombre"]] = item["codigo"]

            f_i1, f_i2, f_i3, f_i4, f_i5, f_i_btn = st.columns([1.45, 1.25, 1.05, 1.05, 1.50, 0.90])
            with f_i1:
                sel_hac_i_lbl, hac_i_id = _selector_hacienda(
                    _lbl(lbls, "FILTRO_HACIENDA"),
                    key="rep_inc_hac",
                    df_haciendas=df_haciendas,
                    todas_label=_lbl(lbls, "TODAS_HACIENDAS"),
                )
            with f_i2:
                sel_area_i = _selector_area_hacienda(
                    _lbl(lbls, "FILTRO_AREA"),
                    key="rep_inc_area",
                    hac_id=hac_i_id,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                    todas_areas_label=todas_areas_lbl,
                )
            with f_i3:
                f_inc_ini = st.date_input(_lbl(lbls, "FILTRO_FECHA_DESDE"), value=date.today(), key="rep_inc_desde")
            with f_i4:
                f_inc_fin = st.date_input(_lbl(lbls, "FILTRO_FECHA_HASTA"), value=date.today(), key="rep_inc_hasta")
            with f_i5:
                tipo_inc_lbl = st.selectbox(
                    _lbl(lbls, "FILTRO_TIPO_INCIDENCIA"),
                    list(inc_opts_map.keys()),
                    key="rep_inc_tipo",
                )
            with f_i_btn:
                st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
                btn_buscar_inc = st.button(btn_buscar_lbl, key="btn_rep_inc_buscar", type="primary", use_container_width=True)

            tipo_inc_cod = inc_opts_map.get(tipo_inc_lbl, "TODAS")

            filtros_actuales_inc = {
                "desde": f_inc_ini,
                "hasta": f_inc_fin,
                "tipo_incidencia_lbl": tipo_inc_lbl,
                "tipo_incidencia_cod": tipo_inc_cod,
                "hacienda_lbl": sel_hac_i_lbl,
                "hac_id": hac_i_id,
                "area_biometrico": sel_area_i,
            }
            if "rep_inc_applied" not in st.session_state or btn_buscar_inc:
                if btn_buscar_inc:
                    _consultar_df_cacheado.clear()
                st.session_state["rep_inc_applied"] = filtros_actuales_inc
                st.session_state["rep_inc_page"] = 1

            aplicados_inc = st.session_state["rep_inc_applied"]
            filtros_inc = {
                "desde": aplicados_inc["desde"],
                "hasta": aplicados_inc["hasta"],
                "tipo_incidencia": aplicados_inc["tipo_incidencia_lbl"],
                "hacienda": aplicados_inc["hacienda_lbl"],
                "area_biometrico": aplicados_inc["area_biometrico"],
            }

            if aplicados_inc["desde"] > aplicados_inc["hasta"]:
                st.warning(_lbl(lbls, "WARN_RANGO_FECHAS"))
            elif _rango_excede_limite(aplicados_inc["desde"], aplicados_inc["hasta"]):
                st.warning(warn_limite_rango_lbl)
            else:
                sql_inc, params_inc = construir_sql_inconsistencias(
                    hac_id=aplicados_inc["hac_id"],
                    area_filtro=aplicados_inc["area_biometrico"],
                    todas_areas_label=todas_areas_lbl,
                    tipo_inc_codigo=aplicados_inc["tipo_incidencia_cod"],
                    excluidos_areas=excluidos_areas,
                )

                if sql_inc:
                    params_inc[0] = aplicados_inc["desde"]
                    params_inc[1] = aplicados_inc["hasta"]
                    idx_fechas_marc = 2 + (len(excluidos_areas) * 3)
                    params_inc[idx_fechas_marc] = aplicados_inc["desde"]
                    params_inc[idx_fechas_marc + 1] = aplicados_inc["hasta"]
                    df_inc = _consultar_df_cacheado(sql_inc, tuple(params_inc))

                if df_inc.empty:
                    st.info(_lbl(lbls, "SIN_RESULTADOS_INCIDENCIAS"))
                else:
                    cols_inc_cfg = {
                        "fecha": _lbl(lbls, "COL_FECHA"),
                        "pin": _lbl(lbls, "COL_CEDULA"),
                        "colaborador": _lbl(lbls, "COL_COLABORADOR"),
                        "hacienda": _lbl(lbls, "COL_HACIENDA"),
                        "area": _lbl(lbls, "COL_AREA"),
                        "departamento": _lbl(lbls, "COL_DEPTO"),
                        "cargo": _lbl(lbls, "COL_CARGO"),
                        "total_marcas": _lbl(lbls, "COL_TOTAL_MARCAS"),
                        "primera_marca": _lbl(lbls, "COL_PRIMERA_MARCA"),
                        "ultima_marca": _lbl(lbls, "COL_ULTIMA_MARCA"),
                        "gracia_entrada_min": _lbl(lbls, "COL_GRACIA_ENTRADA"),
                        "gracia_salida_min": _lbl(lbls, "COL_GRACIA_SALIDA"),
                        "codigo_incidencia": _lbl(lbls, "COL_INCIDENCIA"),
                    }
                    _render_paginacion(
                        df_inc,
                        state_key="rep_inc_page",
                        column_config=cols_inc_cfg,
                        page_size=PAGE_SIZE,
                        etiqueta_total=_lbl(lbls, "TOTAL_INCIDENCIAS"),
                    )
                    _render_descarga_excel_directa(
                        df_inc,
                        nombre_base=f"{_lbl(lbls, 'ARCHIVO_INCONSISTENCIAS')}_{aplicados_inc['desde']}_{aplicados_inc['hasta']}",
                        titulo_hoja=_lbl(lbls, "HOJA_INCONSISTENCIAS"),
                        column_labels=cols_inc_cfg,
                        key_prefix="rep_inc_xlsx",
                        label_descargar=_lbl(lbls, "BTN_DL_INCONSISTENCIAS"),
                        label_total=_lbl(lbls, "TOTAL_INCIDENCIAS"),
                        sugerencia_rango=sugerencia_rango_lbl,
                    )

        render_asistente_ollama(
            "inc",
            _lbl(lbls, "TAB_INCONSISTENCIAS"),
            df_inc,
            filtros_activos=filtros_inc,
        )

    # --------------------------------------------------------------------------
    # PESTAÑA 5: REPORTE RRHH (TURNO / REGLA VIGENTE)
    # --------------------------------------------------------------------------
    with tab_rep_rrhh:
        render_reporte_rrhh()