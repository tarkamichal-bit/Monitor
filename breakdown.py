"""
PC Monitor v2 - rozpiska poboru mocy ("na co idzie prąd") i analiza obciążenia.

Co jest MIERZONE (czujniki):  CPU (pakiet, rdzenie, na Intelu też RAM przez RAPL "CPU Memory"),
                              karta graficzna, moc rozładowania baterii (laptop na baterii),
                              gniazdko Shelly (cały komputer).
Co jest SZACOWANE:            dyski (wg aktywności), RAM (gdy brak RAPL), wentylatory (wg obrotów),
                              urządzenia USB (wg rodzaju), płyta główna/chipset, ekran laptopa,
                              straty zasilacza. Każda pozycja ma znacznik kind = measured/derived/estimated.

Procesy: udział w CPU liczony z czasów procesora (Windows: GetProcessTimes, Linux: /proc),
         udział w GPU (Windows): liczniki wydajności "GPU Engine" przez PDH (angielskie nazwy,
         działają też na polskim Windows dzięki PdhAddEnglishCounterW).
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time

IS_WIN = sys.platform.startswith("win")
NO_WINDOW = 0x08000000

# ---------------------------------------------------------------------------------------------
# Typowe wartości poboru [W] - SZACUNKI. (idle, aktywny). Źródła w README (sekcja "Skąd liczby").
# ---------------------------------------------------------------------------------------------
TYPICAL = {
    # RAM: ~3 W / moduł DDR4 8 GB (Tom's Hardware), DDR5 < 3 W / moduł pod obciążeniem (Igor's Lab, OCinside).
    #      Pobór w spoczynku na moduł: brak dobrych danych -> dolna wartość to [domysł].
    "ram_ddr4_dimm":   (1.5, 3.0),
    "ram_ddr5_dimm":   (1.0, 3.0),
    "ram_sodimm":      (0.5, 2.0),     # [domysł] - brak pomiarów SO-DIMM/LPDDR5
    "ram_unknown":     (1.0, 3.0),
    # NVMe: 0,03-0,055 W w spoczynku (APST), ~5-6 W odczyt/zapis (karty katalogowe Samsung 970/980/990)
    "nvme":            (0.05, 6.0),
    # SATA SSD: ~0,03 W spoczynek, 2,2-2,5 W średnio przy pracy (Samsung 870 EVO)
    "ssd_sata":        (0.03, 2.5),
    # HDD 3,5": 3,1-6,1 W spoczynek, 4,7-6,8 W praca (Seagate BarraCuda, WD Blue - zależnie od modelu)
    "hdd_35":          (4.0, 5.5),
    # HDD 2,5": 0,5-1,3 W spoczynek, 1,4-1,7 W praca (WD Blue mobile; pomiar Tom's Hardware)
    "hdd_25":          (0.8, 1.7),
    # zewnętrzny dysk USB 2,5": 2,5-3,5 W przy pracy (AnandTech, WD My Passport)
    "disk_usb":        (1.0, 3.5),
    # wentylator 120 mm: 1,68 W maks. (Noctua NF-A12x25: 0,14 A x 12 V); przy niższych obrotach P ~ obroty^3
    "fan_max":         1.7,
    "fan_ref_rpm":     2000.0,
    # chipset: Intel Z790 6 W (Intel ARK), AMD Promontory 21 ~7 W na układ (X670 = 2 układy ~14 W);
    # do tego VRM, LAN, audio - brak pomiarów samej płyty -> całość to [szacunek]
    "board_desktop":   (8.0, 15.0),
    "board_laptop":    (1.5, 3.5),     # [domysł]: Wi-Fi w spoczynku < 0,2 W, reszta bez dobrych danych
    # ekran laptopa: 13" ~2 W; 15,6" FHD maks. 4,4-5,1 W (karty katalogowe BOE); jasność min->maks +3 W
    "screen_laptop":   (2.0, 5.0),
}
USB_TYPICAL = {          # (W, opis) - wg rodzaju urządzenia; źródła głównie pomiary hobbystyczne [szacunek]
    "hid":       (0.2, "klawiatura / mysz (~0,1-0,3 W)"),
    "camera":    (1.2, "kamera (~1,2 W podczas pracy)"),
    "audio":     (0.5, "słuchawki / karta dźwiękowa [domysł]"),
    "bluetooth": (0.3, "Bluetooth [domysł]"),
    "net":       (1.0, "karta sieciowa / Wi-Fi USB [domysł]"),
    "phone":     (2.5, "telefon / tablet - jeśli się ładuje: 2,5 W (USB 2.0) do 7,5 W (ładowanie BC 1.2)"),
    "storage":   (3.0, "dysk / pamięć USB (dysk 2,5\": 2,5-3,5 W)"),
    "printer":   (0.5, "drukarka / skaner (główne zasilanie osobne)"),
    "other":     (0.5, "inne urządzenie USB [domysł]"),
}


# =============================================================================================
# Procesy: udział w CPU
# =============================================================================================
class ProcessSampler:
    def __init__(self):
        self.lock = threading.Lock()
        self.prev = None        # (t, {pid: (name, cpu_s)})
        self.ncpu = os.cpu_count() or 1
        self.err = None
        if IS_WIN:
            self._init_win()

    # ---- Windows (ctypes, bez zależności)
    def _init_win(self):
        from ctypes import wintypes as wt
        self.wt = wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)

        class FILETIME(ctypes.Structure):
            _fields_ = [("lo", wt.DWORD), ("hi", wt.DWORD)]
        self.FILETIME = FILETIME
        psapi.EnumProcesses.argtypes = [ctypes.POINTER(wt.DWORD), wt.DWORD, ctypes.POINTER(wt.DWORD)]
        psapi.EnumProcesses.restype = wt.BOOL
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(FILETIME)] * 4
        k32.GetProcessTimes.restype = wt.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        self.k32, self.psapi = k32, psapi

    def _snap_win(self):
        wt = self.wt
        n = 4096
        while True:
            arr = (wt.DWORD * n)()
            needed = wt.DWORD(0)
            if not self.psapi.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(needed)):
                raise OSError("EnumProcesses")
            if needed.value < ctypes.sizeof(arr):
                break
            n *= 2
        count = needed.value // ctypes.sizeof(wt.DWORD)
        out = {}
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        buf = ctypes.create_unicode_buffer(1024)
        c, e, k, u = self.FILETIME(), self.FILETIME(), self.FILETIME(), self.FILETIME()
        for i in range(count):
            pid = arr[i]
            if pid == 0:
                continue
            h = self.k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                continue
            try:
                if not self.k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                    continue
                cpu = (((k.hi << 32) | k.lo) + ((u.hi << 32) | u.lo)) / 1e7
                size = wt.DWORD(len(buf))
                name = "System" if pid == 4 else f"pid {pid}"
                if self.k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    name = os.path.basename(buf.value) or name
                out[pid] = (name, cpu)
            finally:
                self.k32.CloseHandle(h)
        return out

    # ---- Linux (/proc)
    def _snap_linux(self):
        tick = os.sysconf("SC_CLK_TCK")
        out = {}
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/stat", "r") as f:
                    st = f.read()
                rp = st.rfind(")")
                name = st[st.find("(") + 1:rp]
                fields = st[rp + 2:].split()
                cpu = (int(fields[11]) + int(fields[12])) / tick
                out[int(d)] = (name, cpu)
            except (OSError, ValueError, IndexError):
                continue
        return out

    def _snap(self):
        return self._snap_win() if IS_WIN else self._snap_linux()

    def sample(self, top=12):
        """Lista procesów (zgrupowanych po nazwie) z % CPU całego komputera."""
        with self.lock:
            try:
                now = time.time()
                if not self.prev or now - self.prev[0] > 30:
                    self.prev = (now, self._snap())
                    time.sleep(1.0)
                    now = time.time()
                cur = self._snap()
                t0, old = self.prev
                self.prev = (now, cur)
            except Exception as e:          # nigdy nie wywracaj API
                self.err = str(e)
                return []
        dt = max(now - t0, 0.2)
        agg = {}
        for pid, (name, cpu) in cur.items():
            o = old.get(pid)
            if not o or o[0] != name:
                continue
            d = max(cpu - o[1], 0.0)
            a = agg.setdefault(name, {"name": name, "cpu": 0.0, "count": 0, "pids": []})
            a["cpu"] += d / (dt * self.ncpu) * 100.0
            a["count"] += 1
            a["pids"].append(pid)
        rows = sorted(agg.values(), key=lambda r: -r["cpu"])
        return rows[: max(top, 40)]


# =============================================================================================
# Procesy: udział w GPU (Windows, liczniki "GPU Engine" przez PDH)
# =============================================================================================
class GpuProcSampler:
    PDH_FMT_DOUBLE = 0x00000200      # pdh.h
    PDH_MORE_DATA = 0x800007D2       # pdhmsg.h (Microsoft Learn: PDH error codes)

    def __init__(self):
        self.lock = threading.Lock()
        self.ok = IS_WIN
        self.q = self.c = None
        self.last = 0.0
        self.err = None

    def _init(self):
        from ctypes import wintypes as wt
        pdh = ctypes.WinDLL("pdh")
        H = ctypes.c_void_p
        pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(H)]
        pdh.PdhAddEnglishCounterW.argtypes = [H, wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(H)]
        pdh.PdhAddCounterW.argtypes = [H, wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(H)]
        pdh.PdhRemoveCounter.argtypes = [H]
        pdh.PdhCollectQueryData.argtypes = [H]
        pdh.PdhGetCounterInfoW.argtypes = [H, ctypes.c_ubyte, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        pdh.PdhGetFormattedCounterArrayW.argtypes = [H, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                                     ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        for f in ("PdhOpenQueryW", "PdhAddEnglishCounterW", "PdhAddCounterW", "PdhRemoveCounter",
                  "PdhCollectQueryData", "PdhGetCounterInfoW", "PdhGetFormattedCounterArrayW"):
            getattr(pdh, f).restype = ctypes.c_uint32

        class INFO_HEAD(ctypes.Structure):          # początek PDH_COUNTER_INFO_W
            _fields_ = [("dwLength", wt.DWORD), ("dwType", wt.DWORD), ("CVersion", wt.DWORD),
                        ("CStatus", wt.DWORD), ("lScale", ctypes.c_long), ("lDefaultScale", ctypes.c_long),
                        ("dwUserData", ctypes.c_size_t), ("dwQueryUserData", ctypes.c_size_t),
                        ("szFullPath", ctypes.c_wchar_p)]

        class FMTVAL(ctypes.Structure):             # PDH_FMT_COUNTERVALUE (union -> double)
            _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]

        class ITEM(ctypes.Structure):               # PDH_FMT_COUNTERVALUE_ITEM_W
            _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", FMTVAL)]

        self.pdh, self.wt, self.ITEM = pdh, wt, ITEM
        q = H()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
            raise OSError("PdhOpenQuery")
        # angielska nazwa -> zlokalizowana ścieżka z wieloznacznikiem -> PdhAddCounter (rozwija instancje)
        ce = H()
        st = pdh.PdhAddEnglishCounterW(q, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(ce))
        if st != 0:
            raise OSError(f"PdhAddEnglishCounter 0x{st:08X}")
        size = wt.DWORD(0)
        pdh.PdhGetCounterInfoW(ce, 0, ctypes.byref(size), None)
        buf = ctypes.create_string_buffer(max(size.value, ctypes.sizeof(INFO_HEAD)))
        st = pdh.PdhGetCounterInfoW(ce, 0, ctypes.byref(size), buf)
        path = ctypes.cast(buf, ctypes.POINTER(INFO_HEAD)).contents.szFullPath if st == 0 else None
        pdh.PdhRemoveCounter(ce)
        c = H()
        st = pdh.PdhAddCounterW(q, path or r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(c))
        if st != 0:
            raise OSError(f"PdhAddCounter 0x{st:08X}")
        self.q, self.c = q, c
        pdh.PdhCollectQueryData(q)
        self.last = time.time()

    def sample(self):
        """{pid: % GPU} - jak 'GPU' w Menedżerze zadań (najbardziej zajęty silnik danego procesu)."""
        if not self.ok:
            return {}
        with self.lock:
            try:
                if self.q is None:
                    self._init()
                    time.sleep(1.0)
                elif time.time() - self.last > 20:
                    self.pdh.PdhCollectQueryData(self.q)
                    time.sleep(1.0)
                self.pdh.PdhCollectQueryData(self.q)
                self.last = time.time()
                wt = self.wt
                size, count = wt.DWORD(0), wt.DWORD(0)
                st = self.pdh.PdhGetFormattedCounterArrayW(self.c, self.PDH_FMT_DOUBLE, ctypes.byref(size),
                                                           ctypes.byref(count), None)
                if st != self.PDH_MORE_DATA or size.value == 0:
                    return {}
                buf = ctypes.create_string_buffer(size.value)
                st = self.pdh.PdhGetFormattedCounterArrayW(self.c, self.PDH_FMT_DOUBLE, ctypes.byref(size),
                                                           ctypes.byref(count), buf)
                if st != 0:
                    return {}
                items = ctypes.cast(buf, ctypes.POINTER(self.ITEM * count.value)).contents
                per = {}
                for it in items:
                    if it.FmtValue.CStatus not in (0, 1):
                        continue
                    m = re.search(r"pid_(\d+)_.*engtype_([A-Za-z0-9]+)", it.szName or "")
                    if not m:
                        continue
                    key = (int(m.group(1)), m.group(2))
                    per[key] = per.get(key, 0.0) + it.FmtValue.doubleValue
                out = {}
                for (pid, _eng), v in per.items():
                    out[pid] = max(out.get(pid, 0.0), min(v, 100.0))
                return out
            except Exception as e:
                self.err = str(e)
                self.ok = False                       # nie próbuj co chwilę
                return {}


# =============================================================================================
# Spis sprzętu (RAM, dyski, USB) - raz na 10 min
# =============================================================================================
PS_INVENTORY = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$o = [ordered]@{}
$o.ram = @(Get-CimInstance Win32_PhysicalMemory | ForEach-Object {
    [ordered]@{ capacity = [double]$_.Capacity; type = [int]$_.SMBIOSMemoryType; form = [int]$_.FormFactor; speed = [int]$_.Speed } })
$o.disks = @(Get-PhysicalDisk | ForEach-Object {
    [ordered]@{ name = [string]$_.FriendlyName; media = [int]$_.MediaType; bus = [int]$_.BusType; size = [double]$_.Size; rpm = [double]$_.SpindleSpeed } })
$o.usb = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\VID_*' } | ForEach-Object {
    [ordered]@{ name = [string]$_.FriendlyName; cls = [string]$_.Class; id = [string]$_.InstanceId } })
$o | ConvertTo-Json -Depth 4 -Compress
"""


class Inventory:
    def __init__(self, demo=False):
        self.demo = demo
        self.data = None
        self.t = 0.0
        self.busy = False
        self.lock = threading.Lock()
        self.err = None

    def get(self):
        """Zwraca ostatni spis (może być None przy pierwszym wywołaniu); odświeża w tle."""
        with self.lock:
            stale = time.time() - self.t > 600
            if (self.data is None or stale) and not self.busy:
                self.busy = True
                threading.Thread(target=self._refresh, daemon=True).start()
            return self.data

    def _refresh(self):
        try:
            if self.demo:
                d = demo_inventory()
            elif IS_WIN:
                d = self._win()
            else:
                d = self._linux()
            with self.lock:
                self.data, self.t = d, time.time()
        except Exception as e:
            self.err = str(e)
            with self.lock:
                self.data, self.t = self.data or {"ram": [], "disks": [], "usb": []}, time.time()
        finally:
            self.busy = False

    @staticmethod
    def _win():
        ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), r"System32\WindowsPowerShell\v1.0\powershell.exe")
        enc = base64.b64encode(PS_INVENTORY.encode("utf-16-le")).decode()
        r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
                           capture_output=True, timeout=60, creationflags=NO_WINDOW)
        d = json.loads(r.stdout.decode("utf-8", errors="replace").strip() or "{}")
        for k in ("ram", "disks", "usb"):            # PowerShell 5.1 potrafi zwinąć 1-elementową tablicę
            v = d.get(k) or []
            d[k] = v if isinstance(v, list) else [v]
        return d

    @staticmethod
    def _linux():
        disks = []
        for dev in sorted(os.listdir("/sys/block")) if os.path.isdir("/sys/block") else []:
            if dev.startswith(("loop", "ram", "zram", "dm-", "sr")):
                continue
            base = f"/sys/block/{dev}"
            try:
                rot = open(f"{base}/queue/rotational").read().strip() == "1"
                model = open(f"{base}/device/model").read().strip() if os.path.exists(f"{base}/device/model") else dev
            except OSError:
                continue
            bus = 17 if dev.startswith("nvme") else (7 if "/usb" in os.path.realpath(base) else 11)
            disks.append({"name": model, "media": 3 if rot else 4, "bus": bus, "size": 0, "rpm": 0})
        usb = []
        for d in glob_safe("/sys/bus/usb/devices/*/product"):
            try:
                name = open(d).read().strip()
                cls = open(os.path.join(os.path.dirname(d), "bDeviceClass")).read().strip()
            except OSError:
                continue
            if cls == "09":       # hub
                continue
            usb.append({"name": name, "cls": "", "id": "USB\\" + os.path.basename(os.path.dirname(d))})
        return {"ram": [], "disks": disks, "usb": usb}


def glob_safe(pattern):
    import glob
    try:
        return glob.glob(pattern)
    except OSError:
        return []


def demo_inventory():
    G = 1024 ** 3
    return {
        "ram": [{"capacity": 16 * G, "type": 34, "form": 8, "speed": 6000}] * 2,
        "disks": [{"name": "Samsung SSD 990 PRO 2TB", "media": 4, "bus": 17, "size": 2e12, "rpm": 0},
                  {"name": "ST4000DM004-2U9104", "media": 3, "bus": 11, "size": 4e12, "rpm": 5400}],
        "usb": [{"name": "Logitech USB Receiver", "cls": "HIDClass", "id": "USB\\VID_046D&PID_C52B\\1"},
                {"name": "HD Pro Webcam C920", "cls": "Camera", "id": "USB\\VID_046D&PID_082D\\2"},
                {"name": "USB Audio Device", "cls": "MEDIA", "id": "USB\\VID_0D8C&PID_0014\\3"},
                {"name": "Apple iPhone", "cls": "WPD", "id": "USB\\VID_05AC&PID_12A8\\4"}],
    }


# =============================================================================================
# Pomocnicze: czujniki z LibreHardwareMonitor
# =============================================================================================
def sensors(hw, stype=None):
    return [(t, n, v) for t, n, v in hw.get("sensors", []) if stype is None or t == stype]


def find(hw, stype, *names):
    low = {n.lower(): v for t, n, v in hw.get("sensors", []) if t == stype}
    for nm in names:
        if nm in low:
            return low[nm]
    return None


def usb_category(classes, names):
    cl = {c.lower() for c in classes}
    blob = " ".join(names).lower()
    if cl & {"camera", "image"} or "cam" in blob:
        return "camera"
    if cl & {"wpd", "androidusbdevice"} or any(x in blob for x in ("iphone", "android", "phone", "telefon")):
        return "phone"
    if cl & {"media", "audioendpoint"} or any(x in blob for x in ("audio", "headset", "słuchawk")):
        return "audio"
    if "bluetooth" in cl or "bluetooth" in blob:
        return "bluetooth"
    if "net" in cl or "wireless" in blob or "wi-fi" in blob:
        return "net"
    if cl & {"diskdrive", "scsiadapter", "wpdbusenum"} or "storage" in blob or "mass" in blob:
        return "storage"
    if cl & {"printer", "printqueue"}:
        return "printer"
    if cl & {"hidclass", "keyboard", "mouse", "xnagamepad", "xboxcomposite"}:
        return "hid"
    return "other"


GENERIC_USB = re.compile(r"composite|złożone|input device|wejściow|hub|koncentrator|generic|ogólne|root", re.I)


def group_usb(usb_list):
    """Grupuje wpisy PnP 'USB\\VID_xxxx&PID_yyyy...' w fizyczne urządzenia."""
    groups = {}
    for d in usb_list:
        m = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", (d.get("id") or "").upper())
        key = m.group(0) if m else d.get("id")
        g = groups.setdefault(key, {"names": [], "classes": []})
        if d.get("name"):
            g["names"].append(d["name"])
        if d.get("cls"):
            g["classes"].append(d["cls"])
    out = []
    for key, g in groups.items():
        cls = {c.lower() for c in g["classes"]}
        nice = [n for n in g["names"] if not GENERIC_USB.search(n)]
        if not nice and cls <= {"usb"}:          # sam koncentrator / kontroler
            continue
        name = max(nice, key=len) if nice else (g["names"][0] if g["names"] else key)
        out.append({"name": name, "cat": usb_category(g["classes"], g["names"]), "key": key})
    return out


def disk_profile(name, media=0, bus=0, rpm=0):
    n = (name or "").lower()
    if bus == 7 or "usb" in n:
        return "disk_usb", "dysk USB"
    if bus == 17 or "nvme" in n:
        return "nvme", "SSD NVMe"
    if media == 3 or (rpm and rpm > 0) or re.search(r"\b(st\d{3,}|wd\d{2,}|hdd|barracuda|ironwolf|toshiba dt|hgst)", n):
        if any(x in n for x in ("2.5", "mobile", "laptop", "st1000lm", "st2000lm", "wd10spzx", "wd20spzx")):
            return "hdd_25", "dysk HDD 2,5\""
        return "hdd_35", "dysk HDD 3,5\""
    if media == 4 or "ssd" in n:
        return "ssd_sata", "SSD SATA"
    return "ssd_sata", "dysk (typ nieznany)"


def lerp(lo_hi, frac):
    lo, hi = lo_hi
    return lo + (hi - lo) * max(0.0, min(1.0, frac))


# =============================================================================================
# Rozpiska
# =============================================================================================
def build(sample: dict, hws: list, cfg: dict, inv: dict | None, procs: list, gpu_pids: dict,
          live: list, laptop: bool, calib: dict | None, names: dict) -> dict:
    s = sample or {}
    items = []

    def add(group, name, w, kind, detail="", key=None):
        if w is None:
            return
        items.append({"group": group, "name": name, "w": round(max(float(w), 0.0), 2), "kind": kind,
                      "detail": detail, "key": key or name})

    by_kind = {}
    for h in hws or []:
        by_kind.setdefault(h["kind"], []).append(h)
    cpu_hw = (by_kind.get("cpu") or [None])[0]
    cpu_l = s.get("cpu_l") or 0.0

    # ---------------- Procesor
    pkg = find(cpu_hw, "Power", "cpu package", "package") if cpu_hw else None
    if pkg is None:
        pkg = s.get("cpu_w")
    cores = None
    ram_measured = None
    platform = None
    if cpu_hw:
        cores = find(cpu_hw, "Power", "cpu cores")
        if cores is None:
            per_core = [v for t, n, v in sensors(cpu_hw, "Power") if re.match(r"core #\d+ \(smu\)", n.lower())]
            cores = sum(per_core) if per_core else None
        ram_measured = find(cpu_hw, "Power", "cpu memory")
        platform = find(cpu_hw, "Power", "cpu platform")
    igpu_note = ""
    gpus = by_kind.get("gpu") or []
    if any(g.get("prio", 2) < 2 for g in gpus) or (s.get("gpu_w") is None and names.get("gpu")):
        igpu_note = " (zawiera grafikę zintegrowaną)"
    if pkg is not None:
        if cores is not None and 0 < cores <= pkg:
            add("Procesor", "Rdzenie procesora", cores, "measured", f"obciążenie CPU {cpu_l:.0f}%", "cpu_cores")
            add("Procesor", "Reszta procesora: cache, kontroler pamięci, I/O" + igpu_note, pkg - cores, "derived",
                "pakiet minus rdzenie", "cpu_uncore")
        else:
            add("Procesor", "Procesor (cały układ)" + igpu_note, pkg, "measured", f"obciążenie CPU {cpu_l:.0f}%", "cpu")

    # ---------------- Pamięć RAM
    if ram_measured is not None:
        add("Pamięć RAM", "Pamięć RAM (pomiar Intel RAPL)", ram_measured, "measured", "", "ram")
    elif inv and inv.get("ram"):
        mods = inv["ram"]
        for i, m in enumerate(mods, 1):
            gb = (m.get("capacity") or 0) / 1024 ** 3
            t = {26: "DDR4", 34: "DDR5", 24: "DDR3"}.get(m.get("type"), "")
            if m.get("form") == 12:
                prof, label = "ram_sodimm", f"SO-DIMM {t}".strip()
            else:
                prof = {26: "ram_ddr4_dimm", 34: "ram_ddr5_dimm"}.get(m.get("type"), "ram_unknown")
                label = f"DIMM {t}".strip()
            w = lerp(TYPICAL[prof], min(cpu_l / 70.0, 1.0))   # ruch w pamięci ~ obciążenie CPU (przybliżenie)
            add("Pamięć RAM", f"Moduł RAM #{i}: {label} {gb:.0f} GB", w, "estimated",
                f"{m.get('speed') or '?'} MT/s", f"ram{i}")
    elif laptop:
        add("Pamięć RAM", "Pamięć RAM (wlutowana / brak danych)", lerp(TYPICAL["ram_sodimm"], cpu_l / 70.0),
            "estimated", "", "ram")

    # ---------------- Karta graficzna
    dg = [g for g in gpus if g.get("prio", 2) >= 2]
    if s.get("gpu_w") is not None:
        gname = (dg[0]["name"] if dg else names.get("gpu")) or "Karta graficzna"
        add("Karta graficzna", gname, s["gpu_w"], "measured", f"obciążenie GPU {(s.get('gpu_l') or 0):.0f}%", "gpu")

    # ---------------- Dyski
    storage = by_kind.get("storage") or []
    inv_disks = list((inv or {}).get("disks") or [])
    used_inv = set()
    for h in storage:
        act = find(h, "Load", "total activity") or 0.0
        match = None
        for i, d in enumerate(inv_disks):
            dn = (d.get("name") or "").lower()
            if i not in used_inv and dn and (dn in h["name"].lower() or h["name"].lower() in dn):
                match = d
                used_inv.add(i)
                break
        hid = (h.get("hid") or "").lower()
        hint_bus = 17 if "/nvme" in hid else 0
        prof, label = disk_profile(h["name"], *(([match.get("media", 0), match.get("bus", 0), match.get("rpm", 0)])
                                                if match else [3 if "/hdd" in hid else 0, hint_bus, 0]))
        w = lerp(TYPICAL[prof], act / 100.0)
        add("Dyski", f"{h['name']} ({label})", w, "estimated", f"aktywność {act:.0f}%", "disk:" + h["name"])
    for i, d in enumerate(inv_disks):
        if i in used_inv or storage:
            continue
        prof, label = disk_profile(d.get("name"), d.get("media", 0), d.get("bus", 0), d.get("rpm", 0))
        add("Dyski", f"{d.get('name')} ({label})", TYPICAL[prof][0], "estimated", "aktywność nieznana", "disk:" + str(d.get("name")))

    # ---------------- Chłodzenie
    fans = []
    for h in (by_kind.get("board") or []) + (by_kind.get("cooler") or []):
        for t, n, v in sensors(h, "Fan"):
            if v and v > 50 and "gpu" not in n.lower():
                fans.append((n, v))
    for n, rpm in fans:
        w = max(0.2, TYPICAL["fan_max"] * min(1.0, rpm / TYPICAL["fan_ref_rpm"]) ** 3)   # P ~ obroty^3
        add("Chłodzenie", f"Wentylator: {n}", w, "estimated", f"{rpm:.0f} obr./min", "fan:" + n)

    # ---------------- USB
    for d in group_usb((inv or {}).get("usb") or []):
        w, desc = USB_TYPICAL[d["cat"]]
        add("Urządzenia USB", d["name"], w, "estimated", desc, "usb:" + d["key"])

    # ---------------- Płyta główna, ekran, sieć
    if laptop:
        add("Płyta główna i inne", "Płyta główna, chipset, Wi-Fi, audio", lerp(TYPICAL["board_laptop"], cpu_l / 100),
            "estimated", "", "board")
        add("Płyta główna i inne", "Ekran laptopa (podświetlenie)", sum(TYPICAL["screen_laptop"]) / 2, "estimated",
            "zależy mocno od jasności", "screen")
    else:
        add("Płyta główna i inne", "Płyta główna: chipset, sekcja zasilania (VRM), LAN, audio",
            lerp(TYPICAL["board_desktop"], cpu_l / 100), "estimated", "", "board")

    # ---------------- Bateria (ładowanie)
    if s.get("battery_state") == "charging" and s.get("battery_w"):
        add("Bateria", "Ładowanie baterii", s["battery_w"], "measured", f"poziom {s.get('battery_pct') or '?'}%", "charge")

    # ---------------- Bilans
    eff = min(max(float(cfg.get("psu_efficiency") or 0.9), 0.5), 1.0)
    src = s.get("src")
    total = s.get("total_w")
    meas_sum = sum(i["w"] for i in items if i["kind"] in ("measured", "derived"))
    est_sum = sum(i["w"] for i in items if i["kind"] == "estimated")
    notes = []
    dc_ref = None
    if src == "battery" and total:
        dc_ref = total
    elif src == "wall" and total:
        dc_ref = total * eff
        add("Straty", f"Straty zasilacza (sprawność {eff * 100:.0f}%)", total - dc_ref, "estimated", "ciepło w zasilaczu", "psu")
    if dc_ref is not None:
        rest = dc_ref - meas_sum - est_sum
        if rest >= 0:
            add("Pozostałe", "Nieprzypisane (niezmierzone elementy, niedokładność szacunków)", rest, "derived",
                "różnica: pomiar całości minus rozpisane pozycje", "unassigned")
        elif est_sum > 0:
            f = max(dc_ref - meas_sum, 0) / est_sum
            for i in items:
                if i["kind"] == "estimated" and i["key"] != "psu":
                    i["w"] = round(i["w"] * f, 2)
            notes.append(f"Szacunki zostały przeskalowane ×{f:.2f}, żeby suma zgadzała się ze zmierzonym poborem.")
        model_total = total
    else:
        dc_model = meas_sum + est_sum
        loss = dc_model / eff - dc_model
        add("Straty", f"Straty zasilacza (sprawność {eff * 100:.0f}%)", loss, "estimated", "ciepło w zasilaczu", "psu")
        mon = float(cfg.get("include_monitor_w") or 0)
        if mon:
            add("Płyta główna i inne", "Monitor (z ustawień)", mon, "estimated", "", "monitor")
        model_total = dc_model / eff + mon

    # ---------------- Procesy: ≈W
    gpu_total_util = sum(gpu_pids.values()) if gpu_pids else 0.0
    cpu_ws = [x.get("cpu_w") for x in live if x.get("cpu_w") is not None]
    gpu_ws = [x.get("gpu_w") for x in live if x.get("gpu_w") is not None]
    cpu_idle = min(cpu_ws) if cpu_ws else 0.0
    gpu_idle = min(gpu_ws) if gpu_ws else 0.0
    cpu_dyn = max((pkg or 0) - cpu_idle, 0.0)
    gpu_dyn = max((s.get("gpu_w") or 0) - gpu_idle, 0.0)
    # dziel moc wg udziału w CAŁYM obciążeniu procesora (nie tylko widocznych procesów)
    cpu_total_proc = max(sum(p["cpu"] for p in procs), s.get("cpu_l") or 0.0, 1e-9)
    plist = []
    for p in procs:
        g = sum(gpu_pids.get(pid, 0.0) for pid in p["pids"]) if gpu_pids else None
        w = cpu_dyn * (p["cpu"] / cpu_total_proc)
        if g and gpu_total_util > 0:
            w += gpu_dyn * (g / gpu_total_util)
        plist.append({"name": p["name"], "count": p["count"], "cpu": round(p["cpu"], 1),
                      "gpu": round(g, 1) if g is not None else None, "w": round(w, 1)})
    plist.sort(key=lambda r: (-(r["w"]), -(r["cpu"])))
    plist = [p for p in plist if p["name"].lower() not in ("idle", "system idle process")
             and (p["cpu"] >= 0.1 or (p["gpu"] or 0) >= 0.5)][:12]

    # ---------------- Wnioski ("dlaczego tyle?")
    hints = []
    if plist and plist[0]["cpu"] >= 10:
        p = plist[0]
        hints.append({"level": "warn" if p["cpu"] >= 25 else "info",
                      "text": f"Najwięcej pracy daje procesowi „{p['name']}”"
                              + (f" ({p['count']} procesy)" if p["count"] > 1 else "")
                              + f": {p['cpu']:.0f}% całego procesora, ≈{p['w']:.0f} W."})
    gtop = max((p for p in plist if p["gpu"]), key=lambda r: r["gpu"], default=None)
    if gtop and gtop["gpu"] >= 15:
        hints.append({"level": "info", "text": f"Kartę graficzną najbardziej obciąża „{gtop['name']}” ({gtop['gpu']:.0f}%)."})
    if s.get("gpu_w") and s["gpu_w"] >= 35 and (s.get("gpu_l") or 0) < 10:
        hints.append({"level": "warn", "text": f"Karta graficzna pobiera {s['gpu_w']:.0f} W prawie bez obciążenia. "
                      "Częsta przyczyna: kilka monitorów albo wysokie odświeżanie (karta nie obniża taktowania pamięci). "
                      "Sprawdź, czy przy jednym monitorze / 60 Hz pobór spada."})
    if cpu_ws and len(cpu_ws) > 60:
        idle_lim = 12 if laptop else 30
        if cpu_idle >= idle_lim:
            hints.append({"level": "warn", "text": f"Procesor nawet w najspokojniejszym momencie ostatnich minut pobierał "
                          f"{cpu_idle:.0f} W. Sprawdź plan zasilania (Zrównoważony) i programy w tle."})
    rest_cfg = float(cfg.get("rest_of_system_w") or 0)
    if src is None:
        comp_rest = sum(i["w"] for i in items if i["kind"] == "estimated" and i["key"] not in ("psu", "monitor"))
        if laptop and rest_cfg >= 20:
            hints.append({"level": "warn", "text": f"To laptop, a w Ustawieniach „reszta zestawu” = {rest_cfg:.0f} W "
                          "(wartość dla komputera stacjonarnego). Dlatego szacowany pobór na dashboardzie jest zawyżony."})
        if abs(comp_rest - rest_cfg) >= 5:
            hints.append({"level": "info", "text": f"Rozpiska komponentów daje {comp_rest:.0f} W na „resztę zestawu”, "
                          f"a w Ustawieniach jest {rest_cfg:.0f} W.", "action": {"rest_of_system_w": round(comp_rest)}})
    if calib and calib.get("rest_w") is not None and src != "battery":
        hints.append({"level": "info", "text": f"Na baterii zmierzyłem, że „reszta” laptopa (poza CPU i GPU) to ≈{calib['rest_w']:.0f} W "
                      f"(z {calib['n']} pomiarów). To najdokładniejsza wartość do Ustawień.",
                      "action": {"rest_of_system_w": round(calib["rest_w"])}})
    for i in items:
        if i["key"].startswith("disk:") and "HDD" in i["name"] and "aktywność" in i["detail"]:
            a = to_num(i["detail"])
            if a is not None and a >= 50:
                hints.append({"level": "info", "text": f"Dysk {i['name']} jest mocno zajęty ({a:.0f}%) — HDD przy pracy pobiera kilka watów więcej."})
    for i in items:
        if i["key"].startswith("usb:") and "telefon" in i["detail"]:
            hints.append({"level": "info", "text": f"Podłączony „{i['name']}” może się ładować z USB — to kilka watów."})
    if s.get("battery_state") == "charging" and s.get("battery_w"):
        hints.append({"level": "info", "text": f"Bateria się ładuje: +{s['battery_w']:.0f} W ponad bieżącą pracę."})

    # ---------------- Surowe czujniki mocy (przejrzystość)
    raw = []
    for h in hws or []:
        for t, n, v in sensors(h, "Power"):
            raw.append({"hw": h["name"], "sensor": n, "w": round(v, 2)})

    return {
        "total_w": total, "src": src, "laptop": laptop, "model_total_w": round(model_total, 1) if model_total else None,
        "items": items, "processes": plist, "hints": hints, "notes": notes, "raw": raw,
        "platform_w": round(platform, 1) if platform is not None else None,
        "inventory_loading": inv is None,
        "gpu_per_process": bool(gpu_pids) or None,
    }


def to_num(text):
    m = re.search(r"-?\d+(?:[.,]\d+)?", text or "")
    return float(m.group(0).replace(",", ".")) if m else None
