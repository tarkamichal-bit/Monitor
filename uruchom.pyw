"""
PC Monitor - uruchamianie jednym kliknięciem (skrót w menu Start / na pasku zadań).
.pyw = uruchamiane przez pythonw.exe, bez okna konsoli.

1. Jeśli LibreHardwareMonitor nie działa -> uruchom zadanie z Harmonogramu (admin bez UAC);
   awaryjnie zwykłe uruchomienie z oknem UAC.
2. Jeśli serwer PC Monitor nie odpowiada -> uruchom zadanie; awaryjnie pythonw pcmon.py.
3. Otwórz dashboard w przeglądarce.
"""
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser

APP = os.path.dirname(os.path.abspath(__file__))
URL = "http://127.0.0.1:8787/"
TASK_LHM = "PC Monitor - LibreHardwareMonitor"
TASK_SRV = "PC Monitor - serwer"
NO_WINDOW = 0x08000000


def up(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def run_task(name: str) -> bool:
    try:
        r = subprocess.run(["schtasks", "/run", "/tn", name], capture_output=True,
                           timeout=15, creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def lhm_running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/fi", "imagename eq LibreHardwareMonitor.exe", "/nh"],
                             capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW).stdout
        return "librehardwaremonitor.exe" in out.lower()
    except Exception:
        return True          # nie wiemy - nie uruchamiaj drugi raz


def message(text: str, error: bool = False):
    ctypes.windll.user32.MessageBoxW(None, text, "PC Monitor", 0x10 if error else 0x40)


def main():
    try:
        with open(os.path.join(APP, "data", "launcher.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}

    if not lhm_running():
        if not run_task(TASK_LHM) and cfg.get("lhm") and os.path.exists(cfg["lhm"]):
            # SW_SHOWMINNOACTIVE = 7
            ctypes.windll.shell32.ShellExecuteW(None, "runas", cfg["lhm"], None, os.path.dirname(cfg["lhm"]), 7)

    if not up(URL + "api/ping"):
        if not run_task(TASK_SRV):
            args = cfg.get("server_args") or []
            if isinstance(args, str):          # PowerShell 5.1 potrafi zapisać 1-elementową tablicę jako tekst
                args = [args]
            subprocess.Popen([sys.executable, os.path.join(APP, "pcmon.py")] + [str(a) for a in args],
                             cwd=APP, creationflags=NO_WINDOW)
        for _ in range(40):
            if up(URL + "api/ping"):
                break
            time.sleep(0.5)
        else:
            message("PC Monitor nie wystartował w ciągu 20 s.\n\nLog: "
                    + os.path.join(APP, "data", "pcmon.log"), error=True)
            return 1

    webbrowser.open(URL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
