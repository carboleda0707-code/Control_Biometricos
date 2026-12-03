# -*- coding: utf-8 -*-
from datetime import date, time, timedelta
import re
import httpx
import ollama
import pandas as pd
import streamlit as st

from config import settings
from db import get_conn
from excel_engine import generar_excel_reporte_df


def _ejecutar_select_bd(sql: str, params: tuple | list = ()) -> pd.DataFrame:
    """Ejecuta exclusivamente consultas SELECT de lectura directa sobre PostgreSQL."""
    sql_limpio = (sql or "").strip()
    if not re.match(r"^(?:WITH\b|SELECT\b)", sql_limpio, flags=re.IGNORECASE):
        raise ValueError("Solo se permiten consultas de lectura SELECT sobre PostgreSQL.")

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(sql_limpio, tuple(params or ()))
        cols = [desc[0] for desc in (cur.description or [])]
        rows = cur.fetchall()
        return pd.DataFrame(rows, columns=cols)
    finally:
        cur.close()
        conn.close()


@st.cache_data(ttl=120, show_spinner=False)
def _cargar_haciendas_activas() -> list[dict]:
    """Cachea haciendas/empacadoras activas para evitar abrir conexiones en cada evaluación."""
    try:
        df = _ejecutar_select_bd(
            "SELECT id, codigo, nombre FROM empacadoras WHERE COALESCE(activa, TRUE) = TRUE;"
        )
        return df.to_dict("records")
    except Exception:
        return []


def _parsear_rango_horas(texto_low: str, es_comedor: bool) -> tuple[time | None, time | None]:
    """Detecta rango horario explícito o aplica el horario de comedor (11:00 a 14:30)."""
    horas_24 = re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?\b", texto_low)
    if len(horas_24) >= 2:
        h1, m1, s1 = int(horas_24[0][0]), int(horas_24[0][1]), int(horas_24[0][2] or 0)
        h2, m2, s2 = int(horas_24[1][0]), int(horas_24[1][1]), int(horas_24[1][2] or 0)
        return time(h1, m1, s1), time(h2, m2, s2)

    if es_comedor or "11am" in texto_low or "11 am" in texto_low or "2:30" in texto_low or "14:30" in texto_low:
        return time(11, 0, 0), time(14, 30, 0)

    return None, None


def _extraer_criterios_pregunta(pregunta: str) -> dict:
    """Extrae PIN, fechas, hacienda, área/localidad física, horario y tipo de reporte."""
    texto = str(pregunta or "").strip()
    texto_low = texto.lower()
    hoy = date.today()

    pin_match = re.search(r"\b(\d{6,15})\b", texto)
    pin = pin_match.group(1) if pin_match else None

    fechas = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", texto)
    fecha_desde = None
    fecha_hasta = None

    if len(fechas) >= 2:
        fecha_desde, fecha_hasta = fechas[0], fechas[1]
    elif len(fechas) == 1:
        fecha_desde = fecha_hasta = fechas[0]
    elif "ayer" in texto_low:
        ayer_str = (hoy - timedelta(days=1)).isoformat()
        fecha_desde = fecha_hasta = ayer_str
    elif "hoy" in texto_low:
        fecha_desde = fecha_hasta = hoy.isoformat()

    areas_conocidas = ("COMEDOR", "EMPAQUE", "PALETIZADO", "OFICINA", "GARITA", "CAMPO")
    area_detectada = next((a for a in areas_conocidas if re.search(rf"\b{a.lower()}\b", texto_low)), None)

    es_comedor = any(
        k in texto_low
        for k in ("comedor", "almuerzo", "almorzaron", "refrigerio", "11am", "11 am", "2:30", "14:30")
    )
    if es_comedor and not area_detectada:
        area_detectada = "COMEDOR"

    hora_desde, hora_hasta = _parsear_rango_horas(texto_low, es_comedor)

    hacienda_id = None
    hacienda_nombre = None
    for row in _cargar_haciendas_activas():
        cod = str(row.get("codigo") or "").strip().lower()
        nom = str(row.get("nombre") or "").strip().lower()
        if (cod and re.search(rf"\b{re.escape(cod)}\b", texto_low)) or (
            nom and len(nom) >= 3 and nom in texto_low
        ):
            hacienda_id = int(row["id"])
            hacienda_nombre = str(row["nombre"])
            break

    es_falta = any(
        k in texto_low
        for k in ("no marcaron", "no marco", "no marcó", "falta", "faltas", "ausencia", "ausencias", "sin marcar", "no vinieron")
    )
    es_una_sola_marca = any(
        k in texto_low
        for k in (
            "1 vez",
            "una vez",
            "solo 1",
            "sólo 1",
            "una sola",
            "1 marcacion",
            "1 marcación",
            "una marcacion",
            "una marcación",
            "entrada o salida",
        )
    )
    es_inconsistencia = any(
        k in texto_low for k in ("inconsistencia", "inconsistencias", "impar", "desconocido")
    )
    es_empleados = (
        any(k in texto_low for k in ("empleados", "colaboradores", "personal", "nomina", "nómina", "registrados"))
        and not any(
            k in texto_low
            for k in ("marcacion", "marcaciones", "marcaron", "almuerzo", "almorzaron", "comedor", "falta", "faltas", "no marco", "no marcó")
        )
    )

    return {
        "pin": pin,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "hora_desde": hora_desde,
        "hora_hasta": hora_hasta,
        "es_comedor": es_comedor,
        "area": area_detectada,
        "hacienda_id": hacienda_id,
        "hacienda_nombre": hacienda_nombre,
        "es_falta": es_falta,
        "es_una_sola_marca": es_una_sola_marca,
        "es_inconsistencia": es_inconsistencia,
        "es_empleados": es_empleados,
    }


def _consultar_bd_segun_pregunta(pregunta: str, seccion_key: str) -> tuple[str, str, pd.DataFrame]:
    """Devuelve (modo_reporte, titulo, dataframe) consultando directamente PostgreSQL."""
    c = _extraer_criterios_pregunta(pregunta)
    hoy_str = date.today().isoformat()
    f_ini = c["fecha_desde"] or hoy_str
    f_fin = c["fecha_hasta"] or f_ini

    # 1. Quiénes NO marcaron (falta / ausencia) en el rango o fecha
    if c["es_falta"]:
        filtros_emp = ["COALESCE(emp.activo, TRUE) = TRUE"]
        params_emp: list = []
        if c["pin"]:
            filtros_emp.append("(emp.pin = %s OR COALESCE(emp.cedula, '') = %s)")
            params_emp.extend([c["pin"], c["pin"]])
        if c["hacienda_id"] is not None:
            filtros_emp.append(
                "emp.pin IN (SELECT pin_empleado FROM empleado_haciendas WHERE empacadora_id = %s::int)"
            )
            params_emp.append(int(c["hacienda_id"]))
        if c["area"]:
            filtros_emp.append(
                """
                emp.pin IN (
                    SELECT eh_a.pin_empleado
                    FROM empleado_haciendas eh_a
                    WHERE UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                      AND (%s::int IS NULL OR eh_a.empacadora_id = %s::int)
                )
                """
            )
            params_emp.extend([str(c["area"]), c["hacienda_id"], c["hacienda_id"]])

        conds_m = ["m.fecha_hora::date BETWEEN %s::date AND %s::date"]
        params_m: list = [f_ini, f_fin]
        if c["hora_desde"] and c["hora_hasta"]:
            conds_m.append("m.fecha_hora::time BETWEEN %s::time AND %s::time")
            params_m.extend([c["hora_desde"].isoformat(), c["hora_hasta"].isoformat()])
        if c["hacienda_id"] is not None:
            conds_m.append("d.empacadora_id = %s::int")
            params_m.append(int(c["hacienda_id"]))
        if c["area"]:
            conds_m.append("UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))")
            params_m.append(str(c["area"]))

        sql_faltas = f"""
            SELECT
                emp.pin,
                emp.nombres AS empleado,
                COALESCE(emp_f.nombre, eh_emp.nombre, 'Sin Hacienda') AS hacienda,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                COALESCE(NULLIF(TRIM(eh_area.area_autorizada), ''), NULLIF(TRIM(d_area.rol), ''), 'Sin Área') AS area_localidad
            FROM empleados emp
            LEFT JOIN departamentos dept ON emp.departamento_id = dept.id
            LEFT JOIN cargos cg ON emp.cargo_id = cg.id
            LEFT JOIN empacadoras emp_f ON emp_f.id = %s::int
            LEFT JOIN LATERAL (
                SELECT e2.nombre
                FROM empleado_haciendas eh2
                JOIN empacadoras e2 ON eh2.empacadora_id = e2.id
                WHERE eh2.pin_empleado = emp.pin
                ORDER BY e2.nombre ASC
                LIMIT 1
            ) eh_emp ON TRUE
            LEFT JOIN LATERAL (
                SELECT eh3.area_autorizada
                FROM empleado_haciendas eh3
                WHERE eh3.pin_empleado = emp.pin
                  AND (%s::int IS NULL OR eh3.empacadora_id = %s::int)
                  AND (%s::text IS NULL OR UPPER(TRIM(COALESCE(eh3.area_autorizada, ''))) = UPPER(TRIM(%s::text)))
                ORDER BY eh3.area_autorizada ASC
                LIMIT 1
            ) eh_area ON TRUE
            LEFT JOIN LATERAL (
                SELECT d2.rol
                FROM dispositivos d2
                WHERE (%s::int IS NULL OR d2.empacadora_id = %s::int)
                  AND d2.rol IS NOT NULL
                ORDER BY d2.sn ASC
                LIMIT 1
            ) d_area ON TRUE
            WHERE {" AND ".join(filtros_emp)}
              AND NOT EXISTS (
                  SELECT 1
                  FROM marcaciones m
                  JOIN dispositivos d ON m.sn_dispositivo = d.sn
                  WHERE fn_resolver_empleado_pin(m.pin_empleado) = emp.pin
                    AND {" AND ".join(conds_m)}
              )
            ORDER BY emp.nombres ASC
            LIMIT 500;
        """
        params_select = [
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["area"],
            c["area"],
            c["hacienda_id"],
            c["hacienda_id"],
        ]
        df = _ejecutar_select_bd(sql_faltas, params_select + params_emp + params_m)
        hac_txt = f" | {c['hacienda_nombre']}" if c["hacienda_nombre"] else ""
        area_txt = f" | {c['area']}" if c["area"] else ""
        return "faltas", f"Faltas / Sin marcación ({f_ini} a {f_fin}{hac_txt}{area_txt})", df

    # 2. Quiénes marcaron SOLO 1 VEZ (entrada o salida) en el rango o fecha
    if c["es_una_sola_marca"]:
        conds_m = ["m.fecha_hora::date BETWEEN %s::date AND %s::date"]
        params_m: list = [f_ini, f_fin]
        if c["pin"]:
            conds_m.append("(m.pin_empleado = %s OR COALESCE(e.cedula, '') = %s)")
            params_m.extend([c["pin"], c["pin"]])
        if c["hacienda_id"] is not None:
            conds_m.append("d.empacadora_id = %s::int")
            params_m.append(int(c["hacienda_id"]))
        if c["area"]:
            conds_m.append("UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))")
            params_m.append(str(c["area"]))

        sql_una = f"""
            WITH conteo_diario AS (
                SELECT
                    m.fecha_hora::date AS fecha,
                    COALESCE(e.pin, m.pin_empleado) AS pin,
                    MIN(m.fecha_hora) AS fecha_hora,
                    MIN(COALESCE(emp.nombre, 'Sin Hacienda')) AS hacienda,
                    MIN(COALESCE(NULLIF(TRIM(d.rol), ''), 'Sin Área')) AS area_localidad
                FROM marcaciones m
                LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
                LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                LEFT JOIN empacadoras emp ON d.empacadora_id = emp.id
                WHERE {" AND ".join(conds_m)}
                GROUP BY m.fecha_hora::date, COALESCE(e.pin, m.pin_empleado)
                HAVING COUNT(*) = 1
            )
            SELECT
                cd.pin,
                COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                cd.hacienda,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                cd.area_localidad,
                cd.fecha_hora
            FROM conteo_diario cd
            LEFT JOIN empleados e ON e.pin = cd.pin
            LEFT JOIN departamentos dept ON e.departamento_id = dept.id
            LEFT JOIN cargos cg ON e.cargo_id = cg.id
            ORDER BY cd.fecha_hora ASC, empleado ASC
            LIMIT 500;
        """
        df = _ejecutar_select_bd(sql_una, params_m)
        return "una_marca", f"Solo 1 marcación — entrada o salida ({f_ini} a {f_fin})", df

    # 3. Empleados / nómina sin fechas ni marcaciones
    if c["es_empleados"] or (seccion_key == "emps" and not c["fecha_desde"] and not c["pin"]):
        conds_emp = ["COALESCE(emp.activo, TRUE) = TRUE"]
        params_emp = []
        if c["pin"]:
            conds_emp.append("(emp.pin = %s OR COALESCE(emp.cedula, '') = %s)")
            params_emp.extend([c["pin"], c["pin"]])
        if c["hacienda_id"] is not None:
            conds_emp.append(
                "emp.pin IN (SELECT pin_empleado FROM empleado_haciendas WHERE empacadora_id = %s::int)"
            )
            params_emp.append(int(c["hacienda_id"]))
        if c["area"]:
            conds_emp.append(
                """
                emp.pin IN (
                    SELECT eh_a.pin_empleado
                    FROM empleado_haciendas eh_a
                    WHERE UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                      AND (%s::int IS NULL OR eh_a.empacadora_id = %s::int)
                )
                """
            )
            params_emp.extend([str(c["area"]), c["hacienda_id"], c["hacienda_id"]])

        sql_emp = f"""
            SELECT
                emp.pin,
                emp.nombres AS empleado,
                COALESCE(emp_f.nombre, eh_emp.nombre, 'Sin Hacienda') AS hacienda,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                COALESCE(NULLIF(TRIM(eh_area.area_autorizada), ''), 'Sin Área') AS area_localidad
            FROM empleados emp
            LEFT JOIN departamentos dept ON emp.departamento_id = dept.id
            LEFT JOIN cargos cg ON emp.cargo_id = cg.id
            LEFT JOIN empacadoras emp_f ON emp_f.id = %s::int
            LEFT JOIN LATERAL (
                SELECT e2.nombre
                FROM empleado_haciendas eh2
                JOIN empacadoras e2 ON eh2.empacadora_id = e2.id
                WHERE eh2.pin_empleado = emp.pin
                ORDER BY e2.nombre ASC
                LIMIT 1
            ) eh_emp ON TRUE
            LEFT JOIN LATERAL (
                SELECT eh3.area_autorizada
                FROM empleado_haciendas eh3
                WHERE eh3.pin_empleado = emp.pin
                  AND (%s::int IS NULL OR eh3.empacadora_id = %s::int)
                  AND (%s::text IS NULL OR UPPER(TRIM(COALESCE(eh3.area_autorizada, ''))) = UPPER(TRIM(%s::text)))
                ORDER BY eh3.area_autorizada ASC
                LIMIT 1
            ) eh_area ON TRUE
            WHERE {" AND ".join(conds_emp)}
            ORDER BY emp.nombres ASC
            LIMIT 500;
        """
        params_select = [
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["area"],
            c["area"],
        ]
        df = _ejecutar_select_bd(sql_emp, params_select + params_emp)
        return "empleados", "Listado de empleados activos", df

    # 4. Marcaciones en rango de fecha / horario (incluye comedor 11:00 a 14:30) e inconsistencias
    conds_marc: list[str] = []
    params_marc: list = []

    if c["pin"]:
        conds_marc.append("(m.pin_empleado = %s OR COALESCE(e.cedula, '') = %s)")
        params_marc.extend([c["pin"], c["pin"]])

    if c["fecha_desde"] or c["fecha_hasta"] or not c["pin"]:
        conds_marc.append("m.fecha_hora::date BETWEEN %s::date AND %s::date")
        params_marc.extend([f_ini, f_fin])

    if c["hora_desde"] and c["hora_hasta"]:
        conds_marc.append("m.fecha_hora::time BETWEEN %s::time AND %s::time")
        params_marc.extend([c["hora_desde"].isoformat(), c["hora_hasta"].isoformat()])

    if c["hacienda_id"] is not None:
        conds_marc.append("d.empacadora_id = %s::int")
        params_marc.append(int(c["hacienda_id"]))

    if c["area"]:
        conds_marc.append("UPPER(TRIM(COALESCE(d.rol, ''))) = UPPER(TRIM(%s::text))")
        params_marc.append(str(c["area"]))

    where_sql = ("WHERE " + " AND ".join(conds_marc)) if conds_marc else ""
    modo = "comedor" if c["es_comedor"] else "marcaciones"

    if modo == "comedor":
        sql_marc = f"""
            WITH marcas_tempranas AS (
                SELECT
                    m.fecha_hora::date AS fecha,
                    COALESCE(e.pin, m.pin_empleado) AS pin,
                    MIN(m.fecha_hora) AS fecha_hora,
                    MIN(COALESCE(emp.nombre, 'Sin Hacienda')) AS hacienda,
                    MIN(COALESCE(NULLIF(TRIM(d.rol), ''), 'Sin Área')) AS area_localidad
                FROM marcaciones m
                LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
                LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                LEFT JOIN empacadoras emp ON d.empacadora_id = emp.id
                {where_sql}
                GROUP BY m.fecha_hora::date, COALESCE(e.pin, m.pin_empleado)
            )
            SELECT
                mt.pin,
                COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                mt.hacienda,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                mt.area_localidad,
                mt.fecha_hora
            FROM marcas_tempranas mt
            LEFT JOIN empleados e ON e.pin = mt.pin
            LEFT JOIN departamentos dept ON e.departamento_id = dept.id
            LEFT JOIN cargos cg ON e.cargo_id = cg.id
            ORDER BY mt.fecha_hora ASC, empleado ASC
            LIMIT 500;
        """
    else:
        sql_marc = f"""
            SELECT
                COALESCE(e.pin, m.pin_empleado) AS pin,
                COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                COALESCE(NULLIF(TRIM(d.rol), ''), 'Sin Área') AS area_localidad,
                m.fecha_hora
            FROM marcaciones m
            LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
            LEFT JOIN departamentos dept ON e.departamento_id = dept.id
            LEFT JOIN cargos cg ON e.cargo_id = cg.id
            LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
            LEFT JOIN empacadoras emp ON d.empacadora_id = emp.id
            {where_sql}
            ORDER BY m.fecha_hora ASC, empleado ASC
            LIMIT 500;
        """

    df = _ejecutar_select_bd(sql_marc, params_marc)

    if c["es_inconsistencia"] and not df.empty:
        conteos = df.groupby(["pin", df["fecha_hora"].astype(str).str[:10]])["fecha_hora"].transform("count")
        df = df[(conteos % 2 != 0) | (df["empleado"] == "Desconocido / Sin Registro")].copy()

    rango_txt = f"{f_ini} a {f_fin}" if (c["fecha_desde"] or not c["pin"]) else "Todas las fechas"
    franja_txt = (
        f" | Horario {c['hora_desde'].strftime('%H:%M')}–{c['hora_hasta'].strftime('%H:%M')}"
        if c["hora_desde"] and c["hora_hasta"]
        else ""
    )
    pin_txt = f" | PIN {c['pin']}" if c["pin"] else ""
    hac_txt = f" | {c['hacienda_nombre']}" if c["hacienda_nombre"] else ""

    return modo, f"Marcaciones ({rango_txt}{franja_txt}{pin_txt}{hac_txt})", df


def _preparar_tabla_resultado(modo: str, df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Devuelve (df_formateado, column_config) con 1 fila por registro y columnas clave."""
    if df is None or df.empty:
        return pd.DataFrame(), {}

    tabla = df.copy()
    if "fecha_hora" in tabla.columns:
        fh = pd.to_datetime(tabla["fecha_hora"], errors="coerce")
        tabla["fecha_hora"] = fh.dt.strftime("%Y-%m-%d %H:%M:%S").fillna(tabla["fecha_hora"].astype(str))

    if modo in ("faltas", "empleados"):
        cols = [
            c
            for c in ["pin", "empleado", "hacienda", "departamento", "cargo", "area_localidad"]
            if c in tabla.columns
        ]
    else:
        cols = [
            c
            for c in ["pin", "empleado", "hacienda", "departamento", "cargo", "area_localidad", "fecha_hora"]
            if c in tabla.columns
        ]

    col_cfg = {
        "pin": "PIN / Cédula",
        "empleado": "Colaborador",
        "hacienda": "Hacienda",
        "departamento": "Departamento",
        "cargo": "Cargo",
        "area_localidad": "Área / Localidad",
        "fecha_hora": "Fecha y Hora",
    }
    return tabla[cols], {k: v for k, v in col_cfg.items() if k in cols}


@st.cache_resource(show_spinner=False)
def _obtener_cliente_ollama(base_url: str, timeout_sec: float) -> ollama.Client:
    return ollama.Client(
        host=base_url,
        timeout=httpx.Timeout(connect=5.0, read=timeout_sec, write=15.0, pool=5.0),
    )


def _obtener_sintesis_ia(pregunta: str, titulo_consulta: str, df_bd: pd.DataFrame) -> str | None:
    """Genera síntesis breve con Ollama solo cuando se solicita explícitamente."""
    texto_low = (pregunta or "").lower()
    pide_redaccion_ia = any(k in texto_low for k in ("analiza", "resumen", "resume", "explica", "por que", "por qué"))
    if not pide_redaccion_ia or df_bd is None or df_bd.empty:
        return None

    base_url = str(getattr(settings, "OLLAMA_BASE_URL", "") or "http://127.0.0.1:11434").strip().rstrip("/")
    modelo = str(getattr(settings, "OLLAMA_MODEL", "") or "qwen2.5:3b").strip()
    timeout_sec = min(45.0, max(15.0, float(getattr(settings, "OLLAMA_TIMEOUT_SEC", 45) or 45)))

    muestra = df_bd.head(20).to_csv(index=False)
    try:
        client = _obtener_cliente_ollama(base_url, timeout_sec)
        response = client.chat(
            model=modelo,
            stream=False,
            keep_alive="30m",
            options={
                "temperature": 0.1,
                "num_predict": 220,
            },
            messages=[
                {
                    "role": "system",
                    "content": "Resume en español, en máximo 5 viñetas breves, los datos de asistencia entregados. No inventes datos.",
                },
                {
                    "role": "user",
                    "content": f"{titulo_consulta}\n{muestra}\nPregunta: {pregunta}",
                },
            ],
        )
        resumen_ia = ((response.get("message") or {}).get("content") or "").strip()
        return resumen_ia or None
    except Exception:
        return None


def render_asistente_ollama(
    seccion_key: str,
    titulo_reporte: str,
    df_actual: pd.DataFrame | None = None,
    filtros_activos: dict | None = None,
):
    """Renderiza el asistente local optimizado para consultas rápidas sobre PostgreSQL."""
    del df_actual, filtros_activos

    st.markdown("---")
    st.caption(
        f"Asistente rápido PostgreSQL + Ollama ({settings.OLLAMA_MODEL}) — "
        "Listados directos (rango, faltas, 1 marca, comedor 11:00–14:30) y síntesis IA"
    )

    if not settings.OLLAMA_ENABLED:
        st.info("La integración con Ollama está desactivada en la configuración (`[OLLAMA] ENABLED = false`).")
        return

    payload_key = f"ollama_payload_{seccion_key}"
    q_key = f"ollama_q_{seccion_key}"

    with st.form(key=f"ollama_form_{seccion_key}", clear_on_submit=False):
        c_inp, c_btn = st.columns([4.5, 1.3])
        with c_inp:
            st.text_input(
                "Pregunta directa a PostgreSQL:",
                placeholder="Ej: quienes marcaron en comedor de 11:00 a 14:30 ayer / quienes no marcaron / solo 1 vez",
                label_visibility="collapsed",
                key=q_key,
            )
        with c_btn:
            enviado = st.form_submit_button(
                "Preguntar a IA",
                type="primary",
                use_container_width=True,
            )

    if enviado:
        pregunta_actual = str(st.session_state.get(q_key, "")).strip()
        try:
            with st.spinner("Consultando PostgreSQL..."):
                modo_bd, titulo_bd, df_bd = _consultar_bd_segun_pregunta(pregunta_actual, seccion_key)
                df_tabla, col_cfg = _preparar_tabla_resultado(modo_bd, df_bd)
                sintesis = _obtener_sintesis_ia(pregunta_actual, titulo_bd, df_bd)
                st.session_state[payload_key] = {
                    "error": None,
                    "titulo": titulo_bd,
                    "modo": modo_bd,
                    "df_tabla": df_tabla,
                    "col_cfg": col_cfg,
                    "sintesis": sintesis,
                }
        except Exception as exc:
            st.session_state[payload_key] = {
                "error": f"Error al consultar PostgreSQL: {exc}",
            }

    payload = st.session_state.get(payload_key)
    if not payload:
        return

    if payload.get("error"):
        st.error(payload["error"])
        return

    df_tabla = payload.get("df_tabla")
    titulo_bd = payload.get("titulo", titulo_reporte)
    modo_bd = payload.get("modo", "marcaciones")
    col_cfg = payload.get("col_cfg", {})
    sintesis = payload.get("sintesis")

    if df_tabla is None or df_tabla.empty:
        st.markdown(f"**{titulo_bd}**\n\nNo se encontraron registros para los criterios consultados.")
        return

    st.markdown(f"**{titulo_bd}** — Total de registros: **{len(df_tabla)}**")
    st.dataframe(
        df_tabla,
        use_container_width=True,
        hide_index=True,
        column_config=col_cfg,
    )

    excel_buf, excel_name = generar_excel_reporte_df(
        df_tabla,
        nombre_base=f"Consulta_IA_{modo_bd}_{date.today().isoformat()}",
        titulo_hoja="Consulta_IA",
        column_labels=col_cfg,
    )
    st.download_button(
        label="📥 Descargar Consulta a Excel",
        data=excel_buf,
        file_name=excel_name,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"dl_ollama_xlsx_{seccion_key}",
    )

    if sintesis:
        st.markdown(f"---\n**Síntesis IA ({settings.OLLAMA_MODEL}):**\n{sintesis}")