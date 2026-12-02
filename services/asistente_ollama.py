# -*- coding: utf-8 -*-
from datetime import date, datetime, timedelta
import re
import httpx
import ollama
import pandas as pd
import streamlit as st

from config import settings
from db import get_conn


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


def _extraer_criterios_pregunta(pregunta: str) -> dict:
    """Extrae PIN/cédula, fechas/rango, hacienda, rol/área y tipo de consulta desde el texto."""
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
    elif "hoy" in texto_low or "marcaron hoy" in texto_low or "de hoy" in texto_low:
        fecha_desde = fecha_hasta = hoy.isoformat()

    roles_conocidos = ("COMEDOR", "EMPAQUE", "PALETIZADO", "OFICINA", "GARITA", "CAMPO")
    rol_detectado = next((r for r in roles_conocidos if re.search(rf"\b{r.lower()}\b", texto_low)), None)

    # Busca coincidencia con nombres o códigos de empacadoras/haciendas activas en BD
    hacienda_id = None
    hacienda_nombre = None
    try:
        df_hac = _ejecutar_select_bd(
            "SELECT id, codigo, nombre FROM empacadoras WHERE COALESCE(activa, TRUE) = TRUE;"
        )
        for _, row in df_hac.iterrows():
            cod = str(row["codigo"] or "").strip().lower()
            nom = str(row["nombre"] or "").strip().lower()
            if (cod and re.search(rf"\b{re.escape(cod)}\b", texto_low)) or (
                nom and len(nom) >= 3 and nom in texto_low
            ):
                hacienda_id = int(row["id"])
                hacienda_nombre = str(row["nombre"])
                break
    except Exception:
        pass

    es_inconsistencia = any(
        k in texto_low
        for k in ("inconsistencia", "ausencia", "ausencias", "no marcaron", "sin marcar", "impar", "desconocido")
    )
    es_empleados = any(
        k in texto_low
        for k in ("empleados", "colaboradores", "personal", "nomina", "nómina", "registrados")
    ) and not any(k in texto_low for k in ("marcacion", "marcaciones", "marcaron", "almuerzo", "comedor"))

    es_conteo = any(
        k in texto_low
        for k in ("cuantos", "cuántos", "total", "conteo", "resumen", "cantidad")
    )

    return {
        "pin": pin,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "rol": rol_detectado,
        "hacienda_id": hacienda_id,
        "hacienda_nombre": hacienda_nombre,
        "es_inconsistencia": es_inconsistencia,
        "es_empleados": es_empleados,
        "es_conteo": es_conteo,
    }


def _consultar_bd_segun_pregunta(pregunta: str, seccion_key: str) -> tuple[str, pd.DataFrame]:
    """Consulta directamente PostgreSQL sin usar filtros manuales de pantalla."""
    c = _extraer_criterios_pregunta(pregunta)
    hoy_str = date.today().isoformat()

    # 1. Consulta de empleados / personal
    if c["es_empleados"] or (seccion_key == "emps" and not c["fecha_desde"] and not c["pin"]):
        conds = ["COALESCE(emp.activo, TRUE) = TRUE"]
        params: list = []

        if c["pin"]:
            conds.append("(emp.pin = %s OR COALESCE(emp.cedula, '') = %s)")
            params.extend([c["pin"], c["pin"]])

        if c["hacienda_id"] is not None:
            conds.append(
                "emp.pin IN (SELECT pin_empleado FROM empleado_haciendas WHERE empacadora_id = %s::int)"
            )
            params.append(c["hacienda_id"])

        if c["rol"]:
            conds.append(
                "(UPPER(COALESCE(emp.area, '')) = %s OR UPPER(COALESCE(dept.nombre, '')) = %s)"
            )
            params.extend([c["rol"], c["rol"]])

        sql_emp = f"""
            SELECT
                emp.pin AS cedula,
                emp.nombres AS empleado,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                COALESCE(emp.area, dept.nombre, 'Sin área') AS area_empleado,
                STRING_AGG(DISTINCT CONCAT('[', h.codigo, '] ', h.nombre), ', ') AS hacienda_ubicacion
            FROM empleados emp
            LEFT JOIN departamentos dept ON emp.departamento_id = dept.id
            LEFT JOIN cargos cg ON emp.cargo_id = cg.id
            LEFT JOIN empleado_haciendas eh ON emp.pin = eh.pin_empleado
            LEFT JOIN empacadoras h ON eh.empacadora_id = h.id
            WHERE {" AND ".join(conds)}
            GROUP BY emp.pin, emp.nombres, dept.nombre, cg.nombre, emp.area
            ORDER BY emp.nombres ASC
            LIMIT 250;
        """
        df = _ejecutar_select_bd(sql_emp, params)
        return "Consulta directa PostgreSQL: Empleados", df

    # 2. Consulta de inconsistencias o ausencias
    if c["es_inconsistencia"] or seccion_key == "inc":
        f_ini = c["fecha_desde"] or hoy_str
        f_fin = c["fecha_hasta"] or f_ini
        filtros_m = ["m.fecha_hora::date BETWEEN %s::date AND %s::date"]
        params_m: list = [f_ini, f_fin]

        if c["pin"]:
            filtros_m.append("(m.pin_empleado = %s OR COALESCE(e.cedula, '') = %s)")
            params_m.extend([c["pin"], c["pin"]])
        if c["hacienda_id"] is not None:
            filtros_m.append("COALESCE(d.empacadora_id, e.empacadora_id) = %s::int")
            params_m.append(c["hacienda_id"])
        if c["rol"]:
            filtros_m.append("UPPER(COALESCE(d.rol, e.area, '')) = %s")
            params_m.append(c["rol"])

        sql_inc = f"""
            SELECT
                m.fecha_hora::date AS fecha,
                MIN(m.fecha_hora) AS fecha_hora,
                COALESCE(e.pin, m.pin_empleado) AS cedula,
                COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                COALESCE(e.area, d.rol, 'N/D') AS area_empleado,
                COALESCE(d.nombre, m.sn_dispositivo) AS dispositivo,
                COALESCE(d.rol, 'N/D') AS rol_dispositivo,
                COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda_ubicacion,
                COUNT(*) AS total_marcas,
                CASE
                    WHEN e.pin IS NULL THEN 'Marcación sin registro (PIN desconocido)'
                    WHEN MOD(COUNT(*), 2) <> 0 THEN 'Marcación impar (falta entrada o salida)'
                    ELSE 'Revisar'
                END AS incidencia
            FROM marcaciones m
            LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
            LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
            LEFT JOIN empacadoras emp ON COALESCE(d.empacadora_id, e.empacadora_id) = emp.id
            WHERE {" AND ".join(filtros_m)}
            GROUP BY
                m.fecha_hora::date,
                COALESCE(e.pin, m.pin_empleado),
                COALESCE(e.nombres, 'Desconocido / Sin Registro'),
                COALESCE(e.area, d.rol, 'N/D'),
                COALESCE(d.nombre, m.sn_dispositivo),
                COALESCE(d.rol, 'N/D'),
                COALESCE(emp.nombre, 'Sin Hacienda'),
                e.pin
            HAVING (e.pin IS NULL OR MOD(COUNT(*), 2) <> 0)
            ORDER BY fecha_hora DESC
            LIMIT 250;
        """
        df = _ejecutar_select_bd(sql_inc, params_m)
        return f"Consulta directa PostgreSQL: Inconsistencias ({f_ini} a {f_fin})", df

    # 3. Consulta general / por PIN / por rango de fechas / por hoy / por rol o hacienda
    conds_marc: list[str] = []
    params_marc: list = []

    if c["pin"]:
        conds_marc.append("(m.pin_empleado = %s OR COALESCE(e.cedula, '') = %s)")
        params_marc.extend([c["pin"], c["pin"]])

    if c["fecha_desde"]:
        conds_marc.append("m.fecha_hora::date >= %s::date")
        params_marc.append(c["fecha_desde"])

    if c["fecha_hasta"]:
        conds_marc.append("m.fecha_hora::date <= %s::date")
        params_marc.append(c["fecha_hasta"])

    # Si no se indicó PIN ni fecha ni conteo global, por defecto consulta las marcaciones de hoy
    if not c["pin"] and not c["fecha_desde"] and not c["es_conteo"]:
        conds_marc.append("m.fecha_hora::date = %s::date")
        params_marc.append(hoy_str)

    if c["hacienda_id"] is not None:
        conds_marc.append("d.empacadora_id = %s::int")
        params_marc.append(c["hacienda_id"])

    if c["rol"]:
        conds_marc.append(
            "(UPPER(COALESCE(d.rol, '')) = %s OR UPPER(COALESCE(e.area, '')) = %s)"
        )
        params_marc.extend([c["rol"], c["rol"]])

    where_sql = ("WHERE " + " AND ".join(conds_marc)) if conds_marc else ""
    sql_marc = f"""
        SELECT
            m.fecha_hora,
            m.pin_empleado AS cedula,
            COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
            COALESCE(dept.nombre, 'Sin departamento') AS departamento,
            COALESCE(cg.nombre, 'Sin cargo') AS cargo,
            COALESCE(e.area, 'N/D') AS area_empleado,
            COALESCE(d.nombre, m.sn_dispositivo) AS dispositivo,
            COALESCE(d.rol, 'N/D') AS rol_dispositivo,
            COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda_ubicacion
        FROM marcaciones m
        LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
        LEFT JOIN departamentos dept ON e.departamento_id = dept.id
        LEFT JOIN cargos cg ON e.cargo_id = cg.id
        LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
        LEFT JOIN empacadoras emp ON d.empacadora_id = emp.id
        {where_sql}
        ORDER BY m.fecha_hora ASC
        LIMIT 300;
    """
    df = _ejecutar_select_bd(sql_marc, params_marc)

    rango_desc = (
        f"{c['fecha_desde']} a {c['fecha_hasta']}"
        if c["fecha_desde"]
        else ("Todas las fechas" if c["es_conteo"] or c["pin"] else f"Hoy ({hoy_str})")
    )
    pin_desc = f" | PIN: {c['pin']}" if c["pin"] else ""
    rol_desc = f" | Área/Rol: {c['rol']}" if c["rol"] else ""
    hac_desc = f" | Hacienda: {c['hacienda_nombre']}" if c["hacienda_nombre"] else ""

    return f"Consulta directa PostgreSQL: Marcaciones ({rango_desc}{pin_desc}{rol_desc}{hac_desc})", df


def _construir_bloque_detalle_bd(df: pd.DataFrame, max_items: int = 200) -> str:
    """Construye el listado exacto con fecha, hora, PIN/cédula, colaborador y área desde PostgreSQL."""
    if df is None or df.empty:
        return "Registros encontrados en PostgreSQL: 0."

    col_fh = next((c for c in ("fecha_hora", "fecha") if c in df.columns), None)
    col_emp = next((c for c in ("empleado", "colaborador", "nombres") if c in df.columns), None)
    col_pin = next((c for c in ("cedula", "pin", "pin_empleado") if c in df.columns), None)
    col_area = next((c for c in ("area_empleado", "rol_dispositivo", "area") if c in df.columns), None)
    col_disp = "dispositivo" if "dispositivo" in df.columns else None

    serie_dt = pd.to_datetime(df[col_fh], errors="coerce") if col_fh else pd.Series([], dtype="datetime64[ns]")
    lineas = [f"Registros exactos desde PostgreSQL ({len(df)} filas):"]

    for idx, (_, fila) in enumerate(df.head(max_items).iterrows()):
        nombre = str(fila[col_emp]).strip() if col_emp and pd.notna(fila[col_emp]) else "Sin nombre"
        pin = str(fila[col_pin]).strip() if col_pin and pd.notna(fila[col_pin]) else "N/D"
        area = str(fila[col_area]).strip() if col_area and pd.notna(fila[col_area]) else ""
        disp = str(fila[col_disp]).strip() if col_disp and pd.notna(fila[col_disp]) else ""

        if col_fh and idx < len(serie_dt) and pd.notna(serie_dt.iloc[idx]):
            fh_txt = serie_dt.iloc[idx].strftime("%Y-%m-%d %H:%M:%S")
        elif col_fh:
            fh_txt = str(fila[col_fh]).strip()
        else:
            fh_txt = "Sin fecha/hora"

        extras = []
        if area:
            extras.append(f"Área/Rol: {area}")
        if disp:
            extras.append(f"Reloj: {disp}")
        extra_str = (" | " + " | ".join(extras)) if extras else ""

        lineas.append(f"- {fh_txt} | PIN/Cédula: {pin} | {nombre}{extra_str}")

    if len(df) > max_items:
        lineas.append(f"... ({len(df) - max_items} filas adicionales omitidas por límite de contexto)")

    return "\n".join(lineas)


@st.cache_resource(show_spinner=False)
def _obtener_cliente_ollama(base_url: str, timeout_sec: float) -> ollama.Client:
    return ollama.Client(
        host=base_url,
        timeout=httpx.Timeout(connect=10.0, read=timeout_sec, write=30.0, pool=10.0),
    )


def consultar_asistente_bd(pregunta: str, titulo_consulta: str, df_bd: pd.DataFrame) -> str:
    """Envía a Ollama únicamente los datos consultados directamente desde PostgreSQL."""
    prompt_limpio = (pregunta or "").strip() or "Resume los registros consultados en PostgreSQL."

    system_msg = (
        "Eres un asistente analítico de RR. HH. y control biométrico conectado a PostgreSQL. "
        "Responde en español, de forma clara, ordenada y directa. "
        "Al listar marcaciones o reportes, incluye siempre fecha, hora, PIN/cédula y nombre de cada registro "
        "a partir de los datos devueltos por PostgreSQL. "
        "No inventes ni agregues registros que no estén en el resultado de la base de datos."
    )

    detalle_bd = _construir_bloque_detalle_bd(df_bd)
    user_msg = f"{titulo_consulta}\n{detalle_bd}\n\nPregunta del usuario: {prompt_limpio}"

    base_url = str(getattr(settings, "OLLAMA_BASE_URL", "") or "http://127.0.0.1:11434").strip().rstrip("/")
    modelo = str(getattr(settings, "OLLAMA_MODEL", "") or "qwen2.5:1.5b").strip()
    timeout_sec = max(15.0, float(getattr(settings, "OLLAMA_TIMEOUT_SEC", 120) or 120))

    try:
        client = _obtener_cliente_ollama(base_url, timeout_sec)
        response = client.chat(
            model=modelo,
            stream=False,
            keep_alive="15m",
            options={
                "temperature": 0.1,
                "num_predict": 800,
            },
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg},
            ],
        )
        texto = ((response.get("message") or {}).get("content") or "").strip()
        return texto or "Ollama no devolvió contenido."
    except ollama.ResponseError as exc:
        return f"Error de respuesta de Ollama ({exc.status_code}): {exc.error}"
    except (TimeoutError, httpx.TimeoutException):
        return (
            f"Ollama superó el tiempo de espera ({int(timeout_sec)}s) al procesar '{modelo}'. "
            "Aumenta TIMEOUT_SEC en config.ini o verifica que el servicio no esté saturado."
        )
    except Exception as exc:
        return (
            f"No se pudo conectar o consultar Ollama en `{base_url}`: {exc}. "
            "Verifica que el servicio esté activo y el modelo esté descargado."
        )


def render_asistente_ollama(
    seccion_key: str,
    titulo_reporte: str,
    df_actual: pd.DataFrame | None = None,
    filtros_activos: dict | None = None,
):
    """Renderiza el asistente local que consulta directamente PostgreSQL en cada pregunta."""
    del df_actual, filtros_activos

    st.markdown("---")
    st.caption(f"Asistente local Ollama ({settings.OLLAMA_MODEL}) — Consulta directa a PostgreSQL")

    if not settings.OLLAMA_ENABLED:
        st.info("La integración con Ollama está desactivada en la configuración (`[OLLAMA] ENABLED = false`).")
        return

    resp_key = f"ollama_resp_{seccion_key}"
    q_key = f"ollama_q_{seccion_key}"

    with st.form(key=f"ollama_form_{seccion_key}", clear_on_submit=False):
        c_inp, c_btn = st.columns([4.5, 1.3])
        with c_inp:
            st.text_input(
                "Pregunta directa a PostgreSQL:",
                placeholder="Ej: Reporte de marcaciones del pin 914592936 del 2026-12-01 al 2026-12-01",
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
            with st.spinner("Consultando PostgreSQL y Ollama local..."):
                titulo_bd, df_bd = _consultar_bd_segun_pregunta(pregunta_actual, seccion_key)
                st.session_state[resp_key] = consultar_asistente_bd(
                    pregunta_actual,
                    titulo_bd,
                    df_bd,
                )
        except Exception as exc:
            st.session_state[resp_key] = f"Error al consultar PostgreSQL: {exc}"

    if st.session_state.get(resp_key):
        st.markdown(st.session_state[resp_key])