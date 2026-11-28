"""This computer's stats (mocked ctypes, NVML and /proc) and the headroom maths."""

from __future__ import annotations

import ctypes
from pathlib import Path
from types import SimpleNamespace

import pytest

from console import headroom
from hoststats import sysinfo as sysstats

GIB = 1024**3

MEMINFO = "MemTotal:       16384000 kB\nMemFree:         1000000 kB\nMemAvailable:    8192000 kB\nCommitLimit:    20480000 kB\nCommitted_AS:   10240000 kB\n"
STAT = "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 1 1 1 1 0 0 0 0 0 0\n"


# ----------------------------------------------------------------------------------------------- Linux parsers
def test_linux_memory_and_cpu_parse():
    m = sysstats.linux_memory(MEMINFO)
    assert m["ram_total"] == 16384000 * 1024 and m["ram_free"] == 8192000 * 1024 and m["commit_limit"] == 20480000 * 1024 and m["commit_used"] == 10240000 * 1024
    assert sysstats.linux_cpu_times(STAT) == (200, 1000)
    with pytest.raises(OSError):
        sysstats.linux_memory("nonsense")


# ----------------------------------------------------------------------------------------------- Windows calls, mocked
def fake_windll(monkeypatch, mem_ok=True):
    def global_memory(ref):
        st = ref._obj
        st.ullTotalPhys, st.ullAvailPhys = 32 * GIB, 9 * GIB
        st.ullTotalPageFile, st.ullAvailPageFile = 64 * GIB, 20 * GIB
        return 1 if mem_ok else 0

    def system_times(idle, kernel, user):
        idle._obj.lo, idle._obj.hi = 700, 0
        kernel._obj.lo, kernel._obj.hi = 5, 1  # 2**32 + 5 ticks: exercises the high word
        user._obj.lo, user._obj.hi = 300, 0
        return 1

    k = SimpleNamespace(GlobalMemoryStatusEx=global_memory, GetSystemTimes=system_times)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=k), raising=False)


def test_windows_memory_and_cpu_times_from_mocked_kernel32(monkeypatch):
    fake_windll(monkeypatch)
    m = sysstats.windows_memory()
    assert m == {"ram_total": 32 * GIB, "ram_free": 9 * GIB, "commit_limit": 64 * GIB, "commit_used": 44 * GIB}
    busy, total = sysstats.windows_cpu_times()
    assert total == (1 << 32) + 5 + 300 and busy == total - 700
    fake_windll(monkeypatch, mem_ok=False)
    with pytest.raises(OSError):
        sysstats.windows_memory()


# ----------------------------------------------------------------------------------------------- NVML, mocked
class FakeNvml:
    def __init__(self, init=0, count=1, mem_rc=0):
        self.init, self.count, self.mem_rc = init, count, mem_rc

    def nvmlInit_v2(self):
        return self.init

    def nvmlDeviceGetCount_v2(self, ref):
        ref._obj.value = self.count
        return 0

    def nvmlDeviceGetHandleByIndex_v2(self, i, ref):
        ref._obj.value = 1234
        return 0

    def nvmlDeviceGetName(self, h, buf, n):
        buf.value = b"Test GPU 8GB"
        return 0

    def nvmlDeviceGetMemoryInfo(self, h, ref):
        ref._obj.total, ref._obj.free, ref._obj.used = 8 * GIB, 2 * GIB, 6 * GIB
        return self.mem_rc

    def nvmlDeviceGetUtilizationRates(self, h, ref):
        ref._obj.gpu, ref._obj.memory = 83, 40
        return 0

    def nvmlDeviceGetTemperature(self, h, kind, ref):
        ref._obj.value = 71
        return 0

    def nvmlDeviceGetPowerUsage(self, h, ref):
        ref._obj.value = 142500
        return 0


def test_nvml_reads_name_memory_utilisation_temperature_and_power():
    g = sysstats.Nvml(FakeNvml()).read()
    assert g == {"name": "Test GPU 8GB", "vram_total": 8 * GIB, "vram_used": 6 * GIB, "util": 83, "temp_c": 71, "power_w": 142.5}


@pytest.mark.parametrize("lib", [FakeNvml(init=1), FakeNvml(count=0), FakeNvml(mem_rc=3), None])
def test_nvml_failures_mean_no_gpu_stats_and_never_raise(lib):
    if lib is None:
        class Boom:
            def __getattr__(self, n):
                raise OSError("no such function")

        lib = Boom()
    assert sysstats.Nvml(lib).read() is None


def test_load_nvml_returns_none_when_no_driver(monkeypatch):
    monkeypatch.setattr(sysstats.ctypes, "CDLL", lambda p: (_ for _ in ()).throw(OSError("missing")), raising=False)
    monkeypatch.setattr(sysstats.ctypes, "WinDLL", lambda p: (_ for _ in ()).throw(OSError("missing")), raising=False)
    assert sysstats.load_nvml() is None


# ----------------------------------------------------------------------------------------------- the sampler
class FakeReader(sysstats.Reader):
    def __init__(self, gpu=True, mem_ok=True):
        super().__init__(platform="test")
        self.calls = {"memory": 0}
        self.ticks = [(0, 0), (50, 100), (60, 200)]  # busy, total
        self.gpu_ok, self.mem_ok = gpu, mem_ok

    def memory(self):
        self.calls["memory"] += 1
        if not self.mem_ok:
            raise OSError("no memory stats")
        return {"ram_total": 16 * GIB, "ram_free": 6 * GIB, "commit_limit": 30 * GIB, "commit_used": 27 * GIB + GIB // 2}

    def cpu_times(self):
        return self.ticks.pop(0) if len(self.ticks) > 1 else self.ticks[0]

    def disk(self, path):
        return 500 * GIB, 125 * GIB

    def gpu(self):
        return {"name": "G", "vram_total": 8 * GIB, "vram_used": 5 * GIB, "util": 40, "temp_c": 60, "power_w": 90.0} if self.gpu_ok else None


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def test_sampler_caches_for_three_seconds_and_cpu_is_a_delta(tmp_path):
    clock, r = Clock(), FakeReader()
    s = sysstats.SysStats(tmp_path, tmp_path, r, clock)
    first = s.snapshot()
    assert first["cpu"]["percent"] is None  # one sample cannot give a rate
    clock.t += 1.0
    assert s.snapshot() is first and r.calls["memory"] == 1  # inside the 3 s cache: no new system calls
    clock.t += 3.0
    second = s.snapshot()
    assert second["cpu"]["percent"] == 50.0 and r.calls["memory"] == 2
    assert second["ram"] == {"available": True, "total_gb": 16.0, "used_gb": 10.0, "free_gb": 6.0, "percent": 62.5, "commit_used_gb": 27.5, "commit_limit_gb": 30.0, "commit_percent": 91.7}
    assert second["gpu"]["vram_free_gb"] == 3.0 and second["gpu"]["vram_percent"] == 62.5 and second["gpu"]["temp_c"] == 60
    assert [d["label"] for d in second["disks"]] == ["models folder", "repo drive"] and second["disks"][0]["free_gb"] == 125.0 and second["disks"][0]["used_percent"] == 75.0


def test_history_is_kept_for_thirty_minutes_and_thinned(tmp_path):
    clock, r = Clock(), FakeReader()
    r.ticks = [(i * 10, i * 20) for i in range(1000)]
    s = sysstats.SysStats(tmp_path, None, r, clock)
    for _ in range(900):  # 45 minutes of samples
        clock.t += 3.1
        snap = s.snapshot()
    h = snap["history"]
    assert len(h["t"]) <= sysstats.HISTORY_POINTS and h["t"][-1] == clock.t and clock.t - h["t"][0] <= sysstats.HISTORY_SECONDS
    assert all(len(h[k]) == len(h["t"]) for k in ("cpu", "ram", "gpu_util", "gpu_temp", "vram")) and h["gpu_temp"][-1] == 60
    assert [d["label"] for d in snap["disks"]] == ["repo drive"]  # no models folder configured


def test_missing_gpu_and_missing_memory_are_reported_not_raised(tmp_path):
    s = sysstats.SysStats(tmp_path, None, FakeReader(gpu=False, mem_ok=False), Clock())
    d = s.snapshot()
    assert d["gpu"] == {"available": False, "message": "GPU stats unavailable"} and d["ram"] == {"available": False} and d["available"] is False
    s2 = sysstats.SysStats(tmp_path, None, sysstats.Reader(platform="other"), Clock())
    d2 = s2.snapshot()
    assert d2["ram"]["available"] is False and d2["cpu"]["percent"] is None and d2["available"] is False


def test_the_real_reader_works_here_or_says_unavailable(tmp_path):
    d = sysstats.SysStats(tmp_path).snapshot()  # whatever this machine is: no exception, and a sane shape
    assert d["ram"]["available"] in (True, False) and (d["gpu"]["available"] or d["gpu"]["message"] == "GPU stats unavailable")
    if d["ram"]["available"]:
        assert d["ram"]["total_gb"] > 0 and 0 <= d["ram"]["percent"] <= 100
    assert d["disks"][-1]["label"] == "repo drive"


def test_default_models_dir_ignores_missing_folders(tmp_path):
    assert sysstats.default_models_dir("") is None and sysstats.default_models_dir(str(tmp_path / "nope")) is None
    assert sysstats.default_models_dir(str(tmp_path)) == Path(tmp_path)


# ----------------------------------------------------------------------------------------------- headroom
def test_ram_low_flags_free_ram_under_4gb_or_commit_over_90():
    assert headroom.ram_low(3.9, 50)["flag"] and headroom.ram_low(8, 90.1)["flag"] and not headroom.ram_low(4.0, 90.0)["flag"] and not headroom.ram_low(None, None)["flag"]
    both = headroom.ram_low(2.0, 95)
    assert both["flag"] and len(both["reasons"]) == 2


def test_fit_in_vram_with_room_to_spare():
    r = headroom.fit("m", 4.0, 6.0, 10.0)
    assert r["verdict"] == "fits_vram" and "1.5 GB to spare" in r["text"]


def test_fit_needs_vram_plus_ram_and_reports_the_ram_left():
    r = headroom.fit("m", 7.0, 3.0, 12.0)  # needs 7.5: 3 in VRAM, 4.5 spills to RAM, 7.5 RAM left
    assert r["verdict"] == "split" and r["ram_after_gb"] == 7.5 and "7.5 GB RAM free" in r["text"]


def test_fit_tight_when_the_ram_reserve_would_be_eaten():
    r = headroom.fit("m", 7.0, 3.0, 7.0)  # 4.5 spills, 2.5 left: under the 4 GB reserve
    assert r["verdict"] == "tight" and r["ram_after_gb"] == 2.5 and "reserve" in r["text"]


def test_fit_does_not_fit_and_names_the_shortfall():
    r = headroom.fit("m", 20.0, 2.0, 10.0)  # 18.5 spills over 10 free
    assert r["verdict"] == "no" and r["shortfall_gb"] == 8.5 and "short by 8.5 GB" in r["text"]


def test_fit_unknowns_and_loaded():
    assert headroom.fit("m", None, 5, 5)["verdict"] == "unknown"
    assert headroom.fit("m", 4.0, None, 20.0)["verdict"] == "unknown"
    assert headroom.fit("m", 9.0, 2.0, None)["verdict"] == "unknown"  # a remote machine: RAM not reported
    assert headroom.fit("m", 99.0, 0.0, 0.0, loaded=True)["verdict"] == "loaded"


def test_fit_boundary_includes_the_overhead():
    assert headroom.fit("m", 3.5, 4.0, None)["verdict"] == "fits_vram"  # 3.5 + 0.5 = 4.0 exactly fits
    assert headroom.fit("m", 3.6, 4.0, None)["verdict"] == "unknown"  # spills a little and RAM is not reported
