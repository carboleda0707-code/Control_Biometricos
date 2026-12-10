# -*- coding: utf-8 -*-
import streamlit as st

from views.empleados_db import obtener_columnas_tabla, obtener_tablas_publicas, run_query


def limpiar_pin_raw(pin_str: str) -> str:
    return str(pin_str or "").strip()


def _sin_ceros_izq(pin_str: str) -> str:
    clean = limpiar_pin_raw(pin_str)
    if not clean:
        return ""
    if clean.isdigit():
        stripped = clean.lstrip("0")
        return stripped if stripped else "0"
    return clean.lstrip("0")


def _primeros_9_digitos(pin_str: str) -> str:
    digits = "".join(ch for ch in limpiar_pin_raw(pin_str) if ch.isdigit())
    return digits[:9] if len(digits) >= 9 else ""


def _ultimos_9_digitos(pin_str: str) -> str:
    digits = "".join(ch for ch in limpiar_pin_raw(pin_str) if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else ""


def _claves_equivalencia_pin(pin_str: str) -> dict[str, str]:
    claves: dict[str, str] = {}
    raw = limpiar_pin_raw(pin_str)
    if not raw:
        return claves

    claves["exacto"] = raw
    if sin_ceros := _sin_ceros_izq(raw):
        claves["sin_ceros"] = sin_ceros
    if p9 := _primeros_9_digitos(raw):
        claves["primeros_9"] = p9
    if u9 := _ultimos_9_digitos(raw):
        claves["ultimos_9"] = u9
        claves["finales_9"] = u9
    return claves


def variantes_pin_sql(pin_str: str) -> list[str]:
    raw = limpiar_pin_raw(pin_str)
    if not raw:
        return []
    variantes = {raw}
    if sin_ceros := _sin_ceros_izq(raw):
        variantes.add(sin_ceros)
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) >= 9:
        variantes.add(digits[:9])
        variantes.add(digits[-9:])
    return [v for v in variantes if v]


def resolver_pin_unico_en_candidatos(
    pin_buscado: str,
    candidatos: list[str],
    excluir_pin: str | None = None,
) -> tuple[str | None, str]:
    claves = _claves_equivalencia_pin(pin_buscado)
    if not claves:
        return None, ""

    excl_norm = limpiar_pin_raw(excluir_pin or "")
    limpios: list[str] = []
    for c in candidatos:
        c_raw = limpiar_pin_raw(c)
        if c_raw and c_raw != excl_norm and c_raw not in limpios:
            limpios.append(c_raw)

    if not limpios:
        return None, ""

    extractores = {
        "exacto": lambda s: s,
        "sin_ceros": _sin_ceros_izq,
        "primeros_9": _primeros_9_digitos,
        "ultimos_9": _ultimos_9_digitos,
        "finales_9": _ultimos_9_digitos,
    }

    for criterio, fn_ext in extractores.items():
        val_c = claves.get(criterio)
        if not val_c:
            continue
        matches = [c for c in limpios if fn_ext(c) == val_c]
        if len(matches) == 1:
            return matches[0], criterio
        if len(matches) > 1:
            return None, f"ambiguo_{criterio}"

    return None, ""


def buscar_empleado_equivalente_bd(
    pin_buscado: str,
    excluir_pin: str | None = None,
) -> tuple[str | None, str]:
    variantes = variantes_pin_sql(pin_buscado)
    if not variantes:
        return None, ""
    ph = ", ".join(["%s"] * len(variantes))
    df_pins = run_query(
        f"""
        SELECT pin
        FROM empleados
        WHERE pin IS NOT NULL
          AND TRIM(pin) <> ''
          AND TRIM(pin) IN ({ph});
        """,
        tuple(variantes),
        fetch=True,
    )
    if df_pins.empty:
        return None, ""
    return resolver_pin_unico_en_candidatos(pin_buscado, df_pins["pin"].astype(str).tolist(), excluir_pin=excluir_pin)


def _contar_por_pin_en_tablas(pin_limpio: str, tablas: list[str]) -> tuple[int, dict[str, int]]:
    variantes = variantes_pin_sql(pin_limpio)
    if not variantes or not tablas:
        return 0, {}

    detalle: dict[str, int] = {}
    total = 0
    ph = ", ".join(["%s"] * len(variantes))

    for tabla in tablas:
        cols = obtener_columnas_tabla(tabla)
        col_pin = next((c for c in ("pin_empleado", "pin", "empleado_pin", "user_pin", "cedula") if c in cols), None)
        if not col_pin:
            continue
        try:
            df_vals = run_query(
                f"""
                SELECT TRIM({col_pin}::text) AS pin_ref, COUNT(*)::int AS cnt
                FROM {tabla}
                WHERE {col_pin} IS NOT NULL
                  AND TRIM({col_pin}::text) IN ({ph})
                GROUP BY TRIM({col_pin}::text);
                """,
                tuple(variantes),
                fetch=True,
            )
            if df_vals.empty:
                continue
            match_pin, _ = resolver_pin_unico_en_candidatos(pin_limpio, df_vals["pin_ref"].astype(str).tolist())
            for _, rv in df_vals.iterrows():
                p_ref = limpiar_pin_raw(rv["pin_ref"])
                cnt_v = int(rv["cnt"] or 0)
                if cnt_v > 0 and (p_ref == pin_limpio or (match_pin and p_ref == match_pin)):
                    detalle[tabla] = detalle.get(tabla, 0) + cnt_v
                    total += cnt_v
        except Exception:
            continue

    return total, detalle


@st.cache_data(ttl=15, show_spinner=False)
def _consultar_marcaciones_empleado_cached(pin_limpio: str) -> tuple[int, dict[str, int]]:
    tablas_marc = [
        t
        for t in sorted(obtener_tablas_publicas())
        if any(k in t for k in ("marcac", "asistenc", "checad", "fichaj", "log_reloj", "attendance"))
    ]
    return _contar_por_pin_en_tablas(pin_limpio, tablas_marc)


def _consultar_marcaciones_empleado(pin_str: str) -> tuple[int, dict[str, int]]:
    pin_limpio = limpiar_pin_raw(pin_str)
    if not pin_limpio:
        return 0, {}
    total, detalle = _consultar_marcaciones_empleado_cached(pin_limpio)
    return int(total), dict(detalle)


def validar_operacion_empleado(
    pin_str: str,
    activo: bool,
    accion: str = "modificar o eliminar",
) -> tuple[bool, str]:
    if str(accion or "").strip().lower() == "actualizar":
        return True, ""

    total_marc, detalle_marc = _consultar_marcaciones_empleado(pin_str)
    motivos = []
    if bool(activo):
        motivos.append("el empleado está ACTIVO")
    if total_marc > 0:
        resumen = ", ".join(f"{t}: {n}" for t, n in detalle_marc.items())
        motivos.append(f"tiene {total_marc} marcación(es) registrada(s) ({resumen})")

    if motivos:
        return False, f"No está permitido {accion} al empleado porque " + " y ".join(motivos) + "."
    return True, ""


@st.cache_data(ttl=15, show_spinner=False)
def _consultar_registros_asociados_pin_cached(pin_limpio: str) -> dict:
    tablas_cand = [
        t for t in sorted(obtener_tablas_publicas()) if t not in {"empleados", "empleado_haciendas"}
    ]
    total, detalle = _contar_por_pin_en_tablas(pin_limpio, tablas_cand)
    return {"total": total, "tiene_registros": total > 0, "detalle": detalle}


def consultar_registros_asociados_pin(pin_str: str) -> dict:
    pin_limpio = limpiar_pin_raw(pin_str)
    res = _consultar_registros_asociados_pin_cached(pin_limpio)
    return {"total": int(res["total"]), "tiene_registros": bool(res["tiene_registros"]), "detalle": dict(res["detalle"])}


def validar_cambio_pin_empleado(pin_actual: str, pin_nuevo: str) -> tuple[bool, str]:
    pin_act_limpio = limpiar_pin_raw(pin_actual)
    pin_new_limpio = limpiar_pin_raw(pin_nuevo)
    if not pin_new_limpio or pin_act_limpio == pin_new_limpio:
        return True, ""

    info = consultar_registros_asociados_pin(pin_act_limpio)
    if info["tiene_registros"]:
        resumen = ", ".join(f"{t}: {n}" for t, n in info["detalle"].items())
        return (
            False,
            f"No se puede actualizar el PIN de '{pin_act_limpio}' a '{pin_new_limpio}' porque "
            f"tiene {info['total']} registro(s) asociado(s) ({resumen}).",
        )
    return True, ""


def limpiar_caches_pin_validaciones() -> None:
    _consultar_marcaciones_empleado_cached.clear()
    _consultar_registros_asociados_pin_cached.clear()