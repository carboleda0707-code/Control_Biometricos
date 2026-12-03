# -*- coding: utf-8 -*-
import os
import sys
from streamlit.web import cli as stcli


def _base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def main() -> None:
    base = _base_dir()
    os.chdir(base)

    app_script = os.path.join(base, "app_admin.py")
    if not os.path.exists(app_script) and getattr(sys, "_MEIPASS", None):
        candidato = os.path.join(sys._MEIPASS, "app_admin.py")
        if os.path.exists(candidato):
            app_script = candidato

    sys.argv = [
        "streamlit",
        "run",
        app_script,
        "--server.address=0.0.0.0",
        "--server.port=8501",
        "--browser.gatherUsageStats=false",
    ]
    sys.exit(stcli.main())


if __name__ == "__main__":
    main()