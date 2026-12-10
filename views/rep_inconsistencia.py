# -*- coding: utf-8 -*-
from datetime import date
import pandas as pd
import streamlit as st
from services.asistente_ollama import render_asistente_ollama
from rep_common import (
    PAGE_SIZE,
    consultar_df_cacheado,
    lbl,
    rango_excede_limite,
    render_descarga_excel_directa,
    render_paginacion,
    selector_area_hacienda,
    selector_hacienda,
)


def construir_sql_inconsistencias(
    hac_id=None,
    area_filtro=None,
    todas_areas_label="",
    tipo_inc_codigo=None,
    excluidos_areas=None,
):
    excl_list = sorted(excluidos_areas) if excluidos_areas else []
    area_limpia = str(area_filtro or "").strip()
    filtrar_area = bool(area_limpia and area_limpia != todas_areas_label)

    filtros_inc_marcas = [
        "(sin_registro_maestro OR tiene_marca_no_autorizada OR MOD(total_marcas, 2) <> 0)"
    ]
    params_inc_marcas = []

    if hac_id is not None:
        filtros_inc_marcas.append("hacienda_id = %s::int")
        params_inc_marcas.append(int(hac_id))

    if filtrar_area:
        filtros_inc_marcas.append("UPPER(TRIM(area)) = UPPER(TRIM(%s::text))")
        params_inc_marcas.append(area_limpia)

    if tipo_inc_codigo == "PIN_DESCONOCIDO":
        filtros_inc_marcas.append("sin_registro_maestro = TRUE")
    elif tipo_inc_codigo == "AREA_NO_AUTORIZADA":
        filtros_inc_marcas.append("(sin_registro_maestro = FALSE AND tiene_marca_no_autorizada = TRUE)")
    elif tipo_inc_codigo == "MARCA_IMPAR":
        filtros_inc_marcas.append("(sin_registro_maestro = FALSE AND MOD(total_marcas, 2) <> 0)")

    filtros_ausencias = ["COALESCE(e.activo, TRUE) = TRUE", "m_dia.pin_resuelto IS NULL"]
    params_ausencias = []

    if hac_id is not None:
        filtros_ausencias.append("eh.empacadora_id = %s::int")
        params_ausencias.append(int(hac_id))

    if filtrar_area:
        filtros_ausencias.append(
            """
            (
                UPPER(TRIM(COALESCE(eh.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                OR EXISTS (
                    SELECT 1
                    FROM dispositivos d_a
                    WHERE d_a.empacadora_id = eh.empacadora_id
                      AND UPPER(TRIM(COALESCE(d_a.rol, ''))) = UPPER(TRIM(%s::text))
                )
            )
            """
        )
        params_ausencias.extend([area_limpia, area_limpia])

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
                COALESCE(NULLIF(UPPER(TRIM(eh.area_autorizada)), ''), '') AS area,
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
            LEFT JOIN marcas_resumen_dia m_dia
                ON m_dia.fecha = f.fecha
               AND m_dia.pin_resuelto = e.pin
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
        marcas_rango AS (
            SELECT
                m.fecha_hora,
                m.fecha_hora::date AS fecha,
                m.pin_empleado,
                m.sn_dispositivo,
                fn_resolver_empleado_pin(m.pin_empleado) AS pin_resuelto
            FROM marcaciones m
            WHERE m.fecha_hora >= (%s::date)::timestamp
              AND m.fecha_hora < ((%s::date + interval '1 day'))::timestamp
        ),
        marcas_resumen_dia AS (
            SELECT DISTINCT
                fecha,
                pin_resuelto
            FROM marcas_rango
            WHERE pin_resuelto IS NOT NULL
        ),
        marcas_por_dia AS (
            SELECT
                mr.fecha,
                COALESCE(e.pin, mr.pin_empleado) AS pin,
                COALESCE(e.nombres, '') AS colaborador,
                COALESCE(emp.nombre, '') AS hacienda,
                COALESCE(d.empacadora_id, e.empacadora_id) AS hacienda_id,
                COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), '') AS area,
                COALESCE(dept.nombre, '') AS departamento,
                COALESCE(cg.nombre, '') AS cargo,
                COUNT(*) AS total_marcas,
                MIN(mr.fecha_hora) AS primera_marca,
                MAX(mr.fecha_hora) AS ultima_marca,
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
            FROM marcas_rango mr
            LEFT JOIN empleados e
                ON e.pin = mr.pin_resuelto
            LEFT JOIN departamentos dept
                ON e.departamento_id = dept.id
            LEFT JOIN cargos cg
                ON e.cargo_id = cg.id
            LEFT JOIN dispositivos d
                ON mr.sn_dispositivo = d.sn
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
                  AND mr.fecha >= asig.vigente_desde
                  AND (asig.vigente_hasta IS NULL OR mr.fecha <= asig.vigente_hasta)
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
            GROUP BY
                mr.fecha,
                COALESCE(e.pin, mr.pin_empleado),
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
    todos_params = [None, None, None, None] + excl_params_x3 + params_finales
    return sql, todos_params


def render(cat: dict) -> pd.DataFrame:
    df_haciendas = cat["haciendas"]
    mapa_areas_hac = cat["mapa_areas_hac"]
    areas_fisicas = cat["areas_fisicas"]
    excluidos_areas = cat["excluidos_areas"]
    lbls = cat["etiquetas"]
    tipos_inc_bd = cat["tipos_incidencia"]

    todas_areas_lbl = lbl(lbls, "TODAS_AREAS")
    btn_buscar_lbl = lbl(lbls, "BTN_BUSCAR")
    sugerencia_rango_lbl = lbl(lbls, "SUGERENCIA_RANGO_MES")
    warn_limite_rango_lbl = lbl(lbls, "WARN_LIMITE_RANGO_MES")

    df_inc = pd.DataFrame()
    filtros_inc = {}

    if df_haciendas.empty:
        st.caption(lbl(lbls, "SIN_HACIENDAS"))
        return df_inc

    inc_opts_map: dict[str, str] = {lbl(lbls, "TODAS_INCIDENCIAS"): "TODAS"}
    for item in tipos_inc_bd:
        if item["nombre"] and item["codigo"]:
            inc_opts_map[item["nombre"]] = item["codigo"]

    f_i1, f_i2, f_i3, f_i4, f_i5, f_i_btn = st.columns([1.45, 1.25, 1.05, 1.05, 1.50, 0.90])
    with f_i1:
        sel_hac_i_lbl, hac_i_id = selector_hacienda(
            lbl(lbls, "FILTRO_HACIENDA"),
            key="rep_inc_hac",
            df_haciendas=df_haciendas,
            todas_label=lbl(lbls, "TODAS_HACIENDAS"),
        )
    with f_i2:
        sel_area_i = selector_area_hacienda(
            lbl(lbls, "FILTRO_AREA"),
            key="rep_inc_area",
            hac_id=hac_i_id,
            mapa_areas_hac=mapa_areas_hac,
            todas_areas_global=areas_fisicas,
            todas_areas_label=todas_areas_lbl,
        )
    with f_i3:
        f_inc_ini = st.date_input(lbl(lbls, "FILTRO_FECHA_DESDE"), value=date.today(), key="rep_inc_desde")
    with f_i4:
        f_inc_fin = st.date_input(lbl(lbls, "FILTRO_FECHA_HASTA"), value=date.today(), key="rep_inc_hasta")
    with f_i5:
        tipo_inc_lbl = st.selectbox(
            lbl(lbls, "FILTRO_TIPO_INCIDENCIA"),
            list(inc_opts_map.keys()),
            key="rep_inc_tipo",
        )
    with f_i_btn:
        st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
        btn_buscar_inc = st.button(btn_buscar_lbl, key="btn_rep_inc_buscar", type="primary", use_container_width=True)

    tipo_inc_cod = inc_opts_map.get(tipo_inc_lbl, "TODAS")

    filtros_actuales = {
        "desde": f_inc_ini,
        "hasta": f_inc_fin,
        "tipo_incidencia_lbl": tipo_inc_lbl,
        "tipo_incidencia_cod": tipo_inc_cod,
        "hacienda_lbl": sel_hac_i_lbl,
        "hac_id": hac_i_id,
        "area_biometrico": sel_area_i,
    }
    if btn_buscar_inc:
        consultar_df_cacheado.clear()
        st.session_state["rep_inc_applied"] = filtros_actuales
        st.session_state["rep_inc_page"] = 1
        st.session_state["rep_inc_ejecutado"] = True

    aplicados = st.session_state.get("rep_inc_applied", filtros_actuales)
    filtros_inc = {
        "desde": aplicados["desde"],
        "hasta": aplicados["hasta"],
        "tipo_incidencia": aplicados["tipo_incidencia_lbl"],
        "hacienda": aplicados["hacienda_lbl"],
        "area_biometrico": aplicados["area_biometrico"],
    }

    if not st.session_state.get("rep_inc_ejecutado"):
        st.caption(f"Seleccione los filtros y pulse **{btn_buscar_lbl}** para auditar inconsistencias y ausencias.")
    elif aplicados["desde"] > aplicados["hasta"]:
        st.warning(lbl(lbls, "WARN_RANGO_FECHAS"))
    elif rango_excede_limite(aplicados["desde"], aplicados["hasta"]):
        st.warning(warn_limite_rango_lbl)
    else:
        sql_inc, params_inc = construir_sql_inconsistencias(
            hac_id=aplicados["hac_id"],
            area_filtro=aplicados["area_biometrico"],
            todas_areas_label=todas_areas_lbl,
            tipo_inc_codigo=aplicados["tipo_incidencia_cod"],
            excluidos_areas=excluidos_areas,
        )

        if sql_inc:
            idx_fechas_marc = 2 + (len(excluidos_areas) * 3)
            params_inc[0] = aplicados["desde"]
            params_inc[1] = aplicados["hasta"]
            params_inc[idx_fechas_marc] = aplicados["desde"]
            params_inc[idx_fechas_marc + 1] = aplicados["hasta"]
            df_inc = consultar_df_cacheado(sql_inc, tuple(params_inc))

        if df_inc.empty:
            st.info(lbl(lbls, "SIN_RESULTADOS_INCIDENCIAS"))
        else:
            cols_inc_cfg = {
                "fecha": lbl(lbls, "COL_FECHA"),
                "pin": lbl(lbls, "COL_CEDULA"),
                "colaborador": lbl(lbls, "COL_COLABORADOR"),
                "hacienda": lbl(lbls, "COL_HACIENDA"),
                "area": lbl(lbls, "COL_AREA"),
                "departamento": lbl(lbls, "COL_DEPTO"),
                "cargo": lbl(lbls, "COL_CARGO"),
                "total_marcas": lbl(lbls, "COL_TOTAL_MARCAS"),
                "primera_marca": lbl(lbls, "COL_PRIMERA_MARCA"),
                "ultima_marca": lbl(lbls, "COL_ULTIMA_MARCA"),
                "gracia_entrada_min": lbl(lbls, "COL_GRACIA_ENTRADA"),
                "gracia_salida_min": lbl(lbls, "COL_GRACIA_SALIDA"),
                "codigo_incidencia": lbl(lbls, "COL_INCIDENCIA"),
            }
            render_paginacion(
                df_inc,
                state_key="rep_inc_page",
                column_config=cols_inc_cfg,
                page_size=PAGE_SIZE,
                etiqueta_total=lbl(lbls, "TOTAL_INCIDENCIAS"),
            )
            render_descarga_excel_directa(
                df_inc,
                nombre_base=f"{lbl(lbls, 'ARCHIVO_INCONSISTENCIAS')}_{aplicados['desde']}_{aplicados['hasta']}",
                titulo_hoja=lbl(lbls, "HOJA_INCONSISTENCIAS"),
                column_labels=cols_inc_cfg,
                key_prefix="rep_inc_xlsx",
                label_descargar=lbl(lbls, "BTN_DL_INCONSISTENCIAS"),
                label_total=lbl(lbls, "TOTAL_INCIDENCIAS"),
                sugerencia_rango=sugerencia_rango_lbl,
            )

    render_asistente_ollama(
        "inc",
        lbl(lbls, "TAB_INCONSISTENCIAS"),
        df_inc,
        filtros_activos=filtros_inc,
    )

    return df_inc