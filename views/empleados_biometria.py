# -*- coding: utf-8 -*-
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import sys

import pandas as pd
import streamlit as st

_RAIZ_PROYECTO = Path(__file__).resolve().parent.parent
if str(_RAIZ_PROYECTO) not in sys.path:
    sys.path.insert(0, str(_RAIZ_PROYECTO))

from db import get_conn
from main import encolar_comando_usuario_adms
from views.empleados_db import (
    cargar_cargos_bd,
    obtener_columnas_tabla,
    obtener_tablas_publicas,
    run_query,
)
from views.empleados_pin_validaciones import (
    limpiar_caches_pin_validaciones,
    limpiar_pin_raw,
    resolver_pin_unico_en_candidatos,
    variantes_pin_sql,
)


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
    return permite_rostro if t == "ROSTRO" else permite_huella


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
            conn_zk.set_user(uid=uid_asignado, name=nombre_zk, privilege=0, password="", card=0, user_id=pin_zk)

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

    conds, params = [], []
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
    errores: list[str] = []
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
            pool.submit(_sync_un_reloj_pull, ip_d, pt_d, nom_d, pin_limpio, nombre_zk, activo, plantillas_emp, fw_d)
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


def _acumular_conteo_tabla(
    tabla: str,
    ph: str,
    variantes: list[str],
    pins: list[str],
    conteos: dict[str, list[int]],
) -> None:
    cols_set = obtener_columnas_tabla(tabla)
    col_pin = next((c for c in ("pin_empleado", "pin", "empleado_pin", "cedula", "user_pin") if c in cols_set), None)
    if not col_pin:
        return

    col_tipo = next((c for c in ("tipo", "tipo_biometria", "bio_type", "template_type", "categoria") if c in cols_set), None)
    col_huellas = next((c for c in ("huellas", "num_huellas", "finger_count", "cant_huellas") if c in cols_set), None)
    col_rostros = next((c for c in ("rostros", "num_rostros", "face_count", "cant_rostros") if c in cols_set), None)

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
        return

    if col_tipo:
        df_b = run_query(
            f"""
            SELECT TRIM({col_pin}::text) AS pin_ref, LOWER(COALESCE({col_tipo}::text, '')) AS tipo_val, COUNT(*)::int AS cnt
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
                idx = 1 if any(x in t_val for x in ("face", "rostro", "cara")) else 0
                conteos[p_match][idx] += cnt_v
        return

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
            idx = 1 if ("rostro" in tabla or "face" in tabla) else 0
            conteos[p_match][idx] += int(rb["cnt"] or 0)


@st.cache_data(ttl=10, show_spinner=False)
def _obtener_conteo_biometria_cached(pins_tuple: tuple[str, ...]) -> dict[str, tuple[int, int]]:
    pins = [limpiar_pin_raw(p) for p in pins_tuple if limpiar_pin_raw(p)]
    conteos: dict[str, list[int]] = {p: [0, 0] for p in pins}
    if not pins:
        return {}

    variantes_set: set[str] = set()
    for p in pins:
        variantes_set.update(variantes_pin_sql(p))
    variantes = sorted(variantes_set)
    if not variantes:
        return {k: (0, 0) for k in conteos}

    ph = ", ".join(["%s"] * len(variantes))
    tablas = obtener_tablas_publicas()

    if "biometria_empleados" in tablas:
        try:
            df_bio = run_query(
                f"""
                SELECT TRIM(pin_empleado::text) AS pin_ref,
                       UPPER(TRIM(COALESCE(tipo_biometria, ''))) AS tipo_bio,
                       COUNT(*)::int AS cnt
                FROM biometria_empleados
                WHERE pin_empleado IS NOT NULL AND TRIM(pin_empleado::text) IN ({ph})
                GROUP BY TRIM(pin_empleado::text), UPPER(TRIM(COALESCE(tipo_biometria, '')));
                """,
                tuple(variantes),
                fetch=True,
            )
            for _, rb in df_bio.iterrows():
                p_match, _ = resolver_pin_unico_en_candidatos(str(rb["pin_ref"]).strip(), pins)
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
        if t != "biometria_empleados" and any(k in t for k in ("huella", "biometr", "template", "rostro", "face", "bio"))
    ]
    for tabla in candidatas_tablas:
        try:
            _acumular_conteo_tabla(tabla, ph, variantes, pins, conteos)
        except Exception:
            continue

    return {k: (v[0], v[1]) for k, v in conteos.items()}


def obtener_conteo_biometria(pins: list[str], todos_pins_bd: list[str] | None = None) -> dict[str, tuple[int, int]]:
    pins_limpios = [limpiar_pin_raw(p) for p in pins if limpiar_pin_raw(p)]
    if not pins_limpios:
        return {}
    res = _obtener_conteo_biometria_cached(tuple(dict.fromkeys(pins_limpios)))
    return {p: res.get(p, (0, 0)) for p in pins_limpios}


def limpiar_caches_empleados() -> None:
    cargar_cargos_bd.clear()
    _obtener_conteo_biometria_cached.clear()
    limpiar_caches_pin_validaciones()


def get_biometricos_area(empacadora_id: int, area: str | None = None) -> pd.DataFrame:
    if not empacadora_id:
        return pd.DataFrame(columns=["sn", "nombre", "rol", "tipo_conexion", "ip_address", "port"])
    if area:
        return run_query(
            """
            SELECT sn, nombre, UPPER(TRIM(rol)) AS rol, tipo_conexion, ip_address, port
            FROM dispositivos
            WHERE empacadora_id = %s AND UPPER(TRIM(rol)) = UPPER(TRIM(%s))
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


def get_areas_biometricos(empacadora_id) -> list[str]:
    df_disp = run_query(
        """
        SELECT DISTINCT UPPER(TRIM(rol)) AS rol
        FROM dispositivos
        WHERE empacadora_id = %s AND rol IS NOT NULL AND TRIM(rol) <> ''
        ORDER BY 1 ASC;
        """,
        (int(empacadora_id),),
        fetch=True,
    )
    return df_disp["rol"].astype(str).tolist() if not df_disp.empty else []


def guardar_permisos_empleado(cur, pin_limpio: str, asignaciones: list[tuple[int, str]]) -> None:
    cur.execute("DELETE FROM empleado_haciendas WHERE pin_empleado = %s;", (pin_limpio,))
    vistas: set[tuple[int, str]] = set()
    for s_id, area_auth in asignaciones:
        sid_int = int(s_id)
        area_norm = str(area_auth or "").strip().upper()
        if area_norm and (sid_int, area_norm) not in vistas:
            vistas.add((sid_int, area_norm))
            cur.execute(
                """
                INSERT INTO empleado_haciendas (pin_empleado, empacadora_id, area_autorizada)
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING;
                """,
                (pin_limpio, sid_int, area_norm),
            )


def eliminar_empleado_con_baja_adms(pin_target: str, nombres_emp: str) -> None:
    df_auth = run_query(
        "SELECT empacadora_id, UPPER(TRIM(area_autorizada)) AS area_autorizada FROM empleado_haciendas WHERE pin_empleado = %s;",
        (pin_target,),
        fetch=True,
    )
    permisos_prev = [
        (int(ra["empacadora_id"]), str(ra["area_autorizada"]).strip().upper())
        for _, ra in df_auth.iterrows()
    ]
    if permisos_prev:
        encolar_comando_usuario_adms(pin=pin_target, nombres=nombres_emp, permisos_hacienda_area=permisos_prev, activo=False)
        sincronizar_usuario_relojes_pull(pin_target, nombres_emp, permisos_prev, activo=False)

    run_query("DELETE FROM empleados WHERE pin=%s;", (pin_target,))
    limpiar_caches_empleados()


def notificar_sincronizacion_biometricos(
    pin_limpio: str,
    nombre_limpio: str,
    asignaciones: list[tuple[int, str]],
    activo: bool,
    permisos_baja: list[tuple[int, str]] | None = None,
) -> str:
    partes = []
    if permisos_baja:
        encolar_comando_usuario_adms(pin=pin_limpio, nombres=nombre_limpio, permisos_hacienda_area=permisos_baja, activo=False)
        sincronizar_usuario_relojes_pull(pin_limpio, nombre_limpio, permisos_baja, activo=False)

    if not activo and asignaciones:
        encolar_comando_usuario_adms(pin=pin_limpio, nombres=nombre_limpio, permisos_hacienda_area=asignaciones, activo=False)
        pull_baja, pull_errs_baja, _ = sincronizar_usuario_relojes_pull(pin_limpio, nombre_limpio, asignaciones, activo=False)
        if pull_baja > 0:
            partes.append(f"{pull_baja} biométrico(s) PULL dados de baja")
        if pull_errs_baja:
            partes.append(f"avisos PULL: {' | '.join(pull_errs_baja)}")
        return (" (" + ", ".join(partes) + ")") if partes else ""

    cmds_adms = encolar_comando_usuario_adms(pin=pin_limpio, nombres=nombre_limpio, permisos_hacienda_area=asignaciones, activo=bool(activo))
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


def guardar_conteo_biometria_manual(cur, pin_limpio: str, cant_huellas: int, cant_rostros: int) -> None:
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
                f"DELETE FROM biometria_empleados WHERE pin_empleado = %s AND {cond_tipo} AND COALESCE(indice_slot, 0) >= %s;",
                tuple(params_del),
            )

        for slot_idx in range(objetivo):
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
                ins_vals.append(f"MANUAL_{tipo_bio}_{slot_idx + 1}")
            if tiene_clave:
                ins_cols.append("clave_biometria")
                ins_vals.append(f"MANUAL:{tipo_bio}:{slot_idx}")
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
                    f"INSERT INTO biometria_empleados ({', '.join(ins_cols)}) VALUES ({placeholders}) ON CONFLICT DO NOTHING;",
                    tuple(params_ins),
                )
                cur.execute("RELEASE SAVEPOINT sp_bio_manual;")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT sp_bio_manual;")