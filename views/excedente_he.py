# -*- coding: utf-8 -*-
from datetime import date, datetime
from pathlib import Path
import sys
import pandas as pd
import streamlit as st

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from db import get_conn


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


def guardar_calculo_y_justificacion(
    df_calc: pd.DataFrame,
    pin_sel: str,
    fecha_sel: date,
    justificacion_txt: str,
    marcar_revisado: bool,
    revisado_por_txt: str,
) -> None:
    fila = df_calc[(df_calc["pin"].astype(str) == str(pin_sel)) & (df_calc["fecha"] == fecha_sel)]
    if fila.empty:
        return
    r = fila.iloc[0]
    estado_final = "REVISADO_RRHH" if marcar_revisado else str(r["estado_rrhh"])
    revisado_en_val = datetime.now() if marcar_revisado else None

    _run_query(
        """
        INSERT INTO rrhh_calculo_horas_extras (
            pin_empleado, fecha, periodo_tipo, regla_id,
            horas_extras_reales, horas_extras_calculadas, horas_extras_excedentes,
            tope_aplicado, estado_rrhh, justificacion_hora_extras,
            revisado_por, revisado_en
        )
        VALUES (%s, %s, 'DIARIO', %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (pin_empleado, fecha, periodo_tipo)
        DO UPDATE SET
            regla_id = EXCLUDED.regla_id,
            horas_extras_reales = EXCLUDED.horas_extras_reales,
            horas_extras_calculadas = EXCLUDED.horas_extras_calculadas,
            horas_extras_excedentes = EXCLUDED.horas_extras_excedentes,
            tope_aplicado = EXCLUDED.tope_aplicado,
            estado_rrhh = EXCLUDED.estado_rrhh,
            justificacion_hora_extras = EXCLUDED.justificacion_hora_extras,
            revisado_por = COALESCE(EXCLUDED.revisado_por, rrhh_calculo_horas_extras.revisado_por),
            revisado_en = COALESCE(EXCLUDED.revisado_en, rrhh_calculo_horas_extras.revisado_en);
        """,
        (
            str(r["pin"]),
            fecha_sel,
            int(r["regla_id"]) if pd.notna(r.get("regla_id")) else None,
            float(r["horas_extras_reales"]),
            float(r["horas_extras_calculadas"]),
            float(r["horas_extras_excedentes"]),
            float(r["tope_he_aplicado"]),
            estado_final,
            justificacion_txt.strip(),
            revisado_por_txt.strip() or "RR. HH.",
            revisado_en_val,
        ),
    )


def render_excedente_he(
    df_calc: pd.DataFrame | None = None,
    on_saved_callback=None,
) -> None:
    """Renderiza el módulo de constancia de conversación y justificación de excedentes de horas extras."""
    st.markdown("#### Constancia de Conversación y Justificación de Excedente (RR. HH.)")

    if df_calc is None or df_calc.empty:
        df_calc = st.session_state.get("he_df_calculado", pd.DataFrame())

    if df_calc is None or df_calc.empty:
        st.caption("No hay cálculos cargados para revisar excedentes.")
        return

    df_exced = df_calc[df_calc["horas_extras_excedentes"] > 0].copy()
    if df_exced.empty:
        st.caption("No se detectaron excedentes sobre los topes configurados en este rango.")
        return

    opciones_reg = {
        f"{r['fecha']} | {r['colaborador']} ({r['pin']}) — Real: {r['horas_extras_reales']}h / Rango-Tope: {r['horas_extras_calculadas']}h / Exceso: {r['horas_extras_excedentes']}h [{r['estado_rrhh']}]": (
            str(r["pin"]),
            r["fecha"],
            _texto_limpio(r.get("justificacion_hora_extras"), ""),
        )
        for _, r in df_exced.iterrows()
    }
    sel_lbl = st.selectbox("Selecciona el registro con excedente", list(opciones_reg.keys()), key="he_exced_sel")
    pin_e, fec_e, just_actual = opciones_reg[sel_lbl]

    c_rev1, c_rev2 = st.columns([2.0, 1.0])
    resp_rrhh = c_rev1.text_input("Responsable RR. HH. / Supervisor", value="RR. HH.", key="he_resp_rrhh")
    marcar_rev = c_rev2.checkbox("Marcar como REVISADO_RRHH", value=True, key="he_marcar_revisado")

    just_texto = st.text_area(
        "Justificación / Constancia de conversación con el empleado (justificacion_hora_extras)",
        value=just_actual,
        height=90,
        placeholder="Ej.: Se conversó con el colaborador sobre el límite de horas extras y se dejó constancia de que debe cuidar no pasarse de las horas permitidas.",
        key="he_just_input",
    )

    if st.button("Guardar justificación en BD", type="primary", key="btn_he_guardar_just"):
        if not just_texto.strip():
            st.warning("Ingresa la constancia de conversación y justificación antes de guardar.")
        else:
            guardar_calculo_y_justificacion(
                df_calc=df_calc,
                pin_sel=pin_e,
                fecha_sel=fec_e,
                justificacion_txt=just_texto,
                marcar_revisado=bool(marcar_rev),
                revisado_por_txt=resp_rrhh,
            )
            if callable(on_saved_callback):
                on_saved_callback()
            st.success("Constancia y justificación guardadas en la base de datos.")
            st.rerun()