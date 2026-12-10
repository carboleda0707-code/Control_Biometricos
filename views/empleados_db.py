# -*- coding: utf-8 -*-
import base64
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
def obtener_tablas_publicas() -> set[str]:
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
    ruta_destino.write_bytes(archivo_subido.getvalue())

    try:
        return str(ruta_destino.relative_to(base_dir)).replace("\\", "/")
    except Exception:
        return str(ruta_destino)