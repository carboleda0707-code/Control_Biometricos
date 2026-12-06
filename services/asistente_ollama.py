# -*- coding: utf-8 -*-
from calendar import monthrange
from configparser import ConfigParser
from datetime import date, datetime, time, timedelta
from pathlib import Path
import re
import sys
import unicodedata
import httpx
import ollama
import pandas as pd
import streamlit as st

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from config import settings
from db import get_conn
from excel_engine import generar_excel_reporte_df

MESES_ES = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}


def _normalizar_texto(texto: str | None) -> str:
    """Elimina tildes, pasa a minúsculas y compacta espacios para búsquedas flexibles."""
    s = str(texto or "").strip().lower()
    if not s:
        return ""
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return " ".join(re.findall(r"[a-z0-9]+", s))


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


def _parsear_hora_cfg(raw_val: str | None, fallback: time) -> time:
    s = str(raw_val or "").strip()
    if not s:
        return fallback
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue
    return fallback


@st.cache_data(ttl=120, show_spinner=False)
def _obtener_horario_comedor_cfg() -> tuple[time, time]:
    """Lee el rango horario de comedor desde config.ini con respaldo a settings/11:00-14:30."""
    h_ini_def = time(11, 0, 0)
    h_fin_def = time(14, 30, 0)

    rutas = [
        Path(_ROOT_DIR) / "config.ini",
        Path(__file__).resolve().parent / "config.ini",
    ]
    cfg = ConfigParser()
    for ruta in rutas:
        if ruta.exists() and ruta.is_file():
            cfg.read(ruta, encoding="utf-8")
            break

    for sec in ("COMEDOR", "comedor"):
        if cfg.has_section(sec):
            ini_raw = cfg.get(sec, "HORA_INICIO", fallback="")
            fin_raw = cfg.get(sec, "HORA_FIN", fallback="")
            return (
                _parsear_hora_cfg(ini_raw, h_ini_def),
                _parsear_hora_cfg(fin_raw, h_fin_def),
            )

    ini_s = getattr(settings, "COMEDOR_HORA_INICIO", None)
    fin_s = getattr(settings, "COMEDOR_HORA_FIN", None)
    return (
        _parsear_hora_cfg(str(ini_s) if ini_s else "", h_ini_def),
        _parsear_hora_cfg(str(fin_s) if fin_s else "", h_fin_def),
    )


@st.cache_data(ttl=120, show_spinner=False)
def _cargar_catalogos_busqueda() -> dict:
    """Cachea haciendas, departamentos, cargos y áreas desde PostgreSQL."""
    haciendas: list[dict] = []
    departamentos: list[dict] = []
    cargos: list[dict] = []
    areas: list[str] = []

    try:
        df_h = _ejecutar_select_bd(
            "SELECT id, codigo, nombre FROM empacadoras WHERE COALESCE(activa, TRUE) = TRUE;"
        )
        haciendas = df_h.to_dict("records")
    except Exception:
        pass

    try:
        df_d = _ejecutar_select_bd(
            "SELECT id, nombre FROM departamentos WHERE COALESCE(activo, TRUE) = TRUE;"
        )
        departamentos = df_d.to_dict("records")
    except Exception:
        pass

    try:
        df_c = _ejecutar_select_bd(
            "SELECT id, nombre FROM cargos WHERE COALESCE(activo, TRUE) = TRUE;"
        )
        cargos = df_c.to_dict("records")
    except Exception:
        pass

    areas_set: set[str] = set()
    for sql_a in (
        "SELECT DISTINCT UPPER(TRIM(rol)) AS area FROM dispositivos WHERE rol IS NOT NULL AND TRIM(rol) <> '';",
        "SELECT DISTINCT UPPER(TRIM(area_autorizada)) AS area FROM empleado_haciendas WHERE area_autorizada IS NOT NULL AND TRIM(area_autorizada) <> '';",
    ):
        try:
            df_a = _ejecutar_select_bd(sql_a)
            for val in df_a["area"].dropna().astype(str):
                limpio = val.strip().upper()
                if limpio:
                    areas_set.add(limpio)
        except Exception:
            pass

    areas = sorted(areas_set)
    return {
        "haciendas": haciendas,
        "departamentos": departamentos,
        "cargos": cargos,
        "areas": areas,
    }


def _resolver_rango_fechas_texto(texto_norm: str, hoy: date) -> tuple[str | None, str | None]:
    """Resuelve fechas explícitas, hoy/ayer, 'del X al Y', quincenas, semanas o mes completo."""
    fechas_iso = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", texto_norm)
    if len(fechas_iso) >= 2:
        return fechas_iso[0], fechas_iso[1]
    if len(fechas_iso) == 1:
        return fechas_iso[0], fechas_iso[0]

    tokens = re.findall(r"\b[a-z0-9]+\b", texto_norm)
    if "ayer" in tokens:
        d = (hoy - timedelta(days=1)).isoformat()
        return d, d
    if "hoy" in tokens:
        d = hoy.isoformat()
        return d, d

    mes_detectado: int | None = None
    for nombre_mes, num_mes in MESES_ES.items():
        if re.search(rf"\b{nombre_mes}\b", texto_norm):
            mes_detectado = num_mes
            break

    anio_match = re.search(r"\b(20\d{2})\b", texto_norm)
    anio = int(anio_match.group(1)) if anio_match else hoy.year
    if mes_detectado is not None and mes_detectado > hoy.month and not anio_match:
        anio -= 1

    rango_dias_match = re.search(r"\b(?:del\s+)?(\d{1,2})\s+al\s+(\d{1,2})\b", texto_norm)
    if rango_dias_match:
        d1 = int(rango_dias_match.group(1))
        d2 = int(rango_dias_match.group(2))
        mes_ref = mes_detectado or hoy.month
        if mes_detectado is None and mes_ref > hoy.month and not anio_match:
            anio = hoy.year - 1
        ultimo_dia = monthrange(anio, mes_ref)[1]
        d1 = max(1, min(d1, ultimo_dia))
        d2 = max(d1, min(d2, ultimo_dia))
        return date(anio, mes_ref, d1).isoformat(), date(anio, mes_ref, d2).isoformat()

    if mes_detectado is not None:
        ultimo_dia = monthrange(anio, mes_detectado)[1]

        if "primera quincena" in texto_norm or "1ra quincena" in texto_norm:
            return date(anio, mes_detectado, 1).isoformat(), date(anio, mes_detectado, 15).isoformat()
        if "segunda quincena" in texto_norm or "2da quincena" in texto_norm:
            return date(anio, mes_detectado, 16).isoformat(), date(anio, mes_detectado, ultimo_dia).isoformat()

        if "primera semana" in texto_norm or "1ra semana" in texto_norm or "semana 1" in texto_norm:
            return date(anio, mes_detectado, 1).isoformat(), date(anio, mes_detectado, min(7, ultimo_dia)).isoformat()
        if "segunda semana" in texto_norm or "2da semana" in texto_norm or "semana 2" in texto_norm:
            return date(anio, mes_detectado, min(8, ultimo_dia)).isoformat(), date(anio, mes_detectado, min(14, ultimo_dia)).isoformat()
        if "tercera semana" in texto_norm or "3ra semana" in texto_norm or "semana 3" in texto_norm:
            return date(anio, mes_detectado, min(15, ultimo_dia)).isoformat(), date(anio, mes_detectado, min(21, ultimo_dia)).isoformat()
        if "cuarta semana" in texto_norm or "4ta semana" in texto_norm or "semana 4" in texto_norm:
            return date(anio, mes_detectado, min(22, ultimo_dia)).isoformat(), date(anio, mes_detectado, ultimo_dia).isoformat()

        return date(anio, mes_detectado, 1).isoformat(), date(anio, mes_detectado, ultimo_dia).isoformat()

    return None, None


def _parsear_rango_horas(texto_norm: str, es_comedor: bool) -> tuple[time | None, time | None]:
    """Detecta rango horario explícito o aplica el horario configurado de comedor."""
    horas_24 = re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?\b", texto_norm)
    if len(horas_24) >= 2:
        h1, m1, s1 = int(horas_24[0][0]), int(horas_24[0][1]), int(horas_24[0][2] or 0)
        h2, m2, s2 = int(horas_24[1][0]), int(horas_24[1][1]), int(horas_24[1][2] or 0)
        return time(h1, m1, s1), time(h2, m2, s2)

    if es_comedor:
        return _obtener_horario_comedor_cfg()

    return None, None


def _buscar_coincidencia_catalogo(texto_norm: str, registros: list[dict], campo_nombre: str) -> tuple[int | None, str | None]:
    """Busca coincidencia exacta por palabra/frase normalizada evitando falsos positivos parciales."""
    if not texto_norm or not registros:
        return None, None

    palabras_texto = set(texto_norm.split())
    variantes_palabras = set(palabras_texto)
    for tok in list(palabras_texto):
        if len(tok) >= 4:
            if tok.startswith("gi"):
                variantes_palabras.add("gui" + tok[2:])
            elif tok.startswith("gui"):
                variantes_palabras.add("gi" + tok[3:])

    mejor_id: int | None = None
    mejor_nombre: str | None = None
    mejor_score = 0

    for reg in registros:
        nombre_real = str(reg.get(campo_nombre) or "").strip()
        nom_norm = _normalizar_texto(nombre_real)
        if not nom_norm:
            continue

        palabras_cat = [p for p in nom_norm.split() if len(p) >= 3]
        if not palabras_cat:
            continue

        score = 0
        if re.search(rf"\b{re.escape(nom_norm)}\b", texto_norm):
            score = 100 + len(nom_norm)
        else:
            coincidencias_palabras = sum(1 for p in palabras_cat if p in variantes_palabras)
            if coincidencias_palabras > 0:
                score = 60 * coincidencias_palabras + len(nom_norm)

        if score > mejor_score:
            mejor_score = score
            mejor_id = int(reg["id"])
            mejor_nombre = nombre_real

    return mejor_id, mejor_nombre


def _extraer_criterios_pregunta(pregunta: str) -> dict:
    """Extrae criterios y clasifica el tipo de consulta de asistencia/marcaciones."""
    texto = str(pregunta or "").strip()
    texto_norm = _normalizar_texto(texto)
    palabras = set(texto_norm.split())
    hoy = date.today()

    pin_match = re.search(r"\b(\d{6,15})\b", texto)
    pin = pin_match.group(1) if pin_match else None

    fecha_desde, fecha_hasta = _resolver_rango_fechas_texto(texto_norm, hoy)

    cat = _cargar_catalogos_busqueda()
    hacienda_id, hacienda_nombre = _buscar_coincidencia_catalogo(texto_norm, cat["haciendas"], "nombre")

    menciona_depto = any(
        k in texto_norm
        for k in ("departamento", "depto", "area de", "del area", "de campo", "de empaque", "de oficina", "de garita")
    )
    menciona_cargo = any(
        k in texto_norm
        for k in ("cargo", "chofer", "operador", "supervisor", "guardia", "asistente", "jefe")
    )

    departamento_id, departamento_nombre = (
        _buscar_coincidencia_catalogo(texto_norm, cat["departamentos"], "nombre")
        if (menciona_depto or any(p in palabras for p in ("campo", "empaque", "oficina", "garita", "paletizado")))
        else (None, None)
    )
    cargo_id, cargo_nombre = (
        _buscar_coincidencia_catalogo(texto_norm, cat["cargos"], "nombre")
        if menciona_cargo
        else (None, None)
    )

    area_detectada: str | None = None
    for ar in cat["areas"]:
        ar_norm = _normalizar_texto(ar)
        if ar_norm and re.search(rf"\b{re.escape(ar_norm)}\b", texto_norm):
            area_detectada = ar
            break

    if not area_detectada:
        for base_ar in ("COMEDOR", "EMPAQUE", "PALETIZADO", "OFICINA", "GARITA", "CAMPO"):
            if _normalizar_texto(base_ar) in palabras:
                area_detectada = base_ar
                break

    es_comedor = any(
        k in texto_norm
        for k in ("comedor", "almuerzo", "almorzaron", "almuerzan", "refrigerio", "comer", "comieron", "11am", "11 am", "2 30", "14 30")
    )
    hora_desde, hora_hasta = _parsear_rango_horas(texto_norm, es_comedor)

    no_marco_entrada = any(
        k in texto_norm
        for k in (
            "no marcaron entrada",
            "no marco entrada",
            "sin entrada",
            "falta entrada",
            "faltan entrada",
            "no registraron entrada",
            "no registro entrada",
        )
    )
    no_marco_salida = any(
        k in texto_norm
        for k in (
            "no marcaron salida",
            "no marco salida",
            "sin salida",
            "falta salida",
            "faltan salida",
            "no registraron salida",
            "no registro salida",
        )
    )

    marco_entrada = (not no_marco_entrada) and any(
        k in texto_norm
        for k in ("marcaron entrada", "marco entrada", "con entrada", "marcaciones de entrada", "tienen entrada")
    )
    marco_salida = (not no_marco_salida) and any(
        k in texto_norm
        for k in ("marcaron salida", "marco salida", "con salida", "marcaciones de salida", "tienen salida")
    )

    es_falta = (
        not no_marco_entrada
        and not no_marco_salida
        and not marco_entrada
        and not marco_salida
        and any(
            k in texto_norm
            for k in (
                "no marcaron",
                "no marco",
                "no almorzaron",
                "no almorzo",
                "no comieron",
                "no comio",
                "falta",
                "faltas",
                "ausencia",
                "ausencias",
                "sin marcar",
                "sin marca",
                "no vinieron",
                "no asistieron",
            )
        )
    )

    es_empleados = (
        any(k in texto_norm for k in ("empleados", "colaboradores", "personal", "nomina", "registrados"))
        and not es_falta
        and not no_marco_entrada
        and not no_marco_salida
        and not marco_entrada
        and not marco_salida
        and not es_comedor
        and "marcacion" not in texto_norm
        and "marcaron" not in texto_norm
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
        "departamento_id": departamento_id,
        "departamento_nombre": departamento_nombre,
        "cargo_id": cargo_id,
        "cargo_nombre": cargo_nombre,
        "no_marco_entrada": no_marco_entrada,
        "no_marco_salida": no_marco_salida,
        "marco_entrada": marco_entrada,
        "marco_salida": marco_salida,
        "es_falta": es_falta,
        "es_empleados": es_empleados,
    }


def _agregar_filtros_empleado_sql(c: dict, filtros_emp: list[str], params_emp: list) -> None:
    if c["pin"]:
        filtros_emp.append("(emp.pin = %s OR COALESCE(emp.cedula, '') = %s)")
        params_emp.extend([c["pin"], c["pin"]])
    if c["departamento_id"] is not None:
        filtros_emp.append("emp.departamento_id = %s::int")
        params_emp.append(int(c["departamento_id"]))
    if c["cargo_id"] is not None:
        filtros_emp.append("emp.cargo_id = %s::int")
        params_emp.append(int(c["cargo_id"]))
    if c["hacienda_id"] is not None:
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
        params_emp.extend([int(c["hacienda_id"]), int(c["hacienda_id"])])
    if c["area"] and not c["es_comedor"] and c["departamento_id"] is None:
        filtros_emp.append(
            """
            EXISTS (
                SELECT 1
                FROM empleado_haciendas eh_a
                WHERE eh_a.pin_empleado = emp.pin
                  AND UPPER(TRIM(COALESCE(eh_a.area_autorizada, ''))) = UPPER(TRIM(%s::text))
                  AND (%s::int IS NULL OR eh_a.empacadora_id = %s::int)
            )
            """
        )
        params_emp.extend([str(c["area"]), c["hacienda_id"], c["hacienda_id"]])


_CTE_REGLA_TURNO = """
    regla_dia AS (
        SELECT
            rj.hora_entrada,
            rj.hora_salida,
            COALESCE(rj.tolerancia_entrada_min, 0) AS tol_ent_min,
            COALESCE(rj.tolerancia_salida_min, 0) AS tol_sal_min,
            tur.nombre AS nombre_turno
        FROM rrhh_asignaciones asig
        LEFT JOIN rrhh_turnos tur ON asig.turno_id = tur.id
        LEFT JOIN rrhh_reglas_jornada rj
            ON COALESCE(asig.regla_id, tur.regla_id) = rj.id
        WHERE asig.activo = TRUE
          AND d_ref.fecha >= asig.vigente_desde
          AND (asig.vigente_hasta IS NULL OR d_ref.fecha <= asig.vigente_hasta)
          AND (
              (asig.ambito = 'EMPLEADO' AND asig.pin_empleado = emp_ref.pin)
              OR (asig.ambito = 'CARGO' AND asig.cargo_id = emp_ref.cargo_id)
              OR (asig.ambito = 'DEPARTAMENTO' AND asig.departamento_id = emp_ref.departamento_id)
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
    )
"""


def _consultar_bd_segun_pregunta(pregunta: str, seccion_key: str) -> tuple[str, str, pd.DataFrame]:
    """Devuelve (modo_reporte, titulo, dataframe) usando reglas/turnos vigentes del empleado."""
    c = _extraer_criterios_pregunta(pregunta)
    hoy_str = date.today().isoformat()
    f_ini = c["fecha_desde"] or hoy_str
    f_fin = c["fecha_hasta"] or f_ini

    # 1. Quien faltó (sin entrada y sin salida) en días con regla/turno definida
    if c["es_falta"]:
        filtros_emp = ["COALESCE(emp.activo, TRUE) = TRUE"]
        params_emp: list = []
        _agregar_filtros_empleado_sql(c, filtros_emp, params_emp)

        conds_m = ["m.fecha_hora::date = f.fecha"]
        params_m: list = []
        if c["hora_desde"] and c["hora_hasta"]:
            conds_m.append("m.fecha_hora::time BETWEEN %s::time AND %s::time")
            params_m.extend([c["hora_desde"].isoformat(), c["hora_hasta"].isoformat()])
        if c["hacienda_id"] is not None:
            conds_m.append("COALESCE(d.empacadora_id, emp.empacadora_id) = %s::int")
            params_m.append(int(c["hacienda_id"]))

        sql_faltas = f"""
            WITH rango_dias AS (
                SELECT generate_series(%s::date, %s::date, interval '1 day')::date AS fecha
            ),
            base_faltas AS (
                SELECT
                    f.fecha,
                    emp.pin,
                    emp.nombres AS empleado,
                    COALESCE(emp_f.nombre, eh_emp.nombre, emp_d.nombre, 'Sin Hacienda') AS hacienda,
                    COALESCE(NULLIF(TRIM(eh_area.area_autorizada), ''), NULLIF(TRIM(d_area.rol), ''), 'Sin Área') AS area_localidad,
                    COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                    COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                    reg.nombre_turno AS turno,
                    NULL::timestamp AS entrada,
                    NULL::timestamp AS salida,
                    (reg.hora_entrada IS NOT NULL OR reg.hora_salida IS NOT NULL OR reg.nombre_turno IS NOT NULL) AS tiene_regla
                FROM rango_dias f
                CROSS JOIN empleados emp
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
                    FROM dispositivos d2
                    WHERE (%s::int IS NULL OR d2.empacadora_id = %s::int)
                      AND d2.rol IS NOT NULL
                    ORDER BY d2.sn ASC
                    LIMIT 1
                ) d_area ON TRUE
                LEFT JOIN LATERAL (
                    SELECT
                        rj.hora_entrada,
                        rj.hora_salida,
                        tur.nombre AS nombre_turno
                    FROM rrhh_asignaciones asig
                    LEFT JOIN rrhh_turnos tur ON asig.turno_id = tur.id
                    LEFT JOIN rrhh_reglas_jornada rj
                        ON COALESCE(asig.regla_id, tur.regla_id) = rj.id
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
                      FROM marcaciones m
                      LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                      WHERE fn_resolver_empleado_pin(m.pin_empleado) = emp.pin
                        AND {" AND ".join(conds_m)}
                  )
            )
            SELECT
                fecha,
                pin,
                empleado,
                hacienda,
                area_localidad,
                departamento,
                cargo,
                turno,
                entrada,
                salida
            FROM base_faltas
            WHERE (NOT EXISTS (SELECT 1 FROM rrhh_asignaciones a_chk WHERE a_chk.activo = TRUE))
               OR tiene_regla = TRUE
            ORDER BY fecha ASC, empleado ASC;
        """
        params_select = [
            f_ini,
            f_fin,
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
        ]
        df = _ejecutar_select_bd(sql_faltas, params_select + params_emp + params_m)
        partes_tit = [f"Faltas sin entrada ni salida ({f_ini} a {f_fin})"]
        if c["es_comedor"]:
            partes_tit.append("Comedor")
        if c["hacienda_nombre"]:
            partes_tit.append(c["hacienda_nombre"])
        if c["departamento_nombre"]:
            partes_tit.append(f"Depto: {c['departamento_nombre']}")
        if c["cargo_nombre"]:
            partes_tit.append(f"Cargo: {c['cargo_nombre']}")
        if c["pin"]:
            partes_tit.append(f"PIN: {c['pin']}")
        return "faltas", " | ".join(partes_tit), df

    # 2. Casos de Entrada / Salida / Sin Entrada / Sin Salida según regla/turno
    if c["no_marco_entrada"] or c["no_marco_salida"] or c["marco_entrada"] or c["marco_salida"]:
        conds_m = ["m.fecha_hora::date BETWEEN %s::date AND %s::date"]
        params_m: list = [f_ini, f_fin]

        if c["pin"]:
            conds_m.append("(m.pin_empleado = %s OR COALESCE(e.cedula, '') = %s)")
            params_m.extend([c["pin"], c["pin"]])
        if c["hacienda_id"] is not None:
            conds_m.append("COALESCE(d.empacadora_id, e.empacadora_id) = %s::int")
            params_m.append(int(c["hacienda_id"]))
        if c["departamento_id"] is not None:
            conds_m.append("e.departamento_id = %s::int")
            params_m.append(int(c["departamento_id"]))
        if c["cargo_id"] is not None:
            conds_m.append("e.cargo_id = %s::int")
            params_m.append(int(c["cargo_id"]))
        if c["hora_desde"] and c["hora_hasta"]:
            conds_m.append("m.fecha_hora::time BETWEEN %s::time AND %s::time")
            params_m.extend([c["hora_desde"].isoformat(), c["hora_hasta"].isoformat()])

        # Evaluamos la regla/turno vigente del día para clasificar entrada vs salida:
        # - Si hay >= 2 marcas: primera = entrada, última = salida.
        # - Si hay 1 sola marca:
        #     * Si el turno tiene hora_entrada y hora_salida definidas, comparamos la distancia en minutos
        #       a la hora de entrada vs hora de salida del turno (con tolerancias).
        #     * Si no hay hora de salida en el turno, una sola marca corresponde a entrada (sin salida).
        if c["no_marco_entrada"]:
            filtro_estado = "WHERE entrada_dt IS NULL AND salida_dt IS NOT NULL"
            modo_res = "sin_entrada"
            etiqueta_modo = "No marcaron entrada (sin entrada y con salida)"
        elif c["no_marco_salida"]:
            filtro_estado = "WHERE entrada_dt IS NOT NULL AND salida_dt IS NULL"
            modo_res = "sin_salida"
            etiqueta_modo = "No marcaron salida (con entrada y sin salida)"
        elif c["marco_salida"]:
            filtro_estado = "WHERE salida_dt IS NOT NULL"
            modo_res = "con_salida"
            etiqueta_modo = "Marcaron salida"
        else:
            filtro_estado = "WHERE entrada_dt IS NOT NULL"
            modo_res = "con_entrada"
            etiqueta_modo = "Marcaron entrada"

        sql_es = f"""
            WITH marcas_enriquecidas AS (
                SELECT
                    m.fecha_hora::date AS fecha,
                    COALESCE(e.pin, m.pin_empleado) AS pin,
                    m.fecha_hora,
                    COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda,
                    COALESCE(NULLIF(TRIM(d.rol), ''), 'Sin Área') AS area_localidad,
                    e.departamento_id,
                    e.cargo_id,
                    reg.hora_entrada AS reg_hora_entrada,
                    reg.hora_salida AS reg_hora_salida,
                    reg.nombre_turno
                FROM marcaciones m
                LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
                LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
                LEFT JOIN empacadoras emp ON COALESCE(d.empacadora_id, e.empacadora_id) = emp.id
                LEFT JOIN LATERAL (
                    SELECT
                        rj.hora_entrada,
                        rj.hora_salida,
                        tur.nombre AS nombre_turno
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
                WHERE {" AND ".join(conds_m)}
            ),
            agrupado_dia AS (
                SELECT
                    fecha,
                    pin,
                    COUNT(*) AS cant_marcas,
                    MIN(fecha_hora) AS primera_marca,
                    MAX(fecha_hora) AS ultima_marca,
                    MIN(hacienda) AS hacienda,
                    MIN(area_localidad) AS area_localidad,
                    MAX(nombre_turno) AS turno,
                    (ARRAY_AGG(reg_hora_entrada ORDER BY fecha_hora ASC))[1] AS h_ent_turno,
                    (ARRAY_AGG(reg_hora_salida ORDER BY fecha_hora ASC))[1] AS h_sal_turno
                FROM marcas_enriquecidas
                GROUP BY fecha, pin
            ),
            clasificado AS (
                SELECT
                    fecha,
                    pin,
                    hacienda,
                    area_localidad,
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
                        ELSE primera_marca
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
                        ELSE NULL::timestamp
                    END AS salida_dt
                FROM agrupado_dia
            )
            SELECT
                cl.fecha,
                cl.pin,
                COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
                cl.hacienda,
                cl.area_localidad,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo,
                COALESCE(cl.turno, 'Sin turno asignado') AS turno,
                cl.entrada_dt AS entrada,
                cl.salida_dt AS salida
            FROM clasificado cl
            LEFT JOIN empleados e ON e.pin = cl.pin
            LEFT JOIN departamentos dept ON e.departamento_id = dept.id
            LEFT JOIN cargos cg ON e.cargo_id = cg.id
            {filtro_estado}
            ORDER BY cl.fecha ASC, empleado ASC;
        """
        df = _ejecutar_select_bd(sql_es, params_m)
        partes_tit = [f"{etiqueta_modo} ({f_ini} a {f_fin})"]
        if c["hacienda_nombre"]:
            partes_tit.append(c["hacienda_nombre"])
        if c["departamento_nombre"]:
            partes_tit.append(f"Depto: {c['departamento_nombre']}")
        if c["cargo_nombre"]:
            partes_tit.append(f"Cargo: {c['cargo_nombre']}")
        return modo_res, " | ".join(partes_tit), df

    # 3. Empleados / nómina filtrados por sede, departamento, cargo o PIN
    if c["es_empleados"] or (seccion_key == "emps" and not c["fecha_desde"] and not c["pin"]):
        conds_emp = ["COALESCE(emp.activo, TRUE) = TRUE"]
        params_emp = []
        _agregar_filtros_empleado_sql(c, conds_emp, params_emp)

        sql_emp = f"""
            SELECT
                emp.pin,
                emp.nombres AS empleado,
                COALESCE(emp_f.nombre, eh_emp.nombre, emp_d.nombre, 'Sin Hacienda') AS hacienda,
                COALESCE(NULLIF(TRIM(eh_area.area_autorizada), ''), 'Sin Área') AS area_localidad,
                COALESCE(dept.nombre, 'Sin departamento') AS departamento,
                COALESCE(cg.nombre, 'Sin cargo') AS cargo
            FROM empleados emp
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
            WHERE {" AND ".join(conds_emp)}
            ORDER BY emp.nombres ASC;
        """
        params_select = [
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
            c["hacienda_id"],
        ]
        df = _ejecutar_select_bd(sql_emp, params_select + params_emp)
        return "empleados", "Listado de empleados", df

    # 4. Marcaciones / comedor generales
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
        conds_marc.append("COALESCE(d.empacadora_id, e.empacadora_id) = %s::int")
        params_marc.append(int(c["hacienda_id"]))

    if c["departamento_id"] is not None:
        conds_marc.append("e.departamento_id = %s::int")
        params_marc.append(int(c["departamento_id"]))

    if c["cargo_id"] is not None:
        conds_marc.append("e.cargo_id = %s::int")
        params_marc.append(int(c["cargo_id"]))

    where_sql = ("WHERE " + " AND ".join(conds_marc)) if conds_marc else ""
    modo = "comedor" if c["es_comedor"] else "marcaciones"

    sql_marc = f"""
        SELECT
            m.fecha_hora::date AS fecha,
            COALESCE(e.pin, m.pin_empleado) AS pin,
            COALESCE(e.nombres, 'Desconocido / Sin Registro') AS empleado,
            COALESCE(emp.nombre, 'Sin Hacienda') AS hacienda,
            COALESCE(NULLIF(TRIM(d.rol), ''), 'Sin Área') AS area_localidad,
            COALESCE(dept.nombre, 'Sin departamento') AS departamento,
            COALESCE(cg.nombre, 'Sin cargo') AS cargo,
            m.fecha_hora
        FROM marcaciones m
        LEFT JOIN empleados e ON e.pin = fn_resolver_empleado_pin(m.pin_empleado)
        LEFT JOIN departamentos dept ON e.departamento_id = dept.id
        LEFT JOIN cargos cg ON e.cargo_id = cg.id
        LEFT JOIN dispositivos d ON m.sn_dispositivo = d.sn
        LEFT JOIN empacadoras emp ON COALESCE(d.empacadora_id, e.empacadora_id) = emp.id
        {where_sql}
        ORDER BY m.fecha_hora ASC, empleado ASC;
    """
    df = _ejecutar_select_bd(sql_marc, params_marc)

    rango_txt = f"{f_ini} a {f_fin}" if (c["fecha_desde"] or not c["pin"]) else "Todas las fechas"
    franja_txt = (
        f" | Horario {c['hora_desde'].strftime('%H:%M')}–{c['hora_hasta'].strftime('%H:%M')}"
        if c["hora_desde"] and c["hora_hasta"]
        else ""
    )
    pin_txt = f" | PIN {c['pin']}" if c["pin"] else ""
    hac_txt = f" | {c['hacienda_nombre']}" if c["hacienda_nombre"] else ""
    depto_txt = f" | Depto: {c['departamento_nombre']}" if c["departamento_nombre"] else ""
    cargo_txt = f" | Cargo: {c['cargo_nombre']}" if c["cargo_nombre"] else ""

    return modo, f"Marcaciones ({rango_txt}{franja_txt}{pin_txt}{hac_txt}{depto_txt}{cargo_txt})", df


def _preparar_tabla_resultado(modo: str, df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Devuelve (df_formateado, column_config) completo sin recortes artificiales."""
    if df is None or df.empty:
        return pd.DataFrame(), {}

    tabla = df.copy()
    for col_fh in ("fecha_hora", "entrada", "salida"):
        if col_fh in tabla.columns:
            fh = pd.to_datetime(tabla[col_fh], errors="coerce")
            tabla[col_fh] = fh.dt.strftime("%Y-%m-%d %H:%M:%S").where(fh.notna(), "")

    if "fecha" in tabla.columns:
        f_dt = pd.to_datetime(tabla["fecha"], errors="coerce")
        tabla["fecha"] = f_dt.dt.strftime("%Y-%m-%d").fillna(tabla["fecha"].astype(str))

    if modo == "faltas":
        cols = [
            c
            for c in ["fecha", "pin", "empleado", "hacienda", "area_localidad", "departamento", "cargo", "turno"]
            if c in tabla.columns
        ]
    elif modo in ("sin_salida", "sin_entrada", "con_salida", "con_entrada"):
        cols = [
            c
            for c in ["fecha", "pin", "empleado", "hacienda", "area_localidad", "departamento", "cargo", "turno", "entrada", "salida"]
            if c in tabla.columns
        ]
    elif modo == "empleados":
        cols = [
            c
            for c in ["pin", "empleado", "hacienda", "area_localidad", "departamento", "cargo"]
            if c in tabla.columns
        ]
    else:
        cols = [
            c
            for c in ["fecha", "pin", "empleado", "hacienda", "area_localidad", "departamento", "cargo", "fecha_hora"]
            if c in tabla.columns
        ]

    col_cfg = {
        "fecha": "Fecha",
        "pin": "PIN / Cédula",
        "empleado": "Colaborador",
        "hacienda": "Hacienda",
        "area_localidad": "Área / Localidad",
        "departamento": "Departamento",
        "cargo": "Cargo",
        "turno": "Turno / Regla",
        "entrada": "Entrada",
        "salida": "Salida",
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
    texto_low = _normalizar_texto(pregunta)
    pide_redaccion_ia = any(
        k in texto_low for k in ("analiza", "resumen", "resume", "explica", "por que", "sintesis")
    )
    if not pide_redaccion_ia or df_bd is None or df_bd.empty:
        return None

    base_url = str(getattr(settings, "OLLAMA_BASE_URL", "") or "http://127.0.0.1:11434").strip().rstrip("/")
    modelo = str(getattr(settings, "OLLAMA_MODEL", "") or "qwen2.5:3b").strip()
    timeout_sec = min(45.0, max(15.0, float(getattr(settings, "OLLAMA_TIMEOUT_SEC", 45) or 45)))

    muestra = df_bd.head(25).to_csv(index=False)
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
    """Renderiza el asistente en una sola línea sobre PostgreSQL sin recortar resultados."""
    del df_actual, filtros_activos

    st.markdown("---")
    st.caption(
        f"Consulta directa en una línea a PostgreSQL + IA ({settings.OLLAMA_MODEL}) — "
        "Faltas, entrada, salida, sin entrada, sin salida, turnos y períodos"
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
                "Consulta en una sola línea:",
                placeholder="Ej: listame empleados que no marcaron salida en divino nino del 1 al 15 de noviembre 2026",
                label_visibility="collapsed",
                key=q_key,
            )
        with c_btn:
            enviado = st.form_submit_button(
                "Consultar",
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
        nombre_base=f"Consulta_RRHH_{modo_bd}_{date.today().isoformat()}",
        titulo_hoja="Consulta_RRHH",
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