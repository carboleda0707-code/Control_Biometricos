# -*- coding: utf-8 -*-
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import math

import pandas as pd
import streamlit as st

from db import get_conn
from sync_biometricos import (
    obtener_reporte_marcaciones_respaldo,
    sincronizar_area_biometricos,
    sincronizar_dispositivos_seleccionados,
)

POR_PAGINA_USR_BIO = 20

OPCIONES_DESCARGAR = [
    "Por Área",
    "Por Hacienda",
    "Marcaciones de un Reloj",
    "Colaboradores del Reloj",
]

OPCIONES_SUBIR = [
    "Por Área",
    "Por Colaborador",
    "Colaboradores a un Reloj",
]


def _titulo_con_ayuda(titulo: str, ayuda: str, nivel: str = "h4"):
    prefijo = "###" if nivel == "sub" else "####"
    st.markdown(f"{prefijo} {titulo} :grey[?]", help=ayuda)


def _run_query(query: str, params=None, fetch: bool = False):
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


def _norm_area(area_str: str | None) -> str:
    return " ".join(str(area_str or "").strip().upper().split())


def _obtener_tablas_publicas() -> set[str]:
    try:
        df_t = _run_query(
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


def _cargar_areas_sucursal_bd(empacadora_id: int) -> list[str]:
    areas: list[str] = []
    tablas = _obtener_tablas_publicas()

    if "areas_biometricos" in tablas:
        try:
            df_a = _run_query(
                """
                SELECT DISTINCT UPPER(TRIM(nombre)) AS area_nom
                FROM areas_biometricos
                WHERE empacadora_id = %s
                  AND COALESCE(activa, TRUE) = TRUE
                  AND nombre IS NOT NULL
                  AND TRIM(nombre) <> ''
                ORDER BY 1 ASC;
                """,
                (int(empacadora_id),),
                fetch=True,
            )
            for _, r in df_a.iterrows():
                val = _norm_area(r["area_nom"])
                if val and val not in areas:
                    areas.append(val)
        except Exception:
            pass

    if not areas:
        try:
            df_d = _run_query(
                """
                SELECT DISTINCT UPPER(TRIM(rol)) AS area_nom
                FROM dispositivos
                WHERE empacadora_id = %s
                  AND rol IS NOT NULL
                  AND TRIM(rol) <> ''
                ORDER BY 1 ASC;
                """,
                (int(empacadora_id),),
                fetch=True,
            )
            for _, r in df_d.iterrows():
                val = _norm_area(r["area_nom"])
                if val and val not in areas:
                    areas.append(val)
        except Exception:
            pass

    return areas


def _normalizar_pin_zk(pin_str: str) -> str:
    clean = str(pin_str or "").strip()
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


def _resolver_pin_existente_bd(pin_ingresado: str) -> str:
    raw = str(pin_ingresado or "").strip()
    if not raw:
        return ""
    norm = _normalizar_pin_zk(raw)
    df_ex = _run_query(
        """
        SELECT pin
        FROM empleados
        WHERE TRIM(pin) = %s OR TRIM(pin) = %s
        ORDER BY CASE WHEN TRIM(pin) = %s THEN 0 ELSE 1 END, LENGTH(TRIM(pin)) DESC
        LIMIT 1;
        """,
        (raw, norm, raw),
        fetch=True,
    )
    if not df_ex.empty:
        return str(df_ex.iloc[0]["pin"]).strip()
    return raw


def _contar_marcaciones_pin(pin_str: str) -> int:
    pin_raw = str(pin_str or "").strip()
    if not pin_raw:
        return 0
    pin_norm = _normalizar_pin_zk(pin_raw)
    try:
        df_cnt = _run_query(
            """
            SELECT COUNT(*) AS total
            FROM marcaciones
            WHERE TRIM(pin_empleado) = %s
               OR TRIM(pin_empleado) = %s
               OR fn_pin_canonico(pin_empleado) = fn_pin_canonico(%s);
            """,
            (pin_raw, pin_norm, pin_raw),
            fetch=True,
        )
    except Exception:
        df_cnt = _run_query(
            """
            SELECT COUNT(*) AS total
            FROM marcaciones
            WHERE TRIM(pin_empleado) = %s OR TRIM(pin_empleado) = %s;
            """,
            (pin_raw, pin_norm),
            fetch=True,
        )
    if df_cnt.empty:
        return 0
    return int(df_cnt.iloc[0]["total"] or 0)


def enviar_colaboradores_a_reloj(ip: str, port: int, colaboradores_df: pd.DataFrame):
    from zk import ZK

    zk = ZK(ip, port=int(port or 4370), timeout=5)
    conn_zk = zk.connect()
    enviados = 0
    errores = []

    try:
        uid_por_user_id = {}
        uids_en_uso = set()
        try:
            usuarios_actuales = conn_zk.get_users() or []
            for u in usuarios_actuales:
                u_uid = int(getattr(u, "uid", 0) or 0)
                u_pin = _normalizar_pin_zk(getattr(u, "user_id", "") or "")
                if 1 <= u_uid <= 65535:
                    uids_en_uso.add(u_uid)
                    if u_pin:
                        uid_por_user_id[u_pin] = u_uid
        except Exception:
            pass

        for _, colab in colaboradores_df.iterrows():
            pin_raw = str(colab["pin"]).strip()
            pin_zk = _normalizar_pin_zk(pin_raw)
            nombre_str = str(colab["nombres"]).strip()[:24]
            try:
                if pin_zk in uid_por_user_id:
                    uid_asignado = uid_por_user_id[pin_zk]
                elif pin_raw in uid_por_user_id:
                    uid_asignado = uid_por_user_id[pin_raw]
                else:
                    uid_asignado = _uid_desde_pin(pin_zk, uids_en_uso)

                conn_zk.set_user(
                    uid=uid_asignado,
                    name=nombre_str,
                    privilege=0,
                    password="",
                    card=0,
                    user_id=pin_zk,
                )
                enviados += 1
            except Exception as sub_ex:
                errores.append(f"PIN {pin_raw} (zk:{pin_zk}): {sub_ex}")
    finally:
        conn_zk.disconnect()

    return enviados, errores


def _enviar_a_multiples_relojes_paralelo(
    relojes_rows: list[dict], uno_df: pd.DataFrame
) -> tuple[list[str], list[str]]:
    ok_relojes: list[str] = []
    falla_relojes: list[str] = []

    def _task(r_dev: dict):
        dev_label = f"{r_dev['nombre']} ({r_dev['ip_address']}:{r_dev['port']})"
        try:
            env, errs = enviar_colaboradores_a_reloj(
                str(r_dev["ip_address"]).strip(),
                int(r_dev["port"] or 4370),
                uno_df,
            )
            if env > 0 and not errs:
                return True, dev_label
            return False, f"{dev_label}: {', '.join(errs) if errs else 'sin confirmación'}"
        except Exception as dev_ex:
            return False, f"{dev_label}: {dev_ex}"

    max_w = min(8, len(relojes_rows)) or 1
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        futures = [pool.submit(_task, r_d) for r_d in relojes_rows]
        for fut in as_completed(futures):
            ok, msg = fut.result()
            if ok:
                ok_relojes.append(msg)
            else:
                falla_relojes.append(msg)

    return ok_relojes, falla_relojes


def _ventanas_paginas(pag_actual: int, total_pags: int, radio: int = 2) -> list[int | str]:
    """Genera una lista compacta de páginas con '...' para navegar hasta cualquier hoja."""
    if total_pags <= 9:
        return list(range(1, total_pags + 1))

    items: list[int | str] = [1]
    inicio = max(2, pag_actual - radio)
    fin = min(total_pags - 1, pag_actual + radio)

    if inicio > 2:
        items.append("...")
    for p in range(inicio, fin + 1):
        items.append(p)
    if fin < total_pags - 1:
        items.append("...")
    items.append(total_pags)
    return items


def _render_colaboradores_del_reloj_tabla(pull_dict: dict):
    _titulo_con_ayuda(
        "🛠️ Colaboradores del Reloj",
        "Consulta los colaboradores registrados en el biométrico en formato de tabla compacta, permite filtrarlos y guarda cambios asignando la hacienda y área del biométrico sin opción de borrar.",
    )

    st.markdown(
        """
        <style>
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-th-marker) {
            background: linear-gradient(90deg, #93c5fd 0%, #89c0fc 100%);
            border-radius: 8px;
            padding: 6px 10px 7px 10px;
            margin-top: 10px;
            margin-bottom: 6px;
            align-items: center;
        }
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-th-marker) div[data-testid="stMarkdownContainer"],
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-th-marker) p,
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-th-marker) span {
            color: #0f172a !important;
            font-weight: 700 !important;
            font-size: 0.9rem !important;
            line-height: 1.15 !important;
            margin: 0 !important;
            padding: 0 !important;
            transform: translateY(-1px);
        }
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-row-marker) {
            border-bottom: 1px solid #e2e8f0;
            padding: 3px 6px;
            align-items: center;
        }
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-row-marker) p {
            margin: 0 !important;
            font-size: 0.9rem !important;
            line-height: 1.35 !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-row-marker) div[data-testid="stButton"] {
            margin-top: 3px !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-row-marker) button[kind="secondary"] {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            color: #2563eb !important;
            font-weight: 600 !important;
            padding: 3px 6px 1px 6px !important;
            min-height: unset !important;
            line-height: 1.2 !important;
            text-align: left !important;
        }
        div[data-testid="stHorizontalBlock"]:has(.bc-bio-row-marker) button[kind="secondary"]:hover {
            color: #1d4ed8 !important;
            text-decoration: underline !important;
            background: transparent !important;
        }
        .bc-pag-compacto div[data-testid="column"] {
            padding-left: 2px !important;
            padding-right: 2px !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    st.session_state.setdefault("usr_reloj_page", 1)
    st.session_state.setdefault("usr_reloj_edit_uid", None)

    sel_usr_label = st.selectbox(
        "Seleccione el Reloj Biométrico:",
        list(pull_dict.keys()),
        key="sel_reloj_usr_tab",
    )
    sn_usr, ip_usr, port_usr, hac_id_usr, area_usr, _ = pull_dict[sel_usr_label]

    c_b_cons, c_b_filt, c_b_est = st.columns([1.35, 1.85, 1.1])
    with c_b_cons:
        btn_leer_zk = st.button(
            "🔎 Consultar Colaboradores",
            type="primary",
            use_container_width=True,
            key=f"btn_leer_zk_{sn_usr}",
        )
    with c_b_filt:
        filtro_usr_txt = st.text_input(
            "Buscar colaborador",
            value="",
            placeholder="Buscar por nombre, cédula, PIN o UID...",
            label_visibility="collapsed",
            key=f"txt_filtro_zk_usr_{sn_usr}",
        ).strip()
    with c_b_est:
        filtro_marc_usr = st.selectbox(
            "Marcaciones",
            ["Todos", "Con marcaciones", "Sin marcaciones"],
            label_visibility="collapsed",
            key=f"sel_filtro_marc_usr_{sn_usr}",
        )

    if btn_leer_zk:
        try:
            from zk import ZK

            with st.spinner(f"Leyendo colaboradores desde {ip_usr}:{port_usr}..."):
                zk_read = ZK(ip_usr, port=port_usr, timeout=5)
                conn_read = zk_read.connect()
                try:
                    raw_users = conn_read.get_users() or []
                finally:
                    conn_read.disconnect()

            usuarios_leidos = []
            for u in raw_users:
                uid_val = int(getattr(u, "uid", 0) or 0)
                pin_val = str(getattr(u, "user_id", "") or "").strip()
                nom_val = str(getattr(u, "name", "") or "").strip()
                marc_cnt = _contar_marcaciones_pin(pin_val) if pin_val else 0
                usuarios_leidos.append(
                    {
                        "uid": uid_val,
                        "user_id": pin_val,
                        "name": nom_val,
                        "marcaciones": marc_cnt,
                        "privilege": int(getattr(u, "privilege", 0) or 0),
                    }
                )

            st.session_state[f"zk_users_{sn_usr}"] = usuarios_leidos
            st.session_state["usr_reloj_page"] = 1
            st.session_state["usr_reloj_edit_uid"] = None
            if not usuarios_leidos:
                st.info("El biométrico no devolvió colaboradores registrados.")
        except Exception as ex_read:
            st.error(f"No se pudo consultar los colaboradores del biométrico: {ex_read}")

    usuarios_cache = st.session_state.get(f"zk_users_{sn_usr}", [])
    if not usuarios_cache:
        return

    usuarios_filtrados = []
    q_low = filtro_usr_txt.lower()
    q_norm = _normalizar_pin_zk(filtro_usr_txt).lower()

    for u_item in usuarios_cache:
        pin_val = str(u_item.get("user_id") or "")
        nom_val = str(u_item.get("name") or "")
        uid_val = str(u_item.get("uid") or "")
        marc_val = int(u_item.get("marcaciones") or 0)

        if filtro_marc_usr == "Con marcaciones" and marc_val <= 0:
            continue
        if filtro_marc_usr == "Sin marcaciones" and marc_val > 0:
            continue

        if filtro_usr_txt:
            coincide = (
                q_low in pin_val.lower()
                or (q_norm and q_norm in _normalizar_pin_zk(pin_val).lower())
                or q_low in nom_val.lower()
                or q_low in uid_val.lower()
            )
            if not coincide:
                continue
        usuarios_filtrados.append(u_item)

    total_u = len(usuarios_filtrados)
    total_pags_u = max(1, math.ceil(total_u / POR_PAGINA_USR_BIO))
    pag_u = min(max(1, int(st.session_state.get("usr_reloj_page", 1))), total_pags_u)
    ini_u = (pag_u - 1) * POR_PAGINA_USR_BIO
    fin_u = ini_u + POR_PAGINA_USR_BIO
    page_u = usuarios_filtrados[ini_u:fin_u]

    cols_u = [0.06, 0.08, 0.16, 0.29, 0.18, 0.10, 0.13]
    headers_u = ["#", "UID", "Cédula / PIN", "Nombre", "Biométrico / Área", "Marc.", "Acciones"]

    th_u = st.columns(cols_u)
    for idx_h, (col_h, h_txt) in enumerate(zip(th_u, headers_u)):
        with col_h:
            marcador_h = '<span class="bc-bio-th-marker"></span>' if idx_h == 0 else ""
            st.markdown(f"{marcador_h}{h_txt}", unsafe_allow_html=True)

    for idx_p, u_row in enumerate(page_u, start=ini_u + 1):
        td_u = st.columns(cols_u)
        u_uid_r = int(u_row.get("uid") or 0)
        u_pin_r = str(u_row.get("user_id") or "").strip()
        u_nom_r = str(u_row.get("name") or "").strip() or "—"
        u_marc_r = int(u_row.get("marcaciones") or 0)
        pin_cls = "bc-pin-activo" if u_pin_r else "bc-pin-inactivo"

        with td_u[0]:
            st.markdown(f'<span class="bc-bio-row-marker"></span><span class="bc-num-plain">{idx_p}</span>', unsafe_allow_html=True)
        with td_u[1]:
            st.markdown(f'<span class="bc-bio-plain">{u_uid_r}</span>', unsafe_allow_html=True)
        with td_u[2]:
            st.markdown(f'<span class="{pin_cls}">{u_pin_r or "—"}</span>', unsafe_allow_html=True)
        with td_u[3]:
            st.markdown(u_nom_r, unsafe_allow_html=True)
        with td_u[4]:
            st.markdown(f"{sn_usr} · {area_usr}", unsafe_allow_html=True)
        with td_u[5]:
            st.markdown(f'<span class="bc-bio-plain">{u_marc_r}</span>', unsafe_allow_html=True)
        with td_u[6]:
            if st.button("EDITAR", key=f"btn_ed_usr_{sn_usr}_{u_uid_r}_{idx_p}", type="secondary"):
                st.session_state["usr_reloj_edit_uid"] = u_uid_r
                st.rerun()

    edit_uid_sel = st.session_state.get("usr_reloj_edit_uid")
    if edit_uid_sel is not None:
        u_sel_item = next(
            (x for x in usuarios_cache if int(x.get("uid") or 0) == int(edit_uid_sel)),
            None,
        )
        if u_sel_item:
            u_uid = int(u_sel_item.get("uid") or 0)
            u_pin = str(u_sel_item.get("user_id") or "").strip()
            u_nom = str(u_sel_item.get("name") or "").strip()
            total_marc_usr = int(u_sel_item.get("marcaciones") or 0)
            tiene_marcaciones = total_marc_usr > 0

            st.divider()
            st.markdown(
                f"**UID:** `{u_uid}` | **PIN:** `{u_pin or '—'}` | **Nombre:** `{u_nom or '—'}` | **Biométrico / Área por defecto:** `{sn_usr}` (`{area_usr}`)"
            )
            if tiene_marcaciones:
                st.warning(
                    f"Este registro ya tiene **{total_marc_usr}** marcación(es) asociada(s): **no se permite modificar la Cédula / PIN** para evitar desalinear el historial de asistencias."
                )

            c_ed1, c_ed2, c_ed3 = st.columns([1, 2, 2])
            with c_ed1:
                nuevo_uid = st.number_input(
                    "UID",
                    min_value=1,
                    max_value=65535,
                    value=u_uid if 1 <= u_uid <= 65535 else 10,
                    key=f"inp_uid_{sn_usr}_{u_uid}",
                )
            with c_ed2:
                nuevo_pin = st.text_input(
                    "ID / PIN (Cédula)",
                    value=u_pin,
                    disabled=tiene_marcaciones,
                    key=f"inp_pin_{sn_usr}_{u_uid}",
                )
            with c_ed3:
                nuevo_nombre = st.text_input(
                    "Nuevo Nombre",
                    value=u_nom,
                    key=f"inp_nom_{sn_usr}_{u_uid}",
                )

            sincronizar_bd_emp = st.checkbox(
                "Actualizar también en base de datos del servidor",
                value=True,
                key=f"chk_sync_bd_{sn_usr}_{u_uid}",
            )

            b_g1, b_g2, _ = st.columns([1.8, 1.0, 2.2])
            with b_g1:
                guardar_click = st.button(
                    "💾 Guardar Cambios en Biométrico y BD",
                    type="primary",
                    key=f"btn_save_zk_users_{sn_usr}_{u_uid}",
                )
            with b_g2:
                if st.button("Cancelar", type="secondary", key=f"btn_cancel_zk_usr_{sn_usr}_{u_uid}"):
                    st.session_state["usr_reloj_edit_uid"] = None
                    st.rerun()

            if guardar_click:
                from zk import ZK

                ok_updates = []
                err_updates = []

                pin_solicitado = u_pin.strip() if tiene_marcaciones else nuevo_pin.strip()
                pin_final = _resolver_pin_existente_bd(pin_solicitado)
                nom_limpio = nuevo_nombre.strip()[:24]

                if not pin_final or not nom_limpio:
                    err_updates.append(f"UID {u_uid}: PIN y Nombre son obligatorios.")
                elif tiene_marcaciones and _normalizar_pin_zk(nuevo_pin.strip()) != _normalizar_pin_zk(u_pin.strip()):
                    err_updates.append("No se permite actualizar la Cédula / PIN porque el colaborador ya tiene marcaciones.")
                else:
                    try:
                        zk_w = ZK(ip_usr, port=port_usr, timeout=5)
                        conn_w = zk_w.connect()
                        try:
                            conn_w.set_user(
                                uid=int(nuevo_uid),
                                name=nom_limpio,
                                privilege=0,
                                password="",
                                card=0,
                                user_id=_normalizar_pin_zk(pin_final),
                            )
                            ok_updates.append(f"ID {pin_final} ({nom_limpio}) — Biométrico {sn_usr} / Área {area_usr}")
                        except Exception as ex_set:
                            err_updates.append(f"ID {pin_final}: {ex_set}")
                        finally:
                            conn_w.disconnect()
                    except Exception as ex_conn:
                        err_updates.append(f"Conexión al reloj: {ex_conn}")

                    if sincronizar_bd_emp:
                        conn_db = None
                        cur_db = None
                        try:
                            conn_db = get_conn()
                            cur_db = conn_db.cursor()
                            cur_db.execute(
                                """
                                INSERT INTO empleados (pin, cedula, nombres, empacadora_id, area, activo)
                                VALUES (%s, %s, %s, %s, %s, TRUE)
                                ON CONFLICT (pin) DO UPDATE SET
                                    cedula = EXCLUDED.cedula,
                                    nombres = EXCLUDED.nombres,
                                    empacadora_id = EXCLUDED.empacadora_id,
                                    area = EXCLUDED.area,
                                    activo = TRUE;
                                """,
                                (pin_final, pin_final, nom_limpio.upper(), hac_id_usr, area_usr),
                            )
                            cur_db.execute(
                                """
                                INSERT INTO empleado_haciendas (pin_empleado, empacadora_id, area_autorizada)
                                VALUES (%s, %s, %s)
                                ON CONFLICT DO NOTHING;
                                """,
                                (pin_final, hac_id_usr, area_usr),
                            )
                            conn_db.commit()
                        except Exception as ex_db:
                            if conn_db is not None:
                                try:
                                    conn_db.rollback()
                                except Exception:
                                    pass
                            err_updates.append(f"BD colaborador {pin_final}: {ex_db}")
                        finally:
                            if cur_db is not None:
                                try:
                                    cur_db.close()
                                except Exception:
                                    pass
                            if conn_db is not None:
                                try:
                                    conn_db.close()
                                except Exception:
                                    pass

                for ok_msg in ok_updates:
                    st.success(f"Guardado y actualizado: **{ok_msg}**")
                for err_msg in err_updates:
                    st.error(err_msg)
                if ok_updates:
                    st.session_state["usr_reloj_edit_uid"] = None
                    st.session_state.pop(f"zk_users_{sn_usr}", None)
                    st.rerun()

    st.markdown(
        f'<div class="bc-emp-footer-info">Mostrando {ini_u + 1 if total_u else 0} - {min(fin_u, total_u)} de {total_u} registros (Pág. {pag_u} de {total_pags_u})</div>',
        unsafe_allow_html=True,
    )

    if total_pags_u > 1:
        ventana = _ventanas_paginas(pag_u, total_pags_u, radio=2)
        total_slots = len(ventana) + 2
        pesos_cols = [0.42] + [0.42 if it == "..." else 0.52 for it in ventana] + [0.42, 4.2]

        st.markdown('<div class="bc-pag-compacto">', unsafe_allow_html=True)
        p_cols_u = st.columns(pesos_cols)

        with p_cols_u[0]:
            if st.button(
                "←",
                key=f"usr_reloj_prev_{sn_usr}",
                disabled=(pag_u <= 1),
                help="Página anterior",
            ):
                st.session_state["usr_reloj_page"] = max(1, pag_u - 1)
                st.rerun()

        for idx_v, item_v in enumerate(ventana, start=1):
            with p_cols_u[idx_v]:
                if item_v == "...":
                    st.markdown("<div style='text-align:center; padding-top:6px;'>…</div>", unsafe_allow_html=True)
                else:
                    num_p = int(item_v)
                    if st.button(
                        str(num_p),
                        type="primary" if num_p == pag_u else "secondary",
                        key=f"usr_reloj_pg_{sn_usr}_{num_p}",
                    ):
                        st.session_state["usr_reloj_page"] = num_p
                        st.rerun()

        with p_cols_u[total_slots - 1]:
            if st.button(
                "→",
                key=f"usr_reloj_next_{sn_usr}",
                disabled=(pag_u >= total_pags_u),
                help="Página siguiente",
            ):
                st.session_state["usr_reloj_page"] = min(total_pags_u, pag_u + 1)
                st.rerun()

        st.markdown("</div>", unsafe_allow_html=True)


def render(df_haciendas: pd.DataFrame | None = None):
    """Renderiza la vista dedicada de Sincronización con Biométrico."""
    if df_haciendas is None:
        df_haciendas = _run_query(
            """
            SELECT e.id, e.codigo, e.nombre, c.nombre AS compania
            FROM empacadoras e
            JOIN companias c ON e.compania_id = c.id
            WHERE e.activa = TRUE
            ORDER BY c.nombre ASC, e.codigo ASC;
            """,
            fetch=True,
        )

    _titulo_con_ayuda(
        "🔄 Sincronización con Biométrico",
        "Elija Descargar (biométrico → servidor BD) o Subir (servidor BD → biométrico) y seleccione la modalidad.",
        nivel="sub",
    )

    df_pull = _run_query(
        """
        SELECT d.sn, d.nombre, d.ip_address, d.port, d.empacadora_id, d.rol AS area_fisica,
               COALESCE(d.firmware, '') AS firmware,
               e.codigo AS cod_emp, e.nombre AS emp_nombre
        FROM dispositivos d
        JOIN empacadoras e ON d.empacadora_id = e.id
        WHERE d.ip_address IS NOT NULL AND TRIM(d.ip_address) <> ''
        ORDER BY e.codigo ASC, d.nombre ASC;
        """,
        fetch=True,
    )

    if df_pull.empty:
        st.info("No hay dispositivos con Dirección IP configurada para red local.")
        return

    pull_dict = {
        f"{r['nombre']} (Área: {r['area_fisica']}) - [{r['cod_emp']}] {r['emp_nombre']} ({r['ip_address']}:{r['port']})": (
            str(r["sn"]).strip(),
            str(r["ip_address"]).strip(),
            int(r["port"] or 4370),
            int(r["empacadora_id"]),
            _norm_area(r["area_fisica"]),
            str(r["firmware"] or "").strip(),
        )
        for _, r in df_pull.iterrows()
    }

    c_dir, c_sub = st.columns([1.4, 2.2])
    with c_dir:
        direccion_sync = st.radio(
            "Dirección de Sincronización",
            ["📥 Descargar", "📤 Subir"],
            horizontal=True,
            key="sync_direccion_radio",
        )
    with c_sub:
        if direccion_sync == "📥 Descargar":
            subopcion_activa = st.selectbox(
                "Tipo de Descarga (Biométrico → Servidor BD):",
                OPCIONES_DESCARGAR,
                key="sync_select_descargar",
            )
        else:
            subopcion_activa = st.selectbox(
                "Tipo de Subida (Servidor BD → Biométrico):",
                OPCIONES_SUBIR,
                key="sync_select_subir",
            )

    st.divider()

    # =========================================================================
    # FLUJO: DESCARGAR (Biométrico -> Servidor BD)
    # =========================================================================
    if direccion_sync == "📥 Descargar":
        if subopcion_activa == "Por Área":
            _titulo_con_ayuda(
                "📥 Descargar Marcaciones por Área → Servidor BD",
                "Descarga marcaciones desde todos los biométricos asignados a la sucursal y área elegida hacia PostgreSQL.",
            )

            if df_haciendas is None or df_haciendas.empty:
                st.info("No hay haciendas empacadoras activas.")
                return

            loc_area_opts = {
                f"[{r_hac['codigo']}] {r_hac['nombre']} ({r_hac['compania']})": int(r_hac["id"])
                for _, r_hac in df_haciendas.iterrows()
            }

            c_loc_a, c_area_a = st.columns([2.2, 1.4])
            with c_loc_a:
                sel_loc_area = st.selectbox(
                    "Sucursal / Empacadora:",
                    list(loc_area_opts.keys()),
                    key="sel_loc_desc_area",
                )
            hac_area_id = loc_area_opts[sel_loc_area]
            areas_disp = _cargar_areas_sucursal_bd(hac_area_id)

            if not areas_disp:
                st.info("Esta sucursal no tiene áreas registradas aún.")
            else:
                with c_area_a:
                    area_sel_sync = st.selectbox(
                        "Área Física:",
                        areas_disp,
                        key="sel_area_desc_area",
                    )

                relojes_area = df_pull[
                    (df_pull["empacadora_id"] == hac_area_id)
                    & (df_pull["area_fisica"].apply(_norm_area) == _norm_area(area_sel_sync))
                ]
                st.caption(f"Biométricos en **{area_sel_sync}**: {len(relojes_area)} reloj(es) con IP configurada.")

                inc_tpl_area = st.checkbox(
                    "Incluir respaldo de plantillas biométricas según firmware registrado",
                    value=False,
                    key="chk_tpl_desc_area",
                )

                if st.button(
                    "📥 Descargar Área → Servidor",
                    type="primary",
                    use_container_width=True,
                    key="btn_descargar_area_lote",
                ):
                    with st.spinner(f"Descargando marcaciones del área {area_sel_sync}..."):
                        rep_a = sincronizar_area_biometricos(
                            empacadora_id=hac_area_id,
                            area_fisica=area_sel_sync,
                            accion="descargar",
                            incluir_plantillas=inc_tpl_area,
                        )
                    st.success(
                        f"Área **{area_sel_sync}**: {rep_a['dispositivos_ok']}/{rep_a['total_dispositivos']} reloj(es) OK · "
                        f"{rep_a['marcaciones_nuevas']} marcación(es) nueva(s) · "
                        f"{rep_a.get('plantillas_guardadas', 0)} plantilla(s)."
                    )
                    if rep_a["detalle_dispositivos"]:
                        st.dataframe(pd.DataFrame(rep_a["detalle_dispositivos"]), use_container_width=True, hide_index=True)

        elif subopcion_activa == "Por Hacienda":
            _titulo_con_ayuda(
                "📥 Descargar y Sincronizar por Hacienda → Servidor BD",
                "Sincroniza los biométricos marcados de una localidad: importa colaboradores nuevos, acumula permisos de área/hacienda y descarga marcaciones sin duplicar.",
            )

            if df_haciendas is None or df_haciendas.empty:
                st.info("No hay haciendas empacadoras activas.")
                return

            loc_opts = {
                f"[{r_hac['codigo']}] {r_hac['nombre']} ({r_hac['compania']})": int(r_hac["id"])
                for _, r_hac in df_haciendas.iterrows()
            }
            sel_loc_label = st.selectbox(
                "Localidad / Hacienda Empacadora:",
                list(loc_opts.keys()),
                key="sel_loc_sync_chk",
            )
            loc_id_sel = loc_opts[sel_loc_label]
            df_devs_loc = df_pull[df_pull["empacadora_id"] == loc_id_sel]

            if df_devs_loc.empty:
                st.info("Esta localidad no tiene biométricos con IP configurada.")
            else:
                sns_marcados = []
                for idx_d, r_d in df_devs_loc.iterrows():
                    sn_d = str(r_d["sn"]).strip()
                    chk_val = st.checkbox(
                        f"{r_d['nombre']} — {_norm_area(r_d['area_fisica'])} | {r_d['ip_address']}:{r_d['port']} ({sn_d})",
                        value=True,
                        key=f"chk_sync_loc_{loc_id_sel}_{sn_d}_{idx_d}",
                    )
                    if chk_val:
                        sns_marcados.append(sn_d)

                solo_cedulas_loc = st.checkbox(
                    "Ignorar IDs cortos de prueba y sincronizar automáticamente solo cédulas reales",
                    value=True,
                    key=f"chk_solo_ced_loc_{loc_id_sel}",
                )

                if st.button(
                    "📥 Descargar Biométricos Marcados de Esta Hacienda",
                    type="primary",
                    key=f"btn_sync_loc_{loc_id_sel}",
                ):
                    if not sns_marcados:
                        st.warning("Marque al menos un biométrico con el checkbox para descargar.")
                    else:
                        try:
                            with st.spinner(f"Descargando {len(sns_marcados)} biométrico(s) de la localidad..."):
                                rep = sincronizar_dispositivos_seleccionados(
                                    sns_seleccionados=sns_marcados,
                                    solo_cedulas_reales=solo_cedulas_loc,
                                )

                            c1, c2, c3, c4 = st.columns(4)
                            c1.metric("Biométricos OK", f"{rep['dispositivos_ok']} / {rep['total_dispositivos']}")
                            c2.metric("Colaboradores Nuevos", rep["empleados_nuevos"])
                            c3.metric("Permisos Área/Hac. Nuevos", rep["permisos_agregados"])
                            c4.metric("Marcaciones Nuevas", rep["marcaciones_nuevas"])

                            if rep["ids_cortos_omitidos"] > 0:
                                st.info(f"Se omitieron {rep['ids_cortos_omitidos']} registros con IDs cortos antiguos.")

                            if rep["detalle_dispositivos"]:
                                st.dataframe(pd.DataFrame(rep["detalle_dispositivos"]), use_container_width=True, hide_index=True)
                        except Exception as ex_loc:
                            st.error(f"Error al descargar los biométricos seleccionados: {ex_loc}")

        elif subopcion_activa == "Marcaciones de un Reloj":
            _titulo_con_ayuda(
                "📥 Descargar Marcaciones de un Reloj",
                "Descarga marcaciones del reloj hacia PostgreSQL (y permite exportar CSV opcional o limpiar memoria del reloj cuando ya estén guardadas en BD).",
            )

            sel_desc_label = st.selectbox(
                "Seleccione el Reloj Biométrico objetivo:",
                list(pull_dict.keys()),
                key="sel_reloj_descarga",
            )
            sn_target, ip_target, port_target, _, _, _ = pull_dict[sel_desc_label]

            if st.button(
                "🚀 Descargar Marcaciones Ahora",
                type="primary",
                key="btn_descargar_marc_main",
            ):
                try:
                    from zk import ZK

                    with st.spinner(f"Conectando al reloj en {ip_target}:{port_target}..."):
                        zk = ZK(ip_target, port=port_target, timeout=5)
                        conn_zk = zk.connect()
                        try:
                            attendance = conn_zk.get_attendance()
                        finally:
                            conn_zk.disconnect()

                    if attendance:
                        nuevos_count = 0
                        conn_db = get_conn()
                        cur_db = conn_db.cursor()
                        try:
                            for att in attendance:
                                pin_emp = _normalizar_pin_zk(str(att.user_id))
                                f_hora = att.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                                status = int(att.status) if hasattr(att, "status") else 1
                                try:
                                    cur_db.execute(
                                        """
                                        INSERT INTO marcaciones (pin_empleado, fecha_hora, sn_dispositivo, estado_verificacion)
                                        VALUES (%s, %s, %s, %s)
                                        ON CONFLICT ON CONSTRAINT uq_marcacion_unica DO NOTHING;
                                        """,
                                        (pin_emp, f_hora, sn_target, status),
                                    )
                                    if cur_db.rowcount > 0:
                                        nuevos_count += 1
                                except Exception:
                                    conn_db.rollback()
                            conn_db.commit()
                        finally:
                            cur_db.close()
                            conn_db.close()
                        st.success(f"¡Descarga exitosa! Se guardaron {nuevos_count} marcaciones nuevas en PostgreSQL.")
                    else:
                        st.info("El reloj respondió, pero no devolvió registros nuevos.")
                except Exception as ex:
                    st.error(f"Error al conectar con el reloj: {ex}")

            st.divider()
            st.caption("Opcional: exportar CSV desde PostgreSQL o limpiar memoria del reloj tras descargar a la base de datos.")
            df_resp = obtener_reporte_marcaciones_respaldo(sn_target)
            c_exp, c_clr = st.columns([1.4, 1.6])
            with c_exp:
                if not df_resp.empty:
                    st.download_button(
                        label=f"⬇️ Exportar CSV ({len(df_resp)} reg.)",
                        data=df_resp.to_csv(index=False).encode("utf-8-sig"),
                        file_name=f"marcaciones_{sn_target}_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                        mime="text/csv",
                        use_container_width=True,
                        key=f"btn_dl_respaldo_{sn_target}",
                    )
            with c_clr:
                if st.button(
                    "🧹 Limpiar Memoria del Reloj",
                    use_container_width=True,
                    key=f"btn_clear_att_{sn_target}",
                ):
                    from zk import ZK

                    try:
                        zk_c = ZK(ip_target, port=port_target, timeout=6)
                        conn_c = zk_c.connect()
                        try:
                            conn_c.clear_attendance()
                        finally:
                            conn_c.disconnect()
                        st.success(f"Memoria de marcaciones limpiada en `{sn_target}`.")
                    except Exception as ex_c:
                        st.error(f"No se pudo limpiar la memoria del reloj: {ex_c}")

        elif subopcion_activa == "Colaboradores del Reloj":
            _render_colaboradores_del_reloj_tabla(pull_dict)

    # =========================================================================
    # FLUJO: SUBIR (Servidor BD -> Biométrico)
    # =========================================================================
    else:
        if subopcion_activa == "Por Área":
            _titulo_con_ayuda(
                "📤 Subir Colaboradores por Área ← Servidor BD",
                "Envía los colaboradores activos autorizados para la sucursal y área elegida hacia todos los biométricos de esa área.",
            )

            if df_haciendas is None or df_haciendas.empty:
                st.info("No hay haciendas empacadoras activas.")
                return

            loc_area_opts = {
                f"[{r_hac['codigo']}] {r_hac['nombre']} ({r_hac['compania']})": int(r_hac["id"])
                for _, r_hac in df_haciendas.iterrows()
            }

            c_loc_s, c_area_s = st.columns([2.2, 1.4])
            with c_loc_s:
                sel_loc_area = st.selectbox(
                    "Sucursal / Empacadora:",
                    list(loc_area_opts.keys()),
                    key="sel_loc_sub_area",
                )
            hac_area_id = loc_area_opts[sel_loc_area]
            areas_disp = _cargar_areas_sucursal_bd(hac_area_id)

            if not areas_disp:
                st.info("Esta sucursal no tiene áreas registradas aún.")
            else:
                with c_area_s:
                    area_sel_sync = st.selectbox(
                        "Área Física:",
                        areas_disp,
                        key="sel_area_sub_area",
                    )

                relojes_area = df_pull[
                    (df_pull["empacadora_id"] == hac_area_id)
                    & (df_pull["area_fisica"].apply(_norm_area) == _norm_area(area_sel_sync))
                ]
                st.caption(f"Biométricos en **{area_sel_sync}**: {len(relojes_area)} reloj(es) con IP configurada.")

                inc_tpl_area = st.checkbox(
                    "Incluir envío de plantillas biométricas según firmware registrado",
                    value=True,
                    key="chk_tpl_sub_area",
                )

                if st.button(
                    "📤 Subir Área ← Servidor",
                    type="primary",
                    use_container_width=True,
                    key="btn_enviar_area_lote",
                ):
                    with st.spinner(f"Subiendo colaboradores autorizados al área {area_sel_sync}..."):
                        rep_e = sincronizar_area_biometricos(
                            empacadora_id=hac_area_id,
                            area_fisica=area_sel_sync,
                            accion="enviar",
                            incluir_plantillas=inc_tpl_area,
                        )
                    total_tpl_env = sum(int(x.get("plantillas_enviadas", 0) or 0) for x in (rep_e.get("detalle") or []))
                    st.success(
                        f"Subida a **{area_sel_sync}**: {rep_e['dispositivos_ok']}/{rep_e['total_dispositivos']} reloj(es) OK · "
                        f"{rep_e['empleados_autorizados']} colaborador(es) autorizado(s) · "
                        f"{total_tpl_env} plantilla(s)."
                    )
                    if rep_e["detalle"]:
                        st.dataframe(pd.DataFrame(rep_e["detalle"]), use_container_width=True, hide_index=True)

        elif subopcion_activa == "Por Colaborador":
            _titulo_con_ayuda(
                "📤 Subir Colaborador Específico a Sus Biométricos Autorizados",
                "Escriba la cédula, PIN o nombre para filtrar y súbalo a todos los relojes biométricos que coincidan con sus permisos de Hacienda y Área.",
            )

            df_emps_activos = _run_query(
                """
                SELECT e.pin, e.nombres,
                       STRING_AGG(DISTINCT CONCAT('[', emp.codigo, '] ', emp.nombre, ' (', UPPER(TRIM(eh.area_autorizada)), ')'), ', ') AS permisos
                FROM empleados e
                JOIN empleado_haciendas eh ON TRIM(e.pin) = TRIM(eh.pin_empleado)
                JOIN empacadoras emp ON eh.empacadora_id = emp.id
                WHERE e.activo = TRUE
                GROUP BY e.pin, e.nombres
                ORDER BY e.nombres ASC;
                """,
                fetch=True,
            )

            if df_emps_activos.empty:
                st.info("No hay colaboradores activos con permisos Hacienda + Área asignados.")
            else:
                c_busq_f, c_sel_f = st.columns([1.45, 2.55])
                with c_busq_f:
                    filtro_emp_txt = st.text_input(
                        "Buscar (Cédula, PIN o Nombre):",
                        value="",
                        placeholder="Escriba cédula, PIN o nombre...",
                        key="txt_filtro_emp_sync_unificado",
                    ).strip()

                df_emp_filtrado = df_emps_activos.copy()
                if filtro_emp_txt:
                    q_low = filtro_emp_txt.lower()
                    q_norm = _normalizar_pin_zk(filtro_emp_txt).lower()
                    df_emp_filtrado = df_emp_filtrado[
                        df_emp_filtrado["pin"].astype(str).str.lower().str.contains(q_low, na=False)
                        | df_emp_filtrado["pin"].astype(str).apply(_normalizar_pin_zk).str.lower().str.contains(q_norm, na=False)
                        | df_emp_filtrado["nombres"].astype(str).str.lower().str.contains(q_low, na=False)
                    ]

                if df_emp_filtrado.empty:
                    st.warning("No se encontró ningún colaborador activo con ese criterio de búsqueda.")
                else:
                    emp_sync_map = {
                        f"[{r['pin']}] {r['nombres']} -> {r['permisos']}": (str(r["pin"]), str(r["nombres"]))
                        for _, r in df_emp_filtrado.iterrows()
                    }
                    with c_sel_f:
                        sel_emp_sync = st.selectbox(
                            "Seleccione el colaborador a subir:",
                            list(emp_sync_map.keys()),
                            key="sel_emp_sync_main",
                        )
                    pin_sync, nom_sync = emp_sync_map[sel_emp_sync]

                    df_relojes_emp = _run_query(
                        """
                        SELECT DISTINCT d.sn, d.nombre, d.ip_address, d.port, UPPER(TRIM(d.rol)) AS area_fisica,
                                        emp.codigo AS cod_emp, emp.nombre AS emp_nombre
                        FROM empleado_haciendas eh
                        JOIN dispositivos d
                          ON d.empacadora_id = eh.empacadora_id
                         AND UPPER(TRIM(d.rol)) = UPPER(TRIM(eh.area_autorizada))
                        JOIN empacadoras emp ON d.empacadora_id = emp.id
                        WHERE TRIM(eh.pin_empleado) = TRIM(%s)
                          AND d.ip_address IS NOT NULL
                          AND TRIM(d.ip_address) <> '';
                        """,
                        (pin_sync,),
                        fetch=True,
                    )

                    if df_relojes_emp.empty:
                        st.warning("Este colaborador no tiene relojes biométricos con IP configurada en sus áreas autorizadas.")
                    else:
                        if st.button(
                            "📡 Subir Colaborador en Todos Sus Biométricos",
                            type="primary",
                            key="btn_sync_emp_todos",
                        ):
                            uno_df = pd.DataFrame([{"pin": pin_sync, "nombres": nom_sync}])
                            with st.spinner(f"Subiendo a {nom_sync} en {len(df_relojes_emp)} biométrico(s)..."):
                                ok_relojes, falla_relojes = _enviar_a_multiples_relojes_paralelo(
                                    df_relojes_emp.to_dict("records"),
                                    uno_df,
                                )

                            for ok_lbl in ok_relojes:
                                st.success(f"Subido en **{ok_lbl}**")
                            for fl_lbl in falla_relojes:
                                st.error(f"Error en **{fl_lbl}**")

        elif subopcion_activa == "Colaboradores a un Reloj":
            sel_env_label = st.selectbox(
                "Seleccione el Reloj Biométrico objetivo:",
                list(pull_dict.keys()),
                key="sel_reloj_envio",
            )
            _, ip_target, port_target, hac_id_target, area_fisica_target, _ = pull_dict[sel_env_label]

            df_emps_reloj = _run_query(
                """
                SELECT DISTINCT e.pin, e.nombres
                FROM empleados e
                JOIN empleado_haciendas eh ON TRIM(e.pin) = TRIM(eh.pin_empleado)
                WHERE eh.empacadora_id = %s
                  AND UPPER(TRIM(eh.area_autorizada)) = %s
                  AND e.activo = TRUE
                ORDER BY e.nombres ASC;
                """,
                (hac_id_target, area_fisica_target),
                fetch=True,
            )

            _titulo_con_ayuda(
                f"📤 Subir Colaboradores ({len(df_emps_reloj)} en {area_fisica_target})",
                f"Sube al biométrico objetivo los colaboradores activos autorizados para esta hacienda y el área {area_fisica_target}.",
            )

            inc_tpl_reloj = st.checkbox(
                "Incluir plantillas biométricas (huellas/rostros) registradas en BD",
                value=True,
                key="chk_tpl_sub_reloj",
            )

            if st.button(
                "👥 Subir Colaboradores al Biométrico",
                type="secondary",
                key="btn_enviar_emps_main",
            ):
                if df_emps_reloj.empty:
                    st.warning(f"No hay colaboradores activos autorizados para esta hacienda y el área '{area_fisica_target}'.")
                else:
                    try:
                        with st.spinner(f"Subiendo {len(df_emps_reloj)} colaborador(es) al reloj {ip_target}:{port_target}..."):
                            if inc_tpl_reloj:
                                rep_r = sincronizar_area_biometricos(
                                    empacadora_id=hac_id_target,
                                    area_fisica=area_fisica_target,
                                    accion="enviar",
                                    incluir_plantillas=True,
                                )
                                total_tpl_r = sum(int(x.get("plantillas_enviadas", 0) or 0) for x in (rep_r.get("detalle") or []))
                                st.success(
                                    f"¡Subida completa! {rep_r['dispositivos_ok']}/{rep_r['total_dispositivos']} reloj(es) OK · "
                                    f"{rep_r['empleados_autorizados']} colaborador(es) · {total_tpl_r} plantilla(s)."
                                )
                            else:
                                enviados, errores = enviar_colaboradores_a_reloj(ip_target, port_target, df_emps_reloj)
                                if errores:
                                    st.warning(f"Se subieron {enviados} colaborador(es) con {len(errores)} incidencia(s): {' | '.join(errores[:5])}")
                                else:
                                    st.success(f"¡Subida completa! Se grabaron {enviados} colaborador(es) en el biométrico.")
                    except Exception as ex:
                        st.error(f"Error al conectar con el dispositivo: {ex}")