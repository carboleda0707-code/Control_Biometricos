# -*- coding: utf-8 -*-
from datetime import date, datetime, time, timedelta
import io
import math
from pathlib import Path
import sys
import pandas as pd
import streamlit as st

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from db import get_conn
from views.excedente_he import render_excedente_he
from views.horarios import duracion_programada_horario

PAGE_SIZE = 20


def _fragmento_o_funcion(func):
    frag = getattr(st, "fragment", None)
    return frag(func) if callable(frag) else func


def _run_query(sql: str, params=None, fetch: bool = False):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(sql, params or ())
        if fetch:
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = cur.fetchall()
            conn.commit()
            return pd.DataFrame(rows, columns=cols)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def _canon_pin(p: str) -> str:
    s = str(p or "").strip()
    return s.lstrip("0") or "0" if s.isdigit() else s


def _texto_limpio(val, defecto: str = "-") -> str:
    if val is None:
        return defecto
    if isinstance(val, (list, tuple, set, dict)):
        txt = ", ".join(str(x).strip() for x in (val.values() if isinstance(val, dict) else val) if str(x).strip())
        return txt or defecto
    try:
        if pd.isna(val):
            return defecto
    except Exception:
        pass
    txt = str(val).strip()
    if not txt or txt.lower() in ("nan", "none", "null"):
        return defecto
    return txt


def _a_time(val) -> time | None:
    if val is None:
        return None
    if isinstance(val, time):
        return val
    if isinstance(val, datetime):
        return val.time()
    try:
        if pd.isna(val):
            return None
    except Exception:
        pass
    try:
        return pd.to_datetime(str(val)).time()
    except Exception:
        return None


def _a_date_seguro(val) -> date | None:
    if val is None:
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()
    try:
        if pd.isna(val):
            return None
    except Exception:
        pass
    try:
        return pd.to_datetime(val).date()
    except Exception:
        return None


def _a_int_seguro(val) -> int | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        return int(val)
    except Exception:
        return None


def _a_float_seguro(val, defecto: float) -> float:
    if val is None:
        return defecto
    try:
        if pd.isna(val):
            return defecto
        return float(val)
    except Exception:
        return defecto


def _a_bool_seguro(val, defecto: bool) -> bool:
    if val is None:
        return defecto
    if isinstance(val, bool):
        return val
    try:
        if pd.isna(val):
            return defecto
    except Exception:
        pass
    return str(val).strip().lower() in ("1", "true", "yes", "si", "sí", "on")


def _seleccionar_horario_para_fecha(horarios_turno: list[dict], f_dia: date) -> dict | None:
    if not horarios_turno:
        return None
    iso_dow = str(f_dia.isoweekday())
    for hr in horarios_turno:
        dias_raw = str(hr.get("dias_semana") or "")
        dias_set = {d.strip() for d in dias_raw.split(",") if d.strip()}
        if iso_dow in dias_set:
            return hr
    return horarios_turno[0]


def _ajustar_marcaciones_con_tolerancia_y_receso(
    marcas_dt: list[datetime],
    hr_sel: dict | None,
    g_ent_min: int,
    g_sal_min: int,
    desc_regla_def: bool,
) -> tuple[float, str, datetime | None, datetime | None]:
    if not marcas_dt:
        return 0.0, "Sin marcas", None, None

    marcas_ord = sorted(marcas_dt)
    t_primera = marcas_ord[0]

    if len(marcas_ord) == 1:
        cruza_mn = bool(hr_sel is not None and hr_sel.get("cruza_medianoche"))
        if cruza_mn:
            return 0.0, "Pendiente salida (turno nocturno)", t_primera, None
        return 0.0, "Marcación incompleta (1 registro)", t_primera, None

    t_ultima = marcas_ord[-1]
    t_ent_efectiva = t_primera
    t_sal_efectiva = t_ultima

    if hr_sel is not None:
        h_ent_prog = _a_time(hr_sel.get("hora_entrada"))
        h_sal_prog = _a_time(hr_sel.get("hora_salida"))
        cruza_mn = bool(hr_sel.get("cruza_medianoche"))

        if h_ent_prog is not None:
            dt_ent_prog = datetime.combine(t_primera.date(), h_ent_prog)
            limite_gracia_ent = dt_ent_prog + timedelta(minutes=max(0, int(g_ent_min)))
            if dt_ent_prog <= t_primera <= limite_gracia_ent:
                t_ent_efectiva = dt_ent_prog

        if h_sal_prog is not None:
            fecha_sal_base = t_ultima.date()
            if cruza_mn and fecha_sal_base == t_primera.date() and h_sal_prog < (h_ent_prog or h_sal_prog):
                fecha_sal_base = t_primera.date() + timedelta(days=1)
            dt_sal_prog = datetime.combine(fecha_sal_base, h_sal_prog)
            limite_gracia_sal = dt_sal_prog + timedelta(minutes=max(0, int(g_sal_min)))
            if dt_sal_prog <= t_ultima <= limite_gracia_sal:
                t_sal_efectiva = dt_sal_prog

    if t_sal_efectiva <= t_ent_efectiva:
        return 0.0, "Revisar secuencia entrada/salida", t_primera, t_ultima

    minutos_brutos = (t_sal_efectiva - t_ent_efectiva).total_seconds() / 60.0

    if hr_sel is not None and hr_sel.get("descontar_receso") is not None:
        desc_receso = _a_bool_seguro(hr_sel.get("descontar_receso"), desc_regla_def)
    else:
        desc_receso = bool(desc_regla_def)

    rec_min = int(_a_float_seguro(hr_sel.get("receso_minutos"), 0.0)) if hr_sel is not None else 0
    rec_min = max(0, rec_min)

    if desc_receso and rec_min > 0 and minutos_brutos > rec_min:
        minutos_netos = minutos_brutos - rec_min
    else:
        minutos_netos = minutos_brutos

    return round(max(0.0, minutos_netos / 60.0), 2), "OK", t_primera, t_ultima


def _clave_quincena(f_dia: date) -> str:
    tramo = "Q1" if f_dia.day <= 15 else "Q2"
    return f"{f_dia.year}-{f_dia.month:02d}-{tramo}"


def _clave_mes(f_dia: date) -> str:
    return f"{f_dia.year}-{f_dia.month:02d}"


def _df_a_excel_bytes(df: pd.DataFrame, sheet_name: str = "Reporte") -> tuple[bytes, str]:
    hoja = (sheet_name or "Reporte")[:31]
    try:
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name=hoja)
        return output.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    except Exception:
        csv_bytes = df.to_csv(index=False).encode("utf-8-sig")
        return csv_bytes, "text/csv"


def _construir_df_detallado_export(df_calc: pd.DataFrame) -> pd.DataFrame:
    filas = []
    for _, grp in df_calc.groupby(["pin", "colaborador"], sort=False, dropna=False):
        grp_ord = grp.sort_values("fecha")
        colab_v = _texto_limpio(grp_ord["colaborador"].iloc[0], "Sin nombre")
        ced_v = _texto_limpio(grp_ord["cedula"].iloc[0], "-")
        dep_v = _texto_limpio(grp_ord["departamento"].iloc[0], "-")
        car_v = _texto_limpio(grp_ord["cargo"].iloc[0], "-")
        esq_v = ", ".join(dict.fromkeys(_texto_limpio(x, "") for x in grp_ord["esquema"] if _texto_limpio(x, ""))) or "-"

        tot_ord = round(float(grp_ord["horas_ordinarias"].sum()), 2)
        tot_he_real = round(float(grp_ord["horas_extras_reales"].sum()), 2)
        tot_he_rango = round(float(grp_ord["horas_extras_calculadas"].sum()), 2)
        tot_he_exc = round(float(grp_ord["horas_extras_excedentes"].sum()), 2)

        for r in grp_ord.itertuples(index=False):
            filas.append({
                "Nombre": colab_v,
                "Cédula": ced_v,
                "Departamento": dep_v,
                "Cargo": car_v,
                "Esquema": esq_v,
                "Fecha": str(getattr(r, "fecha")),
                "Primera marca": _texto_limpio(getattr(r, "primera_marca", ""), ""),
                "Última marca": _texto_limpio(getattr(r, "ultima_marca", ""), ""),
                "H. programadas": round(_a_float_seguro(getattr(r, "horas_programadas", 0.0), 0.0), 2),
                "H. trabajadas": round(_a_float_seguro(getattr(r, "horas_trabajadas", 0.0), 0.0), 2),
                "H. ordinarias": round(_a_float_seguro(getattr(r, "horas_ordinarias", 0.0), 0.0), 2),
                "H. extras reales": round(_a_float_seguro(getattr(r, "horas_extras_reales", 0.0), 0.0), 2),
                "H. extras en rango": round(_a_float_seguro(getattr(r, "horas_extras_calculadas", 0.0), 0.0), 2),
                "Excedente": round(_a_float_seguro(getattr(r, "horas_extras_excedentes", 0.0), 0.0), 2),
                "Estado RR. HH.": _texto_limpio(getattr(r, "estado_rrhh", ""), ""),
                "Justificación": _texto_limpio(getattr(r, "justificacion_hora_extras", ""), ""),
            })

        filas.append({
            "Nombre": colab_v,
            "Cédula": ced_v,
            "Departamento": dep_v,
            "Cargo": car_v,
            "Esquema": esq_v,
            "Fecha": f"TOTAL {colab_v}",
            "Primera marca": "",
            "Última marca": "",
            "H. programadas": "",
            "H. trabajadas": "",
            "H. ordinarias": tot_ord,
            "H. extras reales": tot_he_real,
            "H. extras en rango": tot_he_rango,
            "Excedente": tot_he_exc,
            "Estado RR. HH.": "",
            "Justificación": "",
        })

    return pd.DataFrame(filas)


def _boton_descarga_excel(df: pd.DataFrame, nombre_base: str, hoja: str, key_btn: str):
    if df is None or df.empty:
        return
    data_bytes, mime_type = _df_a_excel_bytes(df, sheet_name=hoja)
    ext = "xlsx" if mime_type.endswith("spreadsheetml.sheet") else "csv"
    st.download_button(
        label="📥 Descargar a Excel",
        data=data_bytes,
        file_name=f"{nombre_base}.{ext}",
        mime=mime_type,
        key=key_btn,
    )


def _render_paginacion_df(df: pd.DataFrame, state_key: str, page_size: int = PAGE_SIZE):
    total = len(df)
    if total == 0:
        return
    total_pages = max(1, math.ceil(total / page_size))
    page = max(1, min(int(st.session_state.get(state_key, 1)), total_pages))
    st.session_state[state_key] = page

    ini = (page - 1) * page_size
    fin = ini + page_size
    st.dataframe(df.iloc[ini:fin], use_container_width=True, hide_index=True)

    c_prev, c_info, c_next, _ = st.columns([0.5, 2.0, 0.5, 3.0])
    with c_prev:
        if st.button("◀", key=f"{state_key}_prev", disabled=(page <= 1), use_container_width=True):
            st.session_state[state_key] = page - 1
            st.rerun(scope="fragment") if hasattr(st, "rerun") else None
    with c_info:
        st.markdown(
            f"<div style='padding-top:6px; font-size:0.82rem; color:#475569;'>"
            f"{ini + 1}–{min(fin, total)} / {total} | Página {page}/{total_pages}</div>",
            unsafe_allow_html=True,
        )
    with c_next:
        if st.button("▶", key=f"{state_key}_next", disabled=(page >= total_pages), use_container_width=True):
            st.session_state[state_key] = page + 1
            st.rerun(scope="fragment") if hasattr(st, "rerun") else None


def _preparar_indices_asignaciones(
    df_asig: pd.DataFrame,
    horarios_por_turno: dict[int, list[dict]],
    horarios_por_id: dict[int, dict],
    base_defaults: dict,
) -> tuple[dict[str, list], dict[int, list], dict[int, list]]:
    """Pre-indexa asignaciones por PIN, cargo_id y departamento_id una sola vez."""
    por_pin: dict[str, list] = {}
    por_cargo: dict[int, list] = {}
    por_depto: dict[int, list] = {}

    if df_asig is None or df_asig.empty:
        return por_pin, por_cargo, por_depto

    for r in df_asig.to_dict(orient="records"):
        ambito = str(r.get("ambito") or "").strip().upper()
        v_desde = _a_date_seguro(r.get("vigente_desde"))
        v_hasta = _a_date_seguro(r.get("vigente_hasta"))
        prio_num = _a_int_seguro(r.get("prioridad"))
        if prio_num is None:
            prio_num = 10
        asig_id_num = _a_int_seguro(r.get("id")) or 0

        t_id = _a_int_seguro(r.get("turno_id"))
        h_id = _a_int_seguro(r.get("horario_id"))

        reg_id_val = _a_int_seguro(r.get("regla_id"))
        if reg_id_val is None:
            reg_id_val = base_defaults["regla_id"]

        tipo_sem = _a_int_seguro(r.get("tipo_semana"))
        if tipo_sem is None:
            tipo_sem = base_defaults["tipo_semana"]

        h_dia = _a_float_seguro(r.get("horas_diarias"), base_defaults["h_dia"])
        h_sem = _a_float_seguro(r.get("horas_semanales"), base_defaults["h_sem"])
        g_ent = _a_int_seguro(r.get("tolerancia_entrada_min"))
        if g_ent is None:
            g_ent = base_defaults["g_ent"]
        g_sal = _a_int_seguro(r.get("tolerancia_salida_min"))
        if g_sal is None:
            g_sal = base_defaults["g_sal"]

        desc_reg = _a_bool_seguro(r.get("descontar_receso_defecto"), base_defaults["desc_reg"])
        max_d = _a_float_seguro(r.get("max_horas_extras_dia"), base_defaults["max_d"])
        max_s = _a_float_seguro(r.get("max_horas_extras_sem"), base_defaults["max_s"])
        max_q = _a_float_seguro(r.get("max_horas_extras_qui"), base_defaults["max_q"])
        max_m = _a_float_seguro(r.get("max_horas_extras_mes"), base_defaults["max_m"])
        nom_esq_base = r.get("turno_nombre") or r.get("regla_nombre") or base_defaults["label"]

        item_prep = {
            "v_desde": v_desde,
            "v_hasta": v_hasta,
            "prio_num": prio_num,
            "asig_id_num": asig_id_num,
            "t_id": t_id,
            "h_id": h_id,
            "reg_id_val": reg_id_val,
            "tipo_sem": tipo_sem,
            "h_dia": h_dia,
            "h_sem": h_sem,
            "g_ent": g_ent,
            "g_sal": g_sal,
            "desc_reg": desc_reg,
            "max_d": max_d,
            "max_s": max_s,
            "max_q": max_q,
            "max_m": max_m,
            "nom_esq_base": nom_esq_base,
        }

        if ambito == "EMPLEADO":
            cpin = _canon_pin(r.get("pin_empleado"))
            if cpin:
                por_pin.setdefault(cpin, []).append(((1, prio_num, asig_id_num), item_prep))
        elif ambito == "CARGO":
            cid = _a_int_seguro(r.get("cargo_id"))
            if cid is not None:
                por_cargo.setdefault(cid, []).append(((2, prio_num, asig_id_num), item_prep))
        elif ambito == "DEPARTAMENTO":
            did = _a_int_seguro(r.get("departamento_id"))
            if did is not None:
                por_depto.setdefault(did, []).append(((3, prio_num, asig_id_num), item_prep))

    for bucket in (por_pin, por_cargo, por_depto):
        for k in bucket:
            bucket[k].sort(key=lambda x: x[0])

    return por_pin, por_cargo, por_depto


def calcular_horas_extras_con_topes(
    fecha_ini: date,
    fecha_fin: date,
    empacadora_id: int | None = None,
    departamento_id: int | None = None,
    pin_filtro: str = "",
) -> pd.DataFrame:
    """
    Calcula horas ordinarias y horas extras aplicando topes diarios, semanales,
    quincenales y mensuales. Calcula al tope permitido y marca cualquier excedente
    como PENDIENTE_REVISION_RRHH para constancia de conversación y justificación.
    """
    f_busq_ini = fecha_ini - timedelta(days=1)
    f_busq_fin = fecha_fin + timedelta(days=1)

    df_marc = _run_query(
        """
        SELECT DISTINCT pin_empleado, fecha_hora
        FROM marcaciones
        WHERE fecha_hora >= (%s::date)::timestamp
          AND fecha_hora < ((%s::date + interval '1 day'))::timestamp
        ORDER BY pin_empleado, fecha_hora;
        """,
        (f_busq_ini, f_busq_fin),
        fetch=True,
    )
    if df_marc.empty:
        return pd.DataFrame()

    df_emp = _run_query(
        """
        SELECT DISTINCT ON (e.pin)
               e.pin, e.cedula, e.nombres, e.departamento_id, e.cargo_id, e.empacadora_id,
               d.nombre AS departamento, c.nombre AS cargo, emp.nombre AS hacienda
        FROM empleados e
        LEFT JOIN departamentos d ON e.departamento_id = d.id
        LEFT JOIN cargos c ON e.cargo_id = c.id
        LEFT JOIN empacadoras emp ON e.empacadora_id = emp.id
        ORDER BY e.pin, e.activo DESC NULLS LAST, e.id DESC NULLS LAST;
        """,
        fetch=True,
    )
    df_asig = _run_query(
        """
        SELECT a.*,
               r.nombre AS regla_nombre,
               r.tipo_semana,
               r.horas_diarias,
               r.horas_semanales,
               r.tolerancia_entrada_min,
               r.tolerancia_salida_min,
               r.descontar_receso_defecto,
               r.max_horas_extras_dia,
               r.max_horas_extras_sem,
               r.max_horas_extras_qui,
               r.max_horas_extras_mes,
               t.nombre AS turno_nombre
        FROM rrhh_asignaciones a
        LEFT JOIN rrhh_turnos t ON a.turno_id = t.id
        LEFT JOIN rrhh_reglas_jornada r ON COALESCE(a.regla_id, t.regla_id) = r.id
        WHERE a.activo = TRUE;
        """,
        fetch=True,
    )
    df_reg_base = _run_query(
        """
        SELECT id, nombre, tipo_semana, horas_diarias, horas_semanales,
               tolerancia_entrada_min, tolerancia_salida_min, descontar_receso_defecto,
               max_horas_extras_dia, max_horas_extras_sem, max_horas_extras_qui, max_horas_extras_mes
        FROM rrhh_reglas_jornada
        WHERE activo = TRUE
        ORDER BY id ASC
        LIMIT 1;
        """,
        fetch=True,
    )
    df_th = _run_query(
        """
        SELECT th.turno_id, th.orden, h.*
        FROM rrhh_turno_horarios th
        JOIN rrhh_horarios h ON th.horario_id = h.id
        WHERE h.activo = TRUE
        ORDER BY th.turno_id, th.orden ASC, h.id ASC;
        """,
        fetch=True,
    )
    df_hor_all = _run_query(
        "SELECT * FROM rrhh_horarios WHERE activo = TRUE;",
        fetch=True,
    )

    if not df_reg_base.empty:
        rt = df_reg_base.iloc[0]
        base_regla_id = _a_int_seguro(rt.get("id"))
        base_tipo_sem = _a_int_seguro(rt.get("tipo_semana")) or 5
        base_h_dia = _a_float_seguro(rt.get("horas_diarias"), 8.0)
        base_h_sem = _a_float_seguro(rt.get("horas_semanales"), 40.0)
        base_gracia_ent = _a_int_seguro(rt.get("tolerancia_entrada_min")) or 0
        base_gracia_sal = _a_int_seguro(rt.get("tolerancia_salida_min")) or 0
        base_desc_rec = _a_bool_seguro(rt.get("descontar_receso_defecto"), True)
        base_max_d = _a_float_seguro(rt.get("max_horas_extras_dia"), 4.0)
        base_max_s = _a_float_seguro(rt.get("max_horas_extras_sem"), 12.0)
        base_max_q = _a_float_seguro(rt.get("max_horas_extras_qui"), 24.0)
        base_max_m = _a_float_seguro(rt.get("max_horas_extras_mes"), 48.0)
        base_label = f"{rt['nombre']} ({base_tipo_sem}d / {base_h_sem:g}h)"
    else:
        base_regla_id = None
        base_tipo_sem = 5
        base_h_dia = 8.0
        base_h_sem = 40.0
        base_gracia_ent = 10
        base_gracia_sal = 10
        base_desc_rec = True
        base_max_d = 4.0
        base_max_s = 12.0
        base_max_q = 24.0
        base_max_m = 48.0
        base_label = f"{base_tipo_sem}d / {base_h_sem:g}h"

    base_defaults = {
        "regla_id": base_regla_id,
        "tipo_semana": base_tipo_sem,
        "h_dia": base_h_dia,
        "h_sem": base_h_sem,
        "g_ent": base_gracia_ent,
        "g_sal": base_gracia_sal,
        "desc_reg": base_desc_rec,
        "max_d": base_max_d,
        "max_s": base_max_s,
        "max_q": base_max_q,
        "max_m": base_max_m,
        "label": base_label,
    }

    horarios_por_turno: dict[int, list[dict]] = {}
    if not df_th.empty:
        for r_th in df_th.to_dict(orient="records"):
            tid = _a_int_seguro(r_th.get("turno_id"))
            if tid is not None:
                horarios_por_turno.setdefault(tid, []).append(r_th)

    horarios_por_id: dict[int, dict] = {}
    if not df_hor_all.empty:
        for r_h in df_hor_all.to_dict(orient="records"):
            hid = _a_int_seguro(r_h.get("id"))
            if hid is not None:
                horarios_por_id[hid] = r_h

    emp_por_canon: dict[str, dict] = {}
    if not df_emp.empty:
        for er in df_emp.to_dict(orient="records"):
            emp_por_canon[_canon_pin(er.get("pin"))] = er

    asig_por_pin, asig_por_cargo, asig_por_depto = _preparar_indices_asignaciones(
        df_asig, horarios_por_turno, horarios_por_id, base_defaults
    )
    cache_esquema: dict[tuple[str, int | None, int | None, date], tuple] = {}

    def _resolver_esquema(canon_p: str, dep_e: int | None, car_e: int | None, f_dia: date):
        clave_c = (canon_p, dep_e, car_e, f_dia)
        if clave_c in cache_esquema:
            return cache_esquema[clave_c]

        candidatas = []
        for lista_cand in (
            asig_por_pin.get(canon_p, []),
            asig_por_cargo.get(car_e, []) if car_e is not None else [],
            asig_por_depto.get(dep_e, []) if dep_e is not None else [],
        ):
            for orden_k, item in lista_cand:
                if item["v_desde"] and f_dia < item["v_desde"]:
                    continue
                if item["v_hasta"] and f_dia > item["v_hasta"]:
                    continue
                candidatas.append((orden_k, item))

        if candidatas:
            candidatas.sort(key=lambda x: x[0])
            r0 = candidatas[0][1]
            t_id = r0["t_id"]
            h_id = r0["h_id"]
            hr_sel = None
            if t_id is not None:
                hr_sel = _seleccionar_horario_para_fecha(horarios_por_turno.get(t_id, []), f_dia)
            elif h_id is not None and h_id in horarios_por_id:
                hr_sel = horarios_por_id[h_id]

            h_prog = duracion_programada_horario(hr_sel) if hr_sel is not None else r0["h_dia"]
            nom_hr = f" [{hr_sel['codigo']}]" if hr_sel is not None and hr_sel.get("codigo") else ""
            res_tupla = (
                r0["reg_id_val"],
                r0["tipo_sem"],
                r0["h_dia"],
                r0["h_sem"],
                h_prog,
                r0["g_ent"],
                r0["g_sal"],
                r0["desc_reg"],
                r0["max_d"],
                r0["max_s"],
                r0["max_q"],
                r0["max_m"],
                f"{str(r0['nom_esq_base'])}{nom_hr}",
                hr_sel,
            )
            cache_esquema[clave_c] = res_tupla
            return res_tupla

        res_base = (
            base_regla_id,
            base_tipo_sem,
            base_h_dia,
            base_h_sem,
            base_h_dia,
            base_gracia_ent,
            base_gracia_sal,
            base_desc_rec,
            base_max_d,
            base_max_s,
            base_max_q,
            base_max_m,
            base_label,
            None,
        )
        cache_esquema[clave_c] = res_base
        return res_base

    df_marc["dt"] = pd.to_datetime(df_marc["fecha_hora"], errors="coerce")
    df_marc = df_marc.dropna(subset=["dt"])
    df_marc["fecha"] = df_marc["dt"].dt.date
    df_marc["canon"] = df_marc["pin_empleado"].apply(_canon_pin)

    pin_busq_low = pin_filtro.strip().lower()
    pin_busq_canon = _canon_pin(pin_filtro) if pin_filtro.strip() else ""

    diarios = []
    for canon_p, grp_emp in df_marc.groupby("canon", sort=False):
        if canon_p not in emp_por_canon:
            continue
        er = emp_por_canon[canon_p]
        er_hac_id = _a_int_seguro(er.get("empacadora_id"))
        er_dep_id = _a_int_seguro(er.get("departamento_id"))
        er_car_id = _a_int_seguro(er.get("cargo_id"))

        if empacadora_id is not None and er_hac_id != int(empacadora_id):
            continue
        if departamento_id is not None and er_dep_id != int(departamento_id):
            continue
        if pin_busq_low:
            pin_str = str(er.get("pin") or "").lower()
            ced_str = str(er.get("cedula") or "").lower()
            nom_str = str(er.get("nombres") or "").lower()
            coincide = (
                pin_busq_low in pin_str
                or pin_busq_low in ced_str
                or pin_busq_low in nom_str
                or (pin_busq_canon and pin_busq_canon == _canon_pin(pin_str))
                or (pin_busq_canon and pin_busq_canon == _canon_pin(ced_str))
            )
            if not coincide:
                continue

        # Agrupar marcas por fecha una sola vez para este empleado
        marcas_por_fecha: dict[date, list[datetime]] = {}
        for f_d, sub_f in grp_emp.groupby("fecha", sort=True):
            marcas_por_fecha[f_d] = sorted(sub_f["dt"].tolist())

        for f_dia in sorted(marcas_por_fecha.keys()):
            if not (fecha_ini <= f_dia <= fecha_fin):
                continue

            (
                reg_id_val, tipo_sem, h_dia_lim, h_sem_lim, h_prog, g_ent, g_sal, desc_reg,
                max_d, max_s, max_q, max_m, esq_txt, hr_sel
            ) = _resolver_esquema(canon_p, er_dep_id, er_car_id, f_dia)

            marcas_dia = list(marcas_por_fecha[f_dia])
            if hr_sel is not None and bool(hr_sel.get("cruza_medianoche")) and len(marcas_dia) == 1:
                dt_ent = marcas_dia[0]
                limite_noct = dt_ent + timedelta(hours=16)
                candidatas_sig = [
                    dt_s for dt_s in marcas_por_fecha.get(f_dia + timedelta(days=1), [])
                    if dt_ent < dt_s <= limite_noct
                ]
                if candidatas_sig:
                    marcas_dia.append(min(candidatas_sig))

            horas_efectivas, novedad, t_min_dt, t_max_dt = _ajustar_marcaciones_con_tolerancia_y_receso(
                marcas_dt=marcas_dia,
                hr_sel=hr_sel,
                g_ent_min=g_ent,
                g_sal_min=g_sal,
                desc_regla_def=desc_reg,
            )

            diarios.append({
                "pin": _texto_limpio(er.get("pin"), ""),
                "cedula": _texto_limpio(er.get("cedula"), "-"),
                "colaborador": _texto_limpio(er.get("nombres"), "Sin nombre"),
                "hacienda": _texto_limpio(er.get("hacienda"), "-"),
                "departamento": _texto_limpio(er.get("departamento"), "-"),
                "cargo": _texto_limpio(er.get("cargo"), "-"),
                "regla_id": reg_id_val,
                "esquema": _texto_limpio(esq_txt, "-"),
                "fecha": f_dia,
                "semana_iso": f"{f_dia.isocalendar().year}-W{f_dia.isocalendar().week:02d}",
                "quincena": _clave_quincena(f_dia),
                "mes": _clave_mes(f_dia),
                "primera_marca": str(t_min_dt) if t_min_dt else "",
                "ultima_marca": str(t_max_dt) if t_max_dt else "",
                "horas_programadas": h_prog,
                "horas_diarias_regla": h_dia_lim,
                "horas_semanales_regla": h_sem_lim,
                "horas_trabajadas": horas_efectivas,
                "max_he_dia": max_d,
                "max_he_sem": max_s,
                "max_he_qui": max_q,
                "max_he_mes": max_m,
                "novedad": novedad,
            })

    if not diarios:
        return pd.DataFrame()

    df_res = pd.DataFrame(diarios).sort_values(["colaborador", "pin", "fecha"]).reset_index(drop=True)

    horas_ord = []
    he_reales_list = []
    he_calc_tope_list = []
    he_excedentes_list = []
    tope_aplicado_list = []
    motivo_tope_list = []
    estado_rrhh_list = []

    for _, grp_p in df_res.groupby("pin", sort=False, dropna=False):
        acum_ord_sem: dict[str, float] = {}
        acum_he_sem: dict[str, float] = {}
        acum_he_qui: dict[str, float] = {}
        acum_he_mes: dict[str, float] = {}

        for row in grp_p.itertuples(index=False):
            sem_k = str(getattr(row, "semana_iso"))
            qui_k = str(getattr(row, "quincena"))
            mes_k = str(getattr(row, "mes"))

            h_trab = float(getattr(row, "horas_trabajadas"))
            h_prog_val = float(getattr(row, "horas_programadas") or getattr(row, "horas_diarias_regla"))
            h_dia_lim = min(float(getattr(row, "horas_diarias_regla")), h_prog_val)
            h_sem_lim = float(getattr(row, "horas_semanales_regla"))

            max_d = float(getattr(row, "max_he_dia"))
            max_s = float(getattr(row, "max_he_sem"))
            max_q = float(getattr(row, "max_he_qui"))
            max_m = float(getattr(row, "max_he_mes"))

            usado_ord_sem = acum_ord_sem.get(sem_k, 0.0)
            restante_ord_sem = max(0.0, h_sem_lim - usado_ord_sem)
            ord_dia = round(max(0.0, min(h_trab, h_dia_lim, restante_ord_sem)), 2)
            acum_ord_sem[sem_k] = round(usado_ord_sem + ord_dia, 2)

            he_real = round(max(0.0, h_trab - ord_dia), 2)

            usado_he_s = acum_he_sem.get(sem_k, 0.0)
            usado_he_q = acum_he_qui.get(qui_k, 0.0)
            usado_he_m = acum_he_mes.get(mes_k, 0.0)

            disp_d = max(0.0, max_d)
            disp_s = max(0.0, max_s - usado_he_s)
            disp_q = max(0.0, max_q - usado_he_q)
            disp_m = max(0.0, max_m - usado_he_m)

            tope_disp_hoy = round(min(disp_d, disp_s, disp_q, disp_m), 2)
            he_tope = round(min(he_real, tope_disp_hoy), 2)
            excedente = round(max(0.0, he_real - he_tope), 2)

            acum_he_sem[sem_k] = round(usado_he_s + he_tope, 2)
            acum_he_qui[qui_k] = round(usado_he_q + he_tope, 2)
            acum_he_mes[mes_k] = round(usado_he_m + he_tope, 2)

            motivos_exceso = []
            if he_real > 0:
                if he_real > disp_d:
                    motivos_exceso.append(f"Tope diario ({max_d:g}h)")
                if he_real > disp_s:
                    motivos_exceso.append(f"Tope semanal ({max_s:g}h)")
                if he_real > disp_q:
                    motivos_exceso.append(f"Tope quincenal ({max_q:g}h)")
                if he_real > disp_m:
                    motivos_exceso.append(f"Tope mensual ({max_m:g}h)")

            horas_ord.append(ord_dia)
            he_reales_list.append(he_real)
            he_calc_tope_list.append(he_tope)
            he_excedentes_list.append(excedente)
            tope_aplicado_list.append(tope_disp_hoy)
            motivo_tope_list.append(" + ".join(motivos_exceso) if motivos_exceso else "Dentro de tope")
            if excedente > 0:
                estado_rrhh_list.append("PENDIENTE_REVISION_RRHH")
            elif ord_dia <= 0:
                estado_rrhh_list.append("INCONSISTENCIA")
            else:
                estado_rrhh_list.append("APROBADO")

    df_res["horas_ordinarias"] = horas_ord
    df_res["horas_extras_reales"] = he_reales_list
    df_res["horas_extras_calculadas"] = he_calc_tope_list
    df_res["horas_extras_excedentes"] = he_excedentes_list
    df_res["tope_he_aplicado"] = tope_aplicado_list
    df_res["control_tope"] = motivo_tope_list
    df_res["estado_rrhh"] = estado_rrhh_list

    df_guardados = _run_query(
        """
        SELECT pin_empleado, fecha, estado_rrhh, justificacion_hora_extras, revisado_por
        FROM rrhh_calculo_horas_extras
        WHERE fecha BETWEEN %s AND %s;
        """,
        (fecha_ini, fecha_fin),
        fetch=True,
    )
    just_map: dict[tuple[str, date], tuple[str, str]] = {}
    if not df_guardados.empty:
        for rg in df_guardados.to_dict(orient="records"):
            f_g = _a_date_seguro(rg.get("fecha"))
            if f_g is not None:
                just_map[(str(rg.get("pin_empleado") or ""), f_g)] = (
                    _texto_limpio(rg.get("justificacion_hora_extras"), ""),
                    _texto_limpio(rg.get("estado_rrhh"), ""),
                )

    just_col = []
    for idx_r, row in enumerate(df_res.itertuples(index=False)):
        key_fg = (str(getattr(row, "pin")), getattr(row, "fecha"))
        if key_fg in just_map:
            just_txt, est_bd = just_map[key_fg]
            just_col.append(just_txt)
            if est_bd == "REVISADO_RRHH" and float(getattr(row, "horas_extras_excedentes")) > 0:
                df_res.at[idx_r, "estado_rrhh"] = "REVISADO_RRHH"
        else:
            just_col.append("")

    df_res["justificacion_hora_extras"] = just_col
    return df_res


def _construir_reporte_condensado(df_calc: pd.DataFrame) -> pd.DataFrame:
    filas = []
    for _, grp in df_calc.groupby(["pin", "colaborador"], sort=False, dropna=False):
        pin_v = _texto_limpio(grp["pin"].iloc[0], "")
        colab_v = _texto_limpio(grp["colaborador"].iloc[0], "Sin nombre")
        esquemas_txt = ", ".join(dict.fromkeys(_texto_limpio(x, "") for x in grp["esquema"] if _texto_limpio(x, "")))
        haciendas_txt = ", ".join(dict.fromkeys(_texto_limpio(x, "") for x in grp["hacienda"] if _texto_limpio(x, "")))
        deps_txt = ", ".join(dict.fromkeys(_texto_limpio(x, "") for x in grp["departamento"] if _texto_limpio(x, "")))
        cargos_txt = ", ".join(dict.fromkeys(_texto_limpio(x, "") for x in grp["cargo"] if _texto_limpio(x, "")))
        cedulas_txt = ", ".join(
            dict.fromkeys(_texto_limpio(x, "") for x in grp["cedula"] if _texto_limpio(x, "") not in ("", "-"))
        )

        dias_pend = int((grp["estado_rrhh"] == "PENDIENTE_REVISION_RRHH").sum())
        dias_incons = int((grp["estado_rrhh"] == "INCONSISTENCIA").sum())
        filas.append({
            "pin": pin_v,
            "cedula": cedulas_txt or "-",
            "colaborador": colab_v,
            "hacienda": haciendas_txt or "-",
            "departamento": deps_txt or "-",
            "cargo": cargos_txt or "-",
            "esquema": esquemas_txt or "-",
            "dias_trabajados": int(len(grp)),
            "total_horas_programadas": round(float(grp["horas_programadas"].sum()), 2),
            "total_horas_trabajadas": round(float(grp["horas_trabajadas"].sum()), 2),
            "total_horas_diarias_normales": round(float(grp["horas_ordinarias"].sum()), 2),
            "total_horas_extras_reales": round(float(grp["horas_extras_reales"].sum()), 2),
            "total_h_extras_dentro_rango": round(float(grp["horas_extras_calculadas"].sum()), 2),
            "total_horas_extras_excedentes": round(float(grp["horas_extras_excedentes"].sum()), 2),
            "inconsistencias": dias_incons,
            "pendientes_rrhh": dias_pend,
        })
    return pd.DataFrame(filas)


@_fragmento_o_funcion
def _render_reporte_detallado(df_calc: pd.DataFrame):
    grupos = [grp for _, grp in df_calc.groupby(["pin", "colaborador"], sort=False, dropna=False)]
    total_emp = len(grupos)
    per_page = 5
    total_pages = max(1, math.ceil(total_emp / per_page))
    page = max(1, min(int(st.session_state.get("he_det_emp_page", 1)), total_pages))
    st.session_state["he_det_emp_page"] = page

    ini = (page - 1) * per_page
    fin = ini + per_page

    for grp in grupos[ini:fin]:
        grp_ord = grp.sort_values("fecha")
        colab_v = _texto_limpio(grp_ord["colaborador"].iloc[0], "Sin nombre")
        ced_v = _texto_limpio(grp_ord["cedula"].iloc[0], "-")
        dep_v = _texto_limpio(grp_ord["departamento"].iloc[0], "-")
        car_v = _texto_limpio(grp_ord["cargo"].iloc[0], "-")
        esq_v = ", ".join(dict.fromkeys(_texto_limpio(x, "") for x in grp_ord["esquema"] if _texto_limpio(x, ""))) or "-"

        tot_ord = round(float(grp_ord["horas_ordinarias"].sum()), 2)
        tot_he_real = round(float(grp_ord["horas_extras_reales"].sum()), 2)
        tot_he_rango = round(float(grp_ord["horas_extras_calculadas"].sum()), 2)
        tot_he_exc = round(float(grp_ord["horas_extras_excedentes"].sum()), 2)

        with st.container(border=True):
            m1, m2, m3, m4, m5 = st.columns([2.0, 1.2, 1.4, 1.4, 2.2])
            m1.markdown(f"**Nombre:** {colab_v}")
            m2.markdown(f"**Cédula:** {ced_v}")
            m3.markdown(f"**Departamento:** {dep_v}")
            m4.markdown(f"**Cargo:** {car_v}")
            m5.markdown(f"**Esquema:** {esq_v}")

            df_dias_limpio = pd.DataFrame({
                "Fecha": grp_ord["fecha"].astype(str),
                "Primera marca": grp_ord["primera_marca"].apply(lambda x: _texto_limpio(x, "")),
                "Última marca": grp_ord["ultima_marca"].apply(lambda x: _texto_limpio(x, "")),
                "H. programadas": grp_ord["horas_programadas"].round(2),
                "H. trabajadas": grp_ord["horas_trabajadas"].round(2),
                "H. ordinarias": grp_ord["horas_ordinarias"].round(2),
                "H. extras reales": grp_ord["horas_extras_reales"].round(2),
                "H. extras en rango": grp_ord["horas_extras_calculadas"].round(2),
                "Excedente": grp_ord["horas_extras_excedentes"].round(2),
                "Estado RR. HH.": grp_ord["estado_rrhh"].apply(lambda x: _texto_limpio(x, "")),
                "Justificación": grp_ord["justificacion_hora_extras"].apply(lambda x: _texto_limpio(x, "")),
            })
            st.dataframe(df_dias_limpio, use_container_width=True, hide_index=True)

            t1, t2, t3, t4 = st.columns(4)
            t1.markdown(f"**Total H. Diarias Normales:** {tot_ord:.2f}h")
            t2.markdown(f"**Total H. Extras Reales:** {tot_he_real:.2f}h")
            t3.markdown(f"**Total H. Extras en Rango:** {tot_he_rango:.2f}h")
            t4.markdown(f"**Total Excedente:** {tot_he_exc:.2f}h")

    if total_pages > 1:
        c_prev, c_info, c_next, _ = st.columns([0.5, 2.2, 0.5, 3.0])
        with c_prev:
            if st.button("◀", key="he_det_emp_prev", disabled=(page <= 1), use_container_width=True):
                st.session_state["he_det_emp_page"] = page - 1
                st.rerun(scope="fragment") if hasattr(st, "rerun") else None
        with c_info:
            st.markdown(
                f"<div style='padding-top:6px; font-size:0.82rem; color:#475569;'>"
                f"Empleados {ini + 1}–{min(fin, total_emp)} / {total_emp} | Página {page}/{total_pages}</div>",
                unsafe_allow_html=True,
            )
        with c_next:
            if st.button("▶", key="he_det_emp_next", disabled=(page >= total_pages), use_container_width=True):
                st.session_state["he_det_emp_page"] = page + 1
                st.rerun(scope="fragment") if hasattr(st, "rerun") else None


@_fragmento_o_funcion
def _render_tab_paginada_he(
    df: pd.DataFrame,
    titulo: str,
    nombre_base_excel: str,
    hoja_excel: str,
    key_btn_excel: str,
    state_key_page: str,
):
    h_col, d_col = st.columns([4.0, 1.3])
    h_col.markdown(titulo)
    with d_col:
        _boton_descarga_excel(
            df=df,
            nombre_base=nombre_base_excel,
            hoja=hoja_excel,
            key_btn=key_btn_excel,
        )
    _render_paginacion_df(df, state_key=state_key_page, page_size=PAGE_SIZE)


def _persistir_lote_calculo(df_calc: pd.DataFrame, resp_rrhh: str = "RR. HH.") -> int:
    if df_calc is None or df_calc.empty:
        return 0
    conn = get_conn()
    cur = conn.cursor()
    resp_limpio = resp_rrhh.strip() or "RR. HH."
    sql_upsert = """
        INSERT INTO rrhh_calculo_horas_extras (
            pin_empleado, fecha, periodo_tipo, regla_id,
            horas_extras_reales, horas_extras_calculadas, horas_extras_excedentes,
            tope_aplicado, estado_rrhh, justificacion_hora_extras, revisado_por
        )
        VALUES (%s, %s, 'DIARIO', %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (pin_empleado, fecha, periodo_tipo)
        DO UPDATE SET
            regla_id = EXCLUDED.regla_id,
            horas_extras_reales = EXCLUDED.horas_extras_reales,
            horas_extras_calculadas = EXCLUDED.horas_extras_calculadas,
            horas_extras_excedentes = EXCLUDED.horas_extras_excedentes,
            tope_aplicado = EXCLUDED.tope_aplicado,
            estado_rrhh = CASE
                WHEN rrhh_calculo_horas_extras.estado_rrhh = 'REVISADO_RRHH'
                     AND EXCLUDED.horas_extras_excedentes > 0
                THEN 'REVISADO_RRHH'
                ELSE EXCLUDED.estado_rrhh
            END,
            justificacion_hora_extras = CASE
                WHEN COALESCE(TRIM(EXCLUDED.justificacion_hora_extras), '') <> ''
                THEN EXCLUDED.justificacion_hora_extras
                ELSE rrhh_calculo_horas_extras.justificacion_hora_extras
            END,
            revisado_por = COALESCE(EXCLUDED.revisado_por, rrhh_calculo_horas_extras.revisado_por);
    """
    try:
        parametros = []
        for r in df_calc.to_dict(orient="records"):
            parametros.append((
                str(r.get("pin") or ""),
                r.get("fecha"),
                _a_int_seguro(r.get("regla_id")),
                float(r.get("horas_extras_reales") or 0.0),
                float(r.get("horas_extras_calculadas") or 0.0),
                float(r.get("horas_extras_excedentes") or 0.0),
                float(r.get("tope_he_aplicado") or 0.0),
                _texto_limpio(r.get("estado_rrhh"), "APROBADO"),
                _texto_limpio(r.get("justificacion_hora_extras"), ""),
                resp_limpio,
            ))
        if parametros:
            cur.executemany(sql_upsert, parametros)
        conn.commit()
        return len(parametros)
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def render_horas_extras():
    st.subheader("Cálculo de Horas Extras (Al Tope) y Revisión RR. HH.")
    st.caption(
        "Selecciona los filtros y pulsa **Calcular** para procesar jornada ordinaria, horas extras al tope y excedentes pendientes de RR. HH."
    )

    df_hac = _run_query("SELECT id, codigo, nombre FROM empacadoras WHERE activa = TRUE ORDER BY nombre;", fetch=True)
    df_dep_f = _run_query("SELECT id, nombre FROM departamentos WHERE activo = TRUE ORDER BY nombre;", fetch=True)

    f1, f2, f3, f4, f5 = st.columns([1.05, 1.05, 1.35, 1.35, 1.25])
    f_ini = f1.date_input("Desde", value=date.today().replace(day=1), key="he_f_ini")
    f_fin = f2.date_input("Hasta", value=date.today(), key="he_f_fin")

    hac_opts = {"Todas": None}
    if not df_hac.empty:
        for rh in df_hac.to_dict(orient="records"):
            hac_opts[f"[{rh['codigo']}] {rh['nombre']}"] = _a_int_seguro(rh.get("id"))
    hac_sel = f3.selectbox("Hacienda", list(hac_opts.keys()), key="he_hac_sel")

    dep_opts = {"Todos": None}
    if not df_dep_f.empty:
        for rd in df_dep_f.to_dict(orient="records"):
            dep_opts[str(rd["nombre"])] = _a_int_seguro(rd.get("id"))
    dep_sel = f4.selectbox("Departamento", list(dep_opts.keys()), key="he_dep_sel")

    pin_busq = f5.text_input("PIN / Colaborador", key="he_pin_busq").strip()

    b_calc, b_save_lote, _ = st.columns([1.2, 1.6, 3.2])
    btn_calcular = b_calc.button("🧮 Calcular", type="primary", key="btn_he_calcular", use_container_width=True)

    if f_ini > f_fin:
        st.error("La fecha 'Desde' no puede ser mayor que 'Hasta'.")
        return

    filtros_actuales = (f_ini, f_fin, hac_opts[hac_sel], dep_opts[dep_sel], pin_busq)

    if btn_calcular or "he_df_calculado" not in st.session_state:
        with st.spinner("Calculando jornada y topes de horas extras..."):
            st.session_state["he_df_calculado"] = calcular_horas_extras_con_topes(
                fecha_ini=f_ini,
                fecha_fin=f_fin,
                empacadora_id=hac_opts[hac_sel],
                departamento_id=dep_opts[dep_sel],
                pin_filtro=pin_busq,
            )
            st.session_state["he_filtros_calculados"] = filtros_actuales
            st.session_state["he_gen_page"] = 1
            st.session_state["he_cond_page"] = 1
            st.session_state["he_det_emp_page"] = 1

    filtros_activos = st.session_state.get("he_filtros_calculados", filtros_actuales)
    if filtros_activos != filtros_actuales:
        st.info("Los filtros han cambiado. Pulsa **Calcular** para actualizar los resultados con el nuevo criterio.")

    df_calc = st.session_state.get("he_df_calculado", pd.DataFrame())

    with b_save_lote:
        if st.button(
            "💾 Guardar cálculo en BD",
            key="btn_he_guardar_lote",
            disabled=(df_calc is None or df_calc.empty),
            use_container_width=True,
        ):
            total_g = _persistir_lote_calculo(df_calc, resp_rrhh=st.session_state.get("he_resp_rrhh", "RR. HH."))
            st.success(f"Se guardaron/actualizaron {total_g} registro(s) en rrhh_calculo_horas_extras.")
            st.rerun()

    if df_calc is None or df_calc.empty:
        st.info("No hay marcaciones en el rango seleccionado.")
        if pin_busq or hac_opts[hac_sel] is not None:
            st.caption(
                "Sugerencia: si no aparecen marcas para ese PIN/Hacienda en el rango, prueba con **Hacienda = Todas** "
                "y **PIN / Colaborador = vacío** o ajusta el rango de fechas (`Desde` / `Hasta`) y pulsa **Calcular**."
            )
        return

    solo_pendientes = st.checkbox("Mostrar solo colaboradores/días con excedente / pendientes RR. HH.", value=False, key="he_solo_pend")
    df_base_rep = df_calc[df_calc["horas_extras_excedentes"] > 0] if solo_pendientes else df_calc

    if df_base_rep.empty:
        st.info("No hay registros con excedente de horas extras para el filtro actual.")
    else:
        tab_gen, tab_cond, tab_det = st.tabs([
            "📄 Reporte General",
            "📊 Reporte Condensado",
            "📋 Reporte Detallado",
        ])

        with tab_gen:
            _render_tab_paginada_he(
                df=df_base_rep,
                titulo="#### Reporte General (Detalle completo por fila)",
                nombre_base_excel=f"reporte_general_he_{filtros_activos[0]}_{filtros_activos[1]}",
                hoja_excel="Reporte General",
                key_btn_excel="btn_dl_excel_gen",
                state_key_page="he_gen_page",
            )

        with tab_cond:
            df_cond = _construir_reporte_condensado(df_base_rep)
            _render_tab_paginada_he(
                df=df_cond,
                titulo="#### Reporte Condensado (1 fila por empleado con totales)",
                nombre_base_excel=f"reporte_condensado_he_{filtros_activos[0]}_{filtros_activos[1]}",
                hoja_excel="Reporte Condensado",
                key_btn_excel="btn_dl_excel_cond",
                state_key_page="he_cond_page",
            )

        with tab_det:
            h_col, d_col = st.columns([4.0, 1.3])
            h_col.markdown("#### Reporte Detallado (Membrete por Empleado, Detalle Diario y Totales)")
            df_det_exp = _construir_df_detallado_export(df_base_rep)
            with d_col:
                _boton_descarga_excel(
                    df=df_det_exp,
                    nombre_base=f"reporte_detallado_he_{filtros_activos[0]}_{filtros_activos[1]}",
                    hoja="Reporte Detallado",
                    key_btn="btn_dl_excel_det",
                )
            _render_reporte_detallado(df_base_rep)

    cant_exced = int((df_calc["horas_extras_excedentes"] > 0).sum())
    mostrar_exc = bool(st.session_state.get("he_mostrar_excedente", False))

    st.divider()
    b_exc, _ = st.columns([2.2, 3.8])
    lbl_btn_exc = (
        f"🔽 Ocultar constancia de excedentes ({cant_exced})"
        if mostrar_exc
        else f"📝 Constancia / Justificación de excedentes ({cant_exced})"
    )
    if b_exc.button(lbl_btn_exc, key="btn_toggle_excedente_he", use_container_width=True):
        st.session_state["he_mostrar_excedente"] = not mostrar_exc
        st.rerun()

    if st.session_state.get("he_mostrar_excedente", False):
        def _refrescar_calculo():
            st.session_state["he_df_calculado"] = calcular_horas_extras_con_topes(
                fecha_ini=filtros_activos[0],
                fecha_fin=filtros_activos[1],
                empacadora_id=filtros_activos[2],
                departamento_id=filtros_activos[3],
                pin_filtro=filtros_activos[4],
            )

        with st.container(border=True):
            render_excedente_he(df_calc=df_calc, on_saved_callback=_refrescar_calculo)