import base64
import configparser
import mimetypes
import os
from pathlib import Path
import re

import streamlit as st

from config import settings

OPCIONES_MENU_LATERAL: list[tuple[str, str, str]] = [
    ("🏠", "Dashboard", "Dashboard General"),
    ("🏢", "Compañías", "Mantenimiento de Compañías"),
    ("🏢", "Sucursales", "Gestión de Sucursales"),
    ("🗂️", "Áreas", "Áreas y Departamentos"),
    ("👥", "Empleados", "Gestión de Empleados"),
    ("👔", "RR. HH. / Turnos", "RR. HH., Horarios y Turnos"),
    ("🖨️", "Biométricos", "Dispositivos Biométricos"),
    ("📊", "Reportes", "Reportes y Auditoría"),
    ("💾", "Respaldos BD", "Copia de Seguridad / Restaurar"),
]


@st.cache_data(ttl=10, show_spinner=False)
def _cargar_mapa_ini_menu(ruta_str: str, mtime: float) -> dict[str, str]:
    mapa: dict[str, str] = {}
    ruta = Path(ruta_str)
    if not ruta.exists():
        return mapa
    try:
        cp = configparser.ConfigParser()
        cp.read(ruta, encoding="utf-8")
        for k, v in cp["DEFAULT"].items():
            if str(v).strip() != "":
                mapa[k.strip().upper()] = str(v).strip()
        for sec in cp.sections():
            for k, v in cp.items(sec):
                if str(v).strip() != "":
                    mapa[k.strip().upper()] = str(v).strip()
    except Exception:
        pass
    return mapa


def _leer_cfg_menu(clave: str, defecto=None):
    if hasattr(settings, clave):
        val = getattr(settings, clave)
        if val is not None and str(val).strip() != "":
            return val

    env_val = os.getenv(clave)
    if env_val is not None and str(env_val).strip() != "":
        return env_val

    clave_up = clave.strip().upper()
    base_dir = Path(str(getattr(settings, "BASE_DIR", "") or Path(__file__).resolve().parent))
    for ruta_ini in (Path("config.ini"), base_dir / "config.ini"):
        if ruta_ini.exists():
            try:
                mtime = ruta_ini.stat().st_mtime
            except Exception:
                mtime = 0.0
            mapa = _cargar_mapa_ini_menu(str(ruta_ini.resolve()), mtime)
            if clave_up in mapa:
                return mapa[clave_up]

    return defecto


def _leer_bool_menu(clave: str, defecto: bool = False) -> bool:
    val = _leer_cfg_menu(clave, defecto)
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "si", "sí", "on", "activa")


def _construir_whatsapp_url(raw_val: str) -> str:
    ref = str(raw_val or "").strip()
    if not ref:
        return ""
    if ref.startswith(("http://", "https://")):
        return ref
    digitos = re.sub(r"\D+", "", ref)
    if digitos.startswith("5930") and len(digitos) == 13:
        digitos = "593" + digitos[4:]
    return f"https://wa.me/{digitos}" if digitos else ""


@st.cache_data(show_spinner=False)
def _imagen_data_uri_menu(ruta_str: str, mtime: float) -> str:
    ruta = Path(ruta_str)
    mime, _ = mimetypes.guess_type(str(ruta))
    mime = mime or "image/jpeg"
    b64 = base64.b64encode(ruta.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _resolver_imagen_html_menu(img_cfg: str, base_dir: Path, css_class: str, alt_txt: str = "Imagen") -> str:
    ref = str(img_cfg or "").strip()
    if not ref:
        return ""
    if ref.startswith(("http://", "https://", "data:image/")):
        return f'<img src="{ref}" alt="{alt_txt}" class="{css_class}" />'

    candidatas = [Path(ref)]
    if not Path(ref).is_absolute():
        candidatas.extend([base_dir / ref, Path(__file__).resolve().parent / ref, Path.cwd() / ref])

    for ruta in candidatas:
        if ruta.exists() and ruta.is_file():
            try:
                mtime = ruta.stat().st_mtime
            except Exception:
                mtime = 0.0
            src = _imagen_data_uri_menu(str(ruta.resolve()), mtime)
            return f'<img src="{src}" alt="{alt_txt}" class="{css_class}" />'

    return ""


def render_menu_lateral(
    opciones_menu: list[tuple[str, str, str]] | None = None,
    page_title: str = "",
    base_dir: Path | None = None,
) -> str:
    """Renderiza el menú lateral con sus opciones y devuelve la ruta activa seleccionada."""
    opciones = opciones_menu if opciones_menu is not None else OPCIONES_MENU_LATERAL
    base_dir_cfg = base_dir or Path(str(_leer_cfg_menu("BASE_DIR", "") or Path(__file__).resolve().parent))
    modo_hibrido = _leer_bool_menu("RAILWAY_ENABLED", False)

    nombre_cliente = str(
        _leer_cfg_menu("NOMBRE_CLIENTE", "")
        or _leer_cfg_menu("EMPRESA_NOMBRE", "")
        or _leer_cfg_menu("CLIENT_NAME", "")
        or ""
    ).strip()
    autor_nombre = str(_leer_cfg_menu("AUTOR", "") or _leer_cfg_menu("AUTHOR", "") or "").strip()
    autor_wa_cfg = str(
        _leer_cfg_menu("AUTOR", "")
        or _leer_cfg_menu("WHATSAPP_AUTOR", "")
        or _leer_cfg_menu("CELULAR_AUTOR", "")
        or _leer_cfg_menu("AUTOR_CELULAR", "")
        or autor_nombre
    ).strip()
    autor_wa_url = _construir_whatsapp_url(autor_wa_cfg)
    logo_autor_cfg = str(_leer_cfg_menu("LOGO_AUTOR", "") or _leer_cfg_menu("AUTHOR_LOGO", "") or "").strip()
    logo_huella_cfg = str(_leer_cfg_menu("LOGO_HUELLA", "") or "").strip()

    logo_autor_html = _resolver_imagen_html_menu(logo_autor_cfg, base_dir_cfg, "bc-author-logo", "Logo Autor")
    logo_huella_html = _resolver_imagen_html_menu(logo_huella_cfg, base_dir_cfg, "bc-fp-img", "Logo Huella")

    etiquetas_menu = [f"{ico}  {etiqueta}" for ico, etiqueta, _ in opciones]
    mapa_etiqueta_a_ruta = {f"{ico}  {etiqueta}": ruta for ico, etiqueta, ruta in opciones}

    cliente_html = f'<div class="bc-client-name">{nombre_cliente}</div>' if nombre_cliente else ""
    subtitulo_sidebar = str(
        (_leer_cfg_menu("MODO_HIBRIDO_LABEL", "") if modo_hibrido else _leer_cfg_menu("MODO_LOCAL_LABEL", "")) or ""
    ).strip()
    subtitulo_html = f'<div class="bc-app-sub">{subtitulo_sidebar}</div>' if subtitulo_sidebar else ""
    huella_bloque_html = f'<div class="bc-fp-wrap">{logo_huella_html}</div>' if logo_huella_html else ""

    st.sidebar.markdown(
        f"""
        <div class="bc-brand-header">
            {cliente_html}
            {huella_bloque_html}
            <div class="bc-app-title">{page_title}</div>
            {subtitulo_html}
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.sidebar.divider()

    seleccion_etiqueta = st.sidebar.radio(
        "Navegación Principal:",
        etiquetas_menu,
    )
    menu = mapa_etiqueta_a_ruta[seleccion_etiqueta]

    if autor_nombre or autor_wa_url or logo_autor_html:
        st.sidebar.divider()
        etiqueta_autor = autor_nombre or autor_wa_cfg
        if autor_wa_url:
            autor_txt_html = (
                f'<a class="bc-author-link" href="{autor_wa_url}" target="_blank" rel="noopener noreferrer">'
                f"{etiqueta_autor}</a>"
            )
        else:
            autor_txt_html = f'<div class="bc-author-name">{etiqueta_autor}</div>' if etiqueta_autor else ""
        st.sidebar.markdown(
            f"""
            <div class="bc-author-box">
                {logo_autor_html}
                <div>
                    <div class="bc-author-label">Autor / Soporte</div>
                    {autor_txt_html}
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    return menu