import asyncio
import base64
import configparser
from datetime import datetime, timedelta
import json
import mimetypes
import os
from pathlib import Path
import subprocess
import threading

import streamlit as st

from config import settings
from db import init_db
from menu_lateral import render_menu_lateral
from views import areas, companias, dashboard, dispositivos, empleados, reportes, rrhh, sucursales


@st.cache_data(ttl=10, show_spinner=False)
def _cargar_mapa_ini(ruta_str: str, mtime: float) -> dict[str, str]:
    """Lee un archivo .ini una sola vez mientras no cambie su mtime."""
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


def _leer_cfg(clave: str, defecto=None):
    """Lee configuración desde settings, variables de entorno o config.ini con caché."""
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
            mapa = _cargar_mapa_ini(str(ruta_ini.resolve()), mtime)
            if clave_up in mapa:
                return mapa[clave_up]

    return defecto


def _leer_int_cfg(clave: str, defecto: int = 0) -> int:
    val = _leer_cfg(clave, defecto)
    try:
        return int(str(val).strip())
    except Exception:
        return defecto


def _leer_lista_pg_versions() -> list[str]:
    raw = str(_leer_cfg("PG_VERSIONS_WIN", "") or "")
    return [v.strip() for v in raw.split(",") if v.strip()]


def _leer_rutas_pg_base() -> list[Path]:
    raw = str(_leer_cfg("PG_BASE_DIRS_WIN", "") or "")
    return [Path(p.strip()) for p in raw.split(";") if p.strip()]


@st.cache_data(show_spinner=False)
def _leer_css_cacheado(ruta_str: str, mtime: float) -> str:
    return Path(ruta_str).read_text(encoding="utf-8")


def _inyectar_css_externo(base_dir: Path) -> None:
    """Carga el archivo CSS configurado en CSS_FILE (o styles.css) e inyecta en Streamlit."""
    css_cfg = str(_leer_cfg("CSS_FILE", "styles.css") or "styles.css").strip()
    candidatas = [
        Path(css_cfg),
        base_dir / css_cfg,
        Path(__file__).resolve().parent / css_cfg,
        Path.cwd() / css_cfg,
        Path("styles.css"),
        base_dir / "styles.css",
    ]

    for ruta in candidatas:
        if ruta.exists() and ruta.is_file():
            try:
                mtime = ruta.stat().st_mtime
            except Exception:
                mtime = 0.0
            css_texto = _leer_css_cacheado(str(ruta.resolve()), mtime)
            st.markdown(f"<style>\n{css_texto}\n</style>", unsafe_allow_html=True)
            return


@st.cache_data(show_spinner=False)
def _imagen_data_uri(ruta_str: str, mtime: float) -> str:
    ruta = Path(ruta_str)
    mime, _ = mimetypes.guess_type(str(ruta))
    mime = mime or "image/jpeg"
    b64 = base64.b64encode(ruta.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _resolver_url_fondo(img_cfg: str, base_dir: Path) -> str:
    """Devuelve data URI de archivo local o URL directa (http/https) para fondo del banner."""
    ref = str(img_cfg or "").strip()
    if not ref:
        return ""
    if ref.startswith(("http://", "https://", "data:image/")):
        return ref

    cfg_dir = Path(str(getattr(settings, "CONFIG_PATH", "") or "")).resolve().parent if getattr(settings, "CONFIG_PATH", "") else None
    candidatas = [Path(ref)]
    if not Path(ref).is_absolute():
        if cfg_dir:
            candidatas.append(cfg_dir / ref)
        candidatas.extend([base_dir / ref, Path(__file__).resolve().parent / ref, Path.cwd() / ref])

    for ruta in candidatas:
        if ruta.exists() and ruta.is_file():
            try:
                mtime = ruta.stat().st_mtime
            except Exception:
                mtime = 0.0
            return _imagen_data_uri(str(ruta.resolve()), mtime)

    return ""


page_title = str(_leer_cfg("APP_TITLE", ""))
page_icon = str(_leer_cfg("APP_ICON", ""))

st.set_page_config(
    page_title=page_title or "Panel Biométrico",
    page_icon=page_icon or "🏢",
    layout="wide",
    initial_sidebar_state="expanded",
)

base_dir_cfg = Path(str(_leer_cfg("BASE_DIR", "") or Path(__file__).resolve().parent))
_inyectar_css_externo(base_dir_cfg)


@st.cache_resource
def bootstrap_db():
    init_db()
    return True


def _carpeta_respaldos() -> Path:
    carpeta_cfg = str(_leer_cfg("BACKUP_DIR", "") or "").strip()
    base_dir = Path(str(_leer_cfg("BASE_DIR", "") or Path(__file__).resolve().parent))
    subcarpeta = str(_leer_cfg("BACKUP_SUBDIR", "") or "").strip()
    if carpeta_cfg:
        ruta = Path(carpeta_cfg)
    elif subcarpeta:
        ruta = base_dir / subcarpeta
    else:
        ruta = base_dir
    ruta.mkdir(parents=True, exist_ok=True)
    return ruta


def _archivo_programacion() -> Path:
    nombre_prog = str(_leer_cfg("BACKUP_SCHEDULE_FILE", "") or "").strip()
    return _carpeta_respaldos() / (nombre_prog or "programacion_respaldo.json")


def _cargar_programacion() -> dict:
    base = {
        "habilitado": False,
        "fecha_hora": "",
        "repetir_semanal": False,
        "ultima_ejecucion": None,
        "ultimo_estado": None,
    }
    ruta = _archivo_programacion()
    if not ruta.exists():
        return base
    try:
        data = json.loads(ruta.read_text(encoding="utf-8"))
        return {**base, **(data if isinstance(data, dict) else {})}
    except Exception:
        return base


def _guardar_programacion(data: dict) -> None:
    _archivo_programacion().write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _binario_pg(nombre_binario: str) -> str:
    pg_bin = str(_leer_cfg("PG_BIN_DIR", "") or "").strip()
    if pg_bin:
        for candidato in (Path(pg_bin) / f"{nombre_binario}.exe", Path(pg_bin) / nombre_binario):
            if candidato.exists():
                return str(candidato)

    for ver in _leer_lista_pg_versions():
        for base_dir in _leer_rutas_pg_base():
            candidato_win = base_dir / ver / "bin" / f"{nombre_binario}.exe"
            if candidato_win.exists():
                return str(candidato_win)

    return nombre_binario


def _limpiar_dumps_vacios() -> int:
    """Elimina archivos .dump corruptos o de 0 bytes en la carpeta de respaldos."""
    eliminados = 0
    for f in _carpeta_respaldos().glob("*.dump"):
        try:
            if f.is_file() and f.stat().st_size == 0:
                f.unlink()
                eliminados += 1
        except Exception:
            pass
    return eliminados


def ejecutar_pg_dump() -> dict:
    db_name = str(_leer_cfg("DB_NAME", ""))
    db_host = str(_leer_cfg("DB_HOST", ""))
    db_port = str(_leer_cfg("DB_PORT", ""))
    db_user = str(_leer_cfg("DB_USER", ""))
    db_pass = _leer_cfg("DB_PASSWORD", "")
    timeout_sec = _leer_int_cfg("PG_CMD_TIMEOUT", 300)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    nombre_archivo = f"{db_name}_{timestamp}.dump"
    destino = _carpeta_respaldos() / nombre_archivo

    env = os.environ.copy()
    if db_pass:
        env["PGPASSWORD"] = str(db_pass)

    cmd = [
        _binario_pg("pg_dump"),
        "-h", db_host,
        "-p", db_port,
        "-U", db_user,
        "-Fc",
        "-b",
        "-f", str(destino),
        db_name,
    ]

    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout_sec)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "Error ejecutando pg_dump")

        if not destino.exists() or destino.stat().st_size == 0:
            raise RuntimeError("pg_dump finalizó sin escribir datos (archivo de 0 bytes).")

        size_kb = round(destino.stat().st_size / 1024, 2)
        return {
            "archivo": nombre_archivo,
            "tamano_kb": size_kb,
            "creado_en": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    except Exception:
        try:
            if destino.exists() and destino.stat().st_size == 0:
                destino.unlink()
        except Exception:
            pass
        raise


def ejecutar_pg_restore(nombre_archivo: str) -> dict:
    db_name = str(_leer_cfg("DB_NAME", ""))
    db_host = str(_leer_cfg("DB_HOST", ""))
    db_port = str(_leer_cfg("DB_PORT", ""))
    db_user = str(_leer_cfg("DB_USER", ""))
    db_pass = _leer_cfg("DB_PASSWORD", "")
    timeout_sec = _leer_int_cfg("PG_CMD_TIMEOUT", 300)

    base = _carpeta_respaldos().resolve()
    archivo_resuelto = (base / Path(nombre_archivo).name).resolve()

    if not archivo_resuelto.exists() or archivo_resuelto.parent != base:
        raise FileNotFoundError("El archivo de respaldo seleccionado no existe.")

    if archivo_resuelto.stat().st_size == 0:
        raise ValueError("El archivo de respaldo seleccionado está vacío (0 KB) y no puede restaurarse.")

    env = os.environ.copy()
    if db_pass:
        env["PGPASSWORD"] = str(db_pass)

    cmd = [
        _binario_pg("pg_restore"),
        "-h", db_host,
        "-p", db_port,
        "-U", db_user,
        "-d", db_name,
        "--clean",
        "--if-exists",
        str(archivo_resuelto),
    ]

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout_sec)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "Error ejecutando pg_restore")

    return {
        "archivo": archivo_resuelto.name,
        "restaurado_en": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _paso_worker_respaldo() -> None:
    prog = _cargar_programacion()
    if not (prog.get("habilitado") and prog.get("fecha_hora")):
        return
    objetivo = datetime.fromisoformat(prog["fecha_hora"])
    ahora = datetime.now()
    clave_ejecucion = objetivo.strftime("%Y-%m-%d %H:%M")

    if ahora >= objetivo and (prog.get("ultima_ejecucion") or "") != clave_ejecucion:
        info = ejecutar_pg_dump()
        prog["ultima_ejecucion"] = clave_ejecucion
        prog["ultimo_estado"] = f"OK ({info['archivo']} - {info['tamano_kb']} KB)"
        if prog.get("repetir_semanal"):
            siguiente = objetivo + timedelta(days=7)
            prog["fecha_hora"] = siguiente.strftime("%Y-%m-%dT%H:%M")
        else:
            prog["habilitado"] = False
        _guardar_programacion(prog)


async def worker_respaldo_programado() -> None:
    intervalo = max(_leer_int_cfg("BACKUP_POLL_SECONDS", 20), 5)
    while True:
        try:
            _paso_worker_respaldo()
        except Exception as e:
            prog = _cargar_programacion()
            prog["habilitado"] = False
            prog["ultimo_estado"] = f"Error (auto-pausado): {e}"
            _guardar_programacion(prog)
        await asyncio.sleep(intervalo)


@st.cache_resource
def iniciar_worker_respaldo() -> bool:
    def _runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(worker_respaldo_programado())

    hilo = threading.Thread(target=_runner, daemon=True, name="worker-respaldo-bd")
    hilo.start()
    return True


def _render_respaldos_y_restauracion() -> None:
    db_name = str(_leer_cfg("DB_NAME", ""))
    st.title("Copia de Seguridad y Restauración")
    st.caption(f"Base de datos: {db_name} | Binario: {_binario_pg('pg_dump')} | Carpeta: {_carpeta_respaldos()}")

    prog = _cargar_programacion()
    col_izq, col_der = st.columns(2)

    with col_izq:
        st.subheader("Programar por Fecha y Hora")
        fecha_defecto = datetime.now().date()
        hora_defecto = datetime.now().replace(second=0, microsecond=0).time()
        if prog.get("fecha_hora"):
            try:
                dt_prog = datetime.fromisoformat(prog["fecha_hora"])
                fecha_defecto = dt_prog.date()
                hora_defecto = dt_prog.time().replace(second=0, microsecond=0)
            except Exception:
                pass

        fecha_sel = st.date_input("Fecha de respaldo", value=fecha_defecto, key="respaldo_fecha")
        hora_sel = st.time_input("Hora de respaldo", value=hora_defecto, key="respaldo_hora")
        repetir_sem = st.checkbox(
            "Repetir cada semana en el mismo día y hora",
            value=bool(prog.get("repetir_semanal")),
            key="respaldo_semanal",
        )
        habilitado = st.checkbox(
            "Activar programación automática",
            value=bool(prog.get("habilitado")),
            key="respaldo_habilitado",
        )

        b1, b2 = st.columns(2)
        if b1.button("Guardar programación", type="primary", use_container_width=True):
            fecha_hora_iso = f"{fecha_sel.isoformat()}T{hora_sel.strftime('%H:%M')}"
            prog.update({
                "habilitado": bool(habilitado),
                "fecha_hora": fecha_hora_iso,
                "repetir_semanal": bool(repetir_sem),
            })
            _guardar_programacion(prog)
            st.success(f"Programación guardada para {fecha_hora_iso.replace('T', ' ')}.")

        if b2.button("Respaldar ahora", use_container_width=True):
            try:
                info = ejecutar_pg_dump()
                prog["ultima_ejecucion"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                prog["ultimo_estado"] = f"OK ({info['archivo']} - {info['tamano_kb']} KB)"
                _guardar_programacion(prog)
                st.success(f"Respaldo generado: {info['archivo']} ({info['tamano_kb']} KB)")
            except Exception as exc:
                st.error(f"Error al generar respaldo: {exc}")

    with col_der:
        st.subheader("Restaurar Base de Datos")
        estado_txt = prog.get("ultimo_estado") or "Sin ejecuciones registradas"
        prog_txt = (
            f"{prog['fecha_hora'].replace('T', ' ')} ({prog.get('ultimo_estado') or 'Activa'})"
            if prog.get("habilitado") and prog.get("fecha_hora")
            else f"Inactiva | Último estado: {estado_txt}"
        )
        st.info(f"Programación: {prog_txt}")

        carpeta = _carpeta_respaldos()
        archivos_todos = sorted(carpeta.glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
        archivos_validos = [a for a in archivos_todos if a.stat().st_size > 0]
        archivos_vacios = [a for a in archivos_todos if a.stat().st_size == 0]

        if archivos_validos:
            opciones = [a.name for a in archivos_validos]
            archivo_sel = st.selectbox("Seleccione el respaldo (.dump)", opciones, key="respaldo_archivo_sel")
            if st.button("Restaurar base seleccionada", type="primary", use_container_width=True):
                try:
                    info = ejecutar_pg_restore(archivo_sel)
                    st.success(f"Base restaurada desde {info['archivo']}.")
                except Exception as exc:
                    st.error(f"Error al restaurar base de datos: {exc}")
        else:
            st.warning("Aún no existen respaldos válidos (> 0 KB) en la carpeta de respaldos.")

        if archivos_vacios:
            if st.button(f"Limpiar {len(archivos_vacios)} archivo(s) vacíos (0 KB)", use_container_width=True):
                borrados = _limpiar_dumps_vacios()
                st.success(f"Se eliminaron {borrados} archivo(s) vacíos.")
                st.rerun()

    st.divider()
    st.subheader("Historial de Copias de Seguridad")
    carpeta = _carpeta_respaldos()
    archivos = [f for f in sorted(carpeta.glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True) if f.stat().st_size > 0]
    if archivos:
        filas = [
            {
                "Archivo": f.name,
                "Tamaño (KB)": round(f.stat().st_size / 1024, 2),
                "Fecha de Creación": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            }
            for f in archivos
        ]
        st.dataframe(filas, use_container_width=True, hide_index=True)
    else:
        st.caption("Sin respaldos válidos generados todavía.")


def _limpiar_estado_transitorio_empleados() -> None:
    """Limpia estados temporales al salir de Gestión de Empleados para evitar residuos visuales."""
    st.session_state.emp_modo_vista = "listado"
    st.session_state.emp_editar_pin = None
    for clave in ("emp_flash_ok", "emp_flash_warn", "emp_flash_err"):
        st.session_state.pop(clave, None)


bootstrap_db()
iniciar_worker_respaldo()

menu = render_menu_lateral(
    page_title=page_title,
    base_dir=base_dir_cfg,
)

if menu != "Gestión de Empleados":
    _limpiar_estado_transitorio_empleados()

banner_img_cfg = _leer_cfg("BANNER_IMG", "") or _leer_cfg("BANNER_IMG_URL", "")
banner_url = _resolver_url_fondo(banner_img_cfg, base_dir_cfg)
banner_titulo = str(_leer_cfg("BANNER_TITULO", "") or "").strip()
banner_sub = str(_leer_cfg("BANNER_SUBTITULO", "") or "").strip()
banner_s1 = str(_leer_cfg("BANNER_SLOGAN_1", "") or "").strip()
banner_s2 = str(_leer_cfg("BANNER_SLOGAN_2", "") or "").strip()
banner_s3 = str(_leer_cfg("BANNER_SLOGAN_DESTACADO", "") or "").strip()

if banner_url or banner_titulo or banner_sub or banner_s1 or banner_s2 or banner_s3:
    bg_style = f'style="background-image: url(\'{banner_url}\');"' if banner_url else ""
    linea_s1_s2 = "<br>".join([p for p in (banner_s1, banner_s2) if p])
    st.markdown(
        f"""
        <div class="bc-hero-banner">
            <div class="bc-hero-bg" {bg_style}></div>
            <div class="bc-hero-shade"></div>
            <div class="bc-hero-left">
                <div class="bc-hero-title">{banner_titulo}</div>
                <div class="bc-hero-sub">{banner_sub}</div>
            </div>
            <div class="bc-hero-right">
                <div class="bc-hero-slogan">{linea_s1_s2}</div>
                <div class="bc-hero-slogan-accent">{banner_s3}</div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

contenedor_vista = st.empty()

with contenedor_vista.container():
    if menu == "Dashboard General":
        dashboard.render(base_dir=base_dir_cfg)

    elif menu == "Mantenimiento de Compañías":
        companias.render()

    elif menu == "Gestión de Sucursales":
        sucursales.render()

    elif menu == "Áreas y Departamentos":
        areas.render()

    elif menu == "Gestión de Empleados":
        empleados.render()

    elif menu == "RR. HH., Horarios y Turnos":
        rrhh.render()

    elif menu == "Dispositivos Biométricos":
        dispositivos.render()

    elif menu == "Reportes y Auditoría":
        reportes.render()

    elif menu == "Copia de Seguridad / Restaurar":
        _render_respaldos_y_restauracion()