import os
from pathlib import Path
import sys


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _resolve_app_path(base: Path) -> Path:
    direct = base / "app_admin.py"
    if direct.exists():
        return direct

    internal = base / "_internal" / "app_admin.py"
    if internal.exists():
        return internal

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "app_admin.py"
        if candidate.exists():
            return candidate

    return direct


if __name__ == "__main__":
    base = _base_dir()
    os.chdir(base)
    app_path = str(_resolve_app_path(base))

    from streamlit.web import cli as stcli

    sys.argv = [
        "streamlit",
        "run",
        app_path,
        "--server.port=8501",
        "--server.address=127.0.0.1",
        "--server.headless=true",
        "--global.developmentMode=false",
    ]
    sys.exit(stcli.main())