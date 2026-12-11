# -*- coding: utf-8 -*-
from datetime import date
from io import BytesIO
import math
import pandas as pd
import streamlit as st
from db import get_conn
from excel_engine import generar_excel_reporte_df

PAGE_SIZE = 10
MAX_DIAS_RANGO = 31

MODOS_RRHH_MANUAL = {
    "Faltas (sin entrada ni salida)": "faltas",
    "Asistencia (entrada y salida en el mismo día)": "asistencia",
    "No marcaron entrada (sin entrada y con salida)": "sin_entrada",
    "No marcaron salida (con entrada y sin salida)": "sin_salida",
}


def _aplicar_estilo_compacto_rrhh() -> None:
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


def _fragmento_o_funcion(func):
    frag = getattr(st, "fragment", None)
    return frag(func) if callable(frag) else func


def _ejecutar_sql(sql: str, params: tuple | list | None = None) -> pd.DataFrame:
    """Ejecuta una consulta SELECT de lectura sobre PostgreSQL y devuelve un DataFrame."""
    conn = get_conn()
    cur = conn.cursor()
    try:
        if params:
            cur.execute(sql, tuple(params))
        else:
            cur.execute(sql)
        cols = [desc[0] for desc in (cur.description or [])]
        rows = cur.fetchall()
        return pd.DataFrame(rows, columns=cols)
    finally:
        cur.close()
        conn.close()


@st.cache_data(ttl=60, show_spinner=False)
def _consultar_df_cacheado(sql: str, params_tuple: tuple | None) -> pd.DataFrame:
    return _ejecutar_sql(sql, params_tuple)


def _registrar_area(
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
def _cargar_catalogos_rrhh() -> dict:
    """Carga haciendas, áreas, departamentos y cargos activos desde PostgreSQL."""
    df_haciendas = _ejecutar_sql(
        """
        SELECT e.id, e.compania_id, e.codigo, e.nombre, c.nombre AS compania
        FROM empacadoras e
        JOIN companias c ON e.compania_id = c.id
        WHERE e.activa = TRUE
        ORDER BY c.nombre ASC, e.codigo ASC;
        """
    )

    excluidos_areas: set[str] = set()
    try:
        df_cfg_excl = _ejecutar_sql(
            """
            SELECT UPPER(TRIM(valor)) AS valor
            FROM configuracion_reportes
            WHERE activo = TRUE AND categoria = 'AREA_EXCLUIDA';
            """
        )
        if not df_cfg_excl.empty:
            for val in df_cfg_excl["valor"].dropna().astype(str):
                limpio = val.strip().upper()
                if limpio:
                    excluidos_areas.add(limpio)
    except Exception:
        pass

    mapa_hac: dict[int, set[str]] = {}
    todas_set: set[str] = set()

    for tabla, col_area in (
        ("dispositivos", "rol"),
        ("empleado_haciendas", "area_autorizada"),
    ):
        try:
            df_t = _ejecutar_sql(
                f"""
                SELECT empacadora_id, UPPER(TRIM({col_area})) AS area
                FROM {tabla}
                WHERE {col_area} IS NOT NULL
                  AND TRIM({col_area}) <> '';
                """
            )
            if not df_t.empty:
                for r in df_t.to_dict(orient="records"):
                    _registrar_area(
                        mapa_hac,
                        todas_set,
                        r.get("empacadora_id"),
                        r.get("area"),
                        excluidos_areas,
                    )
        except Exception:
            pass

    try:
        df_ab = _ejecutar_sql(
            """
            SELECT empacadora_id, UPPER(TRIM(nombre)) AS area
            FROM areas_biometricos
            WHERE COALESCE(activa, TRUE) = TRUE
              AND nombre IS NOT NULL
              AND TRIM(nombre) <> '';
            """
        )
        if not df_ab.empty:
            for r in df_ab.to_dict(orient="records"):
                _registrar_area(
                    mapa_hac,
                    todas_set,
                    r.get("empacadora_id"),
                    r.get("area"),
                    excluidos_areas,
                )
    except Exception:
        pass

    df_deptos = _ejecutar_sql(
        """
        SELECT DISTINCT TRIM(nombre) AS departamento
        FROM departamentos
        WHERE activo = TRUE AND nombre IS NOT NULL AND TRIM(nombre) <> ''
        ORDER BY departamento ASC;
        """
    )
    departamentos = df_deptos["departamento"].tolist() if not df_deptos.empty else []

    cargos: list[str] = []
    try:
        df_cargos = _ejecutar_sql(
            """
            SELECT DISTINCT TRIM(nombre) AS cargo
            FROM cargos
            WHERE COALESCE(activo, TRUE) = TRUE AND nombre IS NOT NULL AND TRIM(nombre) <> ''
            ORDER BY cargo ASC;
            """
        )
        if not df_cargos.empty:
            cargos = df_cargos["cargo"].tolist()
    except Exception:
        pass

    return {
        "haciendas": df_haciendas,
        "mapa_areas_hac": {k: sorted(v) for k, v in mapa_hac.items()},
        "areas_fisicas": sorted(todas_set),
        "departamentos": departamentos,
        "cargos": cargos,
    }


def _rango_excede_limite(f_desde: date, f_hasta: date, max_dias: int = MAX_DIAS_RANGO) -> bool:
    if f_desde is None or f_hasta is None or f_desde > f_hasta:
        return False
    return (f_hasta - f_desde).days > max_dias


def _selector_hacienda(
    label: str,
    key: str,
    df_haciendas: pd.DataFrame,
    todas_label: str = "Todas las haciendas",
) -> tuple[str, int | None]:
    if df_haciendas is None or df_haciendas.empty:
        return "", None

    opts: dict[str, int | None] = {}
    for r in df_haciendas.to_dict(orient="records"):
        opts[f"[{r['codigo']}] {r['nombre']}"] = int(r["id"])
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


def _selector_area_hacienda(
    label: str,
    key: str,
    hac_id: int | None,
    mapa_areas_hac: dict[int, list[str]],
    todas_areas_global: list[str],
    todas_areas_label: str = "Todas las áreas",
) -> str:
    if hac_id is None:
        areas_disp = list(todas_areas_global or [])
    else:
        areas_disp = list(mapa_areas_hac.get(int(hac_id), []))

    opciones = (areas_disp + [todas_areas_label]) if areas_disp else [todas_areas_label]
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


def _preparar_df_excel(df: pd.DataFrame, column_labels: dict[str, str]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()

    cols = [c for c in column_labels.keys() if c in df.columns]
    limpio = df[cols].copy().reset_index(drop=True)

    for col in limpio.columns:
        if pd.api.types.is_datetime64_any_dtype(limpio[col]):
            limpio[col] = limpio[col].dt.strftime("%Y-%m-%d %H:%M:%S").fillna("")
        else:
            limpio[col] = (
                limpio[col]
                .where(limpio[col].notna(), "")
                .astype(str)
                .str.replace(r"[\r\n]+", " ", regex=True)
                .str.strip()
            )

    return limpio.rename(columns=column_labels)


def _render_descarga_excel(
    df_export: pd.DataFrame,
    nombre_base: str,
    titulo_hoja: str,
    column_labels: dict[str, str],
    key_prefix: str,
    total_registros: int,
) -> None:
    if df_export is None or df_export.empty:
        return

    df_xlsx = _preparar_df_excel(df_export, column_labels)
    if df_xlsx.empty:
        return

    firma = (
        nombre_base,
        titulo_hoja,
        len(df_xlsx),
        tuple(df_xlsx.columns),
        tuple(df_xlsx.iloc[0].tolist()),
        tuple(df_xlsx.iloc[-1].tolist()),
    )
    cache_key = f"rrhh_xlsx_{key_prefix}"
    guardado = st.session_state.get(cache_key)

    if not guardado or guardado.get("firma") != firma:
        buf, fname = generar_excel_reporte_df(
            df_xlsx,
            nombre_base=nombre_base,
            titulo_hoja=titulo_hoja,
            column_labels={c: c for c in df_xlsx.columns},
        )
        raw_bytes = buf.getvalue() if hasattr(buf, "getvalue") else bytes(buf)
        guardado = {"firma": firma, "bytes": raw_bytes, "filename": fname}
        st.session_state[cache_key] = guardado

    c_btn, c_info, _ = st.columns([1.35, 3.25, 1.4])
    with c_btn:
        st.download_button(
            label="Descargar Excel",
            data=BytesIO(guardado["bytes"]),
            file_name=guardado["filename"],
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key=f"dl_{key_prefix}",
            use_container_width=True,
        )
    with c_info:
        st.markdown(
            f"<div style='padding-top:4px; font-size:0.74rem;'>"
            f"<strong>Total de registros:</strong> {total_registros}</div>",
            unsafe_allow_html=True,
        )


def _render_paginacion(
    df: pd.DataFrame,
    state_key: str,
    column_config: dict[str, str],
    page_size: int = PAGE_SIZE,
) -> None:
    total = len(df)
    if total == 0:
        return

    total_paginas = max(1, math.ceil(total / page_size))
    pagina = int(st.session_state.get(state_key, 1) or 1)
    pagina = max(1, min(pagina, total_paginas))
    st.session_state[state_key] = pagina

    inicio = (pagina - 1) * page_size
    fin = inicio + page_size

    st.dataframe(
        df.iloc[inicio:fin],
        use_container_width=True,
        hide_index=True,
        column_config=column_config,
    )

    c_prev, c_info, c_next, c_tot, _ = st.columns([0.42, 1.85, 0.42, 1.55, 1.76])
    with c_prev:
        if st.button("◀", key=f"{state_key}_prev", disabled=(pagina <= 1), use_container_width=True):
            st.session_state[state_key] = pagina - 1
            st.rerun(scope="fragment") if hasattr(st, "rerun") else None
    with c_info:
        st.markdown(
            f"<div style='padding-top:4px; font-size:0.74rem; color:#475569;'>"
            f"{inicio + 1}–{min(fin, total)} / {total} | {pagina} / {total_paginas}</div>",
            unsafe_allow_html=True,
        )
    with c_next:
        if st.button("▶", key=f"{state_key}_next", disabled=(pagina >= total_paginas), use_container_width=True):
            st.session_state[state_key] = pagina + 1
            st.rerun(scope="fragment") if hasattr(st, "rerun") else None
    with c_tot:
        st.markdown(
            f"<div style='padding-top:4px; font-size:0.74rem;'><strong>Total:</strong> {total}</div>",
            unsafe_allow_html=True,
        )


@_fragmento_o_funcion
def _render_bloque_listado_rrhh(
    df_res: pd.DataFrame,
    cols_cfg: dict[str, str],
    nombre_base_excel: str,
) -> None:
    if df_res is None or df_res.empty:
        st.info("No se encontraron registros de RRHH para los filtros seleccionados.")
        return

    _render_paginacion(
        df_res,
        state_key="rrhh_m_page",
        column_config=cols_cfg,
        page_size=PAGE_SIZE,
    )
    _render_descarga_excel(
        df_res,
        nombre_base=nombre_base_excel,
        titulo_hoja="Reporte_RRHH",
        column_labels=cols_cfg,
        key_prefix="rrhh_m_xlsx",
        total_registros=len(df_res),
    )


def _construir_sql_rrhh(
    modo_rrhh: str,
    f_desde: date,
    f_hasta: date,
    hac_id: int | None,
    area_filtro: str | None,
    todas_areas_label: str,
    departamento: str,
    todos_deptos_label: str,
    cargo: str,
    todos_cargos_label: str,
    cedula_pin: str,
) -> tuple[str, tuple]:
    """
    Construye la consulta RRHH según reglas/turnos vigentes del empleado:
    - faltas: sin entrada ni salida en días con turno/regla vigente.
    - asistencia: entrada y salida en el mismo día, evaluando turno y regla vigente cuando aplique.
    - sin_entrada: campo Entrada vacío y campo Salida con marcación.
    - sin_salida: campo Entrada con marcación y campo Salida vacío.
    """
    if modo_rrhh == "faltas":
        filtros_emp = ["COALESCE(emp.activo, TRUE) = TRUE"]
        params_emp: list = []

        if hac_id is not None:
            filtros_emp.append(
                """
                (
                    emp.empacadora_id = %s::int
                    OR EXISTS (
                        SELECT 1
                        FROM empleado_haciendas eh_h
                        WHERE eh_h.pin_empleado = emp.pin
                          AND eh_h.empacadora_id = %s::int
                    )
                )
                """
            )
            params_emp.extend([int(hac_id), int(hac_id)])

        if area_filtro and area_filtro != todas_areas_label:
            filtros_emp.append(
                """
                (
                    EXISTS (
                        SELECT 1
                        FROM empleado_haciendas eh_a
                        WHERE eh_a.pin_empleado = emp.pin
                          AND UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                          AND (%s::int IS NULL OR eh_a.empacadora_id = %s::int)
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM dispositivos d_a
                        WHERE UPPER(TRIM(COALESCE(d_a.rol, ''))) = UPPER(TRIM(%s::text))
                          AND (%s::int IS NULL OR d_a.empacadora_id = %s::int)
                    )
                )
                """
            )
            params_emp.extend([str(area_filtro), hac_id, hac_id, str(area_filtro), hac_id, hac_id])

        if departamento and departamento != todos_deptos_label:
            filtros_emp.append("UPPER(TRIM(COALESCE(dept.nombre, ''))) = UPPER(%s::text)")
            params_emp.append(str(departamento).strip())

        if cargo and cargo != todos_cargos_label:
            filtros_emp.append("UPPER(TRIM(COALESCE(cg.nombre, ''))) = UPPER(%s::text)")
            params_emp.append(str(cargo).strip())

        if cedula_pin and cedula_pin.strip():
            termino = f"%{cedula_pin.strip()}%"
            filtros_emp.append(
                """
                (
                    TRIM(COALESCE(emp.pin, '')) ILIKE %s::text
                    OR TRIM(COALESCE(emp.cedula, '')) ILIKE %s::text
                    OR TRIM(COALESCE(emp.nombres, '')) ILIKE %s::text
                )
                """
            )
            params_emp.extend([termino, termino, termino])

        sql = f"""
            WITH rango_dias AS (
                SELECT generate_series(%s::date, %s::date, interval '1 day')::date AS fecha
            ),
            empleados_unicos AS (
                SELECT DISTINCT ON (pin)
                    pin, cedula, nombres, departamento_id, cargo_id, empacadora_id, activo
                FROM empleados
                ORDER BY pin, activo DESC NULLS LAST, id DESC NULLS LAST
            ),
            dispositivos_unicos AS (
                SELECT DISTINCT ON (sn)
                    sn, rol, empacadora_id
                FROM dispositivos
                ORDER BY sn, id DESC NULLS LAST
            ),
            marcas_dia_pin AS (
                SELECT DISTINCT
                    m.fecha_hora::date AS fecha,
                    fn_resolver_empleado_pin(m.pin_empleado) AS pin_resuelto
                FROM marcaciones m
                LEFT JOIN dispositivos_unicos d ON m.sn_dispositivo = d.sn
                LEFT JOIN empleados_unicos emp ON emp.pin = fn_resolver_empleado_pin(m.pin_empleado)
                WHERE m.fecha_hora >= (%s::date)::timestamp
                  AND m.fecha_hora < ((%s::date + interval '1 day'))::timestamp
                  {"AND COALESCE(d.empacadora_id, emp.empacadora_id) = %s::int" if hac_id is not None else ""}
            ),
            base_faltas AS (
                SELECT
                    f.fecha,
                    emp.pin AS cedula,
                    emp.nombres AS empleado,
                    COALESCE(emp_f.nombre, eh_emp.nombre, emp_d.nombre, '') AS hacienda,
                    COALESCE(NULLIF(UPPER(TRIM(eh_area.area_autorizada)), ''), NULLIF(UPPER(TRIM(d_area.rol)), ''), '') AS area,
                    COALESCE(dept.nombre, '') AS departamento,
                    COALESCE(cg.nombre, '') AS cargo,
                    COALESCE(reg.nombre_turno, '') AS turno,
                    '' AS entrada,
                    '' AS salida,
                    (reg.hora_entrada IS NOT NULL OR reg.hora_salida IS NOT NULL OR reg.nombre_turno IS NOT NULL) AS tiene_regla
                FROM rango_dias f
                CROSS JOIN empleados_unicos emp
                LEFT JOIN departamentos dept ON emp.departamento_id = dept.id
                LEFT JOIN cargos cg ON emp.cargo_id = cg.id
                LEFT JOIN empacadoras emp_d ON emp.empacadora_id = emp_d.id
                LEFT JOIN empacadoras emp_f ON emp_f.id = %s::int
                LEFT JOIN LATERAL (
                    SELECT e2.nombre
                    FROM empleado_haciendas eh2
                    JOIN empacadoras e2 ON eh2.empacadora_id = e2.id
                    WHERE eh2.pin_empleado = emp.pin
                      AND (%s::int IS NULL OR eh2.empacadora_id = %s::int)
                    ORDER BY e2.nombre ASC
                    LIMIT 1
                ) eh_emp ON TRUE
                LEFT JOIN LATERAL (
                    SELECT eh3.area_autorizada
                    FROM empleado_haciendas eh3
                    WHERE eh3.pin_empleado = emp.pin
                      AND (%s::int IS NULL OR eh3.empacadora_id = %s::int)
                    ORDER BY eh3.area_autorizada ASC
                    LIMIT 1
                ) eh_area ON TRUE
                LEFT JOIN LATERAL (
                    SELECT d2.rol
                    FROM dispositivos_unicos d2
                    WHERE (%s::int IS NULL OR d2.empacadora_id = %s::int)
                      AND d2.rol IS NOT NULL
                    ORDER BY d2.sn ASC
                    LIMIT 1
                ) d_area ON TRUE
                LEFT JOIN LATERAL (
                    SELECT
                        hor.hora_entrada,
                        hor.hora_salida,
                        tur.nombre AS nombre_turno
                    FROM rrhh_asignaciones asig
                    LEFT JOIN rrhh_turnos tur ON asig.turno_id = tur.id
                    LEFT JOIN rrhh_reglas_jornada rj
                        ON COALESCE(asig.regla_id, tur.regla_id) = rj.id
                    LEFT JOIN LATERAL (
                        SELECT h.hora_entrada, h.hora_salida
                        FROM rrhh_horarios h
                        WHERE h.activo = TRUE
                          AND (
                              (asig.horario_id IS NOT NULL AND h.id = asig.horario_id)
                              OR (
                                  asig.horario_id IS NULL
                                  AND tur.id IS NOT NULL
                                  AND EXISTS (
                                      SELECT 1
                                      FROM rrhh_turno_horarios th
                                      WHERE th.turno_id = tur.id
                                        AND th.horario_id = h.id
                                  )
                              )
                          )
                        ORDER BY
                            CASE
                                WHEN h.dias_semana IS NOT NULL
                                 AND EXTRACT(ISODOW FROM f.fecha)::int::text = ANY(string_to_array(h.dias_semana, ','))
                                THEN 0
                                ELSE 1
                            END ASC,
                            h.id ASC
                        LIMIT 1
                    ) hor ON TRUE
                    WHERE asig.activo = TRUE
                      AND f.fecha >= asig.vigente_desde
                      AND (asig.vigente_hasta IS NULL OR f.fecha <= asig.vigente_hasta)
                      AND (
                          (asig.ambito = 'EMPLEADO' AND asig.pin_empleado = emp.pin)
                          OR (asig.ambito = 'CARGO' AND asig.cargo_id = emp.cargo_id)
                          OR (asig.ambito = 'DEPARTAMENTO' AND asig.departamento_id = emp.departamento_id)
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
                WHERE {" AND ".join(filtros_emp)}
                  AND NOT EXISTS (
                      SELECT 1
                      FROM marcas_dia_pin md
                      WHERE md.fecha = f.fecha
                        AND md.pin_resuelto = emp.pin
                  )
            )
            SELECT DISTINCT
                fecha,
                cedula,
                empleado,
                hacienda,
                area,
                departamento,
                cargo,
                turno,
                entrada,
                salida
            FROM base_faltas
            WHERE (NOT EXISTS (SELECT 1 FROM rrhh_asignaciones a_chk WHERE a_chk.activo = TRUE))
               OR tiene_regla = TRUE
            ORDER BY fecha ASC, empleado ASC, cedula ASC;
        """
        params_marcas = [f_desde, f_hasta] + ([int(hac_id)] if hac_id is not None else [])
        params_sel = [
            f_desde,
            f_hasta,
            *params_marcas,
            hac_id,
            hac_id,
            hac_id,
            hac_id,
            hac_id,
            hac_id,
            hac_id,
        ]
        return sql, tuple(params_sel + params_emp)

    conds_m = [
        "m.fecha_hora >= (%s::date)::timestamp",
        "m.fecha_hora < ((%s::date + interval '1 day'))::timestamp",
    ]
    params_m = [f_desde, f_hasta]

    if hac_id is not None:
        conds_m.append(
            """
            (
                d.empacadora_id = %s::int
                OR (
                    d.empacadora_id IS NULL
                    AND e.pin IS NOT NULL
                    AND EXISTS (
                        SELECT 1
                        FROM empleado_haciendas eh_f
                        WHERE eh_f.pin_empleado = e.pin
                          AND eh_f.empacadora_id = %s::int
                    )
                )
            )
            """
        )
        params_m.extend([int(hac_id), int(hac_id)])

    if area_filtro and area_filtro != todas_areas_label:
        if hac_id is not None:
            conds_m.append(
                """
                (
                    UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))
                    OR (
                        e.pin IS NOT NULL
                        AND EXISTS (
                            SELECT 1
                            FROM empleado_haciendas eh_a
                            WHERE eh_a.pin_empleado = e.pin
                              AND eh_a.empacadora_id = %s::int
                              AND UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                        )
                    )
                )
                """
            )
            params_m.extend([str(area_filtro), int(hac_id), str(area_filtro)])
        else:
            conds_m.append(
                """
                (
                    UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))
                    OR (
                        e.pin IS NOT NULL
                        AND EXISTS (
                            SELECT 1
                            FROM empleado_haciendas eh_a
                            WHERE eh_a.pin_empleado = e.pin
                              AND UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                        )
                    )
                )
                """
            )
            params_m.extend([str(area_filtro), str(area_filtro)])

    if departamento and departamento != todos_deptos_label:
        conds_m.append("UPPER(TRIM(COALESCE(dept.nombre, ''))) = UPPER(%s::text)")
        params_m.append(str(departamento).strip())

    if cargo and cargo != todos_cargos_label:
        conds_m.append("UPPER(TRIM(COALESCE(cg.nombre, ''))) = UPPER(%s::text)")
        params_m.append(str(cargo).strip())

    if cedula_pin and cedula_pin.strip():
        termino = f"%{cedula_pin.strip()}%"
        conds_m.append(
            """
            (
                TRIM(COALESCE(mb.pin_empleado, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.pin, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.cedula, '')) ILIKE %s::text
                OR TRIM(COALESCE(e.nombres, '')) ILIKE %s::text
                OR TRIM(COALESCE(mb.pin_resuelto, '')) ILIKE %s::text
            )
            """
        )
        params_m.extend([termino, termino, termino, termino, termino])

    if modo_rrhh == "sin_entrada":
        filtro_estado = "WHERE entrada_dt IS NULL AND salida_dt IS NOT NULL"
    elif modo_rrhh == "sin_salida":
        filtro_estado = "WHERE entrada_dt IS NOT NULL AND salida_dt IS NULL"
    else:
        filtro_estado = """
            WHERE entrada_dt IS NOT NULL
              AND salida_dt IS NOT NULL
              AND entrada_dt::date = salida_dt::date
        """

    sql = f"""
        WITH marcas_base AS (
            SELECT DISTINCT
                m.fecha_hora,
                m.pin_empleado,
                m.sn_dispositivo,
                fn_resolver_empleado_pin(m.pin_empleado) AS pin_resuelto
            FROM marcaciones m
            WHERE m.fecha_hora >= (%s::date)::timestamp
              AND m.fecha_hora < ((%s::date + interval '1 day'))::timestamp
        ),
        empleados_unicos AS (
            SELECT DISTINCT ON (pin)
                pin, cedula, nombres, departamento_id, cargo_id, empacadora_id
            FROM empleados
            ORDER BY pin, activo DESC NULLS LAST, id DESC NULLS LAST
        ),
        dispositivos_unicos AS (
            SELECT DISTINCT ON (sn)
                sn, rol, empacadora_id
            FROM dispositivos
            ORDER BY sn, id DESC NULLS LAST
        ),
        marcas_enriquecidas AS (
            SELECT
                mb.fecha_hora::date AS fecha,
                COALESCE(e.pin, mb.pin_empleado) AS cedula,
                mb.fecha_hora,
                COALESCE(emp.nombre, '') AS hacienda,
                COALESCE(NULLIF(UPPER(TRIM(d.rol)), ''), '') AS area,
                reg.hora_entrada AS reg_hora_entrada,
                reg.hora_salida AS reg_hora_salida,
                reg.nombre_turno
            FROM marcas_base mb
            LEFT JOIN empleados_unicos e ON e.pin = mb.pin_resuelto
            LEFT JOIN departamentos dept ON e.departamento_id = dept.id
            LEFT JOIN cargos cg ON e.cargo_id = cg.id
            LEFT JOIN dispositivos_unicos d ON mb.sn_dispositivo = d.sn
            LEFT JOIN empacadoras emp ON COALESCE(d.empacadora_id, e.empacadora_id) = emp.id
            LEFT JOIN LATERAL (
                SELECT
                    hor.hora_entrada,
                    hor.hora_salida,
                    tur.nombre AS nombre_turno
                FROM rrhh_asignaciones asig
                LEFT JOIN rrhh_turnos tur ON asig.turno_id = tur.id
                LEFT JOIN LATERAL (
                    SELECT h.hora_entrada, h.hora_salida
                    FROM rrhh_horarios h
                    WHERE h.activo = TRUE
                      AND (
                          (asig.horario_id IS NOT NULL AND h.id = asig.horario_id)
                          OR (
                              asig.horario_id IS NULL
                              AND tur.id IS NOT NULL
                              AND EXISTS (
                                  SELECT 1
                                  FROM rrhh_turno_horarios th
                                  WHERE th.turno_id = tur.id
                                    AND th.horario_id = h.id
                              )
                          )
                      )
                    ORDER BY
                        CASE
                            WHEN h.dias_semana IS NOT NULL
                             AND EXTRACT(ISODOW FROM mb.fecha_hora::date)::int::text = ANY(string_to_array(h.dias_semana, ','))
                            THEN 0
                            ELSE 1
                        END ASC,
                        h.id ASC
                    LIMIT 1
                ) hor ON TRUE
                WHERE e.pin IS NOT NULL
                  AND asig.activo = TRUE
                  AND mb.fecha_hora::date >= asig.vigente_desde
                  AND (asig.vigente_hasta IS NULL OR mb.fecha_hora::date <= asig.vigente_hasta)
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
            WHERE {" AND ".join(conds_m)}
        ),
        agrupado_dia AS (
            SELECT
                fecha,
                cedula,
                COUNT(*) AS cant_marcas,
                MIN(fecha_hora) AS primera_marca,
                MAX(fecha_hora) AS ultima_marca,
                MIN(hacienda) AS hacienda,
                MIN(area) AS area,
                MAX(nombre_turno) AS turno,
                (ARRAY_AGG(reg_hora_entrada ORDER BY fecha_hora ASC))[1] AS h_ent_turno,
                (ARRAY_AGG(reg_hora_salida ORDER BY fecha_hora ASC))[1] AS h_sal_turno
            FROM marcas_enriquecidas
            GROUP BY fecha, cedula
        ),
        clasificado AS (
            SELECT
                fecha,
                cedula,
                hacienda,
                area,
                turno,
                CASE
                    WHEN cant_marcas >= 2 THEN primera_marca
                    WHEN h_ent_turno IS NOT NULL AND h_sal_turno IS NOT NULL THEN
                        CASE
                            WHEN ABS(EXTRACT(EPOCH FROM (primera_marca::time - h_ent_turno)))
                              <= ABS(EXTRACT(EPOCH FROM (primera_marca::time - h_sal_turno)))
                            THEN primera_marca
                            ELSE NULL::timestamp
                        END
                    WHEN h_ent_turno IS NOT NULL AND h_sal_turno IS NULL THEN
                        CASE
                            WHEN primera_marca::time <= (h_ent_turno + interval '3 hours')
                            THEN primera_marca
                            ELSE NULL::timestamp
                        END
                    WHEN h_ent_turno IS NULL AND h_sal_turno IS NOT NULL THEN
                        CASE
                            WHEN primera_marca::time < (h_sal_turno - interval '2 hours')
                            THEN primera_marca
                            ELSE NULL::timestamp
                        END
                    WHEN primera_marca::time < TIME '12:00:00' THEN primera_marca
                    ELSE NULL::timestamp
                END AS entrada_dt,
                CASE
                    WHEN cant_marcas >= 2 THEN ultima_marca
                    WHEN h_ent_turno IS NOT NULL AND h_sal_turno IS NOT NULL THEN
                        CASE
                            WHEN ABS(EXTRACT(EPOCH FROM (primera_marca::time - h_ent_turno)))
                               > ABS(EXTRACT(EPOCH FROM (primera_marca::time - h_sal_turno)))
                            THEN primera_marca
                            ELSE NULL::timestamp
                        END
                    WHEN h_ent_turno IS NOT NULL AND h_sal_turno IS NULL THEN
                        CASE
                            WHEN primera_marca::time > (h_ent_turno + interval '3 hours')
                            THEN primera_marca
                            ELSE NULL::timestamp
                        END
                    WHEN h_ent_turno IS NULL AND h_sal_turno IS NOT NULL THEN
                        CASE
                            WHEN primera_marca::time >= (h_sal_turno - interval '2 hours')
                            THEN primera_marca
                            ELSE NULL::timestamp
                        END
                    WHEN primera_marca::time >= TIME '12:00:00' THEN primera_marca
                    ELSE NULL::timestamp
                END AS salida_dt
            FROM agrupado_dia
        )
        SELECT DISTINCT
            cl.fecha,
            cl.cedula,
            COALESCE(e.nombres, '') AS empleado,
            cl.hacienda,
            cl.area,
            COALESCE(dept.nombre, '') AS departamento,
            COALESCE(cg.nombre, '') AS cargo,
            COALESCE(cl.turno, '') AS turno,
            COALESCE(TO_CHAR(cl.entrada_dt, 'YYYY-MM-DD HH24:MI:SS'), '') AS entrada,
            COALESCE(TO_CHAR(cl.salida_dt, 'YYYY-MM-DD HH24:MI:SS'), '') AS salida
        FROM clasificado cl
        LEFT JOIN empleados_unicos e ON e.pin = cl.cedula
        LEFT JOIN departamentos dept ON e.departamento_id = dept.id
        LEFT JOIN cargos cg ON e.cargo_id = cg.id
        {filtro_estado}
        ORDER BY cl.fecha ASC, empleado ASC, cl.cedula ASC;
    """
    params_base = [f_desde, f_hasta]
    return sql, tuple(params_base + params_m)


def render() -> None:
    """Renderiza el Reporte RRHH con filtros manuales basados en turnos y reglas vigentes."""
    _aplicar_estilo_compacto_rrhh()

    cat = _cargar_catalogos_rrhh()
    df_haciendas = cat["haciendas"]
    mapa_areas_hac = cat["mapa_areas_hac"]
    areas_fisicas = cat["areas_fisicas"]
    departamentos = cat["departamentos"]
    cargos = cat["cargos"]

    todas_areas_lbl = "Todas las áreas"
    todos_deptos_lbl = "Todos los departamentos"
    todos_cargos_lbl = "Todos los cargos"

    if df_haciendas.empty:
        st.caption("No hay haciendas activas configuradas.")
        return

    f1, f2, f3, f4, f5 = st.columns([1.45, 1.15, 1.05, 1.05, 1.65])
    with f1:
        sel_hac_lbl, hac_id = _selector_hacienda(
            "Hacienda",
            key="rrhh_m_hac",
            df_haciendas=df_haciendas,
            todas_label="Todas las haciendas",
        )
    with f2:
        sel_area = _selector_area_hacienda(
            "Área",
            key="rrhh_m_area",
            hac_id=hac_id,
            mapa_areas_hac=mapa_areas_hac,
            todas_areas_global=areas_fisicas,
            todas_areas_label=todas_areas_lbl,
        )
    with f3:
        f_ini = st.date_input("Desde", value=date.today(), key="rrhh_m_desde")
    with f4:
        f_fin = st.date_input("Hasta", value=date.today(), key="rrhh_m_hasta")
    with f5:
        sel_modo_lbl = st.selectbox(
            "Consulta RRHH",
            list(MODOS_RRHH_MANUAL.keys()),
            key="rrhh_m_modo",
        )

    f6, f7, f8, f_btn = st.columns([1.50, 1.50, 1.55, 0.90])
    with f6:
        sel_depto = st.selectbox(
            "Departamento",
            [todos_deptos_lbl] + departamentos,
            key="rrhh_m_depto",
        )
    with f7:
        sel_cargo = st.selectbox(
            "Cargo",
            [todos_cargos_lbl] + cargos,
            key="rrhh_m_cargo",
        )
    with f8:
        filtro_cedula = st.text_input("Cédula / PIN", key="rrhh_m_cedula")
    with f_btn:
        st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
        btn_buscar = st.button("Buscar", key="btn_rrhh_m_buscar", type="primary", use_container_width=True)

    modo_cod = MODOS_RRHH_MANUAL.get(sel_modo_lbl, "faltas")
    filtros_actuales = {
        "desde": f_ini,
        "hasta": f_fin,
        "modo_lbl": sel_modo_lbl,
        "modo_cod": modo_cod,
        "hacienda_lbl": sel_hac_lbl,
        "hac_id": hac_id,
        "area": sel_area,
        "departamento": sel_depto,
        "cargo": sel_cargo,
        "cedula_pin": filtro_cedula.strip(),
    }

    if btn_buscar:
        _consultar_df_cacheado.clear()
        st.session_state["rrhh_m_applied"] = filtros_actuales
        st.session_state["rrhh_m_page"] = 1
        st.session_state["rrhh_m_ejecutado"] = True

    if not st.session_state.get("rrhh_m_ejecutado"):
        st.caption("Seleccione los filtros y pulse **Buscar** para generar el reporte de RR. HH.")
        return

    aplicados = st.session_state.get("rrhh_m_applied", filtros_actuales)

    if aplicados["desde"] > aplicados["hasta"]:
        st.warning("La fecha 'Desde' no puede ser mayor que la fecha 'Hasta'.")
        return

    if _rango_excede_limite(aplicados["desde"], aplicados["hasta"]):
        st.warning("El rango supera un mes (máximo 31 días). Reduzca las fechas a un período semanal, quincenal o mensual.")
        return

    sql_rrhh, params_rrhh = _construir_sql_rrhh(
        modo_rrhh=aplicados["modo_cod"],
        f_desde=aplicados["desde"],
        f_hasta=aplicados["hasta"],
        hac_id=aplicados["hac_id"],
        area_filtro=aplicados["area"],
        todas_areas_label=todas_areas_lbl,
        departamento=aplicados["departamento"],
        todos_deptos_label=todos_deptos_lbl,
        cargo=aplicados["cargo"],
        todos_cargos_label=todos_cargos_lbl,
        cedula_pin=aplicados["cedula_pin"],
    )
    with st.spinner("Consultando reporte de RR. HH...."):
        df_res = _consultar_df_cacheado(sql_rrhh, params_rrhh)

    if df_res.empty:
        st.info("No se encontraron registros de RRHH para los filtros seleccionados.")
        return

    cols_cfg = {
        "fecha": "Fecha",
        "cedula": "PIN / Cédula",
        "empleado": "Colaborador",
        "hacienda": "Hacienda",
        "area": "Área / Localidad",
        "departamento": "Departamento",
        "cargo": "Cargo",
        "turno": "Turno / Regla",
        "entrada": "Entrada",
        "salida": "Salida",
    }

    _render_bloque_listado_rrhh(
        df_res=df_res,
        cols_cfg=cols_cfg,
        nombre_base_excel=f"Reporte_RRHH_{aplicados['modo_cod']}_{aplicados['desde']}_{aplicados['hasta']}",
    )