from datetime import date
import math
import pandas as pd
import streamlit as st
from services.asistente_ollama import render_asistente_ollama
from excel_engine import generar_excel_reporte_df
from db import get_conn

PAGE_SIZE = 10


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


def _render_titulo_con_ayuda(titulo: str, ayuda: str):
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
                  WHERE m.fecha_hora::date = f.fecha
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
            WHERE m.fecha_hora::date BETWEEN %s::date AND %s::date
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
    _render_titulo_con_ayuda(
        "Reportes y Auditoría",
        "Generación de reportes detallados de personal",
    )

    df_companias = run_query("""
        SELECT id, nombre
        FROM companias
        WHERE activa = TRUE
        ORDER BY nombre ASC;
    """, fetch=True)

    df_haciendas = run_query("""
        SELECT e.id, e.compania_id, e.codigo, e.nombre, c.nombre AS compania
        FROM empacadoras e
        JOIN companias c ON e.compania_id = c.id
        WHERE e.activa = TRUE
        ORDER BY c.nombre ASC, e.codigo ASC;
    """, fetch=True)

    df_areas_fisicas = run_query("""
        SELECT DISTINCT UPPER(TRIM(rol)) AS area
        FROM dispositivos
        WHERE rol IS NOT NULL AND TRIM(rol) <> ''
        UNION
        SELECT DISTINCT UPPER(TRIM(nombre)) AS area
        FROM areas_biometricos
        WHERE activa = TRUE AND nombre IS NOT NULL AND TRIM(nombre) <> ''
        UNION
        SELECT DISTINCT UPPER(TRIM(area_autorizada)) AS area
        FROM empleado_haciendas
        WHERE area_autorizada IS NOT NULL AND TRIM(area_autorizada) <> '' AND UPPER(TRIM(area_autorizada)) <> 'GENERAL'
        ORDER BY area ASC;
    """, fetch=True)
    areas_fisicas = df_areas_fisicas["area"].tolist() if not df_areas_fisicas.empty else []

    df_departamentos = run_query("""
        SELECT DISTINCT TRIM(nombre) AS departamento
        FROM departamentos
        WHERE activo = TRUE AND nombre IS NOT NULL AND TRIM(nombre) <> ''
        ORDER BY departamento ASC;
    """, fetch=True)
    departamentos_disponibles = (
        df_departamentos["departamento"].tolist() if not df_departamentos.empty else []
    )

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
            col_f1, col_f2, col_f3, col_f4, col_f5 = st.columns([1.2, 1.4, 1.3, 1.3, 1.3])

            with col_f1:
                comp_opts = {"Todas las empresas": None}
                for _, r in df_companias.iterrows():
                    comp_opts[str(r["nombre"])] = int(r["id"])
                sel_comp_lbl = st.selectbox("Empresa:", list(comp_opts.keys()), key="rep_emp_comp")
                comp_id_filtro = comp_opts[sel_comp_lbl]

            with col_f2:
                df_hac_filtradas = df_haciendas
                if comp_id_filtro is not None:
                    df_hac_filtradas = df_haciendas[df_haciendas["compania_id"] == comp_id_filtro]

                hac_opts = {"Todas las haciendas": None}
                for _, r in df_hac_filtradas.iterrows():
                    hac_opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
                sel_hac_lbl = st.selectbox("Hacienda:", list(hac_opts.keys()), key="rep_emp_hac")
                hac_id_filtro = hac_opts[sel_hac_lbl]

            with col_f3:
                area_opts = ["Todas las áreas"] + areas_fisicas
                sel_area_emp = st.selectbox("Área (Biométrico):", area_opts, key="rep_emp_area")

            with col_f4:
                depto_opts = ["Todos los departamentos"] + departamentos_disponibles
                sel_depto_emp = st.selectbox("Departamento:", depto_opts, key="rep_emp_depto")

            with col_f5:
                busqueda_cedula = st.text_input(
                    "Buscar por Cédula / PIN:",
                    placeholder="Ej: 0928...",
                    key="rep_emp_cedula",
                )

            filtros_emps = {
                "empresa": sel_comp_lbl,
                "hacienda": sel_hac_lbl,
                "area_biometrico": sel_area_emp,
                "departamento": sel_depto_emp,
                "cedula_pin": busqueda_cedula.strip(),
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

            if comp_id_filtro is not None:
                conds.append("c_hac.id = %s::int")
                params_emp.append(int(comp_id_filtro))

            if hac_id_filtro is not None:
                conds.append("emp.pin IN (SELECT pin_empleado FROM empleado_haciendas WHERE empacadora_id = %s::int)")
                params_emp.append(int(hac_id_filtro))

            if sel_area_emp != "Todas las áreas":
                area_str = str(sel_area_emp).upper()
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

            if sel_depto_emp != "Todos los departamentos":
                conds.append("UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)")
                params_emp.append(str(sel_depto_emp))

            if busqueda_cedula.strip():
                conds.append("(emp.pin ILIKE %s::text OR COALESCE(emp.cedula, '') ILIKE %s::text)")
                termino = f"%{busqueda_cedula.strip()}%"
                params_emp.extend([termino, termino])

            if conds:
                sql_emp += " WHERE " + " AND ".join(conds)

            sql_emp += (
                " GROUP BY emp.pin, emp.nombres, dept.nombre, cg.nombre, emp.fecha_contratacion, emp.activo"
                " ORDER BY emp.nombres ASC;"
            )
            df_resultado_emps = run_query(sql_emp, tuple(params_emp) if params_emp else None, fetch=True)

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
                excel_emp_buf, excel_emp_name = generar_excel_reporte_df(
                    df_resultado_emps,
                    nombre_base="Empleados_Area_Hacienda",
                    titulo_hoja="Empleados",
                    column_labels=cols_emp_cfg,
                )
                st.download_button(
                    label="📥 Descargar Empleados (Excel)",
                    data=excel_emp_buf,
                    file_name=excel_emp_name,
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key="dl_rep_emp_xlsx",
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
    # PESTAÑA 2: MARCACIONES (ASISTENCIA / COMEDOR)
    # --------------------------------------------------------------------------
    with tab_rep_marc:
        df_resultado_marc = pd.DataFrame()
        filtros_marc = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            c_m1, c_m2, c_m3, c_m4, c_m5, c_m6 = st.columns([1.15, 1.15, 1.4, 1.3, 1.2, 1.3])
            with c_m1:
                f_ini = st.date_input("Fecha Desde:", value=date.today(), key="rep_f_ini")
            with c_m2:
                f_fin = st.date_input("Fecha Hasta:", value=date.today(), key="rep_f_fin")
            with c_m3:
                hac_marc_opts = {"Todas las haciendas": None}
                for _, r in df_haciendas.iterrows():
                    hac_marc_opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
                sel_hac_m_lbl = st.selectbox("Hacienda:", list(hac_marc_opts.keys()), key="rep_marc_hac")
                hac_m_id = hac_marc_opts[sel_hac_m_lbl]
            with c_m4:
                area_marc_opts = ["Todas las áreas"] + areas_fisicas
                sel_area_m = st.selectbox("Área (Biométrico):", area_marc_opts, key="rep_marc_area")
            with c_m5:
                filtro_cedula_marc = st.text_input(
                    "Cédula / PIN:",
                    placeholder="Ej: 0912345678",
                    key="rep_marc_cedula",
                )
            with c_m6:
                depto_marc_opts = ["Todos los departamentos"] + departamentos_disponibles
                sel_depto_m = st.selectbox("Departamento:", depto_marc_opts, key="rep_marc_depto")

            filtros_marc = {
                "desde": f_ini,
                "hasta": f_fin,
                "hacienda": sel_hac_m_lbl,
                "area_biometrico": sel_area_m,
                "departamento": sel_depto_m,
                "cedula_pin": filtro_cedula_marc.strip(),
            }

            sql_marc = """
                SELECT
                    m.fecha_hora,
                    m.pin_empleado AS cedula,
                    COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                    COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda_ubicacion,
                    COALESCE(d.rol, 'Sin Área') AS area_biometrico,
                    COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                    COALESCE(cg.nombre, 'Sin cargo') AS cargo
                FROM marcaciones m
                LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
                LEFT JOIN departamentos dept ON e.departamento_id = dept.id
                LEFT JOIN cargos cg ON e.cargo_id = cg.id
                LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                LEFT JOIN empacadoras emp ON d.empacadora_id = emp.id
            """
            conds_m = [
                "m.fecha_hora::date >= %s::date",
                "m.fecha_hora::date <= %s::date",
            ]
            params_m = [f_ini, f_fin]

            if hac_m_id is not None:
                conds_m.append("d.empacadora_id = %s::int")
                params_m.append(int(hac_m_id))

            if sel_area_m != "Todas las áreas":
                conds_m.append("UPPER(COALESCE(d.rol, '')) = UPPER(%s::text)")
                params_m.append(str(sel_area_m))

            if filtro_cedula_marc.strip():
                conds_m.append("(m.pin_empleado ILIKE %s::text OR COALESCE(e.cedula, '') ILIKE %s::text)")
                termino_m = f"%{filtro_cedula_marc.strip()}%"
                params_m.extend([termino_m, termino_m])

            if sel_depto_m != "Todos los departamentos":
                conds_m.append("UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)")
                params_m.append(str(sel_depto_m))

            if conds_m:
                sql_marc += " WHERE " + " AND ".join(conds_m)

            sql_marc += " ORDER BY m.fecha_hora DESC;"
            df_resultado_marc = run_query(sql_marc, tuple(params_m), fetch=True)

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
                excel_marc_buf, excel_marc_name = generar_excel_reporte_df(
                    df_resultado_marc,
                    nombre_base=f"Auditoria_Marcaciones_{f_ini}_{f_fin}",
                    titulo_hoja="Marcaciones",
                    column_labels=cols_marc_cfg,
                )
                st.download_button(
                    label="📥 Descargar Marcaciones (Excel)",
                    data=excel_marc_buf,
                    file_name=excel_marc_name,
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key="dl_rep_marc_xlsx",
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
            c_c1, c_c2, c_c3, c_c4, c_c5, c_c6 = st.columns([1.15, 1.15, 1.4, 1.3, 1.2, 1.3])
            with c_c1:
                f_c_ini = st.date_input("Fecha Desde:", value=date.today(), key="rep_c_f_ini")
            with c_c2:
                f_c_fin = st.date_input("Fecha Hasta:", value=date.today(), key="rep_c_f_fin")
            with c_c3:
                hac_c_opts = {"Todas las haciendas": None}
                for _, r in df_haciendas.iterrows():
                    hac_c_opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
                sel_hac_c_lbl = st.selectbox("Hacienda:", list(hac_c_opts.keys()), key="rep_c_hac")
                hac_c_id = hac_c_opts[sel_hac_c_lbl]
            with c_c4:
                area_c_opts = ["Todas las áreas"] + areas_fisicas
                sel_c_area = st.selectbox("Área (Biométrico):", area_c_opts, key="rep_c_area")
            with c_c5:
                filtro_cedula_c = st.text_input(
                    "Cédula / PIN:",
                    placeholder="Ej: 0912345678",
                    key="rep_c_cedula",
                )
            with c_c6:
                depto_c_opts = ["Todos los departamentos"] + departamentos_disponibles
                sel_depto_c = st.selectbox("Departamento:", depto_c_opts, key="rep_c_depto")

            filtros_cons = {
                "desde": f_c_ini,
                "hasta": f_c_fin,
                "hacienda": sel_hac_c_lbl,
                "area_biometrico": sel_c_area,
                "departamento": sel_depto_c,
                "cedula_pin": filtro_cedula_c.strip(),
            }

            if f_c_ini > f_c_fin:
                st.warning("La fecha 'Desde' no puede ser mayor que 'Hasta'.")
            else:
                sql_cons = """
                    SELECT
                        m.fecha_hora,
                        m.pin_empleado AS cedula,
                        COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                        COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda_ubicacion,
                        COALESCE(d.rol, 'Sin Área') AS area_biometrico,
                        COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                        COALESCE(cg.nombre, 'Sin cargo') AS cargo
                    FROM marcaciones m
                    LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
                    LEFT JOIN departamentos dept ON e.departamento_id = dept.id
                    LEFT JOIN cargos cg ON e.cargo_id = cg.id
                    LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                    LEFT JOIN empacadoras emp ON d.empacadora_id = emp.id
                """
                conds_c = [
                    "m.fecha_hora::date >= %s::date",
                    "m.fecha_hora::date <= %s::date",
                ]
                params_c = [f_c_ini, f_c_fin]

                if hac_c_id is not None:
                    conds_c.append("d.empacadora_id = %s::int")
                    params_c.append(int(hac_c_id))

                if sel_c_area != "Todas las áreas":
                    conds_c.append("UPPER(COALESCE(d.rol, '')) = UPPER(%s::text)")
                    params_c.append(str(sel_c_area))

                if filtro_cedula_c.strip():
                    conds_c.append("(m.pin_empleado ILIKE %s::text OR COALESCE(e.cedula, '') ILIKE %s::text)")
                    termino_c = f"%{filtro_cedula_c.strip()}%"
                    params_c.extend([termino_c, termino_c])

                if sel_depto_c != "Todos los departamentos":
                    conds_c.append("UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)")
                    params_c.append(str(sel_depto_c))

                if conds_c:
                    sql_cons += " WHERE " + " AND ".join(conds_c)

                sql_cons += " ORDER BY m.fecha_hora ASC;"
                df_raw_cons = run_query(sql_cons, tuple(params_c), fetch=True)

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
                    excel_cons_buf, excel_cons_name = generar_excel_reporte_df(
                        df_resultado_cons,
                        nombre_base=f"Consolidado_Empleados_{f_c_ini}_{f_c_fin}",
                        titulo_hoja="Consolidado_Empleados",
                        column_labels=cols_cons_excel,
                    )
                    st.download_button(
                        label="📥 Descargar Consolidado por Empleado (Excel)",
                        data=excel_cons_buf,
                        file_name=excel_cons_name,
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        key="dl_rep_cons_xlsx",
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
            c_i1, c_i2, c_i3, c_i4, c_i5 = st.columns([1.15, 1.15, 1.7, 1.4, 1.3])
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
            with c_i4:
                hac_inc_opts = {"Todas las haciendas": None}
                for _, r in df_haciendas.iterrows():
                    hac_inc_opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
                sel_hac_i_lbl = st.selectbox("Hacienda:", list(hac_inc_opts.keys()), key="rep_inc_hac")
                hac_i_id = hac_inc_opts[sel_hac_i_lbl]
            with c_i5:
                area_inc_opts = ["Todas las áreas"] + areas_fisicas
                sel_area_i = st.selectbox("Área (Biométrico):", area_inc_opts, key="rep_inc_area")

            filtros_inc = {
                "desde": f_inc_ini,
                "hasta": f_inc_fin,
                "tipo_incidencia": tipo_inc,
                "hacienda": sel_hac_i_lbl,
                "area_biometrico": sel_area_i,
            }

            if f_inc_ini > f_inc_fin:
                st.warning("La fecha 'Desde' no puede ser mayor que 'Hasta'.")
            else:
                sql_inc, params_inc = construir_sql_inconsistencias(
                    hac_id=hac_i_id,
                    area_filtro=sel_area_i,
                    tipo_inc=tipo_inc,
                )

                if sql_inc:
                    params_inc[0] = f_inc_ini
                    params_inc[1] = f_inc_fin
                    params_inc[2] = f_inc_ini
                    params_inc[3] = f_inc_fin
                    df_inc = run_query(sql_inc, tuple(params_inc), fetch=True)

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
                    excel_inc_buf, excel_inc_name = generar_excel_reporte_df(
                        df_inc,
                        nombre_base=f"Inconsistencias_{f_inc_ini}_{f_inc_fin}",
                        titulo_hoja="Inconsistencias",
                        column_labels=cols_inc_cfg,
                    )
                    st.download_button(
                        label="📥 Descargar Inconsistencias (Excel)",
                        data=excel_inc_buf,
                        file_name=excel_inc_name,
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        key="dl_rep_inc_xlsx",
                    )

        render_asistente_ollama(
            "inc",
            "Inconsistencias y Ausencias",
            df_inc,
            filtros_activos=filtros_inc,
        )