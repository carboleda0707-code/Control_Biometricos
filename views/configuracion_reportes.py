import pandas as pd
import streamlit as st
from db import get_conn


def _ejecutar_sql(sql: str, params=None, fetch: bool = False):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(sql, params) if params else cur.execute(sql)
        if fetch:
            cols = [desc[0] for desc in cur.description]
            rows = cur.fetchall()
            return pd.DataFrame(rows, columns=cols)
        conn.commit()
        return True
    except Exception as exc:
        conn.rollback()
        raise exc
    finally:
        cur.close()
        conn.close()


def _asegurar_tabla_configuracion() -> None:
    _ejecutar_sql(
        """
        CREATE TABLE IF NOT EXISTS configuracion_reportes (
            id SERIAL PRIMARY KEY,
            categoria VARCHAR(50) NOT NULL,
            codigo VARCHAR(100) NOT NULL,
            valor TEXT NOT NULL,
            activo BOOLEAN NOT NULL DEFAULT TRUE,
            UNIQUE (categoria, codigo)
        );
        """
    )


def render():
    _asegurar_tabla_configuracion()

    df_cats = _ejecutar_sql(
        """
        SELECT DISTINCT TRIM(categoria) AS categoria
        FROM configuracion_reportes
        WHERE categoria IS NOT NULL AND TRIM(categoria) <> ''
        ORDER BY categoria ASC;
        """,
        fetch=True,
    )
    categorias_bd = df_cats["categoria"].tolist() if not df_cats.empty else []

    df_cfg = _ejecutar_sql(
        """
        SELECT id, categoria, codigo, valor, activo
        FROM configuracion_reportes
        ORDER BY categoria ASC, codigo ASC, id ASC;
        """,
        fetch=True,
    )

    with st.expander("+", expanded=False):
        with st.form("form_nuevo_cfg_reporte", clear_on_submit=True):
            c1, c2, c3, c4, c5 = st.columns([1.3, 1.5, 2.2, 0.8, 1.0])
            with c1:
                cat_input = st.text_input("categoria", placeholder="ETIQUETA_UI")
            with c2:
                cod_input = st.text_input("codigo", placeholder="FILTRO_EMPRESA")
            with c3:
                val_input = st.text_input("valor", placeholder="Empresa")
            with c4:
                act_input = st.checkbox("activo", value=True)
            with c5:
                st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
                guardar_nuevo = st.form_submit_button("Guardar", type="primary", use_container_width=True)

            if guardar_nuevo:
                cat_limpia = (cat_input or "").strip().upper()
                cod_limpio = (cod_input or "").strip().upper()
                val_limpio = (val_input or "").strip()
                if cat_limpia and cod_limpio and val_limpio:
                    _ejecutar_sql(
                        """
                        INSERT INTO configuracion_reportes (categoria, codigo, valor, activo)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (categoria, codigo) DO UPDATE
                        SET valor = EXCLUDED.valor,
                            activo = EXCLUDED.activo;
                        """,
                        (cat_limpia, cod_limpio, val_limpio, bool(act_input)),
                    )
                    st.cache_data.clear()
                    st.rerun()

    if df_cfg is None or df_cfg.empty:
        return

    f1, f2, f3 = st.columns([1.5, 2.5, 1.0])
    with f1:
        cat_filtro = st.selectbox("categoria", ["*"] + categorias_bd, key="cfg_rep_cat_filtro")
    with f2:
        texto_filtro = st.text_input("codigo / valor", key="cfg_rep_txt_filtro")
    with f3:
        st.markdown("<div class='rep-toolbar-spacer'></div>", unsafe_allow_html=True)
        btn_recargar = st.button("↻", key="cfg_rep_reload", use_container_width=True)

    if btn_recargar:
        st.cache_data.clear()
        st.rerun()

    df_vista = df_cfg.copy()
    if cat_filtro != "*":
        df_vista = df_vista[df_vista["categoria"] == cat_filtro]

    txt = (texto_filtro or "").strip().lower()
    if txt:
        mask = (
            df_vista["codigo"].astype(str).str.lower().str.contains(txt, na=False)
            | df_vista["valor"].astype(str).str.lower().str.contains(txt, na=False)
        )
        df_vista = df_vista[mask]

    df_editado = st.data_editor(
        df_vista,
        use_container_width=True,
        hide_index=True,
        disabled=["id"],
        key="editor_configuracion_reportes",
    )

    if st.button("Guardar cambios", key="btn_guardar_cfg_reportes", type="primary"):
        for _, fila in df_editado.iterrows():
            _ejecutar_sql(
                """
                UPDATE configuracion_reportes
                SET categoria = %s,
                    codigo = %s,
                    valor = %s,
                    activo = %s
                WHERE id = %s;
                """,
                (
                    str(fila["categoria"]).strip(),
                    str(fila["codigo"]).strip(),
                    str(fila["valor"]).strip(),
                    bool(fila["activo"]),
                    int(fila["id"]),
                ),
            )
        st.cache_data.clear()
        st.rerun()