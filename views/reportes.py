from datetime import date
from io import BytesIO
import math
import pandas as pd
import streamlit as st
from services.asistente_ollama import render_asistente_ollama
from excel_engine import generar_excel_reporte_df
from db import get_conn

PAGE_SIZE = 20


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
        ON marcaciones (fecha_hora DESC);
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_marcaciones_sn_fecha_hora
        ON marcaciones (sn_dispositivo, fecha_hora DESC);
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
) -> None:
    area_limpia = " ".join(str(area_raw or "").strip().upper().split())
    if not area_limpia or area_limpia in ("SIN ÁREA", "N/D", "GENERAL"):
        return
    todas_set.add(area_limpia)
    if emp_id_raw is not None and not pd.isna(emp_id_raw):
        try:
            mapa_hac.setdefault(int(emp_id_raw), set()).add(area_limpia)
        except (TypeError, ValueError):
            pass


@st.cache_data(ttl=60, show_spinner=False)
def _cargar_catalogos_reportes() -> tuple[pd.DataFrame, pd.DataFrame, dict[int, list[str]], list[str], list[str]]:
    """Carga empresas, haciendas, áreas por hacienda y departamentos desde la BD del sistema."""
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

    mapa_hac: dict[int, set[str]] = {}
    todas_set: set[str] = set()

    # 1. Áreas configuradas en dispositivos por hacienda
    try:
        df_disp = run_query(
            """
            SELECT empacadora_id, UPPER(TRIM(rol)) AS area
            FROM dispositivos
            WHERE rol IS NOT NULL
              AND TRIM(rol) <> '';
            """,
            fetch=True,
        )
        if not df_disp.empty:
            for _, r in df_disp.iterrows():
                _registrar_area_en_mapa(mapa_hac, todas_set, r.get("empacadora_id"), r.get("area"))
    except Exception:
        pass

    # 2. Áreas autorizadas en empleado_haciendas por hacienda
    try:
        df_eh = run_query(
            """
            SELECT empacadora_id, UPPER(TRIM(area_autorizada)) AS area
            FROM empleado_haciendas
            WHERE area_autorizada IS NOT NULL
              AND TRIM(area_autorizada) <> '';
            """,
            fetch=True,
        )
        if not df_eh.empty:
            for _, r in df_eh.iterrows():
                _registrar_area_en_mapa(mapa_hac, todas_set, r.get("empacadora_id"), r.get("area"))
    except Exception:
        pass

    # 3. Áreas en areas_biometricos (con o sin columna empacadora_id)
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
                _registrar_area_en_mapa(mapa_hac, todas_set, r.get("empacadora_id"), r.get("area"))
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
                    _registrar_area_en_mapa(mapa_hac, todas_set, None, ar)
        except Exception:
            pass

    # 4. Áreas observadas en dispositivos vinculados a marcaciones recientes
    try:
        df_marc_areas = run_query(
            """
            SELECT DISTINCT d.empacadora_id, UPPER(TRIM(d.rol)) AS area
            FROM marcaciones m
            JOIN dispositivos d ON m.sn_dispositivo = d.sn
            WHERE d.rol IS NOT NULL
              AND TRIM(d.rol) <> '';
            """,
            fetch=True,
        )
        if not df_marc_areas.empty:
            for _, r in df_marc_areas.iterrows():
                _registrar_area_en_mapa(mapa_hac, todas_set, r.get("empacadora_id"), r.get("area"))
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

    mapa_ordenado = {k: sorted(v) for k, v in mapa_hac.items()}
    return df_companias, df_haciendas, mapa_ordenado, sorted(todas_set), departamentos_disponibles


def _selector_empresa(label: str, key: str, df_companias: pd.DataFrame) -> tuple[str, int | None]:
    """Inicia por defecto en la primera empresa de la tabla (o None si está vacía)."""
    if df_companias is None or df_companias.empty:
        return "None", None

    opts: dict[str, int | None] = {}
    for _, r in df_companias.iterrows():
        opts[str(r["nombre"])] = int(r["id"])
    opts["Todas las empresas"] = None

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
    comp_id: int | None = None,
) -> tuple[str, int | None]:
    """Inicia por defecto en la primera hacienda disponible (o None si está vacía)."""
    df_h = df_haciendas
    if comp_id is not None and df_h is not None and not df_h.empty:
        df_h = df_h[df_h["compania_id"] == int(comp_id)]

    if df_h is None or df_h.empty:
        return "None", None

    opts: dict[str, int | None] = {}
    for _, r in df_h.iterrows():
        opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
    opts["Todas las haciendas"] = None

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
) -> str | None:
    """
    Lista las áreas de la hacienda seleccionada (o todas si hac_id es None).
    Incluye siempre 'Todas las áreas' para no bloquear consultas cuando la hacienda no tiene áreas asignadas.
    """
    if hac_id is None:
        areas_disponibles = list(todas_areas_global or [])
    else:
        areas_disponibles = list(mapa_areas_hac.get(int(hac_id), []))

    opciones = (areas_disponibles + ["Todas las áreas"]) if areas_disponibles else ["Todas las áreas"]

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


def _render_titulo_con_ayuda(titulo: str, ayuda: str):
    c_tit, c_ref = st.columns([6.2, 1.0])
    with c_tit:
        st.markdown(
            f"""
            <div style="display:flex; align-items:center; gap:8px; margin-bottom:2px;">
                <h1 style="margin:0; padding:0; font-size:2rem; font-weight:700;">{titulo}</h1>
                <span title="{ayuda}" style="
                    display:inline-flex; align-items:center; justify-content:center;
                    width:20px; height:20px; border-radius:50%;
                    border:1px solid #64748b; color:#475569;
                    font-size:12px; font-weight:700; cursor:help; user-select:none;
                ">?</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with c_ref:
        st.markdown("<div style='height:12px;'></div>", unsafe_allow_html=True)
        if st.button("↻ Áreas / Catálogos", help="Recargar empresas, haciendas, áreas y departamentos desde la BD"):
            _cargar_catalogos_reportes.clear()
            _consultar_df_cacheado.clear()
            st.rerun()


def _render_descarga_excel_bajo_demanda(
    df_export: pd.DataFrame,
    nombre_base: str,
    titulo_hoja: str,
    column_labels: dict,
    btn_preparar_key: str,
    label_preparar: str = "📊 Preparar Excel",
    label_descargar: str = "📥 Descargar Excel",
):
    """Genera el Excel solo cuando el usuario lo solicita para no retrasar la paginación."""
    firma_actual = (
        nombre_base,
        titulo_hoja,
        len(df_export),
        tuple(column_labels.items()),
    )
    cache_key = f"excel_cache_{btn_preparar_key}"
    guardado = st.session_state.get(cache_key)

    if guardado and guardado.get("firma") == firma_actual:
        buf_bytes = guardado["bytes"]
        file_name = guardado["filename"]
        st.download_button(
            label=label_descargar,
            data=BytesIO(buf_bytes),
            file_name=file_name,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{btn_preparar_key}",
        )
    else:
        if st.button(label_preparar, key=btn_preparar_key):
            with st.spinner("Generando archivo Excel..."):
                excel_buf, excel_name = generar_excel_reporte_df(
                    df_export,
                    nombre_base=nombre_base,
                    titulo_hoja=titulo_hoja,
                    column_labels=column_labels,
                )
                raw_bytes = excel_buf.getvalue() if hasattr(excel_buf, "getvalue") else bytes(excel_buf)
                st.session_state[cache_key] = {
                    "firma": firma_actual,
                    "bytes": raw_bytes,
                    "filename": excel_name,
                }
            st.rerun()


def _render_paginacion(
    df: pd.DataFrame,
    state_key: str,
    column_config: dict | None = None,
    page_size: int = PAGE_SIZE,
    etiqueta_total: str = "registros",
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

    c_prev, c_info, c_next, c_total = st.columns([0.7, 3.3, 0.7, 2.3])
    with c_prev:
        if st.button("◀", key=f"{state_key}_prev", disabled=(pagina_actual <= 1), help="Página anterior"):
            st.session_state[state_key] = pagina_actual - 1
            st.rerun()
    with c_info:
        st.caption(
            f"Mostrando {inicio + 1}–{min(fin, total_filas)} de {total_filas} | Página {pagina_actual} de {total_paginas}"
        )
    with c_next:
        if st.button("▶", key=f"{state_key}_next", disabled=(pagina_actual >= total_paginas), help="Página siguiente"):
            st.session_state[state_key] = pagina_actual + 1
            st.rerun()
    with c_total:
        st.caption(f"**{etiqueta_total.capitalize()}:** {total_filas}")


@st.cache_data(ttl=60, show_spinner=False)
def _preparar_consolidado_empleados(df_marc: pd.DataFrame) -> tuple[list[dict], pd.DataFrame]:
    """Agrupa marcaciones por empleado (Nombre + PIN) y ordena sus marcas por Área física y Fecha."""
    if df_marc is None or df_marc.empty:
        return [], pd.DataFrame()

    m = df_marc.copy()
    m["fecha_hora_dt"] = pd.to_datetime(m["fecha_hora"], errors="coerce")
    m["fecha_str"] = m["fecha_hora_dt"].dt.strftime("%Y-%m-%d").fillna("Sin fecha")
    m["pin_limpio"] = m["cedula"].fillna("").astype(str).str.strip()
    m["nombre_limpio"] = m["empleado"].fillna("Desconocido / Sin Registro").astype(str).str.strip()
    m["area_grp"] = (
        m["area_biometrico"]
        .where(
            m["area_biometrico"].notna()
            & (m["area_biometrico"].astype(str).str.strip() != "")
            & (m["area_biometrico"].astype(str).str.upper() != "N/D"),
            "Sin Área",
        )
        .fillna("Sin Área")
        .astype(str)
        .str.strip()
    )
    m.loc[m["area_grp"] == "", "area_grp"] = "Sin Área"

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
            else "Sin departamento"
        )
        cargo_val = str(emp_df["cargo"].dropna().iloc[0]) if not emp_df["cargo"].dropna().empty else "Sin cargo"

        bloques_area_fecha: list[dict] = []
        for (area_nom, fecha_dia), sub_df in emp_df.groupby(["area_grp", "fecha_str"], sort=False):
            cols_detalle = [
                c
                for c in ["fecha_hora", "hacienda_ubicacion", "departamento", "cargo"]
                if c in sub_df.columns
            ]
            bloques_area_fecha.append({
                "area": area_nom,
                "fecha": fecha_dia,
                "df_marcas": sub_df[cols_detalle].copy(),
                "total": len(sub_df),
            })

            for _, fila_m in sub_df.iterrows():
                fh_txt = (
                    fila_m["fecha_hora_dt"].strftime("%Y-%m-%d %H:%M:%S")
                    if pd.notna(fila_m["fecha_hora_dt"])
                    else str(fila_m["fecha_hora"])
                )
                filas_excel.append({
                    "empleado": nombre_emp,
                    "cedula": pin_emp,
                    "hacienda_ubicacion": fila_m.get("hacienda_ubicacion", ""),
                    "area_consolidada": area_nom,
                    "departamento": depto_val,
                    "cargo": cargo_val,
                    "fecha": fecha_dia,
                    "fecha_hora": fh_txt,
                })

        grupos_empleados.append({
            "nombre": nombre_emp,
            "pin": pin_emp,
            "departamento": depto_val,
            "cargo": cargo_val,
            "total_marcas": len(emp_df),
            "bloques": bloques_area_fecha,
        })

    return grupos_empleados, pd.DataFrame(filas_excel)


def _render_consolidado_por_empleado(
    grupos_empleados: list[dict],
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

    cols_cfg_detalle = {
        "fecha_hora": "Fecha y Hora",
        "hacienda_ubicacion": "Hacienda",
        "departamento": "Departamento",
        "cargo": "Rol / Cargo",
    }

    for emp in grupos_empleados[inicio:fin]:
        titulo_emp = f"**{emp['nombre']}** — PIN: `{emp['pin']}`  |  Marcaciones: **{emp['total_marcas']}**"
        with st.expander(titulo_emp, expanded=False):
            st.caption(f"Departamento: {emp['departamento']}  •  Rol / Cargo: {emp['cargo']}")
            for bloque in emp["bloques"]:
                st.markdown(
                    f"**Área (Biométrico):** `{bloque['area']}` — **Fecha:** `{bloque['fecha']}` ({bloque['total']} marcación(es))"
                )
                st.dataframe(
                    bloque["df_marcas"],
                    use_container_width=True,
                    hide_index=True,
                    column_config=cols_cfg_detalle,
                )

    c_prev, c_info, c_next, c_total = st.columns([0.7, 3.3, 0.7, 2.3])
    with c_prev:
        if st.button("◀", key=f"{state_key}_prev", disabled=(pagina_actual <= 1), help="Página anterior"):
            st.session_state[state_key] = pagina_actual - 1
            st.rerun()
    with c_info:
        st.caption(
            f"Mostrando {inicio + 1}–{min(fin, total_emps)} de {total_emps} colaboradores | Página {pagina_actual} de {total_paginas}"
        )
    with c_next:
        if st.button("▶", key=f"{state_key}_next", disabled=(pagina_actual >= total_paginas), help="Página siguiente"):
            st.session_state[state_key] = pagina_actual + 1
            st.rerun()
    with c_total:
        st.caption(f"**Colaboradores:** {total_emps}")


def _construir_sql_marcaciones(
    f_desde: date,
    f_hasta: date,
    hac_id: int | None,
    area_filtro: str | None,
    cedula_pin: str,
    departamento: str,
    orden: str = "DESC",
) -> tuple[str, tuple]:
    """Construye la consulta SQL compartida para Marcaciones y Consolidado por Empleado."""
    sql = """
        SELECT
            m.fecha_hora,
            m.pin_empleado AS cedula,
            COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
            COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda_ubicacion,
            COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), 'SIN ÁREA') AS area_biometrico,
            COALESCE(dept.nombre, 'Sin departamento') AS departamento,
            COALESCE(cg.nombre, 'Sin cargo') AS cargo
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
        conds.append("COALESCE(d.empacadora_id, e.empacadora_id) = %s::int")
        params.append(int(hac_id))

    if area_filtro and area_filtro != "Todas las áreas":
        conds.append("UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))")
        params.append(str(area_filtro))

    if cedula_pin:
        conds.append("(m.pin_empleado ILIKE %s::text OR COALESCE(e.cedula, '') ILIKE %s::text)")
        termino = f"%{cedula_pin}%"
        params.extend([termino, termino])

    if departamento and departamento != "Todos los departamentos":
        conds.append("UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)")
        params.append(str(departamento))

    sql += " WHERE " + " AND ".join(conds)
    dir_ord = "ASC" if str(orden).upper() == "ASC" else "DESC"
    sql += f" ORDER BY m.fecha_hora {dir_ord};"
    return sql, tuple(params)


def construir_sql_inconsistencias(hac_id=None, area_filtro=None, tipo_inc=None):
    """Construye la consulta de inconsistencias aplicando filtros de hacienda, área física e incidencia en SQL."""
    filtros_inc_marcas = ["(sin_registro_maestro OR MOD(total_marcas, 2) <> 0)"]
    params_inc_marcas = []

    if hac_id is not None:
        filtros_inc_marcas.append("hacienda_id = %s::int")
        params_inc_marcas.append(int(hac_id))

    if area_filtro and area_filtro != "Todas las áreas":
        filtros_inc_marcas.append("UPPER(area) = UPPER(%s::text)")
        params_inc_marcas.append(str(area_filtro))

    if tipo_inc == "Marcación sin registro (PIN desconocido)":
        filtros_inc_marcas.append("sin_registro_maestro = TRUE")
    elif tipo_inc == "Marcación impar (falta entrada o salida)":
        filtros_inc_marcas.append("(sin_registro_maestro = FALSE AND MOD(total_marcas, 2) <> 0)")

    filtros_ausencias = ["e.activo = TRUE"]
    params_ausencias = []

    if hac_id is not None:
        filtros_ausencias.append("eh.empacadora_id = %s::int")
        params_ausencias.append(int(hac_id))

    if area_filtro and area_filtro != "Todas las áreas":
        filtros_ausencias.append("UPPER(COALESCE(eh.area_autorizada, '')) = UPPER(%s::text)")
        params_ausencias.append(str(area_filtro))

    incluir_marcas = tipo_inc in (
        None,
        "Todas las incidencias",
        "Marcación sin registro (PIN desconocido)",
        "Marcación impar (falta entrada o salida)",
    )
    incluir_ausencias = tipo_inc in (
        None,
        "Todas las incidencias",
        "Activo sin marcación",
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
                CASE
                    WHEN sin_registro_maestro THEN 'Marcación sin registro (PIN desconocido)'
                    WHEN MOD(total_marcas, 2) <> 0 THEN 'Marcación impar (falta entrada o salida)'
                    ELSE NULL
                END AS incidencia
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
                COALESCE(eh.area_autorizada, 'Sin Área') AS area,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                0::bigint AS total_marcas,
                NULL::text AS primera_marca,
                NULL::text AS ultima_marca,
                COALESCE(reg.tolerancia_entrada_min, 0) AS gracia_entrada_min,
                COALESCE(reg.tolerancia_salida_min, 0) AS gracia_salida_min,
                'Activo sin marcación'::text AS incidencia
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

    sql = f"""
        WITH fechas AS (
            SELECT generate_series(%s::date, %s::date, interval '1 day')::date AS fecha
        ),
        marcas_por_dia AS (
            SELECT
                m.fecha_hora::date AS fecha,
                COALESCE(e.pin, m.pin_empleado) AS pin,
                COALESCE(e.nombres, 'Desconocido / Sin Registro') AS colaborador,
                COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda,
                COALESCE(emp.id, e.empacadora_id) AS hacienda_id,
                COALESCE(d.rol, 'Sin Área') AS area,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                COUNT(*) AS total_marcas,
                MIN(m.fecha_hora) AS primera_marca,
                MAX(m.fecha_hora) AS ultima_marca,
                COALESCE(reg.tolerancia_entrada_min, 0) AS gracia_entrada_min,
                COALESCE(reg.tolerancia_salida_min, 0) AS gracia_salida_min,
                (e.pin IS NULL) AS sin_registro_maestro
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
                COALESCE(e.nombres, 'Desconocido / Sin Registro'),
                COALESCE(emp.nombre, 'Sin Hacienda'),
                COALESCE(emp.id, e.empacadora_id),
                COALESCE(d.rol, 'Sin Área'),
                COALESCE(dept.nombre, 'Sin departamento'),
                COALESCE(cg.nombre, 'Sin cargo'),
                COALESCE(reg.tolerancia_entrada_min, 0),
                COALESCE(reg.tolerancia_salida_min, 0),
                (e.pin IS NULL)
        )
        SELECT *
        FROM (
            {" UNION ALL ".join(uniones)}
        ) reporte_incidencias
        ORDER BY fecha DESC, incidencia ASC, colaborador ASC;
    """

    todos_params = [None, None, None, None] + params_finales
    return sql, todos_params


def render():
    _asegurar_indices_reportes()

    _render_titulo_con_ayuda(
        "Reportes y Auditoría",
        "Generación de reportes detallados desde la base de datos SQL del sistema",
    )

    df_companias, df_haciendas, mapa_areas_hac, areas_fisicas, departamentos_disponibles = _cargar_catalogos_reportes()

    tab_rep_emps, tab_rep_marc, tab_rep_cons, tab_rep_inc = st.tabs([
        "Empleados por Área / Hacienda",
        "Marcaciones (Asistencia / Comedor)",
        "Consolidado por Empleado",
        "Inconsistencias y Ausencias",
    ])

    # --------------------------------------------------------------------------
    # PESTAÑA 1: EMPLEADOS POR ÁREA / HACIENDA
    # --------------------------------------------------------------------------
    with tab_rep_emps:
        df_resultado_emps = pd.DataFrame()
        filtros_emps = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            c_top_1, c_top_2, c_top_3 = st.columns([1.3, 1.5, 1.4])
            with c_top_1:
                sel_comp_lbl, comp_id_filtro = _selector_empresa(
                    "Empresa:",
                    key="rep_emp_comp",
                    df_companias=df_companias,
                )
            with c_top_2:
                sel_hac_lbl, hac_id_filtro = _selector_hacienda(
                    "Hacienda:",
                    key="rep_emp_hac",
                    df_haciendas=df_haciendas,
                    comp_id=comp_id_filtro,
                )
            with c_top_3:
                sel_area_emp = _selector_area_hacienda(
                    "Área (Biométrico):",
                    key="rep_emp_area",
                    hac_id=hac_id_filtro,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                )

            with st.form("form_rep_emps", clear_on_submit=False):
                col_f1, col_f2 = st.columns([1.5, 1.5])
                with col_f1:
                    depto_opts = ["Todos los departamentos"] + departamentos_disponibles
                    sel_depto_emp = st.selectbox("Departamento:", depto_opts, key="rep_emp_depto")
                with col_f2:
                    busqueda_cedula = st.text_input(
                        "Buscar por Cédula / PIN:",
                        placeholder="Ej: 0928...",
                        key="rep_emp_cedula",
                    )
                btn_buscar_emp = st.form_submit_button("🔎 Buscar", type="primary")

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
                st.session_state["rep_emp_applied"] = filtros_actuales_emps
                st.session_state["rep_emp_page"] = 1

            aplicados_emps = st.session_state["rep_emp_applied"]
            filtros_emps = {
                "empresa": aplicados_emps["empresa_lbl"],
                "hacienda": aplicados_emps["hacienda_lbl"],
                "area_biometrico": aplicados_emps["area_biometrico"] if aplicados_emps["area_biometrico"] is not None else "None",
                "departamento": aplicados_emps["departamento"],
                "cedula_pin": aplicados_emps["cedula_pin"],
            }

            sql_emp = """
                SELECT DISTINCT
                    emp.pin AS cedula,
                    emp.nombres,
                    STRING_AGG(DISTINCT CONCAT('[', e_hac.codigo, '] ', e_hac.nombre), ', ') AS haciendas_autorizadas,
                    COALESCE(STRING_AGG(DISTINCT NULLIF(TRIM(eh.area_autorizada), ''), ', '), 'Sin Área') AS area,
                    COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                    COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                    emp.fecha_contratacion,
                    emp.activo
                FROM empleados emp
                LEFT JOIN departamentos dept ON emp.departamento_id = dept.id
                LEFT JOIN cargos cg ON emp.cargo_id = cg.id
                LEFT JOIN empleado_haciendas eh ON emp.pin = eh.pin_empleado
                LEFT JOIN empacadoras e_hac ON eh.empacadora_id = e_hac.id
                LEFT JOIN companias c_hac ON e_hac.compania_id = c_hac.id
            """
            conds = []
            params_emp = []

            if aplicados_emps["comp_id"] is not None:
                conds.append("c_hac.id = %s::int")
                params_emp.append(int(aplicados_emps["comp_id"]))

            if aplicados_emps["hac_id"] is not None:
                conds.append("emp.pin IN (SELECT pin_empleado FROM empleado_haciendas WHERE empacadora_id = %s::int)")
                params_emp.append(int(aplicados_emps["hac_id"]))

            area_ap_emp = aplicados_emps["area_biometrico"]
            if area_ap_emp and area_ap_emp != "Todas las áreas":
                area_str = str(area_ap_emp).upper()
                if aplicados_emps["hac_id"] is not None:
                    conds.append("""
                        (
                            EXISTS (
                                SELECT 1
                                FROM empleado_haciendas eh_a
                                WHERE eh_a.pin_empleado = emp.pin
                                  AND eh_a.empacadora_id = %s::int
                                  AND UPPER(COALESCE(eh_a.area_autorizada, '')) = %s::text
                            )
                            OR EXISTS (
                                SELECT 1
                                FROM marcaciones m_a
                                JOIN dispositivos d_a ON m_a.sn_dispositivo = d_a.sn
                                WHERE fn_resolver_empleado_pin(m_a.pin_empleado) = emp.pin
                                  AND d_a.empacadora_id = %s::int
                                  AND UPPER(COALESCE(d_a.rol, '')) = %s::text
                            )
                        )
                    """)
                    params_emp.extend([int(aplicados_emps["hac_id"]), area_str, int(aplicados_emps["hac_id"]), area_str])
                else:
                    conds.append("""
                        (
                            EXISTS (
                                SELECT 1
                                FROM empleado_haciendas eh_a
                                WHERE eh_a.pin_empleado = emp.pin
                                  AND UPPER(COALESCE(eh_a.area_autorizada, '')) = %s::text
                            )
                            OR EXISTS (
                                SELECT 1
                                FROM marcaciones m_a
                                JOIN dispositivos d_a ON m_a.sn_dispositivo = d_a.sn
                                WHERE fn_resolver_empleado_pin(m_a.pin_empleado) = emp.pin
                                  AND UPPER(COALESCE(d_a.rol, '')) = %s::text
                            )
                        )
                    """)
                    params_emp.extend([area_str, area_str])

            if aplicados_emps["departamento"] != "Todos los departamentos":
                conds.append("UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)")
                params_emp.append(str(aplicados_emps["departamento"]))

            if aplicados_emps["cedula_pin"]:
                conds.append("(emp.pin ILIKE %s::text OR COALESCE(emp.cedula, '') ILIKE %s::text)")
                termino = f"%{aplicados_emps['cedula_pin']}%"
                params_emp.extend([termino, termino])

            if conds:
                sql_emp += " WHERE " + " AND ".join(conds)

            sql_emp += (
                " GROUP BY emp.pin, emp.nombres, dept.nombre, cg.nombre, emp.fecha_contratacion, emp.activo"
                " ORDER BY emp.nombres ASC;"
            )
            df_resultado_emps = _consultar_df_cacheado(sql_emp, tuple(params_emp) if params_emp else None)

            if not df_resultado_emps.empty:
                cols_emp_cfg = {
                    "cedula": "Cédula / PIN",
                    "nombres": "Apellidos y Nombres",
                    "haciendas_autorizadas": "Haciendas Autorizadas",
                    "area": "Área (Biométrico)",
                    "departamento": "Departamento",
                    "cargo": "Rol / Cargo",
                    "fecha_contratacion": "Fecha Contratación",
                    "activo": "Activo",
                }
                _render_paginacion(
                    df_resultado_emps,
                    state_key="rep_emp_page",
                    column_config=cols_emp_cfg,
                    page_size=PAGE_SIZE,
                    etiqueta_total="colaboradores",
                )
                _render_descarga_excel_bajo_demanda(
                    df_resultado_emps,
                    nombre_base="Empleados_Area_Hacienda",
                    titulo_hoja="Empleados",
                    column_labels=cols_emp_cfg,
                    btn_preparar_key="prep_rep_emp_xlsx",
                    label_preparar="📊 Preparar Empleados (Excel)",
                    label_descargar="📥 Descargar Empleados (Excel)",
                )
            else:
                st.caption("No se encontraron registros de empleados para los filtros seleccionados.")

        render_asistente_ollama(
            "emps",
            "Empleados por Área / Hacienda",
            df_resultado_emps,
            filtros_activos=filtros_emps,
        )

    # --------------------------------------------------------------------------
    # PESTAÑA 2: MARCACIONES (ASISTENCIA / COMEDOR) — CONSULTA DESDE BASE SQL
    # --------------------------------------------------------------------------
    with tab_rep_marc:
        df_resultado_marc = pd.DataFrame()
        filtros_marc = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            c_mh1, c_mh2 = st.columns([1.6, 1.6])
            with c_mh1:
                sel_hac_m_lbl, hac_m_id = _selector_hacienda(
                    "Hacienda:",
                    key="rep_marc_hac",
                    df_haciendas=df_haciendas,
                )
            with c_mh2:
                sel_area_m = _selector_area_hacienda(
                    "Área (Biométrico):",
                    key="rep_marc_area",
                    hac_id=hac_m_id,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                )

            with st.form("form_rep_marc", clear_on_submit=False):
                c_m1, c_m2, c_m3, c_m4 = st.columns([1.2, 1.2, 1.3, 1.4])
                with c_m1:
                    f_ini = st.date_input("Fecha Desde:", value=date.today(), key="rep_f_ini")
                with c_m2:
                    f_fin = st.date_input("Fecha Hasta:", value=date.today(), key="rep_f_fin")
                with c_m3:
                    filtro_cedula_marc = st.text_input(
                        "Cédula / PIN:",
                        placeholder="Ej: 0912345678",
                        key="rep_marc_cedula",
                    )
                with c_m4:
                    depto_marc_opts = ["Todos los departamentos"] + departamentos_disponibles
                    sel_depto_m = st.selectbox("Departamento:", depto_marc_opts, key="rep_marc_depto")

                btn_buscar_marc = st.form_submit_button("🔎 Buscar", type="primary")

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
                st.session_state["rep_marc_applied"] = filtros_actuales_marc
                st.session_state["rep_marc_page"] = 1

            aplicados_marc = st.session_state["rep_marc_applied"]
            filtros_marc = {
                "desde": aplicados_marc["desde"],
                "hasta": aplicados_marc["hasta"],
                "hacienda": aplicados_marc["hacienda_lbl"],
                "area_biometrico": aplicados_marc["area_biometrico"] if aplicados_marc["area_biometrico"] is not None else "None",
                "departamento": aplicados_marc["departamento"],
                "cedula_pin": aplicados_marc["cedula_pin"],
            }

            if aplicados_marc["desde"] > aplicados_marc["hasta"]:
                st.warning("La fecha 'Desde' no puede ser mayor que 'Hasta'.")
            else:
                sql_marc, params_m = _construir_sql_marcaciones(
                    f_desde=aplicados_marc["desde"],
                    f_hasta=aplicados_marc["hasta"],
                    hac_id=aplicados_marc["hac_id"],
                    area_filtro=aplicados_marc["area_biometrico"],
                    cedula_pin=aplicados_marc["cedula_pin"],
                    departamento=aplicados_marc["departamento"],
                    orden="DESC",
                )
                df_resultado_marc = _consultar_df_cacheado(sql_marc, params_m)

                if not df_resultado_marc.empty:
                    cols_marc_cfg = {
                        "fecha_hora": "Fecha y Hora",
                        "cedula": "Cédula / PIN",
                        "empleado": "Colaborador",
                        "hacienda_ubicacion": "Hacienda",
                        "area_biometrico": "Área (Biométrico)",
                        "departamento": "Departamento",
                        "cargo": "Rol / Cargo",
                    }
                    _render_paginacion(
                        df_resultado_marc,
                        state_key="rep_marc_page",
                        column_config=cols_marc_cfg,
                        page_size=PAGE_SIZE,
                        etiqueta_total="marcaciones encontradas",
                    )
                    _render_descarga_excel_bajo_demanda(
                        df_resultado_marc,
                        nombre_base=f"Auditoria_Marcaciones_{aplicados_marc['desde']}_{aplicados_marc['hasta']}",
                        titulo_hoja="Marcaciones",
                        column_labels=cols_marc_cfg,
                        btn_preparar_key="prep_rep_marc_xlsx",
                        label_preparar="📊 Preparar Marcaciones (Excel)",
                        label_descargar="📥 Descargar Marcaciones (Excel)",
                    )
                else:
                    st.caption("No se registran marcaciones en el rango de fechas y filtros seleccionados.")

        render_asistente_ollama(
            "marc",
            "Marcaciones (Asistencia / Comedor)",
            df_resultado_marc,
            filtros_activos=filtros_marc,
        )

    # --------------------------------------------------------------------------
    # PESTAÑA 3: CONSOLIDADO POR EMPLEADO (NOMBRE + PIN, ÁREA Y FECHA)
    # --------------------------------------------------------------------------
    with tab_rep_cons:
        df_resultado_cons = pd.DataFrame()
        filtros_cons = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            c_ch1, c_ch2 = st.columns([1.6, 1.6])
            with c_ch1:
                sel_hac_c_lbl, hac_c_id = _selector_hacienda(
                    "Hacienda:",
                    key="rep_c_hac",
                    df_haciendas=df_haciendas,
                )
            with c_ch2:
                sel_c_area = _selector_area_hacienda(
                    "Área (Biométrico):",
                    key="rep_c_area",
                    hac_id=hac_c_id,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                )

            with st.form("form_rep_cons", clear_on_submit=False):
                c_c1, c_c2, c_c3, c_c4 = st.columns([1.2, 1.2, 1.3, 1.4])
                with c_c1:
                    f_c_ini = st.date_input("Fecha Desde:", value=date.today(), key="rep_c_f_ini")
                with c_c2:
                    f_c_fin = st.date_input("Fecha Hasta:", value=date.today(), key="rep_c_f_fin")
                with c_c3:
                    filtro_cedula_c = st.text_input(
                        "Cédula / PIN:",
                        placeholder="Ej: 0912345678",
                        key="rep_c_cedula",
                    )
                with c_c4:
                    depto_c_opts = ["Todos los departamentos"] + departamentos_disponibles
                    sel_depto_c = st.selectbox("Departamento:", depto_c_opts, key="rep_c_depto")

                btn_buscar_cons = st.form_submit_button("🔎 Buscar", type="primary")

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
                st.session_state["rep_cons_applied"] = filtros_actuales_cons
                st.session_state["rep_cons_page"] = 1

            aplicados_cons = st.session_state["rep_cons_applied"]
            filtros_cons = {
                "desde": aplicados_cons["desde"],
                "hasta": aplicados_cons["hasta"],
                "hacienda": aplicados_cons["hacienda_lbl"],
                "area_biometrico": aplicados_cons["area_biometrico"] if aplicados_cons["area_biometrico"] is not None else "None",
                "departamento": aplicados_cons["departamento"],
                "cedula_pin": aplicados_cons["cedula_pin"],
            }

            if aplicados_cons["desde"] > aplicados_cons["hasta"]:
                st.warning("La fecha 'Desde' no puede ser mayor que 'Hasta'.")
            else:
                sql_cons, params_c = _construir_sql_marcaciones(
                    f_desde=aplicados_cons["desde"],
                    f_hasta=aplicados_cons["hasta"],
                    hac_id=aplicados_cons["hac_id"],
                    area_filtro=aplicados_cons["area_biometrico"],
                    cedula_pin=aplicados_cons["cedula_pin"],
                    departamento=aplicados_cons["departamento"],
                    orden="ASC",
                )
                df_raw_cons = _consultar_df_cacheado(sql_cons, params_c)

                grupos_emp, df_resultado_cons = _preparar_consolidado_empleados(df_raw_cons)

                if grupos_emp:
                    _render_consolidado_por_empleado(
                        grupos_emp,
                        state_key="rep_cons_page",
                        page_size=PAGE_SIZE,
                    )

                    cols_cons_excel = {
                        "empleado": "Apellidos y Nombres",
                        "cedula": "Cédula / PIN",
                        "hacienda_ubicacion": "Hacienda",
                        "area_consolidada": "Área (Biométrico)",
                        "departamento": "Departamento",
                        "cargo": "Rol / Cargo",
                        "fecha": "Fecha",
                        "fecha_hora": "Fecha y Hora",
                    }
                    _render_descarga_excel_bajo_demanda(
                        df_resultado_cons,
                        nombre_base=f"Consolidado_Empleados_{aplicados_cons['desde']}_{aplicados_cons['hasta']}",
                        titulo_hoja="Consolidado_Empleados",
                        column_labels=cols_cons_excel,
                        btn_preparar_key="prep_rep_cons_xlsx",
                        label_preparar="📊 Preparar Consolidado por Empleado (Excel)",
                        label_descargar="📥 Descargar Consolidado por Empleado (Excel)",
                    )
                else:
                    st.caption("No se registran marcaciones para consolidar en el rango y filtros seleccionados.")

        render_asistente_ollama(
            "cons",
            "Consolidado por Empleado",
            df_resultado_cons,
            filtros_activos=filtros_cons,
        )

    # --------------------------------------------------------------------------
    # PESTAÑA 4: INCONSISTENCIAS, MARCACIONES SIN REGISTRO Y AUSENCIAS
    # --------------------------------------------------------------------------
    with tab_rep_inc:
        st.subheader("Inconsistencias, Marcaciones Sin Registro y Ausencias")
        df_inc = pd.DataFrame()
        filtros_inc = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            c_ih1, c_ih2 = st.columns([1.6, 1.6])
            with c_ih1:
                sel_hac_i_lbl, hac_i_id = _selector_hacienda(
                    "Hacienda:",
                    key="rep_inc_hac",
                    df_haciendas=df_haciendas,
                )
            with c_ih2:
                sel_area_i = _selector_area_hacienda(
                    "Área (Biométrico):",
                    key="rep_inc_area",
                    hac_id=hac_i_id,
                    mapa_areas_hac=mapa_areas_hac,
                    todas_areas_global=areas_fisicas,
                )

            with st.form("form_rep_inc", clear_on_submit=False):
                c_i1, c_i2, c_i3 = st.columns([1.2, 1.2, 1.8])
                with c_i1:
                    f_inc_ini = st.date_input("Fecha Desde:", value=date.today(), key="rep_inc_desde")
                with c_i2:
                    f_inc_fin = st.date_input("Fecha Hasta:", value=date.today(), key="rep_inc_hasta")
                with c_i3:
                    tipo_inc = st.selectbox(
                        "Tipo de incidencia:",
                        [
                            "Todas las incidencias",
                            "Marcación sin registro (PIN desconocido)",
                            "Marcación impar (falta entrada o salida)",
                            "Activo sin marcación",
                        ],
                        key="rep_inc_tipo",
                    )

                btn_buscar_inc = st.form_submit_button("🔎 Buscar", type="primary")

            filtros_actuales_inc = {
                "desde": f_inc_ini,
                "hasta": f_inc_fin,
                "tipo_incidencia": tipo_inc,
                "hacienda_lbl": sel_hac_i_lbl,
                "hac_id": hac_i_id,
                "area_biometrico": sel_area_i,
            }
            if "rep_inc_applied" not in st.session_state or btn_buscar_inc:
                st.session_state["rep_inc_applied"] = filtros_actuales_inc
                st.session_state["rep_inc_page"] = 1

            aplicados_inc = st.session_state["rep_inc_applied"]
            filtros_inc = {
                "desde": aplicados_inc["desde"],
                "hasta": aplicados_inc["hasta"],
                "tipo_incidencia": aplicados_inc["tipo_incidencia"],
                "hacienda": aplicados_inc["hacienda_lbl"],
                "area_biometrico": aplicados_inc["area_biometrico"] if aplicados_inc["area_biometrico"] is not None else "None",
            }

            if aplicados_inc["desde"] > aplicados_inc["hasta"]:
                st.warning("La fecha 'Desde' no puede ser mayor que 'Hasta'.")
            else:
                sql_inc, params_inc = construir_sql_inconsistencias(
                    hac_id=aplicados_inc["hac_id"],
                    area_filtro=aplicados_inc["area_biometrico"],
                    tipo_inc=aplicados_inc["tipo_incidencia"],
                )

                if sql_inc:
                    params_inc[0] = aplicados_inc["desde"]
                    params_inc[1] = aplicados_inc["hasta"]
                    params_inc[2] = aplicados_inc["desde"]
                    params_inc[3] = aplicados_inc["hasta"]
                    df_inc = _consultar_df_cacheado(sql_inc, tuple(params_inc))

                if df_inc.empty:
                    st.caption("No se encontraron incidencias para el rango y filtros seleccionados.")
                else:
                    cols_inc_cfg = {
                        "fecha": "Fecha",
                        "pin": "PIN / Cédula",
                        "colaborador": "Colaborador",
                        "hacienda": "Hacienda",
                        "area": "Área (Biométrico)",
                        "departamento": "Departamento",
                        "cargo": "Rol / Cargo",
                        "total_marcas": "Total Marcas",
                        "primera_marca": "Primera Marca",
                        "ultima_marca": "Última Marca",
                        "gracia_entrada_min": "Gracia Entrada (min)",
                        "gracia_salida_min": "Gracia Salida (min)",
                        "incidencia": "Diagnóstico / Incidencia",
                    }
                    _render_paginacion(
                        df_inc,
                        state_key="rep_inc_page",
                        column_config=cols_inc_cfg,
                        page_size=PAGE_SIZE,
                        etiqueta_total="incidencias",
                    )
                    _render_descarga_excel_bajo_demanda(
                        df_inc,
                        nombre_base=f"Inconsistencias_{aplicados_inc['desde']}_{aplicados_inc['hasta']}",
                        titulo_hoja="Inconsistencias",
                        column_labels=cols_inc_cfg,
                        btn_preparar_key="prep_rep_inc_xlsx",
                        label_preparar="📊 Preparar Inconsistencias (Excel)",
                        label_descargar="📥 Descargar Inconsistencias (Excel)",
                    )

        render_asistente_ollama(
            "inc",
            "Inconsistencias y Ausencias",
            df_inc,
            filtros_activos=filtros_inc,
        )