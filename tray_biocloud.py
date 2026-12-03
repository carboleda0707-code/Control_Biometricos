# -*- coding: utf-8 -*-
import configparser
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import webbrowser

from PIL import Image, ImageDraw
import pystray


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _cargar_config() -> dict:
    cfg = {
        "server_port": 8081,
        "panel_port": 8501,
        "db_host": "localhost",
        "db_port": 5432,
        "db_name": "bananeras_db",
        "logo_path": "",
    }
    base = _base_dir()
    for candidato in (base / "config.ini", Path.cwd() / "config.ini"):
        if candidato.exists():
            cp = configparser.ConfigParser()
            try:
                cp.read(candidato, encoding="utf-8")
            except UnicodeDecodeError:
                cp.read(candidato, encoding="latin-1")

            cfg["server_port"] = cp.getint("SERVER", "PORT", fallback=cfg["server_port"])
            cfg["panel_port"] = cp.getint("SERVER", "PANEL_PORT", fallback=cfg["panel_port"])
            cfg["db_host"] = cp.get("DATABASE", "HOST", fallback=cfg["db_host"]).strip()
            cfg["db_port"] = cp.getint("DATABASE", "PORT", fallback=cfg["db_port"])
            cfg["db_name"] = cp.get("DATABASE", "NAME", fallback=cfg["db_name"]).strip()

            logo_raw = cp.get("DEFAULT", "logo_huella", fallback=cp.get("DEFAULT", "LOGO_AUTOR", fallback="")).strip()
            if logo_raw:
                p_logo = Path(logo_raw)
                if not p_logo.is_absolute():
                    p_logo = candidato.parent / logo_raw
                if p_logo.exists():
                    cfg["logo_path"] = str(p_logo)
            break

    cfg["db_host"] = os.getenv("DB_HOST", cfg["db_host"])
    cfg["db_port"] = int(os.getenv("DB_PORT", cfg["db_port"]))
    cfg["server_port"] = int(os.getenv("SERVER_PORT", cfg["server_port"]))
    cfg["panel_port"] = int(os.getenv("PANEL_PORT", cfg["panel_port"]))
    return cfg


def _puerto_abierto(host: str, port: int, timeout: float = 1.2) -> bool:
    objetivo = "127.0.0.1" if host in ("0.0.0.0", "", None) else host
    try:
        with socket.create_connection((objetivo, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _crear_icono(db_ok: bool, srv_ok: bool, logo_path: str = "") -> Image.Image:
    if logo_path and os.path.exists(logo_path):
        try:
            img = Image.open(logo_path).convert("RGBA").resize((64, 64))
            draw = ImageDraw.Draw(img)
            color_badge = (34, 197, 94, 255) if (db_ok and srv_ok) else (239, 68, 68, 255)
            draw.ellipse((42, 42, 62, 62), fill=color_badge, outline=(255, 255, 255, 255), width=2)
            return img
        except Exception:
            pass

    img = Image.new("RGBA", (64, 64), (20, 33, 61, 255))
    draw = ImageDraw.Draw(img)
    color = (34, 197, 94, 255) if (db_ok and srv_ok) else (239, 68, 68, 255)
    draw.ellipse((12, 12, 52, 52), fill=color)
    return img


class BioCloudTray:
    def __init__(self) -> None:
        self.cfg = _cargar_config()
        self.db_ok = False
        self.srv_ok = False
        self.panel_ok = False
        self._stop_event = threading.Event()
        self.icon = pystray.Icon(
            "BioCloudMonitor",
            _crear_icono(False, False, self.cfg["logo_path"]),
            "BioCloud - Verificando estado...",
            menu=self._build_menu(),
        )

    def _refrescar_estado(self) -> None:
        self.cfg = _cargar_config()
        self.db_ok = _puerto_abierto(self.cfg["db_host"], self.cfg["db_port"])
        self.srv_ok = _puerto_abierto("127.0.0.1", self.cfg["server_port"])
        self.panel_ok = _puerto_abierto("127.0.0.1", self.cfg["panel_port"])

        txt_db = "Conectada" if self.db_ok else "Sin conexion"
        txt_srv = f"Activo (:{self.cfg['server_port']})" if self.srv_ok else "Detenido"
        self.icon.title = f"BioCloud | BD: {txt_db} | Servidor: {txt_srv}"
        self.icon.icon = _crear_icono(self.db_ok, self.srv_ok, self.cfg["logo_path"])
        self.icon.menu = self._build_menu()

    def _bucle_monitoreo(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._refrescar_estado()
            except Exception:
                pass
            self._stop_event.wait(5)

    def _abrir_panel(self, icon, item) -> None:
        webbrowser.open(f"http://127.0.0.1:{self.cfg['panel_port']}")

    def _abrir_servidor(self, icon, item) -> None:
        webbrowser.open(f"http://127.0.0.1:{self.cfg['server_port']}")

    def _cerrar_procesos_y_salir(self, icon, item) -> None:
        for exe in ("ControlBiometrico.exe", "PanelBiometrico.exe"):
            subprocess.run(
                ["taskkill", "/F", "/IM", exe],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        self._stop_event.set()
        icon.stop()

    def _build_menu(self) -> pystray.Menu:
        estado_bd = f"BD ({self.cfg['db_name']}): {'OK' if self.db_ok else 'ERROR'}"
        estado_srv = f"Servidor (:{self.cfg['server_port']}): {'ACTIVO' if self.srv_ok else 'INACTIVO'}"
        estado_pnl = f"Panel (:{self.cfg['panel_port']}): {'ACTIVO' if self.panel_ok else 'INACTIVO'}"

        return pystray.Menu(
            pystray.MenuItem(estado_bd, None, enabled=False),
            pystray.MenuItem(estado_srv, None, enabled=False),
            pystray.MenuItem(estado_pnl, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Actualizar estado ahora", lambda icon, item: self._refrescar_estado()),
            pystray.MenuItem("Abrir Panel", self._abrir_panel),
            pystray.MenuItem("Abrir Servidor", self._abrir_servidor),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Cerrar procesos y salir", self._cerrar_procesos_y_salir),
        )

    def run(self) -> None:
        self._refrescar_estado()
        hilo = threading.Thread(target=self._bucle_monitoreo, daemon=True)
        hilo.start()
        self.icon.run()


if __name__ == "__main__":
    BioCloudTray().run()