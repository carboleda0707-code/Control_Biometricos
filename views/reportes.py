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


def _render_paginacion(df: pd.DataFrame, state_key: str, column_config: dict | None = None, page_size: int = PAGE_SIZE):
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

    c_prev, c_info, c_next = st.columns([1, 4, 1])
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


def construir_sql_inconsistencias(hac_id=None, area_filtro=None, tipo_inc=None):
    """Construye la consulta de inconsistencias aplicando filtros de hacienda, área e incidencia en SQL."""
    filtros_inc_marcas = ["(sin_registro_maestro OR MOD(total_marcas, 2) <> 0)"]
    params_inc_marcas = []

    if hac_id is not None:
        filtros_inc_marcas.append("hacienda_id = %s::int")
        params_inc_marcas.append(int(hac_id))

    if area_filtro and area_filtro != "Todas las áreas":
        filtros_inc_marcas.append("area = %s::text")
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
        filtros_ausencias.append("eh.area_autorizada = %s::text")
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
                departamento,
                cargo,
                area,
                dispositivo_sn,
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
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                eh.area_autorizada AS area,
                'Sin marcación en el día'::text AS dispositivo_sn,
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
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                COALESCE(d.rol, e.area, 'Sin Área') AS area,
                COALESCE(CONCAT(d.nombre, ' (', m.sn_dispositivo, ')'), m.sn_dispositivo) AS dispositivo_sn,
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
                COALESCE(dept.nombre, 'Sin departamento'),
                COALESCE(cg.nombre, 'Sin cargo'),
                COALESCE(d.rol, e.area, 'Sin Área'),
                COALESCE(CONCAT(d.nombre, ' (', m.sn_dispositivo, ')'), m.sn_dispositivo),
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
    st.title("Reportes y Auditoría")
    st.caption("Generación de reportes detallados de personal")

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

    df_dispositivos = run_query("""
        SELECT
            d.sn,
            d.nombre AS dispositivo,
            d.rol,
            d.empacadora_id,
            COALESCE(emp.codigo, '') AS codigo_hac,
            COALESCE(emp.nombre, 'Sin Hacienda') AS nombre_hac
        FROM dispositivos d
        LEFT JOIN empacadoras emp ON d.empacadora_id = emp.id
        ORDER BY nombre_hac ASC, d.rol ASC, d.nombre ASC;
    """, fetch=True)

    df_areas_base = run_query("""
        SELECT DISTINCT UPPER(TRIM(area)) AS area
        FROM empleados
        WHERE area IS NOT NULL AND TRIM(area) <> ''
        UNION
        SELECT DISTINCT UPPER(TRIM(nombre)) AS area
        FROM departamentos
        WHERE activo = TRUE AND nombre IS NOT NULL AND TRIM(nombre) <> ''
        UNION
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
    areas_disponibles = df_areas_base["area"].tolist() if not df_areas_base.empty else []

    tab_rep_emps, tab_rep_marc, tab_rep_inc = st.tabs([
        "Empleados por Área / Hacienda",
        "Marcaciones (Asistencia / Comedor)",
        "Inconsistencias y Ausencias",
    ])

    # --------------------------------------------------------------------------
    # PESTAÑA 1: REPORTE DE EMPLEADOS POR ÁREA / HACIENDA (MÁX. 10 POR PÁGINA)
    # --------------------------------------------------------------------------
    with tab_rep_emps:
        st.subheader("Filtrar Personal y Autorizaciones")
        df_resultado_emps = pd.DataFrame()
        filtros_emps = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            col_f1, col_f2, col_f3, col_f4, col_f5 = st.columns(5)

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
                sel_hac_lbl = st.selectbox("Hacienda / Localidad:", list(hac_opts.keys()), key="rep_emp_hac")
                hac_id_filtro = hac_opts[sel_hac_lbl]

            with col_f3:
                ubic_opts = {"Todas las ubicaciones": None}
                df_disp_filtrados = df_dispositivos
                if hac_id_filtro is not None:
                    df_disp_filtrados = df_dispositivos[df_dispositivos["empacadora_id"] == hac_id_filtro]

                for _, r in df_disp_filtrados.iterrows():
                    h_id = int(r["empacadora_id"]) if pd.notna(r["empacadora_id"]) else None
                    rol_val = str(r["rol"] or "").strip().upper()
                    cod_hac = str(r["codigo_hac"] or "").strip()
                    nom_hac = str(r["nombre_hac"] or "Sin Hacienda").strip()
                    nom_disp = str(r["dispositivo"] or "").strip()
                    prefijo = f"[{cod_hac}] " if cod_hac else ""
                    etiqueta = f"{prefijo}{nom_hac} + {rol_val.title()} ({nom_disp})"
                    ubic_opts[etiqueta] = ("DISPOSITIVO", h_id, rol_val, str(r["sn"]))

                for rol_rapido in areas_disponibles:
                    etiqueta_rol = f"Área / Localidad: {rol_rapido.title()}"
                    ubic_opts[etiqueta_rol] = ("ROL", hac_id_filtro, rol_rapido, None)

                sel_ubic_lbl = st.selectbox("Ubicación del biométrico:", list(ubic_opts.keys()), key="rep_emp_ubic")
                ubic_filtro = ubic_opts[sel_ubic_lbl]

            with col_f4:
                area_opts = ["Todas las áreas"] + areas_disponibles
                sel_area = st.selectbox("Área / Localidad:", area_opts, key="rep_emp_area")

            with col_f5:
                busqueda_cedula = st.text_input(
                    "Buscar por Cédula / PIN:",
                    placeholder="Ej: 0928...",
                    key="rep_emp_cedula",
                )

            filtros_emps = {
                "empresa": sel_comp_lbl,
                "hacienda": sel_hac_lbl,
                "ubicacion": sel_ubic_lbl,
                "area": sel_area,
                "cedula_pin": busqueda_cedula.strip(),
            }

            sql_emp = """
                SELECT DISTINCT
                    emp.pin AS cedula,
                    emp.nombres,
                    COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                    COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                    COALESCE(emp.area, dept.nombre, 'Sin área') AS area,
                    emp.fecha_contratacion,
                    emp.activo,
                    STRING_AGG(DISTINCT CONCAT('[', e_hac.codigo, '] ', e_hac.nombre), ', ') AS haciendas_autorizadas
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

            if ubic_filtro is not None:
                modo_ubic, ubic_hac_id, ubic_rol, ubic_sn = ubic_filtro
                if modo_ubic == "DISPOSITIVO" and ubic_sn:
                    sub_conds = ["m_u.sn_dispositivo = %s::text"]
                    sub_params = [str(ubic_sn)]
                    if ubic_hac_id is not None:
                        sub_conds.append("d_u.empacadora_id = %s::int")
                        sub_params.append(int(ubic_hac_id))
                    conds.append(f"""
                        (
                            EXISTS (
                                SELECT 1
                                FROM marcaciones m_u
                                JOIN dispositivos d_u ON m_u.sn_dispositivo = d_u.sn
                                WHERE fn_resolver_empleado_pin(m_u.pin_empleado) = emp.pin
                                  AND {" AND ".join(sub_conds)}
                            )
                            OR (
                                UPPER(COALESCE(emp.area, '')) = UPPER(%s::text)
                                OR UPPER(COALESCE(dept.nombre, '')) = UPPER(%s::text)
                            )
                        )
                    """)
                    params_emp.extend(sub_params)
                    params_emp.extend([str(ubic_rol), str(ubic_rol)])
                elif ubic_rol:
                    rol_str = str(ubic_rol).upper()
                    sub_conds = ["UPPER(COALESCE(d_r.rol, '')) = %s::text"]
                    sub_params = [rol_str]
                    if ubic_hac_id is not None:
                        sub_conds.append("d_r.empacadora_id = %s::int")
                        sub_params.append(int(ubic_hac_id))

                    conds.append(f"""
                        (
                            UPPER(COALESCE(emp.area, '')) = %s::text
                            OR UPPER(COALESCE(dept.nombre, '')) = %s::text
                            OR EXISTS (
                                SELECT 1
                                FROM empleado_haciendas eh_r
                                WHERE eh_r.pin_empleado = emp.pin
                                  AND UPPER(COALESCE(eh_r.area_autorizada, '')) = %s::text
                            )
                            OR EXISTS (
                                SELECT 1
                                FROM marcaciones m_r
                                JOIN dispositivos d_r ON m_r.sn_dispositivo = d_r.sn
                                WHERE fn_resolver_empleado_pin(m_r.pin_empleado) = emp.pin
                                  AND {" AND ".join(sub_conds)}
                            )
                        )
                    """)
                    params_emp.extend([rol_str, rol_str, rol_str])
                    params_emp.extend(sub_params)

            if sel_area != "Todas las áreas":
                area_str = str(sel_area).upper()
                conds.append("""
                    (
                        UPPER(COALESCE(emp.area, '')) = %s::text
                        OR UPPER(COALESCE(dept.nombre, '')) = %s::text
                        OR EXISTS (
                            SELECT 1
                            FROM empleado_haciendas eh_a
                            WHERE eh_a.pin_empleado = emp.pin
                              AND UPPER(COALESCE(eh_a.area_autorizada, '')) = %s::text
                        )
                    )
                """)
                params_emp.extend([area_str, area_str, area_str])

            if busqueda_cedula.strip():
                conds.append("(emp.pin ILIKE %s::text OR COALESCE(emp.cedula, '') ILIKE %s::text)")
                termino = f"%{busqueda_cedula.strip()}%"
                params_emp.extend([termino, termino])

            if conds:
                sql_emp += " WHERE " + " AND ".join(conds)

            sql_emp += (
                " GROUP BY emp.pin, emp.nombres, dept.nombre, cg.nombre, emp.area, emp.fecha_contratacion, emp.activo"
                " ORDER BY emp.nombres ASC;"
            )
            df_resultado_emps = run_query(sql_emp, tuple(params_emp) if params_emp else None, fetch=True)

            if not df_resultado_emps.empty:
                st.caption(f"Total colaboradores encontrados: {len(df_resultado_emps)} (máximo {PAGE_SIZE} por página)")
                cols_emp_cfg = {
                    "cedula": "Cédula / PIN",
                    "nombres": "Apellidos y Nombres",
                    "departamento": "Departamento",
                    "cargo": "Cargo",
                    "area": "Área / Localidad",
                    "fecha_contratacion": "Fecha Contratación",
                    "activo": "Activo",
                    "haciendas_autorizadas": "Haciendas Autorizadas",
                }
                _render_paginacion(
                    df_resultado_emps,
                    state_key="rep_emp_page",
                    column_config=cols_emp_cfg,
                    page_size=PAGE_SIZE,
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
    # PESTAÑA 2: REPORTE DE MARCACIONES (ASISTENCIA / COMEDOR)
    # --------------------------------------------------------------------------
    with tab_rep_marc:
        st.subheader("Auditoría de Marcaciones (Empaque vs Comedor)")
        df_resultado_marc = pd.DataFrame()
        filtros_marc = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            c_m1, c_m2, c_m3, c_m4 = st.columns(4)
            with c_m1:
                f_ini = st.date_input("Fecha Desde:", value=date.today(), key="rep_f_ini")
            with c_m2:
                f_fin = st.date_input("Fecha Hasta:", value=date.today(), key="rep_f_fin")
            with c_m3:
                hac_marc_opts = {"Todas las haciendas": None}
                for _, r in df_haciendas.iterrows():
                    hac_marc_opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
                sel_hac_m_lbl = st.selectbox("Hacienda Ubicación:", list(hac_marc_opts.keys()), key="rep_marc_hac")
                hac_m_id = hac_marc_opts[sel_hac_m_lbl]
            with c_m4:
                rol_opts = ["Todos los roles"] + areas_disponibles
                sel_rol = st.selectbox("Área / Rol del Dispositivo:", rol_opts, key="rep_marc_rol")

            c_m5, c_m6 = st.columns(2)
            with c_m5:
                filtro_cedula_marc = st.text_input(
                    "Filtrar por Cédula / PIN específico (Opcional):",
                    placeholder="Ej: 0912345678",
                    key="rep_marc_cedula",
                )
            with c_m6:
                area_marc_opts = ["Todas las áreas"] + areas_disponibles
                sel_area_m = st.selectbox("Área del Colaborador:", area_marc_opts, key="rep_marc_area")

            filtros_marc = {
                "desde": f_ini,
                "hasta": f_fin,
                "hacienda": sel_hac_m_lbl,
                "rol_dispositivo": sel_rol,
                "area_empleado": sel_area_m,
                "cedula_pin": filtro_cedula_marc.strip(),
            }

            sql_marc = """
                SELECT m.fecha_hora, m.pin_empleado AS cedula,
                       COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                       COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                       COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                       COALESCE(e.area, 'N/D') AS area_empleado,
                       d.nombre AS dispositivo, d.rol AS rol_dispositivo,
                       emp.nombre AS hacienda_ubicacion, m.estado_verificacion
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

            if sel_rol != "Todos los roles":
                conds_m.append("UPPER(COALESCE(d.rol, '')) = UPPER(%s::text)")
                params_m.append(str(sel_rol))

            if filtro_cedula_marc.strip():
                conds_m.append("(m.pin_empleado ILIKE %s::text OR COALESCE(e.cedula, '') ILIKE %s::text)")
                termino_m = f"%{filtro_cedula_marc.strip()}%"
                params_m.extend([termino_m, termino_m])

            if sel_area_m != "Todas las áreas":
                conds_m.append("UPPER(COALESCE(e.area, '')) = UPPER(%s::text)")
                params_m.append(str(sel_area_m))

            if conds_m:
                sql_marc += " WHERE " + " AND ".join(conds_m)

            sql_marc += " ORDER BY m.fecha_hora DESC;"
            df_resultado_marc = run_query(sql_marc, tuple(params_m), fetch=True)

            if not df_resultado_marc.empty:
                st.caption(f"Marcaciones encontradas: {len(df_resultado_marc)}")
                cols_marc_cfg = {
                    "fecha_hora": "Fecha y Hora",
                    "cedula": "Cédula / PIN",
                    "empleado": "Colaborador",
                    "departamento": "Departamento",
                    "cargo": "Cargo",
                    "area_empleado": "Área de Trabajo",
                    "dispositivo": "Reloj Biométrico",
                    "rol_dispositivo": "Rol",
                    "hacienda_ubicacion": "Hacienda Ubicación",
                    "estado_verificacion": "Estado",
                }
                _render_paginacion(
                    df_resultado_marc,
                    state_key="rep_marc_page",
                    column_config=cols_marc_cfg,
                    page_size=PAGE_SIZE,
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
    # PESTAÑA 3: INCONSISTENCIAS, MARCACIONES SIN REGISTRO Y AUSENCIAS
    # --------------------------------------------------------------------------
    with tab_rep_inc:
        st.subheader("Inconsistencias, Marcaciones Sin Registro y Ausencias")
        st.caption("Detecta PINs desconocidos, marcaciones impares (falta entrada o salida) y colaboradores activos sin marcación.")
        df_inc = pd.DataFrame()
        filtros_inc = {}

        if df_haciendas.empty:
            st.caption("No hay haciendas registradas en el sistema.")
        else:
            c_i1, c_i2, c_i3 = st.columns(3)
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

            c_i4, c_i5 = st.columns(2)
            with c_i4:
                hac_inc_opts = {"Todas las haciendas": None}
                for _, r in df_haciendas.iterrows():
                    hac_inc_opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
                sel_hac_i_lbl = st.selectbox("Hacienda:", list(hac_inc_opts.keys()), key="rep_inc_hac")
                hac_i_id = hac_inc_opts[sel_hac_i_lbl]
            with c_i5:
                area_inc_opts = ["Todas las áreas"] + areas_disponibles
                sel_area_i = st.selectbox("Área:", area_inc_opts, key="rep_inc_area")

            filtros_inc = {
                "desde": f_inc_ini,
                "hasta": f_inc_fin,
                "tipo_incidencia": tipo_inc,
                "hacienda": sel_hac_i_lbl,
                "area": sel_area_i,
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
                        "departamento": "Departamento",
                        "cargo": "Cargo",
                        "area": "Área",
                        "dispositivo_sn": "Dispositivo / SN",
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