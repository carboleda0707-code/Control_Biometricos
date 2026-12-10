# -*- coding: utf-8 -*-
import streamlit as st
from rep_common import cargar_catalogos_reportes, lbl
import rep_consolidado
import rep_empleados
import rep_inconsistencia
import rep_marcaciones
from reporterrhh import render as render_reporte_rrhh


def render():
    cat = cargar_catalogos_reportes()
    lbls = cat["etiquetas"]

    pestanas = [
        lbl(lbls, "TAB_EMPLEADOS"),
        lbl(lbls, "TAB_MARCACIONES"),
        lbl(lbls, "TAB_CONSOLIDADO"),
        lbl(lbls, "TAB_INCONSISTENCIAS"),
        lbl(lbls, "TAB_RRHH"),
    ]

    if "rep_tab_activa" not in st.session_state or st.session_state["rep_tab_activa"] not in pestanas:
        st.session_state["rep_tab_activa"] = pestanas[0]

    tab_actual = st.radio(
        "Sección de reportes",
        pestanas,
        key="rep_tab_activa",
        horizontal=True,
        label_visibility="collapsed",
    )

    if tab_actual == pestanas[0]:
        rep_empleados.render(cat)
    elif tab_actual == pestanas[1]:
        rep_marcaciones.render(cat)
    elif tab_actual == pestanas[2]:
        rep_consolidado.render(cat)
    elif tab_actual == pestanas[3]:
        rep_inconsistencia.render(cat)
    elif tab_actual == pestanas[4]:
        render_reporte_rrhh()