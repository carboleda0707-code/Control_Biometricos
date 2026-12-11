# -*- coding: utf-8 -*-
from datetime import date, datetime, time, timedelta
from io import BytesIO
import math
import pandas as pd
import streamlit as st
from db import get_conn
from excel_engine import generar_excel_reporte_df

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


def _fragmento_listado(func):
    frag = getattr(st, "fragment", None)
    return frag(func) if callable(frag) else func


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


@st.cache_data(ttl=60, show_spinner=False)
def consultar_df_cacheado(sql: str, params_tuple: tuple | None) -> pd.DataFrame:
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
def cargar_catalogos_reportes() -> dict:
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


def lbl(etiquetas: dict[str, str], codigo: str) -> str:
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


def rango_excede_limite(f_desde: date, f_hasta: date, max_dias: int = MAX_DIAS_RANGO) -> bool:
    if f_desde is None or f_hasta is None or f_desde > f_hasta:
        return False
    return (f_hasta - f_desde).days > max_dias


def formatear_horas_minutos(delta_td, texto_inconsistencia: str) -> str:
    if delta_td is None or pd.isna(delta_td):
        return texto_inconsistencia
    total_segundos = int(delta_td.total_seconds())
    if total_segundos < 0:
        return texto_inconsistencia
    total_minutos = total_segundos // 60
    horas = total_minutos // 60
    minutos = total_minutos % 60
    return f"{horas:02d}:{minutos:02d}"


def _a_time_seguro(val) -> time | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    if isinstance(val, time):
        return val
    if isinstance(val, datetime):
        return val.time()
    if isinstance(val, pd.Timestamp):
        return None if pd.isna(val) else val.time()
    s = str(val).strip()
    if not s:
        return None
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue
    return None


@st.cache_data(ttl=60, show_spinner=False)
def cargar_reglas_horario_rango(f_desde: date, f_hasta: date) -> pd.DataFrame:
    try:
        return run_query(
            """
            SELECT
                asig.ambito,
                asig.pin_empleado,
                asig.cargo_id,
                asig.departamento_id,
                asig.prioridad,
                asig.id AS asig_id,
                asig.vigente_desde,
                asig.vigente_hasta,
                COALESCE(rj.hora_entrada, tur.hora_entrada) AS hora_entrada,
                COALESCE(rj.hora_salida, tur.hora_salida) AS hora_salida
            FROM rrhh_asignaciones asig
            LEFT JOIN rrhh_turnos tur ON asig.turno_id = tur.id
            LEFT JOIN rrhh_reglas_jornada rj ON COALESCE(asig.regla_id, tur.regla_id) = rj.id
            WHERE COALESCE(asig.activo, TRUE) = TRUE
              AND asig.vigente_desde <= %s::date
              AND (asig.vigente_hasta IS NULL OR asig.vigente_hasta >= %s::date)
            ORDER BY asig.prioridad ASC, asig.id DESC;
            """,
            (f_hasta, f_desde),
            fetch=True,
        )
    except Exception:
        return pd.DataFrame()


def resolver_regla_dia(
    df_reglas: pd.DataFrame,
    dia: date,
    pin: str,
    cargo_id=None,
    depto_id=None,
) -> tuple[time | None, time | None]:
    if df_reglas is None or df_reglas.empty or dia is None:
        return None, None

    orden_ambito = {"EMPLEADO": 1, "CARGO": 2, "DEPARTAMENTO": 3}
    mejor_clave = None
    mejor_regla = (None, None)
    pin_str = str(pin or "").strip()

    for _, r in df_reglas.iterrows():
        v_desde = r.get("vigente_desde")
        v_hasta = r.get("vigente_hasta")
        if pd.notna(v_desde) and dia < pd.Timestamp(v_desde).date():
            continue
        if pd.notna(v_hasta) and dia > pd.Timestamp(v_hasta).date():
            continue

        ambito = str(r.get("ambito") or "").strip().upper()
        coincide = False
        if ambito == "EMPLEADO" and pin_str and str(r.get("pin_empleado") or "").strip() == pin_str:
            coincide = True
        elif ambito == "CARGO" and cargo_id is not None and not pd.isna(cargo_id):
            if pd.notna(r.get("cargo_id")) and int(r.get("cargo_id")) == int(cargo_id):
                coincide = True
        elif ambito == "DEPARTAMENTO" and depto_id is not None and not pd.isna(depto_id):
            if pd.notna(r.get("departamento_id")) and int(r.get("departamento_id")) == int(depto_id):
                coincide = True

        if not coincide:
            continue

        h_ent = _a_time_seguro(r.get("hora_entrada"))
        h_sal = _a_time_seguro(r.get("hora_salida"))
        if h_ent is None and h_sal is None:
            continue

        clave = (
            orden_ambito.get(ambito, 9),
            int(r.get("prioridad") if pd.notna(r.get("prioridad")) else 999),
            -(int(r.get("asig_id") if pd.notna(r.get("asig_id")) else 0)),
        )
        if mejor_clave is None or clave < mejor_clave:
            mejor_clave = clave
            mejor_regla = (h_ent, h_sal)

    return mejor_regla


def es_marca_unica_salida(
    marca_dt: datetime,
    h_ent: time | None,
    h_sal: time | None,
) -> bool:
    fecha_m = marca_dt.date()
    dt_ent = datetime.combine(fecha_m, h_ent) if h_ent is not None else None
    dt_sal = datetime.combine(fecha_m, h_sal) if h_sal is not None else None

    if dt_ent is not None and dt_sal is not None:
        if dt_sal <= dt_ent:
            dt_sal = dt_sal + timedelta(days=1)
        punto_medio = dt_ent + (dt_sal - dt_ent) / 2
        return marca_dt >= punto_medio

    if dt_ent is not None:
        return marca_dt > (dt_ent + timedelta(hours=4))

    if dt_sal is not None:
        return marca_dt >= (dt_sal - timedelta(hours=3))

    return marca_dt.time() >= time(12, 0, 0)


def preparar_df_para_excel(df: pd.DataFrame, column_labels: dict) -> pd.DataFrame:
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


def selector_empresa(label: str, key: str, df_companias: pd.DataFrame, todas_label: str) -> tuple[str, int | None]:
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


def selector_hacienda(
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


def selector_area_hacienda(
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


def render_descarga_excel_directa(
    df_export: pd.DataFrame,
    nombre_base: str,
    titulo_hoja: str,
    column_labels: dict,
    key_prefix: str,
    label_descargar: str,
    label_total: str = "",
    sugerencia_rango: str = "",
    texto_extra_total: str = "",
):
    if df_export is None or df_export.empty:
        return

    df_para_xlsx = preparar_df_para_excel(df_export, column_labels)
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
    if label_total or sugerencia_rango or texto_extra_total:
        c_btn, c_info = st.columns([1.25, 4.75])
        with c_btn:
            st.download_button(
                label=label_descargar,
                data=BytesIO(guardado["bytes"]),
                file_name=guardado["filename"],
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"dl_{key_prefix}",
                width="stretch",
            )
        with c_info:
            partes = []
            if label_total:
                extra_txt = f" &nbsp;|&nbsp; {texto_extra_total}" if texto_extra_total else ""
                partes.append(f"<strong>{label_total}:</strong> {total_filas}{extra_txt}")
            elif texto_extra_total:
                partes.append(texto_extra_total)
            if sugerencia_rango:
                partes.append(f"<span style='color:#475569;'>{sugerencia_rango}</span>")
            st.markdown(
                f"<div style='padding-top:6px; font-size:0.82rem; line-height:1.35;'>"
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
                width="stretch",
            )


def render_paginacion(
    df: pd.DataFrame,
    state_key: str,
    column_config: dict | None = None,
    page_size: int = PAGE_SIZE,
    etiqueta_total: str = "",
    texto_extra_total: str = "",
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
        width="stretch",
        hide_index=True,
        column_config=column_config,
    )

    c_prev, c_info, c_next, c_total = st.columns([0.42, 1.75, 0.42, 3.41])
    with c_prev:
        if st.button("◀", key=f"{state_key}_prev", disabled=(pagina_actual <= 1), width="stretch"):
            st.session_state[state_key] = pagina_actual - 1
    with c_info:
        st.markdown(
            f"<div style='padding-top:6px; font-size:0.82rem; color:#475569;'>"
            f"{inicio + 1}–{min(fin, total_filas)} / {total_filas} | {pagina_actual} / {total_paginas}</div>",
            unsafe_allow_html=True,
        )
    with c_next:
        if st.button("▶", key=f"{state_key}_next", disabled=(pagina_actual >= total_paginas), width="stretch"):
            st.session_state[state_key] = pagina_actual + 1
    with c_total:
        extra_txt = f" &nbsp;|&nbsp; {texto_extra_total}" if texto_extra_total else ""
        if etiqueta_total:
            txt_tot = f"<strong>{etiqueta_total}:</strong> {total_filas}{extra_txt}"
        elif texto_extra_total:
            txt_tot = texto_extra_total
        else:
            txt_tot = f"<strong>{total_filas}</strong>"
        st.markdown(
            f"<div style='padding-top:6px; font-size:0.82rem;'>{txt_tot}</div>",
            unsafe_allow_html=True,
        )


@_fragmento_listado
def render_bloque_listado_paginado(
    df: pd.DataFrame,
    state_key: str,
    column_config: dict,
    page_size: int,
    etiqueta_total: str,
    nombre_base_excel: str,
    titulo_hoja_excel: str,
    key_prefix_excel: str,
    label_descargar_excel: str,
    sugerencia_rango: str = "",
    texto_extra_total: str = "",
) -> None:
    if df is None or df.empty:
        return

    render_paginacion(
        df,
        state_key=state_key,
        column_config=column_config,
        page_size=page_size,
        etiqueta_total=etiqueta_total,
        texto_extra_total=texto_extra_total,
    )
    render_descarga_excel_directa(
        df,
        nombre_base=nombre_base_excel,
        titulo_hoja=titulo_hoja_excel,
        column_labels=column_config,
        key_prefix=key_prefix_excel,
        label_descargar=label_descargar_excel,
        label_total=etiqueta_total,
        sugerencia_rango=sugerencia_rango,
        texto_extra_total=texto_extra_total,
    )