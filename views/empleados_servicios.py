# -*- coding: utf-8 -*-
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import configparser
import math
import mimetypes
import os
from pathlib import Path
import sys

import pandas as pd
import streamlit as st

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
if str(_RAIZ_PROYECTO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_PROYECTO))

from config import settings
from db import get_conn
from main import encolar_comando_usuario_adms


@st.cache_data(ttl=10, show_spinner=False)
def _cargar_mapa_ini_emp(ruta_str: str, mtime: float) -> dict[str, str]:
    mapa: dict[str, str] = {}
    ruta = Path(ruta_str)
    if not ruta.exists():
        return mapa
    try:
        cp = configparser.ConfigParser()
        cp.read(ruta, encoding="utf-8")
        for k, v in cp["DEFAULT"].items():
            if str(v).strip() != "":
                mapa[k.upper()] = str(v)
        for sec in cp.sections():
            for k, v in cp.items(sec):
                if str(v).strip() != "":
                    mapa[k.upper()] = str(v)
    except Exception:
        pass
    return mapa


def leer_cfg_emp(clave: str, defecto=None):
    if hasattr(settings, clave):
        val = getattr(settings, clave)
        if val is not None and str(val).strip() != "":
            return val

    env_val = os.getenv(clave)
    if env_val is not None and str(env_val).strip() != "":
        return env_val

    clave_up = clave.upper()
    base_dir = Path(str(getattr(settings, "BASE_DIR", "") or _RAIZ_PROYECTO))
    for ruta_ini in (Path("config.ini"), base_dir / "config.ini", _RAIZ_PROYECTO / "config.ini"):
        if ruta_ini.exists():
            try:
                mtime = ruta_ini.stat().st_mtime
            except Exception:
                mtime = 0.0
            mapa = _cargar_mapa_ini_emp(str(ruta_ini.resolve()), mtime)
            if clave_up in mapa:
                return mapa[clave_up]

    return defecto


@st.cache_data(show_spinner=False)
def _imagen_data_uri_emp(ruta_str: str, mtime: float) -> str:
    ruta = Path(ruta_str)
    mime, _ = mimetypes.guess_type(str(ruta))
    mime = mime or "image/jpeg"
    b64 = base64.b64encode(ruta.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def resolver_foto_empleado(valor_foto, base_dir: Path) -> str:
    """Convierte ruta local, URL, data URI o bytes de foto en src válido para <img>."""
    if valor_foto is None or (isinstance(valor_foto, float) and math.isnan(valor_foto)):
        return ""
    if isinstance(valor_foto, (bytes, bytearray, memoryview)):
        raw = bytes(valor_foto)
        if not raw:
            return ""
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"

    ref = str(valor_foto).strip()
    if not ref:
        return ""
    if ref.startswith(("http://", "https://", "data:image/")):
        return ref

    candidatas = [Path(ref)]
    if not Path(ref).is_absolute():
        candidatas.extend([base_dir / ref, _RAIZ_PROYECTO / ref, Path.cwd() / ref])
    for ruta in candidatas:
        if ruta.exists() and ruta.is_file():
            try:
                mtime = ruta.stat().st_mtime
            except Exception:
                mtime = 0.0
            return _imagen_data_uri_emp(str(ruta.resolve()), mtime)
    return ""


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


@st.cache_data(ttl=300, show_spinner=False)
def obtener_columnas_tabla(tabla: str) -> set[str]:
    try:
        df_c = run_query(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s;
            """,
            (tabla,),
            fetch=True,
        )
        if not df_c.empty:
            return set(df_c["column_name"].astype(str).str.lower().tolist())
    except Exception:
        pass
    return set()


@st.cache_data(ttl=300, show_spinner=False)
def _obtener_tablas_publicas() -> set[str]:
    try:
        df_t = run_query(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public';
            """,
            fetch=True,
        )
        if not df_t.empty:
            return set(df_t["table_name"].astype(str).str.lower().tolist())
    except Exception:
        pass
    return set()


def resolver_columna_cargo_empleados(cols_emp: set[str]) -> str | None:
    for cand in ("cargo_id", "cargo", "cargo_nombre", "puesto"):
        if cand in cols_emp:
            return cand
    return None


def resolver_columna_fecha_empleados(cols_emp: set[str]) -> str | None:
    for cand in ("fecha_contratacion", "fecha_contrato"):
        if cand in cols_emp:
            return cand
    return None


def resolver_columna_fecha_ingreso_empleados(cols_emp: set[str]) -> str | None:
    for cand in ("fecha_ingreso", "fecha_alta", "fecha_inicio"):
        if cand in cols_emp:
            return cand
    return None


@st.cache_data(ttl=30, show_spinner=False)
def cargar_cargos_bd() -> pd.DataFrame:
    cols_cg = obtener_columnas_tabla("cargos")
    if not cols_cg:
        return pd.DataFrame(columns=["id", "nombre"])

    col_nombre = (
        "nombre"
        if "nombre" in cols_cg
        else next((c for c in cols_cg if "nom" in c or "carg" in c or "puest" in c), None)
    )
    if not col_nombre:
        return pd.DataFrame(columns=["id", "nombre"])

    col_id = "id" if "id" in cols_cg else col_nombre
    where_sql = "WHERE COALESCE(activo, TRUE) = TRUE" if "activo" in cols_cg else ""
    try:
        df_cg = run_query(
            f"""
            SELECT {col_id} AS id, {col_nombre} AS nombre
            FROM cargos
            {where_sql}
            ORDER BY {col_nombre} ASC;
            """,
            fetch=True,
        )
        if not df_cg.empty:
            return df_cg
    except Exception:
        pass
    return pd.DataFrame(columns=["id", "nombre"])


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


def _digitos_finales_9(pin_str: str) -> str:
    digits = "".join(ch for ch in limpiar_pin_raw(pin_str) if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else ""


def _claves_equivalencia_pin(pin_str: str) -> dict[str, str]:
    claves: dict[str, str] = {}
    raw = limpiar_pin_raw(pin_str)
    if not raw:
        return claves

    claves["exacto"] = raw
    sin_ceros = _sin_ceros_izq(raw)
    if sin_ceros:
        claves["sin_ceros"] = sin_ceros

    p9 = _primeros_9_digitos(raw)
    if p9:
        claves["primeros_9"] = p9

    u9 = _ultimos_9_digitos(raw)
    if u9:
        claves["ultimos_9"] = u9

    f9 = _digitos_finales_9(raw)
    if f9:
        claves["finales_9"] = f9

    return claves


def _variantes_pin_sql(pin_str: str) -> list[str]:
    raw = limpiar_pin_raw(pin_str)
    if not raw:
        return []
    variantes = {raw}
    sin_ceros = _sin_ceros_izq(raw)
    if sin_ceros:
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
    limpios = []
    for c in candidatos:
        c_raw = limpiar_pin_raw(c)
        if not c_raw:
            continue
        if excl_norm and c_raw == excl_norm:
            continue
        if c_raw not in limpios:
            limpios.append(c_raw)

    if not limpios:
        return None, ""

    for criterio in ("exacto", "sin_ceros", "primeros_9", "ultimos_9", "finales_9"):
        val_c = claves.get(criterio)
        if not val_c:
            continue
        if criterio == "exacto":
            matches = [c for c in limpios if c == val_c]
        elif criterio == "sin_ceros":
            matches = [c for c in limpios if _sin_ceros_izq(c) == val_c]
        elif criterio == "primeros_9":
            matches = [c for c in limpios if _primeros_9_digitos(c) == val_c]
        elif criterio == "ultimos_9":
            matches = [c for c in limpios if _ultimos_9_digitos(c) == val_c]
        else:
            matches = [c for c in limpios if _digitos_finales_9(c) == val_c]

        if len(matches) == 1:
            return matches[0], criterio
        if len(matches) > 1:
            return None, f"ambiguo_{criterio}"

    return None, ""


def buscar_empleado_equivalente_bd(
    pin_buscado: str,
    excluir_pin: str | None = None,
) -> tuple[str | None, str]:
    variantes = _variantes_pin_sql(pin_buscado)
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
    candidatos = df_pins["pin"].astype(str).tolist()
    return resolver_pin_unico_en_candidatos(pin_buscado, candidatos, excluir_pin=excluir_pin)


@st.cache_data(ttl=15, show_spinner=False)
def _consultar_marcaciones_empleado_cached(pin_limpio: str) -> tuple[int, dict[str, int]]:
    variantes = _variantes_pin_sql(pin_limpio)
    if not variantes:
        return 0, {}

    tablas = _obtener_tablas_publicas()
    tablas_marc = [
        t
        for t in sorted(tablas)
        if any(k in t for k in ("marcac", "asistenc", "checad", "fichaj", "log_reloj", "attendance"))
    ]

    detalle: dict[str, int] = {}
    total = 0
    ph = ", ".join(["%s"] * len(variantes))

    for tabla in tablas_marc:
        cols = obtener_columnas_tabla(tabla)
        col_pin = next(
            (c for c in ("pin_empleado", "pin", "empleado_pin", "user_pin", "cedula") if c in cols),
            None,
        )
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
            pins_tabla = df_vals["pin_ref"].astype(str).tolist()
            match_pin, _ = resolver_pin_unico_en_candidatos(pin_limpio, pins_tabla)
            for _, rv in df_vals.iterrows():
                p_ref = limpiar_pin_raw(rv["pin_ref"])
                cnt_v = int(rv["cnt"] or 0)
                if cnt_v > 0 and (p_ref == pin_limpio or (match_pin and p_ref == match_pin)):
                    detalle[tabla] = detalle.get(tabla, 0) + cnt_v
                    total += cnt_v
        except Exception:
            continue

    return total, detalle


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
    accion_norm = str(accion or "").strip().lower()

    if accion_norm == "actualizar":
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
    variantes = _variantes_pin_sql(pin_limpio)
    detalle: dict[str, int] = {}
    total = 0

    if not variantes:
        return {"total": 0, "tiene_registros": False, "detalle": detalle}

    tablas = _obtener_tablas_publicas()
    tablas_excluir = {"empleados", "empleado_haciendas"}
    ph = ", ".join(["%s"] * len(variantes))

    for tabla in sorted(tablas):
        if tabla in tablas_excluir:
            continue
        cols = obtener_columnas_tabla(tabla)
        col_pin = next(
            (c for c in ("pin_empleado", "pin", "empleado_pin", "user_pin", "cedula") if c in cols),
            None,
        )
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
            pins_tabla = df_vals["pin_ref"].astype(str).tolist()
            match_pin, _ = resolver_pin_unico_en_candidatos(pin_limpio, pins_tabla)
            for _, rv in df_vals.iterrows():
                p_ref = limpiar_pin_raw(rv["pin_ref"])
                cnt_v = int(rv["cnt"] or 0)
                if cnt_v > 0 and (p_ref == pin_limpio or (match_pin and p_ref == match_pin)):
                    detalle[tabla] = detalle.get(tabla, 0) + cnt_v
                    total += cnt_v
        except Exception:
            continue

    return {
        "total": total,
        "tiene_registros": total > 0,
        "detalle": detalle,
    }


def consultar_registros_asociados_pin(pin_str: str) -> dict:
    pin_limpio = limpiar_pin_raw(pin_str)
    res = _consultar_registros_asociados_pin_cached(pin_limpio)
    return {
        "total": int(res["total"]),
        "tiene_registros": bool(res["tiene_registros"]),
        "detalle": dict(res["detalle"]),
    }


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


def normalizar_pin_zk(pin_str: str) -> str:
    clean = limpiar_pin_raw(pin_str)
    if clean.isdigit():
        stripped = clean.lstrip("0")
        return stripped if stripped else "0"
    return clean


def _uid_desde_pin(pin_str: str, usados: set | None = None) -> int:
    usados = usados if usados is not None else set()
    digits = "".join(ch for ch in str(pin_str) if ch.isdigit())
    base_uid = ((int(digits) % 65534) + 1) if digits else 1
    uid_candidato = base_uid
    intentos = 0
    while uid_candidato in usados and intentos < 65534:
        uid_candidato = (uid_candidato % 65534) + 1
        intentos += 1
    usados.add(uid_candidato)
    return uid_candidato


def _obtener_plantillas_pin_para_reloj(pin_limpio: str) -> list[tuple[str, int, str]]:
    """Obtiene plantillas válidas (tipo_biometria, slot, b64) del empleado desde PostgreSQL."""
    try:
        from sync_biometricos import obtener_plantillas_empleado_bd

        conn = get_conn()
        cur = conn.cursor()
        try:
            items = obtener_plantillas_empleado_bd(cur, pin_limpio)
            return [
                (str(x["tipo_biometria"]).upper(), int(x["indice_slot"]), str(x["plantilla_b64"]))
                for x in items
                if x.get("plantilla_b64")
            ]
        finally:
            cur.close()
            conn.close()
    except Exception:
        return []


def _firmware_permite_tipo(firmware_str: str, tipo_bio: str) -> bool:
    fw = str(firmware_str or "").strip().upper()
    t = str(tipo_bio or "HUELLA").strip().upper()
    permite_rostro = any(k in fw for k in ("FACE", "ROSTRO", "AI", "PRO", "SPEED", "FACIAL"))
    permite_huella = "SOLO_ROSTRO" not in fw and "FACE_ONLY" not in fw
    if t == "ROSTRO":
        return permite_rostro
    return permite_huella


def _sync_un_reloj_pull(
    ip_dev: str,
    port_dev: int,
    nom_dev: str,
    pin_limpio: str,
    nombre_zk: str,
    activo: bool,
    plantillas_emp: list[tuple[str, int, str]] | None = None,
    firmware_dev: str = "",
) -> tuple[bool, str, int]:
    from zk import ZK

    pin_zk = normalizar_pin_zk(pin_limpio)
    tpls_enviadas = 0
    try:
        zk = ZK(ip_dev, port=port_dev, timeout=4)
        conn_zk = zk.connect()
        try:
            usuarios_actuales = conn_zk.get_users() or []
            uids_en_uso = set()
            uid_existente = None
            pins_zk_actuales = []
            for u in usuarios_actuales:
                u_uid = int(getattr(u, "uid", 0) or 0)
                u_pin = limpiar_pin_raw(getattr(u, "user_id", "") or "")
                if 1 <= u_uid <= 65535:
                    uids_en_uso.add(u_uid)
                if u_pin:
                    pins_zk_actuales.append(u_pin)

            pin_match_zk, _ = resolver_pin_unico_en_candidatos(pin_limpio, pins_zk_actuales)
            for u in usuarios_actuales:
                u_uid = int(getattr(u, "uid", 0) or 0)
                u_pin = limpiar_pin_raw(getattr(u, "user_id", "") or "")
                if 1 <= u_uid <= 65535 and pin_match_zk and u_pin == pin_match_zk:
                    uid_existente = u_uid
                    break

            if not activo:
                if uid_existente is not None:
                    try:
                        conn_zk.delete_user(uid=uid_existente)
                    except Exception:
                        conn_zk.delete_user(user_id=pin_match_zk or pin_zk)
                return True, "", 0

            uid_asignado = uid_existente if uid_existente is not None else _uid_desde_pin(pin_zk, uids_en_uso)
            conn_zk.set_user(
                uid=uid_asignado,
                name=nombre_zk,
                privilege=0,
                password="",
                card=0,
                user_id=pin_zk,
            )

            if plantillas_emp and hasattr(conn_zk, "set_template"):
                for tipo_bio, idx_slot, b64_str in plantillas_emp:
                    if not _firmware_permite_tipo(firmware_dev, tipo_bio):
                        continue
                    try:
                        raw_bytes = base64.b64decode(b64_str.encode("ascii"))
                        conn_zk.set_template(uid=uid_asignado, fid=int(idx_slot), template=raw_bytes)
                        tpls_enviadas += 1
                    except Exception as ex_t:
                        return False, f"{nom_dev} ({ip_dev}:{port_dev}) plantilla {tipo_bio}: {ex_t}", tpls_enviadas

            return True, "", tpls_enviadas
        finally:
            conn_zk.disconnect()
    except Exception as ex_zk:
        return False, f"{nom_dev} ({ip_dev}:{port_dev}): {ex_zk}", tpls_enviadas


def sincronizar_usuario_relojes_pull(
    pin_limpio: str,
    nombre_limpio: str,
    asignaciones: list[tuple[int, str]],
    activo: bool,
    incluir_plantillas: bool = True,
) -> tuple[int, list[str], int]:
    if not asignaciones:
        return 0, [], 0

    conds = []
    params = []
    for s_id, area_auth in asignaciones:
        conds.append("(empacadora_id = %s AND UPPER(TRIM(rol)) = UPPER(TRIM(%s)))")
        params.extend([int(s_id), str(area_auth).strip()])

    df_pull = run_query(
        f"""
        SELECT DISTINCT sn, nombre, ip_address, port, COALESCE(UPPER(TRIM(firmware)), '') AS firmware
        FROM dispositivos
        WHERE ip_address IS NOT NULL
          AND TRIM(ip_address) <> ''
          AND COALESCE(UPPER(TRIM(tipo_conexion)), 'PULL_SDK') <> 'PUSH_ADMS'
          AND ({' OR '.join(conds)});
        """,
        tuple(params),
        fetch=True,
    )

    if df_pull.empty:
        return 0, [], 0

    plantillas_emp = _obtener_plantillas_pin_para_reloj(pin_limpio) if (activo and incluir_plantillas) else []

    ok_count = 0
    total_tpls_env = 0
    errores = []
    nombre_zk = nombre_limpio[:24]

    tareas = [
        (
            str(r_dev["ip_address"]).strip(),
            int(r_dev["port"] or 4370),
            str(r_dev["nombre"] or str(r_dev["ip_address"]).strip()),
            str(r_dev["firmware"] or ""),
        )
        for _, r_dev in df_pull.iterrows()
    ]

    with ThreadPoolExecutor(max_workers=min(8, len(tareas))) as pool:
        futs = [
            pool.submit(
                _sync_un_reloj_pull,
                ip_d,
                pt_d,
                nom_d,
                pin_limpio,
                nombre_zk,
                activo,
                plantillas_emp,
                fw_d,
            )
            for ip_d, pt_d, nom_d, fw_d in tareas
        ]
        for fut in as_completed(futs):
            ok_flag, err_msg, tpls_cnt = fut.result()
            total_tpls_env += int(tpls_cnt or 0)
            if ok_flag:
                ok_count += 1
            elif err_msg:
                errores.append(err_msg)

    return ok_count, errores, total_tpls_env


@st.cache_data(ttl=10, show_spinner=False)
def _obtener_conteo_biometria_cached(pins_tuple: tuple[str, ...]) -> dict[str, tuple[int, int]]:
    pins = [limpiar_pin_raw(p) for p in pins_tuple if limpiar_pin_raw(p)]
    conteos: dict[str, list[int]] = {p: [0, 0] for p in pins}
    if not pins:
        return {}

    variantes_set: set[str] = set()
    for p in pins:
        variantes_set.update(_variantes_pin_sql(p))
    variantes = sorted(variantes_set)
    ph = ", ".join(["%s"] * len(variantes))
    tablas = _obtener_tablas_publicas()

    if "biometria_empleados" in tablas and variantes:
        try:
            df_bio = run_query(
                f"""
                SELECT TRIM(pin_empleado::text) AS pin_ref,
                       UPPER(TRIM(COALESCE(tipo_biometria, ''))) AS tipo_bio,
                       COUNT(*)::int AS cnt
                FROM biometria_empleados
                WHERE pin_empleado IS NOT NULL
                  AND TRIM(pin_empleado::text) IN ({ph})
                GROUP BY TRIM(pin_empleado::text), UPPER(TRIM(COALESCE(tipo_biometria, '')));
                """,
                tuple(variantes),
                fetch=True,
            )
            for _, rb in df_bio.iterrows():
                p_ref = str(rb["pin_ref"]).strip()
                p_match, _ = resolver_pin_unico_en_candidatos(p_ref, pins)
                t_val = str(rb["tipo_bio"] or "")
                cnt_v = int(rb["cnt"] or 0)
                if p_match and p_match in conteos:
                    if t_val == "ROSTRO":
                        conteos[p_match][1] += cnt_v
                    elif t_val == "HUELLA":
                        conteos[p_match][0] += cnt_v
        except Exception:
            pass

    candidatas_tablas = [
        t
        for t in sorted(tablas)
        if t != "biometria_empleados"
        and any(k in t for k in ("huella", "biometr", "template", "rostro", "face", "bio"))
    ]

    for tabla in candidatas_tablas:
        if not variantes:
            break
        try:
            cols_set = obtener_columnas_tabla(tabla)
            if not cols_set:
                continue
            col_pin = next(
                (c for c in ("pin_empleado", "pin", "empleado_pin", "cedula", "user_pin") if c in cols_set),
                None,
            )
            if not col_pin:
                continue

            col_tipo = next(
                (c for c in ("tipo", "tipo_biometria", "bio_type", "template_type", "categoria") if c in cols_set),
                None,
            )
            col_huellas = next(
                (c for c in ("huellas", "num_huellas", "finger_count", "cant_huellas") if c in cols_set),
                None,
            )
            col_rostros = next(
                (c for c in ("rostros", "num_rostros", "face_count", "cant_rostros") if c in cols_set),
                None,
            )

            if col_huellas or col_rostros:
                sel_h = f"COALESCE(SUM({col_huellas}), 0)" if col_huellas else "0"
                sel_r = f"COALESCE(SUM({col_rostros}), 0)" if col_rostros else "0"
                df_b = run_query(
                    f"""
                    SELECT TRIM({col_pin}::text) AS pin_ref, {sel_h}::int AS h_cnt, {sel_r}::int AS r_cnt
                    FROM {tabla}
                    WHERE {col_pin} IS NOT NULL AND TRIM({col_pin}::text) IN ({ph})
                    GROUP BY TRIM({col_pin}::text);
                    """,
                    tuple(variantes),
                    fetch=True,
                )
                for _, rb in df_b.iterrows():
                    p_match, _ = resolver_pin_unico_en_candidatos(str(rb["pin_ref"]).strip(), pins)
                    if p_match and p_match in conteos:
                        conteos[p_match][0] += int(rb["h_cnt"] or 0)
                        conteos[p_match][1] += int(rb["r_cnt"] or 0)
            elif col_tipo:
                df_b = run_query(
                    f"""
                    SELECT TRIM({col_pin}::text) AS pin_ref,
                           LOWER(COALESCE({col_tipo}::text, '')) AS tipo_val,
                           COUNT(*)::int AS cnt
                    FROM {tabla}
                    WHERE {col_pin} IS NOT NULL AND TRIM({col_pin}::text) IN ({ph})
                    GROUP BY TRIM({col_pin}::text), {col_tipo};
                    """,
                    tuple(variantes),
                    fetch=True,
                )
                for _, rb in df_b.iterrows():
                    p_match, _ = resolver_pin_unico_en_candidatos(str(rb["pin_ref"]).strip(), pins)
                    t_val = str(rb["tipo_val"] or "")
                    cnt_v = int(rb["cnt"] or 0)
                    if p_match and p_match in conteos:
                        if any(x in t_val for x in ("face", "rostro", "cara")):
                            conteos[p_match][1] += cnt_v
                        else:
                            conteos[p_match][0] += cnt_v
            else:
                df_b = run_query(
                    f"""
                    SELECT TRIM({col_pin}::text) AS pin_ref, COUNT(*)::int AS cnt
                    FROM {tabla}
                    WHERE {col_pin} IS NOT NULL AND TRIM({col_pin}::text) IN ({ph})
                    GROUP BY TRIM({col_pin}::text);
                    """,
                    tuple(variantes),
                    fetch=True,
                )
                for _, rb in df_b.iterrows():
                    p_match, _ = resolver_pin_unico_en_candidatos(str(rb["pin_ref"]).strip(), pins)
                    if p_match and p_match in conteos:
                        if "rostro" in tabla or "face" in tabla:
                            conteos[p_match][1] += int(rb["cnt"] or 0)
                        else:
                            conteos[p_match][0] += int(rb["cnt"] or 0)
        except Exception:
            continue

    return {k: (v[0], v[1]) for k, v in conteos.items()}


def obtener_conteo_biometria(
    pins: list[str],
    todos_pins_bd: list[str] | None = None,
) -> dict[str, tuple[int, int]]:
    pins_limpios = [limpiar_pin_raw(p) for p in pins if limpiar_pin_raw(p)]
    if not pins_limpios:
        return {}
    res = _obtener_conteo_biometria_cached(tuple(dict.fromkeys(pins_limpios)))
    return {p: res.get(p, (0, 0)) for p in pins_limpios}


def limpiar_caches_empleados() -> None:
    cargar_cargos_bd.clear()
    _consultar_marcaciones_empleado_cached.clear()
    _consultar_registros_asociados_pin_cached.clear()
    _obtener_conteo_biometria_cached.clear()


def get_biometricos_area(empacadora_id: int, area: str | None = None) -> pd.DataFrame:
    if not empacadora_id:
        return pd.DataFrame(columns=["sn", "nombre", "rol", "tipo_conexion", "ip_address", "port"])
    if area:
        return run_query(
            """
            SELECT sn, nombre, UPPER(TRIM(rol)) AS rol, tipo_conexion, ip_address, port
            FROM dispositivos
            WHERE empacadora_id = %s
              AND UPPER(TRIM(rol)) = UPPER(TRIM(%s))
            ORDER BY nombre ASC;
            """,
            (int(empacadora_id), str(area)),
            fetch=True,
        )
    return run_query(
        """
        SELECT sn, nombre, UPPER(TRIM(rol)) AS rol, tipo_conexion, ip_address, port
        FROM dispositivos
        WHERE empacadora_id = %s
        ORDER BY rol ASC, nombre ASC;
        """,
        (int(empacadora_id),),
        fetch=True,
    )


def get_areas_biometricos(empacadora_id):
    df_disp = run_query(
        """
        SELECT DISTINCT UPPER(TRIM(rol)) AS rol
        FROM dispositivos
        WHERE empacadora_id = %s
          AND rol IS NOT NULL
          AND TRIM(rol) <> ''
        ORDER BY 1 ASC;
        """,
        (int(empacadora_id),),
        fetch=True,
    )
    if df_disp.empty:
        return []
    return df_disp["rol"].astype(str).tolist()


def eliminar_empleado_con_baja_adms(pin_target: str, nombres_emp: str) -> None:
    df_auth = run_query(
        """
        SELECT empacadora_id, UPPER(TRIM(area_autorizada)) AS area_autorizada
        FROM empleado_haciendas
        WHERE pin_empleado = %s;
        """,
        (pin_target,),
        fetch=True,
    )
    permisos_prev = []
    if not df_auth.empty:
        for _, ra in df_auth.iterrows():
            permisos_prev.append((int(ra["empacadora_id"]), str(ra["area_autorizada"]).strip().upper()))

    if permisos_prev:
        encolar_comando_usuario_adms(
            pin=pin_target,
            nombres=nombres_emp,
            permisos_hacienda_area=permisos_prev,
            activo=False,
        )
        sincronizar_usuario_relojes_pull(pin_target, nombres_emp, permisos_prev, activo=False)

    run_query("DELETE FROM empleados WHERE pin=%s;", (pin_target,))
    limpiar_caches_empleados()


def guardar_permisos_empleado(cur, pin_limpio: str, asignaciones: list[tuple[int, str]]) -> None:
    cur.execute("DELETE FROM empleado_haciendas WHERE pin_empleado = %s;", (pin_limpio,))
    vistas: set[tuple[int, str]] = set()
    for s_id, area_auth in asignaciones:
        sid_int = int(s_id)
        area_norm = str(area_auth or "").strip().upper()
        if not area_norm or (sid_int, area_norm) in vistas:
            continue
        vistas.add((sid_int, area_norm))
        cur.execute(
            """
            INSERT INTO empleado_haciendas (pin_empleado, empacadora_id, area_autorizada)
            VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING;
            """,
            (pin_limpio, sid_int, area_norm),
        )


def notificar_sincronizacion_biometricos(
    pin_limpio: str,
    nombre_limpio: str,
    asignaciones: list[tuple[int, str]],
    activo: bool,
    permisos_baja: list[tuple[int, str]] | None = None,
) -> str:
    partes = []
    if permisos_baja:
        encolar_comando_usuario_adms(
            pin=pin_limpio,
            nombres=nombre_limpio,
            permisos_hacienda_area=permisos_baja,
            activo=False,
        )
        sincronizar_usuario_relojes_pull(pin_limpio, nombre_limpio, permisos_baja, activo=False)

    if not activo and asignaciones:
        encolar_comando_usuario_adms(
            pin=pin_limpio,
            nombres=nombre_limpio,
            permisos_hacienda_area=asignaciones,
            activo=False,
        )
        pull_baja, pull_errs_baja, _ = sincronizar_usuario_relojes_pull(
            pin_limpio=pin_limpio,
            nombre_limpio=nombre_limpio,
            asignaciones=asignaciones,
            activo=False,
        )
        if pull_baja > 0:
            partes.append(f"{pull_baja} biométrico(s) PULL dados de baja")
        if pull_errs_baja:
            partes.append(f"avisos PULL: {' | '.join(pull_errs_baja)}")
        return (" (" + ", ".join(partes) + ")") if partes else ""

    cmds_adms = encolar_comando_usuario_adms(
        pin=pin_limpio,
        nombres=nombre_limpio,
        permisos_hacienda_area=asignaciones,
        activo=bool(activo),
    )
    if cmds_adms > 0:
        partes.append(f"{cmds_adms} comando(s) PUSH encolado(s)")

    pull_ok, pull_errs, tpls_env = sincronizar_usuario_relojes_pull(
        pin_limpio=pin_limpio,
        nombre_limpio=nombre_limpio,
        asignaciones=asignaciones,
        activo=bool(activo),
        incluir_plantillas=True,
    )
    if pull_ok > 0:
        partes.append(f"{pull_ok} biométrico(s) PULL sincronizado(s)")
    if tpls_env > 0:
        partes.append(f"{tpls_env} plantilla(s) enviada(s)")
    if pull_errs:
        partes.append(f"avisos PULL: {' | '.join(pull_errs)}")

    return (" (" + ", ".join(partes) + ")") if partes else ""


def guardar_foto_empleado_archivo(
    archivo_subido,
    pin_limpio: str,
    foto_actual: str | None = None,
) -> str | None:
    """Guarda un archivo subido (UploadedFile) y devuelve la ruta relativa para foto_url."""
    if archivo_subido is None:
        return foto_actual

    base_dir = Path(str(leer_cfg_emp("BASE_DIR", "") or _RAIZ_PROYECTO))
    carpeta_fotos = base_dir / "uploads" / "fotos_empleados"
    carpeta_fotos.mkdir(parents=True, exist_ok=True)

    nombre_orig = Path(getattr(archivo_subido, "name", "foto.jpg")).name
    ext = Path(nombre_orig).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        ext = ".jpg"

    pin_seguro = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(pin_limpio or "emp"))
    nombre_archivo = f"emp_{pin_seguro}{ext}"
    ruta_destino = carpeta_fotos / nombre_archivo

    contenido = archivo_subido.getvalue()
    ruta_destino.write_bytes(contenido)

    try:
        return str(ruta_destino.relative_to(base_dir)).replace("\\", "/")
    except Exception:
        return str(ruta_destino)


def guardar_conteo_biometria_manual(
    cur,
    pin_limpio: str,
    cant_huellas: int,
    cant_rostros: int,
) -> None:
    """Sincroniza los registros manuales de HUELLA y ROSTRO en biometria_empleados."""
    h_objetivo = max(0, int(cant_huellas or 0))
    r_objetivo = max(0, int(cant_rostros or 0))

    cols_bio = obtener_columnas_tabla("biometria_empleados")
    tiene_tipo_bio = "tipo_biometria" in cols_bio
    tiene_slot = "indice_slot" in cols_bio
    tiene_clave = "clave_biometria" in cols_bio
    tiene_ref = "plantilla_ref" in cols_bio
    tiene_origen = "origen" in cols_bio
    tiene_act = "actualizado_en" in cols_bio

    for tipo_bio, objetivo in (("HUELLA", h_objetivo), ("ROSTRO", r_objetivo)):
        if tiene_slot:
            cond_tipo = (
                "(UPPER(TRIM(COALESCE(tipo, ''))) = %s OR UPPER(TRIM(COALESCE(tipo_biometria, ''))) = %s)"
                if tiene_tipo_bio
                else "UPPER(TRIM(COALESCE(tipo, ''))) = %s"
            )
            params_del = [pin_limpio, tipo_bio, tipo_bio, objetivo] if tiene_tipo_bio else [pin_limpio, tipo_bio, objetivo]
            cur.execute(
                f"""
                DELETE FROM biometria_empleados
                WHERE pin_empleado = %s
                  AND {cond_tipo}
                  AND COALESCE(indice_slot, 0) >= %s;
                """,
                tuple(params_del),
            )

        for slot_idx in range(objetivo):
            ref_manual = f"MANUAL_{tipo_bio}_{slot_idx + 1}"
            clave_manual = f"MANUAL:{tipo_bio}:{slot_idx}"

            ins_cols = ["pin_empleado", "tipo"]
            ins_vals = [pin_limpio, tipo_bio]

            if tiene_tipo_bio:
                ins_cols.append("tipo_biometria")
                ins_vals.append(tipo_bio)
            if tiene_slot:
                ins_cols.append("indice_slot")
                ins_vals.append(slot_idx)
            if tiene_ref:
                ins_cols.append("plantilla_ref")
                ins_vals.append(ref_manual)
            if tiene_clave:
                ins_cols.append("clave_biometria")
                ins_vals.append(clave_manual)
            if tiene_origen:
                ins_cols.append("origen")
                ins_vals.append("MANUAL")
            if tiene_act:
                ins_cols.append("actualizado_en")
                ins_vals.append("NOW()")

            placeholders = ", ".join("NOW()" if v == "NOW()" else "%s" for v in ins_vals)
            params_ins = [v for v in ins_vals if v != "NOW()"]

            cur.execute("SAVEPOINT sp_bio_manual;")
            try:
                cur.execute(
                    f"""
                    INSERT INTO biometria_empleados ({", ".join(ins_cols)})
                    VALUES ({placeholders})
                    ON CONFLICT DO NOTHING;
                    """,
                    tuple(params_ins),
                )
                cur.execute("RELEASE SAVEPOINT sp_bio_manual;")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT sp_bio_manual;")