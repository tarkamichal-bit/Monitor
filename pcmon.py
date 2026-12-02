#!/usr/bin/env python3
"""
PC Monitor - lokalny serwer: pobór mocy, temperatury i obciążenie CPU/GPU
oraz licznik energii (dzień / tydzień / miesiąc / rok) z kosztem.

Bez zewnętrznych zależności (tylko biblioteka standardowa Pythona 3.9+).

Źródła danych (wykrywane automatycznie, łączone w kolejności):
  1. LibreHardwareMonitor (Windows) - Remote Web Server, /data.json
  2. nvidia-smi (Windows/Linux) - GPU NVIDIA
  3. Linux sysfs - RAPL (moc CPU), hwmon (temperatury, amdgpu), /proc/stat
  4. Shelly (opcjonalnie) - rzeczywisty pobór z gniazdka
  5. Tryb demo (--demo) - dane syntetyczne

Uruchomienie:  python pcmon.py                     -> http://127.0.0.1:8787 (tylko ten komputer)
               python pcmon.py --remote            -> dostęp z sieci LAN, wymagany token
               python pcmon.py --demo              -> dane testowe
               python pcmon.py --query http://192.168.1.20:8787 --token ABC   -> stan zdalnego PC w konsoli
"""
from __future__ import annotations

import argparse
import collections
import ctypes
import datetime as dt
import glob
import hmac
import ipaddress
import json
import math
import os
import queue
import random
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import breakdown
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
DATA_DIR = os.path.join(APP_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "energy.sqlite3")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

SAMPLE_INTERVAL = 1.0          # s - próbkowanie czujników
FLUSH_INTERVAL = 10.0          # s - zapis do SQLite
MAX_GAP = 5.0                  # s - dłuższa przerwa (uśpienie) nie jest całkowana
LIVE_BUFFER = 600              # próbek (10 min) trzymanych w RAM dla wykresu "na żywo"

DEFAULT_CONFIG = {
    "price_per_kwh": 1.00,          # zł/kWh brutto ze wszystkimi opłatami - USTAW Z FAKTURY
    "currency": "zł",
    "rest_of_system_w": 40.0,       # płyta, RAM, dyski, wentylatory, USB [szacunek]
    "psu_efficiency": 0.90,         # sprawność zasilacza (80+ Gold ~0.87-0.92 przy 50% obciążenia)
    "include_monitor_w": 0.0,       # opcjonalnie stały pobór monitora(ów)
    "lhm_url": "http://127.0.0.1:8085/data.json",
    "shelly_url": "",               # np. http://192.168.1.50 (Gen2+) - pomiar z gniazdka
    "shelly_gen": 2,                # 1 lub 2 (Gen2/Gen3/Plus/Pro)
    "machine_name": "",             # nazwa wyświetlana (puste = nazwa hosta)
    "access_token": "",             # token dla dostępu z sieci (generowany przy --remote)
}
SECRET_KEYS = {"access_token"}      # nie wysyłane w /api/status

METRICS = ["total_w", "cpu_w", "gpu_w", "cpu_t", "gpu_t", "cpu_l", "gpu_l"]


# --------------------------------------------------------------------------- utils

def now_ts() -> float:
    return time.time()


def to_float(v):
    """Liczba z wartości LHM: float, int albo string typu '45,5 °C' / '12.3 W'."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", "."))
    except ValueError:
        return None


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULT_CONFIG})
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)


def http_get_json(url: str, timeout: float = 1.5):
    req = urllib.request.Request(url, headers={"User-Agent": "pcmon/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


# --------------------------------------------------------------------------- providers

class Provider:
    name = "base"

    def available(self) -> bool:
        return True

    def read(self) -> dict:
        return {}


class OsCpuLoad(Provider):
    """Obciążenie CPU bez psutil: /proc/stat (Linux) lub GetSystemTimes (Windows)."""
    name = "os"

    def __init__(self):
        self._prev = None

    def _times(self):
        if sys.platform.startswith("win"):
            class FILETIME(ctypes.Structure):
                _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]
            idle, kern, user = FILETIME(), FILETIME(), FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
                return None
            f = lambda t: (t.hi << 32) | t.lo
            i, k, u = f(idle), f(kern), f(user)
            return i, k + u          # kernel time zawiera idle
        try:
            with open("/proc/stat", "r") as fh:
                parts = [float(x) for x in fh.readline().split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0.0)
            return idle, sum(parts[:8])
        except (OSError, ValueError, IndexError):
            return None

    def available(self):
        return self._times() is not None

    def read(self):
        t = self._times()
        if t is None:
            return {}
        out = {}
        if self._prev:
            d_idle, d_total = t[0] - self._prev[0], t[1] - self._prev[1]
            if d_total > 0:
                out["cpu_l"] = max(0.0, min(100.0, 100.0 * (1 - d_idle / d_total)))
        self._prev = t
        return out


class LibreHardwareMonitor(Provider):
    """
    LibreHardwareMonitor -> Options -> Remote Web Server -> Run (domyślnie port 8085).
    Struktura /data.json (LibreHardwareMonitor.Windows.Forms/Utilities/HttpServer.cs):
      węzeł: id, Text, Min, Value, Max, ImageURL, Children
      sprzęt: + HardwareId, ImageURL 'images_icon/cpu.png' | 'nvidia.png' | 'ati.png' | 'intel.png'
      czujnik: + SensorId, Type ('Temperature'|'Power'|'Load'...), RawValue
    Starsze wersje nie mają Type/RawValue - wtedy typ z ikony grupy i jednostki w 'Value'.
    """
    name = "LibreHardwareMonitor"

    GROUP_ICON = {"temperature.png": "Temperature", "power.png": "Power", "load.png": "Load", "fan.png": "Fan"}
    UNIT_TYPE = [("°C", "Temperature"), ("°F", "Temperature"), (" W", "Power"), ("%", "Load"), ("RPM", "Fan")]
    # pozostały sprzęt (v2 - rozpiska): ikona -> rodzaj (HttpServer.cs: GetHardwareImageFile)
    OTHER_ICON = {"hdd.png": "storage", "ram.png": "memory", "mainboard.png": "board", "chip.png": "board",
                  "battery.png": "battery", "power-supply.png": "psu", "nic.png": "network",
                  "powermonitor.png": "powermonitor"}

    CPU_TEMP = ["cpu package", "core (tctl/tdie)", "tctl/tdie", "tdie", "tctl", "package",
                "core max", "core average", "cpu cores"]
    CPU_POWER = ["cpu package", "package", "cpu cores"]
    CPU_LOAD = ["cpu total", "total"]
    GPU_TEMP = ["gpu core", "gpu temperature", "gpu", "edge"]
    GPU_POWER = ["gpu package", "gpu power", "board power", "total board power", "gpu core", "gpu ppt"]
    GPU_LOAD = ["gpu core", "d3d 3d", "gpu"]

    def __init__(self, cfg):
        self.cfg = cfg
        self._ok_until = 0.0
        self._fail_until = 0.0

    def url(self):
        return self.cfg.get("lhm_url") or DEFAULT_CONFIG["lhm_url"]

    def available(self):
        try:
            self._fetch()
            return True
        except Exception:
            return False

    def _fetch(self):
        return http_get_json(self.url(), timeout=1.5)

    @staticmethod
    def _hw_kind(node):
        hid = str(node.get("HardwareId", "")).lower()
        img = str(node.get("ImageURL", "")).lower()
        if "nvidia" in hid or img.endswith("nvidia.png"):
            return "gpu", 2
        if "gpu-amd" in hid or "atigpu" in hid or img.endswith("ati.png"):
            # iGPU w Ryzenach: "AMD Radeon(TM) Graphics", "Radeon Vega 8 Graphics", "Radeon 780M"
            if re.search(r"radeon\s*(\(tm\))?\s*graphics|vega \d+ graphics|radeon \d{3}m\b", str(node.get("Text", "")).lower()):
                return "gpu", 1
            return "gpu", 2
        if "gpu-intel" in hid or "intelgpu" in hid or img.endswith("intel.png"):
            return "gpu", 1        # iGPU: niższy priorytet, moc liczona w pakiecie CPU
        if "cpu" in hid or img.endswith("cpu.png"):
            if not hid or "cpu" in hid:   # domyślna ikona to też cpu.png
                return "cpu", 1
        base = img.rsplit("/", 1)[-1]
        if base in LibreHardwareMonitor.OTHER_ICON:
            return LibreHardwareMonitor.OTHER_ICON[base], 0
        if base == "fan.png" and "HardwareId" in node:     # fan.png to też ikona grupy czujników
            return "cooler", 0
        return None, 0

    def _walk(self, node, hw, group_type, out):
        kind, prio = self._hw_kind(node)
        if kind and ("HardwareId" in node or str(node.get("ImageURL", "")).startswith("images_icon/")):
            hw = {"kind": kind, "prio": prio, "name": node.get("Text", ""), "sensors": [],
                  "hid": str(node.get("HardwareId", ""))}
            out.append(hw)
        elif "HardwareId" in node:
            hw = None                                  # nieznany rodzaj sprzętu - pomijamy
        img = str(node.get("ImageURL", "")).lower().rsplit("/", 1)[-1]
        if not kind and "SensorId" not in node and img not in ("", "computer.png", "transparent.png"):
            group_type = self.GROUP_ICON.get(img)      # węzeł grupy (Temperatures/Powers/Load/...)
        children = node.get("Children") or []
        is_sensor = "SensorId" in node or (not children and node.get("Value") not in (None, ""))
        if is_sensor and hw is not None:
            stype = node.get("Type") or group_type
            if not stype:
                val = str(node.get("Value", ""))
                stype = next((t for u, t in self.UNIT_TYPE if val.endswith(u.strip()) or u in val), None)
            v = to_float(node.get("RawValue")) if "RawValue" in node else None
            if v is None:
                v = to_float(node.get("Value"))
            if stype and v is not None:
                hw["sensors"].append((stype, str(node.get("Text", "")).strip(), v))
        for ch in children:
            self._walk(ch, hw, group_type, out)

    @staticmethod
    def _pick(sensors, stype, prefs, fallback="max"):
        cands = [(n.lower(), v) for t, n, v in sensors if t == stype]
        if not cands:
            return None
        for p in prefs:
            for n, v in cands:
                if n == p:
                    return v
        for p in prefs:
            for n, v in cands:
                if n.startswith(p):
                    return v
        vals = [v for _, v in cands]
        return max(vals) if fallback == "max" else sum(vals) / len(vals)

    def read(self):
        if time.time() < self._fail_until:
            return {}
        try:
            data = self._fetch()
        except Exception:
            self._fail_until = time.time() + 10   # nie spamuj, spróbuj za 10 s
            return {}
        hws = []
        self._walk(data, None, None, hws)
        self.snapshot, self.snapshot_t = hws, time.time()
        out = {"_names": {}}
        # bateria: jeden czujnik mocy, nazwa zmienia się z kierunkiem (Battery.cs):
        # "Discharge Rate" / "Charge Rate" / "Charge/Discharge Rate", wartość zawsze >= 0
        for b in (h for h in hws if h["kind"] == "battery"):
            for t, n, v in b["sensors"]:
                nl = n.lower()
                if t == "Power" and "rate" in nl:
                    out["battery_w"] = v
                    out["battery_state"] = ("discharging" if nl.startswith("discharge") else
                                            "charging" if nl.startswith("charge rate") else "idle")
                elif t == "Level" and nl == "charge level":
                    out["battery_pct"] = round(v)
        cpus = [h for h in hws if h["kind"] == "cpu"]
        # dyskretne przed zintegrowanymi; wśród równych - większa moc / obciążenie
        gpus = sorted([h for h in hws if h["kind"] == "gpu"],
                      key=lambda h: (-h["prio"], -(self._pick(h["sensors"], "Power", self.GPU_POWER) or 0),
                                     -(self._pick(h["sensors"], "Load", self.GPU_LOAD) or 0)))
        if cpus:
            s = cpus[0]["sensors"]
            out["cpu_t"] = self._pick(s, "Temperature", self.CPU_TEMP)
            out["cpu_w"] = self._pick(s, "Power", self.CPU_POWER)
            out["cpu_l"] = self._pick(s, "Load", self.CPU_LOAD, fallback="avg")
            out["_names"]["cpu"] = cpus[0]["name"]
        if gpus:
            g = gpus[0]
            s = g["sensors"]
            out["gpu_t"] = self._pick(s, "Temperature", self.GPU_TEMP)
            out["gpu_l"] = self._pick(s, "Load", self.GPU_LOAD)
            # iGPU Intel: moc jest częścią pakietu CPU - nie dubluj w sumie
            out["gpu_w"] = self._pick(s, "Power", self.GPU_POWER) if g["prio"] >= 2 else None
            out["_gpu_integrated"] = g["prio"] < 2
            out["_names"]["gpu"] = g["name"]
            # pozostałe dyskretne GPU (multi-GPU) - dolicz moc
            extra = [self._pick(x["sensors"], "Power", self.GPU_POWER) for x in gpus[1:] if x["prio"] >= 2]
            extra = [e for e in extra if e is not None]
            if extra and out["gpu_w"] is not None:
                out["gpu_w"] += sum(extra)
        return {k: v for k, v in out.items() if v is not None}


class WinPower(Provider):
    """GetSystemPowerStatus: czy jest bateria, czy zasilacz podłączony, poziom baterii."""
    name = "Windows (bateria)"

    class SPS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]

    def read(self):
        if not sys.platform.startswith("win"):
            return {}
        st = self.SPS()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
            return {}
        has_batt = st.BatteryFlag not in (128, 255)          # 128 = brak baterii, 255 = nieznany
        out = {"has_battery": has_batt}
        if has_batt:
            out["on_ac"] = st.ACLineStatus == 1
            if st.BatteryLifePercent <= 100:
                out["battery_pct"] = st.BatteryLifePercent
        return out


class NvidiaSmi(Provider):
    name = "nvidia-smi"
    QUERY = "name,temperature.gpu,utilization.gpu,power.draw"

    def __init__(self):
        self.exe = shutil.which("nvidia-smi")
        if not self.exe and sys.platform.startswith("win"):
            p = r"C:\Windows\System32\nvidia-smi.exe"
            self.exe = p if os.path.exists(p) else None

    def available(self):
        return bool(self.exe) and bool(self.read())

    def read(self):
        if not self.exe:
            return {}
        kw = {}
        if sys.platform.startswith("win"):
            kw["creationflags"] = 0x08000000   # CREATE_NO_WINDOW
        try:
            r = subprocess.run([self.exe, f"--query-gpu={self.QUERY}", "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, timeout=3, **kw)
        except (OSError, subprocess.SubprocessError):
            return {}
        rows = [[c.strip() for c in ln.split(",")] for ln in r.stdout.strip().splitlines() if ln.strip()]
        if r.returncode != 0 or not rows:
            return {}
        num = lambda s: None if "N/A" in s or "Not Supported" in s else to_float(s)
        first = rows[0]
        out = {"_names": {"gpu": first[0]}, "gpu_t": num(first[1]), "gpu_l": num(first[2])}
        powers = [num(r_[3]) for r_ in rows if len(r_) > 3]
        powers = [p for p in powers if p is not None]
        if powers:
            out["gpu_w"] = sum(powers)    # multi-GPU: suma mocy
        return {k: v for k, v in out.items() if v is not None}


class LinuxSysfs(Provider):
    """RAPL (moc pakietu CPU, Intel i AMD Zen) + hwmon (temperatury, amdgpu)."""
    name = "linux-sysfs"

    def __init__(self):
        self.rapl = []      # [(path_energy, max_range)]
        for z in sorted(glob.glob("/sys/class/powercap/intel-rapl:[0-9]*")):
            if z.count(":") != 1:          # tylko strefy pakietu, bez podstref core/uncore
                continue
            try:
                name = open(os.path.join(z, "name")).read().strip()
                rng = int(open(os.path.join(z, "max_energy_range_uj")).read())
                int(open(os.path.join(z, "energy_uj")).read())   # test uprawnień (od 5.10 tylko root)
                if name.startswith("package"):
                    self.rapl.append((os.path.join(z, "energy_uj"), rng))
            except (OSError, ValueError):
                pass
        self._prev_e = None
        self.bat = next((b for b in sorted(glob.glob("/sys/class/power_supply/BAT*"))), None)
        self.cpu_temp_files, self.gpu = [], None
        for h in glob.glob("/sys/class/hwmon/hwmon*"):
            try:
                name = open(os.path.join(h, "name")).read().strip()
            except OSError:
                continue
            if name in ("k10temp", "zenpower", "coretemp", "cpu_thermal"):
                pref = None
                for lab in glob.glob(os.path.join(h, "temp*_label")):
                    l = open(lab).read().strip()
                    if l in ("Tctl", "Tdie", "Package id 0"):
                        pref = lab.replace("_label", "_input")
                        if l != "Tctl":
                            break
                self.cpu_temp_files.append(pref or os.path.join(h, "temp1_input"))
            elif name == "amdgpu" and self.gpu is None:
                dev = os.path.realpath(os.path.join(h, "device"))
                self.gpu = {"hw": h, "dev": dev}

    def available(self):
        return bool(self.rapl or self.cpu_temp_files or self.gpu or self.bat)

    @staticmethod
    def _rd(p, div=1.0):
        try:
            return float(open(p).read().strip()) / div
        except (OSError, ValueError):
            return None

    def read(self):
        out = {}
        if self.rapl:
            t = time.monotonic()
            e = [self._rd(p) for p, _ in self.rapl]
            if self._prev_e and None not in e:
                pt, pe = self._prev_e
                dt_ = t - pt
                tot = 0.0
                for (cur, prev, (_, rng)) in zip(e, pe, self.rapl):
                    d = cur - prev
                    if d < 0:
                        d += rng       # przepełnienie licznika
                    tot += d
                if dt_ > 0:
                    out["cpu_w"] = tot / 1e6 / dt_
            if None not in e:
                self._prev_e = (t, e)
        if self.cpu_temp_files:
            temps = [self._rd(f, 1000) for f in self.cpu_temp_files]
            temps = [x for x in temps if x is not None]
            if temps:
                out["cpu_t"] = max(temps)
        if self.gpu:
            h, d = self.gpu["hw"], self.gpu["dev"]
            out["gpu_t"] = self._rd(os.path.join(h, "temp1_input"), 1000)
            w = self._rd(os.path.join(h, "power1_average"), 1e6)
            if w is None:
                w = self._rd(os.path.join(h, "power1_input"), 1e6)
            out["gpu_w"] = w
            out["gpu_l"] = self._rd(os.path.join(d, "gpu_busy_percent"))
            out["_names"] = {"gpu": "AMD GPU (amdgpu)"}
        if self.bat:
            try:
                status = open(os.path.join(self.bat, "status")).read().strip().lower()
            except OSError:
                status = ""
            w = self._rd(os.path.join(self.bat, "power_now"), 1e6)
            if w is None:
                i, u = self._rd(os.path.join(self.bat, "current_now"), 1e6), self._rd(os.path.join(self.bat, "voltage_now"), 1e6)
                w = i * u if i is not None and u is not None else None
            out["has_battery"] = True
            out["on_ac"] = status != "discharging"
            out["battery_state"] = {"discharging": "discharging", "charging": "charging"}.get(status, "idle")
            out["battery_w"] = abs(w) if w is not None else None
            out["battery_pct"] = self._rd(os.path.join(self.bat, "capacity"))
        return {k: v for k, v in out.items() if v is not None}


class Shelly(Provider):
    """Rzeczywisty pobór z gniazdka. Gen2+: /rpc/Switch.GetStatus?id=0 -> apower; Gen1: /meter/0 -> power."""
    name = "Shelly"

    def __init__(self, cfg):
        self.cfg = cfg
        self._fail_until = 0.0

    def available(self):
        return bool(self.cfg.get("shelly_url")) and "wall_w" in self.read()

    def read(self):
        base = (self.cfg.get("shelly_url") or "").rstrip("/")
        if not base or time.time() < self._fail_until:
            return {}
        try:
            if int(self.cfg.get("shelly_gen", 2)) == 1:
                w = to_float(http_get_json(base + "/meter/0").get("power"))
            else:
                w = to_float(http_get_json(base + "/rpc/Switch.GetStatus?id=0").get("apower"))
        except Exception:
            self._fail_until = time.time() + 10
            return {}
        return {"wall_w": abs(w)} if w is not None else {}


class Demo(Provider):
    name = "demo"

    def __init__(self, laptop=False):
        self.t0 = time.time()
        self.cpu_t, self.gpu_t = 45.0, 40.0
        self.laptop = laptop
        self.snapshot, self.snapshot_t = [], 0.0

    def read(self):
        t = time.time() - self.t0
        burst = 1.0 if (t % 90) > 55 else 0.0          # co 90 s "gra" przez 35 s
        cpu_l = max(2, min(100, 18 + 14 * math.sin(t / 7) + 55 * burst + random.gauss(0, 4)))
        gpu_l = max(0, min(100, 6 + 88 * burst + random.gauss(0, 3)))
        cpu_w = 12 + cpu_l * 1.05 + random.gauss(0, 1.5)
        gpu_w = 18 + gpu_l * 2.6 + random.gauss(0, 3)
        self.cpu_t += ((38 + cpu_l * 0.42) - self.cpu_t) * 0.08
        self.gpu_t += ((34 + gpu_l * 0.38) - self.gpu_t) * 0.05
        if self.laptop:                                   # laptop: mniejsze moce, iGPU, bateria
            cpu_w = 3 + cpu_l * 0.35 + random.gauss(0, 0.4)
            out = {"cpu_l": cpu_l, "cpu_w": cpu_w, "cpu_t": self.cpu_t, "gpu_l": gpu_l * 0.4,
                   "has_battery": True, "on_ac": False, "battery_state": "discharging", "battery_pct": 63,
                   "battery_w": cpu_w + 9.5 + random.gauss(0, 0.5),
                   "_names": {"cpu": "Demo Laptop CPU (Intel)", "gpu": "Demo iGPU"}}
            cores = cpu_w * 0.62
            self.snapshot = [
                {"kind": "cpu", "prio": 1, "name": "Demo Laptop CPU (Intel)", "sensors": [
                    ("Power", "CPU Package", cpu_w), ("Power", "CPU Cores", cores),
                    ("Power", "CPU Memory", 1.1), ("Power", "CPU Platform", out["battery_w"] - 3.0),
                    ("Load", "CPU Total", cpu_l)]},
                {"kind": "gpu", "prio": 1, "name": "Demo iGPU", "sensors": [("Load", "D3D 3D", gpu_l * 0.4)]},
                {"kind": "storage", "prio": 0, "name": "Demo NVMe 1TB", "sensors": [("Load", "Total Activity", 4.0)]},
                {"kind": "battery", "prio": 0, "name": "Demo Battery", "sensors": [
                    ("Power", "Discharge Rate", out["battery_w"]), ("Level", "Charge Level", 63)]},
                {"kind": "board", "prio": 0, "name": "Demo EC", "sensors": [("Fan", "Fan #1", 2400 if burst else 0)]},
            ]
            self.snapshot_t = time.time()
            return out
        act = 70.0 if (t % 40) < 6 else 2.0
        self.snapshot = [
            {"kind": "cpu", "prio": 1, "name": "Demo CPU (8C/16T)", "sensors": [
                ("Power", "Package", cpu_w)] + [("Power", f"Core #{i} (SMU)", cpu_w * 0.07 + random.random()) for i in range(1, 9)]
                + [("Load", "CPU Total", cpu_l)]},
            {"kind": "gpu", "prio": 2, "name": "Demo GPU", "sensors": [("Power", "GPU Package", gpu_w), ("Load", "GPU Core", gpu_l),
                                                                    ("Fan", "GPU Fan", 1200 if burst else 0)]},
            {"kind": "storage", "prio": 0, "name": "Samsung SSD 990 PRO 2TB", "sensors": [("Load", "Total Activity", act)]},
            {"kind": "storage", "prio": 0, "name": "ST4000DM004-2U9104", "sensors": [("Load", "Total Activity", 1.0)]},
            {"kind": "board", "prio": 0, "name": "Nuvoton NCT6799D", "sensors": [
                ("Fan", "Fan #1", 1100 + 500 * burst), ("Fan", "Fan #2", 900 + 400 * burst), ("Fan", "Fan #3", 0)]},
        ]
        self.snapshot_t = time.time()
        return {"cpu_l": cpu_l, "gpu_l": gpu_l, "cpu_w": cpu_w, "gpu_w": gpu_w,
                "cpu_t": self.cpu_t + random.gauss(0, .3), "gpu_t": self.gpu_t + random.gauss(0, .2),
                "_names": {"cpu": "Demo CPU (8C/16T)", "gpu": "Demo GPU"}}


# --------------------------------------------------------------------------- storage

class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        with self.conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            cols = ", ".join([f"s_{m} REAL DEFAULT 0, c_{m} INTEGER DEFAULT 0" for m in METRICS])
            c.execute(f"""CREATE TABLE IF NOT EXISTS minute (
                ts INTEGER PRIMARY KEY, secs REAL DEFAULT 0,
                wh REAL DEFAULT 0, wh_cpu REAL DEFAULT 0, wh_gpu REAL DEFAULT 0,
                measured INTEGER DEFAULT 0,
                max_cpu_t REAL, max_gpu_t REAL, {cols})""")

    def conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def flush(self, buckets: dict):
        if not buckets:
            return
        with self.conn() as c:
            for ts, b in buckets.items():
                names = ["ts", "secs", "wh", "wh_cpu", "wh_gpu", "measured", "max_cpu_t", "max_gpu_t"]
                vals = [ts, b["secs"], b["wh"], b["wh_cpu"], b["wh_gpu"], b["measured"],
                        b["max_cpu_t"], b["max_gpu_t"]]
                for m in METRICS:
                    names += [f"s_{m}", f"c_{m}"]
                    vals += [b["s"][m], b["c"][m]]
                upd = ["secs=secs+excluded.secs", "wh=wh+excluded.wh", "wh_cpu=wh_cpu+excluded.wh_cpu",
                       "wh_gpu=wh_gpu+excluded.wh_gpu", "measured=MAX(measured,excluded.measured)",
                       "max_cpu_t=MAX(COALESCE(max_cpu_t,-1e9),COALESCE(excluded.max_cpu_t,-1e9))",
                       "max_gpu_t=MAX(COALESCE(max_gpu_t,-1e9),COALESCE(excluded.max_gpu_t,-1e9))"]
                upd += [f"s_{m}=s_{m}+excluded.s_{m}, c_{m}=c_{m}+excluded.c_{m}" for m in METRICS]
                c.execute(f"INSERT INTO minute ({','.join(names)}) VALUES ({','.join('?' * len(names))}) "
                          f"ON CONFLICT(ts) DO UPDATE SET {', '.join(upd)}", vals)

    # ---- zapytania

    def energy_between(self, a: float, b: float):
        with self.conn() as c:
            r = c.execute("SELECT COALESCE(SUM(wh),0) wh, COALESCE(SUM(wh_cpu),0) wh_cpu, "
                          "COALESCE(SUM(wh_gpu),0) wh_gpu, COALESCE(SUM(secs),0) secs, "
                          "MAX(max_cpu_t) max_cpu_t, MAX(max_gpu_t) max_gpu_t "
                          "FROM minute WHERE ts >= ? AND ts < ?", (int(a), int(b))).fetchone()
        return dict(r)

    def series(self, a: float, b: float, step: int):
        sel = ", ".join([f"SUM(s_{m}) / NULLIF(SUM(c_{m}),0) AS {m}" for m in METRICS])
        with self.conn() as c:
            rows = c.execute(f"SELECT (ts / ?) * ? AS t, SUM(wh) wh, {sel} FROM minute "
                             f"WHERE ts >= ? AND ts < ? GROUP BY t ORDER BY t",
                             (step, step, int(a), int(b))).fetchall()
        return [dict(r) for r in rows]

    def buckets_local(self, a: float, b: float, fmt: str):
        """Agregacja wg lokalnego czasu ('%Y-%m-%d %H' / '%Y-%m-%d' / '%Y-%m')."""
        with self.conn() as c:
            rows = c.execute("SELECT strftime(?, ts, 'unixepoch', 'localtime') k, SUM(wh) wh, "
                             "SUM(wh_cpu) wh_cpu, SUM(wh_gpu) wh_gpu, SUM(secs) secs "
                             "FROM minute WHERE ts >= ? AND ts < ? GROUP BY k ORDER BY k",
                             (fmt, int(a), int(b))).fetchall()
        return {r["k"]: dict(r) for r in rows}

    def first_ts(self):
        with self.conn() as c:
            r = c.execute("SELECT MIN(ts) FROM minute").fetchone()
        return r[0]


# --------------------------------------------------------------------------- collector

class Collector(threading.Thread):
    def __init__(self, cfg, store: Store, demo=False, demo_laptop=False):
        super().__init__(daemon=True)
        self.demo_laptop = demo_laptop
        self.calib = collections.deque(maxlen=1800)     # "reszta" laptopa zmierzona na baterii (W)
        self.cfg, self.store = cfg, store
        self.lock = threading.Lock()
        self.live = collections.deque(maxlen=LIVE_BUFFER)
        self.latest = {}
        self.subs: list[queue.Queue] = []
        self.pending: dict = {}
        self.names = {"cpu": "CPU", "gpu": "GPU"}
        self.demo = demo
        self.sources = []
        self.detect()

    def detect(self):
        self.os_load = OsCpuLoad()
        self.providers = []
        if self.demo:
            self.providers = [Demo(laptop=self.demo_laptop)]
        else:
            lhm = LibreHardwareMonitor(self.cfg)
            if lhm.available():
                self.providers.append(lhm)
            nv = NvidiaSmi()
            if nv.available():
                self.providers.append(nv)
            if sys.platform.startswith("linux"):
                lx = LinuxSysfs()
                if lx.available():
                    self.providers.append(lx)
            if sys.platform.startswith("win"):
                wp = WinPower()
                if wp.read().get("has_battery"):
                    self.providers.append(wp)
        self.shelly = Shelly(self.cfg)
        self.sources = [p.name for p in self.providers]
        if self.os_load.available() and not self.demo:
            self.sources.insert(0, "system (obciążenie CPU)")

    def _merge(self) -> dict:
        """Pierwszy dostawca, który zwrócił metrykę, wygrywa (kolejność: LHM, nvidia-smi, sysfs).
        Wyjątek: gdy LHM widzi tylko iGPU, dyskretne GPU z nvidia-smi nadpisuje metryki gpu_*."""
        s, names = {}, {}
        integrated = False
        for p in list(self.providers):
            r = p.read()
            n = r.pop("_names", {})
            integ = r.pop("_gpu_integrated", None)
            override_gpu = isinstance(p, NvidiaSmi) and integrated
            if integ is not None:
                integrated = integ
            for k, v in r.items():
                if k not in s or (override_gpu and k.startswith("gpu")):
                    s[k] = v
            for k, v in n.items():
                if k not in names or (override_gpu and k == "gpu"):
                    names[k] = v
        if not self.demo:
            for k, v in self.os_load.read().items():   # najniższy priorytet
                s.setdefault(k, v)
        self.names.update(names)
        s.update(self.shelly.read())
        return s

    def _total(self, s) -> tuple[float | None, str | None]:
        """Zwraca (moc całkowita, źródło pomiaru): 'wall' = gniazdko, 'battery' = rozładowanie baterii,
        None = szacunek (CPU + GPU + reszta zestawu) / sprawność zasilacza."""
        if "wall_w" in s:
            return s["wall_w"], "wall"
        on_batt = s.get("battery_state") == "discharging" or s.get("on_ac") is False
        if on_batt and s.get("battery_w") and s["battery_w"] > 0.3:
            return s["battery_w"], "battery"
        if s.get("cpu_w") is None and s.get("gpu_w") is None:
            return None, None
        eff = float(self.cfg.get("psu_efficiency") or 0.9)
        eff = min(max(eff, 0.5), 1.0)
        dc = (s.get("cpu_w") or 0) + (s.get("gpu_w") or 0) + float(self.cfg.get("rest_of_system_w") or 0)
        return dc / eff + float(self.cfg.get("include_monitor_w") or 0), None

    def _bucket(self, minute_ts):
        b = self.pending.get(minute_ts)
        if b is None:
            b = {"secs": 0.0, "wh": 0.0, "wh_cpu": 0.0, "wh_gpu": 0.0, "measured": 0,
                 "max_cpu_t": None, "max_gpu_t": None,
                 "s": {m: 0.0 for m in METRICS}, "c": {m: 0 for m in METRICS}}
            self.pending[minute_ts] = b
        return b

    def _redetect_lhm(self):
        """LibreHardwareMonitor mógł wystartować później niż my (autostart) - dołącz go, gdy się pojawi."""
        if self.demo or any(isinstance(p, LibreHardwareMonitor) for p in self.providers):
            return
        lhm = LibreHardwareMonitor(self.cfg)
        if lhm.available():
            self.providers = [lhm] + list(self.providers)
            self.sources = [s for s in self.sources if s != lhm.name]
            self.sources.insert(1 if self.sources and self.sources[0].startswith("system") else 0, lhm.name)
            print("Wykryto LibreHardwareMonitor", flush=True)

    def run(self):
        last_t = time.time()
        last_flush = last_t
        last_redetect = last_t
        next_t = last_t + SAMPLE_INTERVAL
        while True:
            if time.time() - last_redetect >= 30:
                last_redetect = time.time()
                try:
                    self._redetect_lhm()
                except Exception as e:
                    print("redetect error:", e, file=sys.stderr)
            time.sleep(max(0.0, next_t - time.time()))
            next_t += SAMPLE_INTERVAL
            t = time.time()
            if next_t < t:                     # po uśpieniu / zawieszeniu
                next_t = t + SAMPLE_INTERVAL
            try:
                s = self._merge()
            except Exception as e:             # nigdy nie zabijaj wątku
                print("collector error:", e, file=sys.stderr)
                s = {}
            total, src = self._total(s)
            measured = src is not None
            s["total_w"] = total
            if src == "battery" and s.get("cpu_w") is not None:
                self.calib.append(s["battery_w"] - s["cpu_w"] - (s.get("gpu_w") or 0))
            gap = t - last_t
            last_t = t
            dt_ = gap if gap <= MAX_GAP else 0.0
            with self.lock:
                b = self._bucket(int(t // 60) * 60)
                b["secs"] += dt_ if total is not None else 0
                if total is not None:
                    b["wh"] += total * dt_ / 3600
                    b["wh_cpu"] += (s.get("cpu_w") or 0) * dt_ / 3600
                    b["wh_gpu"] += (s.get("gpu_w") or 0) * dt_ / 3600
                    b["measured"] = max(b["measured"], int(measured))
                for m in METRICS:
                    v = s.get(m)
                    if v is not None:
                        b["s"][m] += v
                        b["c"][m] += 1
                for k, mk in (("cpu_t", "max_cpu_t"), ("gpu_t", "max_gpu_t")):
                    if s.get(k) is not None:
                        b[mk] = s[k] if b[mk] is None else max(b[mk], s[k])
                sample = {"t": round(t, 3), "measured": measured, "src": src,
                          **{m: (round(s[m], 2) if s.get(m) is not None else None) for m in METRICS}}
                if "wall_w" in s:
                    sample["wall_w"] = round(s["wall_w"], 2)
                for k in ("battery_w", "battery_state", "battery_pct", "on_ac", "has_battery"):
                    if s.get(k) is not None:
                        sample[k] = round(s[k], 2) if isinstance(s[k], float) else s[k]
                self.live.append(sample)
                self.latest = sample
                if t - last_flush >= FLUSH_INTERVAL:
                    pend, self.pending = self.pending, {}
                    last_flush = t
                else:
                    pend = None
            if pend:
                try:
                    self.store.flush(pend)
                except sqlite3.Error as e:
                    print("db error:", e, file=sys.stderr)
                    with self.lock:                     # nie gub energii - spróbuj później
                        for k, v in pend.items():
                            self.pending.setdefault(k, v)
            for q in list(self.subs):
                try:
                    q.put_nowait(sample)
                except queue.Full:
                    pass

    def lhm_snapshot(self):
        """Ostatnie pełne drzewo sprzętu z LibreHardwareMonitor (lub demo), jeśli świeże."""
        for p in list(self.providers):
            snap = getattr(p, "snapshot", None)
            if snap is not None and time.time() - getattr(p, "snapshot_t", 0) < 15:
                return snap
        return []

    def calibration(self):
        vals = sorted(v for v in self.calib if v is not None)
        if len(vals) < 60:
            return None
        return {"rest_w": vals[len(vals) // 2], "n": len(vals)}

    def pending_between(self, a, b):
        with self.lock:
            agg = {"wh": 0.0, "wh_cpu": 0.0, "wh_gpu": 0.0, "secs": 0.0}
            for ts, bk in self.pending.items():
                if a <= ts < b:
                    for k in agg:
                        agg[k] += bk[k]
            return agg

    def flush_now(self):
        with self.lock:
            pend, self.pending = self.pending, {}
        self.store.flush(pend)


# --------------------------------------------------------------------------- periods

def local_midnight(d: dt.date) -> float:
    return dt.datetime(d.year, d.month, d.day).timestamp()


def month_start(d: dt.date) -> dt.date:
    return d.replace(day=1)


def add_months(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.month - 1 + n, 12)
    return dt.date(d.year + y, m + 1, 1)


def periods(now: dt.datetime):
    today = now.date()
    p = {
        "today": (local_midnight(today), local_midnight(today + dt.timedelta(days=1))),
        "yesterday": (local_midnight(today - dt.timedelta(days=1)), local_midnight(today)),
        "week": (local_midnight(today - dt.timedelta(days=today.weekday())),
                 local_midnight(today + dt.timedelta(days=1))),
        "last24h": (now.timestamp() - 86400, now.timestamp() + 60),
        "month": (local_midnight(month_start(today)), local_midnight(add_months(today, 1))),
        "prev_month": (local_midnight(add_months(today, -1)), local_midnight(month_start(today))),
        "year": (local_midnight(dt.date(today.year, 1, 1)), local_midnight(dt.date(today.year + 1, 1, 1))),
        "all": (0, now.timestamp() + 3600),
    }
    return p


# --------------------------------------------------------------------------- http

class App:
    def __init__(self, cfg, store, collector):
        self.cfg, self.store, self.col = cfg, store, collector
        self.server = None
        self.procs = breakdown.ProcessSampler()
        self.gpu_procs = breakdown.GpuProcSampler()
        self.inventory = breakdown.Inventory(demo=collector.demo)
        if sys.platform.startswith("win") or collector.demo:
            self.inventory.get()                       # spis sprzętu w tle od razu po starcie

    def breakdown(self):
        with self.col.lock:
            s = dict(self.col.latest)
            live = list(self.col.live)
        procs = self.procs.sample()
        gpu = self.gpu_procs.sample()
        laptop = bool(s.get("has_battery")) or self.col.demo_laptop
        res = breakdown.build(s, self.col.lhm_snapshot(), self.cfg, self.inventory.get(), procs, gpu,
                              live, laptop, self.col.calibration(), self.col.names)
        res["errors"] = {k: v for k, v in (("procesy", self.procs.err), ("gpu", self.gpu_procs.err),
                                           ("spis", self.inventory.err)) if v}
        return res

    def energy(self):
        now = dt.datetime.now()
        price = float(self.cfg.get("price_per_kwh") or 0)
        out = {}
        for key, (a, b) in periods(now).items():
            r = self.store.energy_between(a, b)
            pend = self.col.pending_between(a, b)
            for k in ("wh", "wh_cpu", "wh_gpu", "secs"):
                r[k] += pend[k]
            kwh = r["wh"] / 1000
            out[key] = {"kwh": kwh, "kwh_cpu": r["wh_cpu"] / 1000, "kwh_gpu": r["wh_gpu"] / 1000,
                        "cost": kwh * price, "hours_on": r["secs"] / 3600,
                        "avg_w": (r["wh"] * 3600 / r["secs"]) if r["secs"] > 0 else None,
                        "max_cpu_t": r["max_cpu_t"], "max_gpu_t": r["max_gpu_t"]}
        # prognoza na koniec miesiąca: dotychczasowe zużycie + średnia/dobę (liczona od początku
        # miesiąca albo od pierwszego pomiaru, jeśli aplikacja ruszyła w trakcie) * pozostałe doby
        today = now.date()
        now_s = now.timestamp()
        ms_ts = local_midnight(month_start(today))
        me_ts = local_midnight(add_months(today, 1))
        first = self.store.first_ts() or now_s
        tracked_days = max((now_s - max(first, ms_ts)) / 86400, 1 / 24)
        remaining_days = max((me_ts - now_s) / 86400, 0)
        m = out["month"]["kwh"]
        if m > 0:
            proj = m + (m / tracked_days) * remaining_days
            out["month_projection"] = {"kwh": proj, "cost": proj * price,
                                       "based_on_days": round(tracked_days, 2)}
        return out

    def bars(self, mode: str):
        now = dt.datetime.now()
        today = now.date()
        price = float(self.cfg.get("price_per_kwh") or 0)
        if mode == "day":            # godziny dzisiaj
            a = local_midnight(today)
            b = local_midnight(today + dt.timedelta(days=1))
            keys = [(f"{today:%Y-%m-%d} {h:02d}", f"{h:02d}") for h in range(24)]
            fmt = "%Y-%m-%d %H"
        elif mode == "year":         # miesiące tego roku
            a = local_midnight(dt.date(today.year, 1, 1))
            b = local_midnight(dt.date(today.year + 1, 1, 1))
            names = ["sty", "lut", "mar", "kwi", "maj", "cze", "lip", "sie", "wrz", "paź", "lis", "gru"]
            keys = [(f"{today.year}-{m:02d}", names[m - 1]) for m in range(1, 13)]
            fmt = "%Y-%m"
        elif mode == "30d":          # ostatnie 30 dni
            start = today - dt.timedelta(days=29)
            a, b = local_midnight(start), local_midnight(today + dt.timedelta(days=1))
            keys = [((start + dt.timedelta(days=i)).strftime("%Y-%m-%d"),
                     (start + dt.timedelta(days=i)).strftime("%d.%m")) for i in range(30)]
            fmt = "%Y-%m-%d"
        else:                        # "month" - dni bieżącego miesiąca
            ms = month_start(today)
            n = (add_months(today, 1) - ms).days
            a, b = local_midnight(ms), local_midnight(add_months(today, 1))
            keys = [((ms + dt.timedelta(days=i)).strftime("%Y-%m-%d"), str(i + 1)) for i in range(n)]
            fmt = "%Y-%m-%d"
        self.col.flush_now()
        rows = self.store.buckets_local(a, b, fmt)
        res = []
        for k, label in keys:
            r = rows.get(k, {})
            kwh = (r.get("wh") or 0) / 1000
            res.append({"key": k, "label": label, "kwh": kwh,
                        "kwh_cpu": (r.get("wh_cpu") or 0) / 1000, "kwh_gpu": (r.get("wh_gpu") or 0) / 1000,
                        "cost": kwh * price, "hours_on": (r.get("secs") or 0) / 3600})
        return {"mode": mode, "items": res}

    def history(self, rng: str):
        spans = {"1h": (3600, 60), "6h": (6 * 3600, 120), "24h": (86400, 300),
                 "7d": (7 * 86400, 1800), "30d": (30 * 86400, 7200)}
        span, step = spans.get(rng, spans["24h"])
        self.col.flush_now()
        b = time.time() + 60
        rows = self.store.series(b - span - 60, b, step)
        for r in rows:
            r["avg_w"] = r["wh"] * 3600 / step if r.get("wh") is not None else None
        return {"range": rng, "step": step, "points": rows}

    def machine(self):
        return self.cfg.get("machine_name") or socket.gethostname()

    def status(self):
        return {"machine": self.machine(), "sources": self.col.sources,
                "shelly": bool(self.cfg.get("shelly_url")),
                "names": self.col.names, "demo": self.col.demo,
                "config": {k: v for k, v in self.cfg.items() if k not in SECRET_KEYS},
                "platform": sys.platform, "first_ts": self.store.first_ts()}

    def summary(self):
        """Zwięzły stan do odpytywania skryptem / Power Automate / Home Assistant."""
        with self.col.lock:
            s = dict(self.col.latest)
        e = self.energy()
        r = lambda v, d=1: None if v is None else round(v, d)
        return {
            "machine": self.machine(), "time": dt.datetime.now().isoformat(timespec="seconds"),
            "online": bool(s) and time.time() - s.get("t", 0) < 10,
            "power_w": r(s.get("total_w")), "power_measured": bool(s.get("measured")),
            "cpu": {"name": self.col.names.get("cpu"), "load_pct": r(s.get("cpu_l")),
                    "temp_c": r(s.get("cpu_t")), "power_w": r(s.get("cpu_w"))},
            "gpu": {"name": self.col.names.get("gpu"), "load_pct": r(s.get("gpu_l")),
                    "temp_c": r(s.get("gpu_t")), "power_w": r(s.get("gpu_w"))},
            "energy_kwh": {k: r(e[k]["kwh"], 3) for k in ("today", "yesterday", "week", "month", "prev_month", "year", "all")},
            "cost": {k: r(e[k]["cost"], 2) for k in ("today", "month", "year")},
            "month_projection_kwh": r(e.get("month_projection", {}).get("kwh"), 2),
            "currency": self.cfg.get("currency"),
        }


def is_loopback(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        return a.is_loopback
    except ValueError:
        return False


def lan_ips() -> list[str]:
    ips = set()
    try:  # adres interfejsu z trasą domyślną (UDP connect nie wysyła pakietów)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


class Server(ThreadingHTTPServer):
    # Na Windows SO_REUSEADDR pozwala DWÓM procesom nasłuchiwać na tym samym porcie - wyłącz,
    # żeby druga kopia programu dostała błąd zamiast po cichu liczyć energię drugi raz.
    allow_reuse_address = not sys.platform.startswith("win")


def start_tray(port: int):
    """Ikona w zasobniku Windows z bieżącym poborem (tray.ps1, Windows PowerShell + WinForms).
    tray.ps1 sam pilnuje, żeby działała tylko jedna kopia (mutex)."""
    script = os.path.join(APP_DIR, "tray.ps1")
    if not (sys.platform.startswith("win") and os.path.exists(script)):
        return
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), r"System32\WindowsPowerShell\v1.0\powershell.exe")
    try:
        subprocess.Popen([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-File", script, "-Port", str(port)],
                         creationflags=0x08000000, close_fds=True)   # CREATE_NO_WINDOW
        print("Uruchomiono ikonę w zasobniku")
    except OSError as e:
        print("Nie udało się uruchomić ikony w zasobniku:", e)


def stop_lhm_task():
    """Zamknij LibreHardwareMonitor uruchomiony przez nasze zadanie autostartu (Windows)."""
    if not sys.platform.startswith("win"):
        return
    try:
        subprocess.run(["schtasks", "/end", "/tn", "PC Monitor - LibreHardwareMonitor"],
                       capture_output=True, timeout=10, creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        pass


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        server_version = "pcmon/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _send(self, code, body: bytes, ctype="application/json; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _authorized(self, q) -> bool:
            """Loopback zawsze; z sieci - tylko z poprawnym tokenem (?token= lub nagłówek X-Token)."""
            if is_loopback(self.client_address[0]):
                return True
            tok = app.cfg.get("access_token") or ""
            if not tok:
                return False
            given = self.headers.get("X-Token") or (q.get("token") or [""])[0]
            return hmac.compare_digest(given.encode(), tok.encode())

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            p = u.path
            try:
                if p in ("/", "/index.html"):          # sam HTML nie zawiera danych
                    with open(os.path.join(STATIC_DIR, "index.html"), "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                if p == "/api/ping":                   # bez tokenu: czy agent żyje
                    return self._json({"ok": True, "app": "pcmon", "machine": app.machine(),
                                       "auth": not is_loopback(self.client_address[0])})
                if not p.startswith("/api/"):
                    return self._send(404, b'{"error":"not found"}')
                if not self._authorized(q):
                    return self._json({"error": "unauthorized - podaj ?token=..."}, 401)
                if p == "/api/live":
                    with app.col.lock:
                        return self._json({"latest": app.col.latest, "buffer": list(app.col.live)})
                if p == "/api/now":                    # lekki odczyt dla ikony w zasobniku
                    with app.col.lock:
                        return self._json({"latest": app.col.latest, "names": app.col.names})
                if p == "/api/status":
                    return self._json(app.status())
                if p == "/api/summary":
                    return self._json(app.summary())
                if p == "/api/breakdown":
                    return self._json(app.breakdown())
                if p == "/api/energy":
                    return self._json(app.energy())
                if p == "/api/bars":
                    return self._json(app.bars(q.get("mode", ["month"])[0]))
                if p == "/api/history":
                    return self._json(app.history(q.get("range", ["24h"])[0]))
                if p == "/api/stream":
                    return self._stream()
                return self._send(404, b'{"error":"not found"}')
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(n, 65536)) if n else b""
            if u.path == "/api/shutdown":
                # ręczne zamknięcie - tylko z tego komputera; program NIE uruchamia się sam ponownie
                if not is_loopback(self.client_address[0]):
                    return self._json({"error": "zatrzymać można tylko z tego komputera"}, 403)
                try:
                    opts = json.loads(raw or b"{}")
                except ValueError:
                    opts = {}
                self._json({"ok": True})
                print("Zatrzymanie z dashboardu" + (" (razem z LibreHardwareMonitor)" if opts.get("stop_lhm") else ""))
                if opts.get("stop_lhm"):
                    stop_lhm_task()
                if app.server is not None:
                    threading.Thread(target=app.server.shutdown, daemon=True).start()
                return
            if u.path != "/api/config":
                return self._send(404, b'{"error":"not found"}')
            if not self._authorized(urllib.parse.parse_qs(u.query)):
                return self._json({"error": "unauthorized"}, 401)
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                return self._json({"error": "bad json"}, 400)
            for k, default in DEFAULT_CONFIG.items():
                if k in data and k not in SECRET_KEYS:
                    v = data[k]
                    if isinstance(default, (int, float)) and not isinstance(default, bool):
                        v = to_float(v)
                        if v is None:
                            continue
                        if isinstance(default, int) and not isinstance(default, float):
                            v = int(v)
                    else:
                        v = str(v).strip()
                    app.cfg[k] = v
            save_config(app.cfg)
            if not app.col.demo and ("lhm_url" in data or "shelly_url" in data):
                app.col.detect()
            return self._json(app.status())

        def _stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.close_connection = True
            q: queue.Queue = queue.Queue(maxsize=50)
            app.col.subs.append(q)
            try:
                self.wfile.write(b"retry: 3000\n\n")
                self.wfile.flush()
                while True:
                    try:
                        s = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(s)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                if q in app.col.subs:
                    app.col.subs.remove(q)

    return H


def query_remote(url: str, token: str) -> int:
    """python pcmon.py --query http://IP:8787 --token XYZ  -> stan zdalnego komputera."""
    base = url.rstrip("/")
    if "://" not in base:
        base = "http://" + base
    if base.count(":") < 2:
        base += ":8787"
    qs = "?token=" + urllib.parse.quote(token) if token else ""
    try:
        s = http_get_json(base + "/api/summary" + qs, timeout=5)
    except urllib.error.HTTPError as e:
        print(f"Błąd HTTP {e.code} - {'zły lub brak tokenu' if e.code == 401 else e.reason}")
        return 2
    except Exception as e:
        print(f"Brak połączenia z {base}: {e}")
        return 1
    f = lambda v, u="", d=0: "–" if v is None else f"{v:.{d}f}{u}"
    c, g, e, cost = s["cpu"], s["gpu"], s["energy_kwh"], s["cost"]
    cur = s.get("currency") or ""
    print(f"== {s['machine']}  ({s['time']})  {'ONLINE' if s['online'] else 'brak świeżych danych'}")
    print(f"Pobór teraz : {f(s['power_w'], ' W')}  ({'pomiar z gniazdka' if s['power_measured'] else 'szacunek'})")
    print(f"CPU         : {f(c['load_pct'], ' %'):>7} | {f(c['temp_c'], ' °C', 1):>8} | {f(c['power_w'], ' W'):>6} | {c['name'] or ''}")
    print(f"GPU         : {f(g['load_pct'], ' %'):>7} | {f(g['temp_c'], ' °C', 1):>8} | {f(g['power_w'], ' W'):>6} | {g['name'] or ''}")
    print(f"Energia     : dziś {f(e['today'], ' kWh', 3)} ({f(cost['today'], ' ' + cur, 2)}) | "
          f"miesiąc {f(e['month'], ' kWh', 2)} ({f(cost['month'], ' ' + cur, 2)}) | rok {f(e['year'], ' kWh', 1)}")
    if s.get("month_projection_kwh") is not None:
        print(f"Prognoza mc : {f(s['month_projection_kwh'], ' kWh', 1)}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="PC Monitor - pobór mocy, temperatury, obciążenie")
    ap.add_argument("--host", default=None, help="adres nasłuchu (domyślnie 127.0.0.1; z --remote 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--remote", action="store_true", help="udostępnij w sieci LAN (wymaga tokenu)")
    ap.add_argument("--new-token", action="store_true", help="wygeneruj nowy token dostępu")
    ap.add_argument("--demo", action="store_true", help="dane syntetyczne (test UI)")
    ap.add_argument("--demo-laptop", action="store_true", help="dane syntetyczne laptopa na baterii")
    ap.add_argument("--open", action="store_true", help="otwórz przeglądarkę po starcie")
    ap.add_argument("--no-tray", action="store_true", help="bez ikony z poborem w zasobniku (Windows)")
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--query", metavar="URL", help="odpytaj zdalny PC Monitor i zakończ")
    ap.add_argument("--token", default="", help="token do --query")
    args = ap.parse_args()

    if args.query:
        sys.exit(query_remote(args.query, args.token))

    host = args.host or ("0.0.0.0" if args.remote else "127.0.0.1")
    if sys.stdout is None or sys.stderr is None:      # pythonw.exe (autostart bez okna) -> log do pliku
        os.makedirs(DATA_DIR, exist_ok=True)
        log = open(os.path.join(DATA_DIR, "pcmon.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
        print(f"\n=== start {dt.datetime.now():%Y-%m-%d %H:%M:%S} ===")

    cfg = load_config()
    exposed = not is_loopback(host if host not in ("0.0.0.0", "::", "") else "8.8.8.8")
    if exposed and (args.new_token or not cfg.get("access_token")):
        cfg["access_token"] = secrets.token_urlsafe(12)
        save_config(cfg)

    store = Store(args.db)
    col = Collector(cfg, store, demo=args.demo or args.demo_laptop, demo_laptop=args.demo_laptop)
    app = App(cfg, store, col)
    # Najpierw port, dopiero potem zbieranie danych: druga kopia programu nie może liczyć energii podwójnie.
    try:
        srv = Server((host, args.port), make_handler(app))
    except OSError as e:
        print(f"Port {args.port} jest zajęty - PC Monitor już działa (albo inny program używa portu): {e}")
        sys.exit(3)
    srv.daemon_threads = True
    app.server = srv
    print("Źródła danych:", ", ".join(col.sources) or "BRAK (sprawdź README)")
    if not col.demo and not any(p.name != "os" for p in col.providers):
        print("Uwaga: brak czujników temperatury/mocy. Na Windows uruchom LibreHardwareMonitor "
              "z Remote Web Server (Options -> Remote Web Server -> Run), potem kliknij Zapisz w ustawieniach.")
    col.start()
    if not args.no_tray:
        start_tray(args.port)
    local =f"http://127.0.0.1:{args.port}/" if exposed or host in ("0.0.0.0", "") else f"http://{host}:{args.port}/"
    print(f"PC Monitor działa: {local}  (Ctrl+C aby zakończyć)")
    if exposed:
        tok = cfg["access_token"]
        print("\nDostęp z innego komputera w sieci (otwórz w przeglądarce):")
        for ip in lan_ips() or ["<IP-tego-komputera>"]:
            print(f"   http://{ip}:{args.port}/?token={tok}")
        print(f"Token: {tok}    (nowy: --new-token)")
        print(f"Konsola: python pcmon.py --query http://{(lan_ips() or ['IP'])[0]}:{args.port} --token {tok}\n")
    if args.open:
        threading.Timer(1.0, lambda: webbrowser.open(local)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        col.flush_now()
        srv.server_close()
        print(f"Zatrzymano {dt.datetime.now():%Y-%m-%d %H:%M:%S}. Zapisano dane. Do zobaczenia.")


if __name__ == "__main__":
    main()
