"""This computer's own numbers for the run monitor and the run modes: CPU, RAM and commit, disk space, the NVIDIA GPU
and how long ago the owner last touched the keyboard or mouse.

Read in-process with the standard library and ctypes only. No other program is launched and no shell is used.
  Windows  GlobalMemoryStatusEx, GetSystemTimes (CPU % is the change between two samples, never a sleep),
           NVML from the driver (nvml.dll) for the GPU
  Linux    /proc/meminfo and /proc/stat, os.statvfs through shutil.disk_usage, libnvidia-ml if present
Anything that is not available is reported as unavailable, never as zero, and never raises.

This package (hoststats/) is the one place that measures the host. It only calls read-only system information
functions (tests/nightops/test_nightops_launch_sites.py pins which files may import ctypes).
"""

from __future__ import annotations

import ctypes
import os
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path

GB = 1024**3
SAMPLE_EVERY_S = 3.0
HISTORY_SECONDS = 30 * 60
HISTORY_POINTS = 60  # what the page gets: the 30 minutes thinned to this many points
NVML_PATHS_WINDOWS = ("nvml.dll", r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll")
NVML_PATHS_LINUX = ("libnvidia-ml.so.1",)
GPU_UNAVAILABLE = "GPU stats unavailable"


def gb(n: float | int | None) -> float | None:
    return None if n is None else round(n / GB, 2)


# ----------------------------------------------------------------------------------------------- Windows
class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class _FileTime(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]

    def value(self) -> int:
        return (self.hi << 32) | self.lo


def windows_memory() -> dict:
    """RAM and commit (the page file backed limit) from GlobalMemoryStatusEx, in bytes."""
    st = _MemoryStatusEx()
    st.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):  # type: ignore[attr-defined]
        raise OSError("GlobalMemoryStatusEx failed")
    return {"ram_total": st.ullTotalPhys, "ram_free": st.ullAvailPhys, "commit_limit": st.ullTotalPageFile,
            "commit_used": st.ullTotalPageFile - st.ullAvailPageFile}


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def windows_input_idle_seconds() -> float | None:
    """Seconds since the last keyboard or mouse input in this session (GetLastInputInfo), or None if unknown."""
    info = _LastInputInfo()
    info.cbSize = ctypes.sizeof(_LastInputInfo)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):  # type: ignore[attr-defined]
        return None
    now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF  # type: ignore[attr-defined]
    return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0


# Ollama's model runner and server. Their GPU memory counts as the sandbox's own, whatever /api/ps reports for a model.
OLLAMA_PROCESS_NAMES = frozenset({"llama-server.exe", "ollama.exe", "ollama_llama_server.exe", "ollama app.exe"})
GPU_PROCESS_COUNTER = r"\GPU Process Memory(*)\Dedicated Usage"
_PDH_FMT_LARGE = 0x00000400
_PDH_MORE_DATA = 0x800007D2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _PdhValue(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("longValue", ctypes.c_long), ("doubleValue", ctypes.c_double), ("largeValue", ctypes.c_longlong)]
    _fields_ = [("CStatus", ctypes.c_ulong), ("u", _U)]


class _PdhItem(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PdhValue)]


def _process_image_name(pid: int) -> str:
    """The lower-case file name of a process's image (QueryFullProcessImageNameW), or "" if it cannot be opened."""
    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(len(buf))
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
    finally:
        k32.CloseHandle(h)


def windows_gpu_dedicated_by_pid() -> dict[int, int]:
    """Dedicated GPU memory per process id, in bytes, from the "GPU Process Memory" performance counters (PDH)."""
    pdh = ctypes.windll.pdh  # type: ignore[attr-defined]
    query, counter = ctypes.c_void_p(), ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None, None, ctypes.byref(query)) != 0:
        raise OSError("PdhOpenQueryW failed")
    try:
        if pdh.PdhAddEnglishCounterW(query, GPU_PROCESS_COUNTER, None, ctypes.byref(counter)) != 0:
            raise OSError("PdhAddEnglishCounterW failed")
        if pdh.PdhCollectQueryData(query) != 0:
            raise OSError("PdhCollectQueryData failed")
        size, count = ctypes.c_ulong(0), ctypes.c_ulong(0)
        rc = pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), None) & 0xFFFFFFFF
        if rc != _PDH_MORE_DATA or size.value == 0:
            return {}
        buf = (ctypes.c_byte * size.value)()
        if pdh.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), buf) != 0:
            raise OSError("PdhGetFormattedCounterArrayW failed")
        items = ctypes.cast(buf, ctypes.POINTER(_PdhItem))
        out: dict[int, int] = {}
        for i in range(count.value):
            name = items[i].szName or ""  # "pid_1234_luid_0x..._phys_0"
            parts = name.split("_")
            if len(parts) > 1 and parts[0] == "pid" and parts[1].isdigit() and items[i].FmtValue.CStatus == 0:
                pid = int(parts[1])
                out[pid] = out.get(pid, 0) + max(int(items[i].FmtValue.u.largeValue), 0)
        return out
    finally:
        pdh.PdhCloseQuery(query)


def windows_ollama_vram_bytes() -> int | None:
    """Dedicated GPU memory held by Ollama's processes (server and model runners), in bytes."""
    total = 0
    for pid, used in windows_gpu_dedicated_by_pid().items():
        if used and _process_image_name(pid) in OLLAMA_PROCESS_NAMES:
            total += used
    return total


def windows_uptime_seconds() -> float:
    """Seconds since boot (GetTickCount64)."""
    fn = ctypes.windll.kernel32.GetTickCount64  # type: ignore[attr-defined]
    fn.restype = ctypes.c_ulonglong
    return fn() / 1000.0


def windows_cpu_times() -> tuple[int, int]:
    """(busy, total) in 100 ns ticks since boot, from GetSystemTimes. Kernel time includes idle time."""
    idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):  # type: ignore[attr-defined]
        raise OSError("GetSystemTimes failed")
    total = kernel.value() + user.value()
    return total - idle.value(), total


# ----------------------------------------------------------------------------------------------- Linux
def linux_memory(meminfo: str | None = None) -> dict:
    text = meminfo if meminfo is not None else Path("/proc/meminfo").read_text(encoding="utf-8")
    kb: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            kb[key] = int(parts[0]) * 1024
    if "MemTotal" not in kb:
        raise OSError("no MemTotal")
    free = kb.get("MemAvailable", kb.get("MemFree", 0))
    return {"ram_total": kb["MemTotal"], "ram_free": free, "commit_limit": kb.get("CommitLimit"), "commit_used": kb.get("Committed_AS")}


def linux_uptime_seconds(text: str | None = None) -> float:
    raw = text if text is not None else Path("/proc/uptime").read_text(encoding="utf-8")
    return float(raw.split()[0])


def linux_cpu_times(stat: str | None = None) -> tuple[int, int]:
    text = stat if stat is not None else Path("/proc/stat").read_text(encoding="utf-8")
    first = text.splitlines()[0].split()
    if first[0] != "cpu":
        raise OSError("no cpu line")
    vals = [int(x) for x in first[1:9]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    return total - idle, total


# ----------------------------------------------------------------------------------------------- NVML
class _Util(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Mem(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


def load_nvml():
    """The driver's NVML library, or None. Tries System32 (the plain name) and the NVSMI folder on Windows."""
    paths = NVML_PATHS_WINDOWS if sys.platform == "win32" else NVML_PATHS_LINUX
    loader = getattr(ctypes, "WinDLL", None) if sys.platform == "win32" else ctypes.CDLL
    for p in paths:
        try:
            return loader(p)
        except (OSError, TypeError):
            continue
    return None


class Nvml:
    """Reads the first NVIDIA GPU. lib is the loaded library (a fake in tests). Never raises from read()."""

    def __init__(self, lib):
        self.lib = lib
        self.handle = None
        self.ok = False
        self.name = ""
        try:
            if lib.nvmlInit_v2() != 0:
                return
            count = ctypes.c_uint(0)
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or count.value < 1:
                return
            h = ctypes.c_void_p()
            if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(h)) != 0:
                return
            self.handle = h
            buf = ctypes.create_string_buffer(96)
            if lib.nvmlDeviceGetName(h, buf, 96) == 0:
                self.name = buf.value.decode("utf-8", "replace")
            self.ok = True
        except Exception:
            self.ok = False

    def read(self) -> dict | None:
        if not self.ok:
            return None
        try:
            lib, h = self.lib, self.handle
            mem, util, temp, power = _Mem(), _Util(), ctypes.c_uint(0), ctypes.c_uint(0)
            if lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(mem)) != 0:
                return None
            out = {"name": self.name, "vram_total": mem.total, "vram_used": mem.used, "util": None, "temp_c": None, "power_w": None}
            if lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(util)) == 0:
                out["util"] = util.gpu
            if lib.nvmlDeviceGetTemperature(h, 0, ctypes.byref(temp)) == 0:
                out["temp_c"] = temp.value
            if lib.nvmlDeviceGetPowerUsage(h, ctypes.byref(power)) == 0:
                out["power_w"] = round(power.value / 1000, 1)
            return out
        except Exception:
            return None


# ----------------------------------------------------------------------------------------------- the sampler
class Reader:
    """The system calls behind a sampler. Tests replace it (or its parts) with canned numbers."""

    def __init__(self, platform: str | None = None, nvml=None):
        self.platform = platform or ("windows" if sys.platform == "win32" else "linux" if sys.platform.startswith("linux") else "other")
        self._nvml = nvml
        self._nvml_tried = nvml is not None

    def memory(self) -> dict:
        if self.platform == "windows":
            return windows_memory()
        if self.platform == "linux":
            return linux_memory()
        raise OSError("memory stats are not available on this platform")

    def cpu_times(self) -> tuple[int, int]:
        if self.platform == "windows":
            return windows_cpu_times()
        if self.platform == "linux":
            return linux_cpu_times()
        raise OSError("cpu stats are not available on this platform")

    def input_idle_seconds(self) -> float | None:
        if self.platform == "windows":
            try:
                return windows_input_idle_seconds()
            except Exception:
                return None
        return None  # not measured on other platforms: input activity never pauses anything there

    def uptime_seconds(self) -> float | None:
        try:
            if self.platform == "windows":
                return windows_uptime_seconds()
            if self.platform == "linux":
                return linux_uptime_seconds()
        except Exception:
            return None
        return None

    def ollama_vram_bytes(self) -> int | None:
        """GPU memory Ollama's own processes hold on this machine, or None where it cannot be measured."""
        if self.platform == "windows":
            try:
                return windows_ollama_vram_bytes()
            except Exception:
                return None
        return None

    def disk(self, path: Path) -> tuple[int, int]:
        du = shutil.disk_usage(path)  # GetDiskFreeSpaceExW on Windows, statvfs on Linux
        return du.total, du.free

    def gpu(self) -> dict | None:
        if not self._nvml_tried:
            self._nvml_tried = True
            lib = load_nvml()
            self._nvml = Nvml(lib) if lib is not None else None
        return self._nvml.read() if self._nvml is not None else None


def _thin(values: list, n: int) -> list:
    if len(values) <= n:
        return list(values)
    step = len(values) / n
    return [values[int(i * step)] for i in range(n - 1)] + [values[-1]]


class SysStats:
    """Samples at most every SAMPLE_EVERY_S seconds (callers share the cached sample) and keeps 30 minutes of history."""

    def __init__(self, repo: Path, models_dir: str | Path | None = None, reader: Reader | None = None, clock=time.time):
        self.repo = Path(repo)
        self.models_dir = Path(models_dir) if models_dir else None
        self.reader = reader or Reader()
        self.clock = clock
        self._lock = threading.Lock()
        self._last = 0.0
        self._cache: dict | None = None
        self._cpu_prev: tuple[float, int, int] | None = None
        self._cpu_pct: float | None = None
        self._hist: deque = deque(maxlen=int(HISTORY_SECONDS / SAMPLE_EVERY_S))

    def _cpu(self, now: float) -> float | None:
        try:
            busy, total = self.reader.cpu_times()
        except Exception:
            return None
        prev = self._cpu_prev
        if prev is None:
            self._cpu_prev = (now, busy, total)
            return None
        if now - prev[0] >= 0.5 and total > prev[2]:  # too short a gap is noise: keep the last reading
            self._cpu_pct = round(100 * (busy - prev[1]) / (total - prev[2]), 1)
            self._cpu_prev = (now, busy, total)
        return self._cpu_pct

    def _disk(self, label: str, path: Path | None) -> dict | None:
        if path is None:
            return None
        try:
            total, free = self.reader.disk(path)
        except Exception:
            return {"label": label, "available": False}
        return {"label": label, "available": True, "total_gb": gb(total), "free_gb": gb(free), "used_gb": gb(total - free), "used_percent": round(100 * (total - free) / total, 1) if total else None}

    def _sample(self, now: float) -> dict:
        out: dict = {"platform": self.reader.platform, "sampled_at": now, "available": True, "cpu": {"percent": self._cpu(now)}}
        try:
            m = self.reader.memory()
            used = m["ram_total"] - m["ram_free"]
            cl, cu = m.get("commit_limit"), m.get("commit_used")
            out["ram"] = {"available": True, "total_gb": gb(m["ram_total"]), "used_gb": gb(used), "free_gb": gb(m["ram_free"]), "percent": round(100 * used / m["ram_total"], 1),
                          "commit_used_gb": gb(cu), "commit_limit_gb": gb(cl), "commit_percent": round(100 * cu / cl, 1) if cl and cu is not None else None}
        except Exception:
            out["ram"] = {"available": False}
            out["available"] = False
        g = None
        try:
            g = self.reader.gpu()
        except Exception:
            g = None
        if g:
            out["gpu"] = {"available": True, "name": g["name"], "util_percent": g["util"], "vram_total_gb": gb(g["vram_total"]), "vram_used_gb": gb(g["vram_used"]),
                          "vram_free_gb": gb(g["vram_total"] - g["vram_used"]), "vram_percent": round(100 * g["vram_used"] / g["vram_total"], 1) if g["vram_total"] else None,
                          "temp_c": g["temp_c"], "power_w": g["power_w"]}
            try:  # Ollama's own processes, measured by the OS: /api/ps under-reports some models (gemma4)
                ob = self.reader.ollama_vram_bytes() if hasattr(self.reader, "ollama_vram_bytes") else None
            except Exception:
                ob = None
            out["gpu"]["ollama_vram_gb"] = gb(ob)
        else:
            out["gpu"] = {"available": False, "message": GPU_UNAVAILABLE}
        out["disks"] = [d for d in (self._disk("models folder", self.models_dir), self._disk("repo drive", self.repo)) if d]
        return out

    def snapshot(self) -> dict:
        with self._lock:
            now = self.clock()
            if self._cache is not None and now - self._last < SAMPLE_EVERY_S:
                return self._cache
            s = self._sample(now)
            gpu = s["gpu"]
            self._hist.append({"t": now, "cpu": s["cpu"]["percent"], "ram": s["ram"].get("percent"), "gpu_util": gpu.get("util_percent"),
                               "gpu_temp": gpu.get("temp_c"), "vram": gpu.get("vram_percent")})
            hist = [h for h in self._hist if now - h["t"] <= HISTORY_SECONDS]
            keys = ("cpu", "ram", "gpu_util", "gpu_temp", "vram")
            s["history"] = {"seconds": HISTORY_SECONDS, "t": _thin([h["t"] for h in hist], HISTORY_POINTS), **{k: _thin([h[k] for h in hist], HISTORY_POINTS) for k in keys}}
            self._cache, self._last = s, now
            return s


def default_models_dir(cfg_value: str) -> Path | None:
    p = Path(cfg_value) if cfg_value else None
    return p if p is not None and os.path.isdir(p) else None
