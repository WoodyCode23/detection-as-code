"""Shared fakes for the nightops tests. Nothing here launches a process, opens a socket or touches the real power plan."""

from __future__ import annotations

import dataclasses
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from nightops.config import CONFIG_EXAMPLE, load_config
from nightops.controller import Controller
from nightops.procs import Launcher
from sandbox import config as sbx_config
from sandbox.backends import registry as sbx_registry
from sandbox.backends.registry import EXAMPLE_PATH, load_registry
from sandbox.config import WORKERS_EXAMPLE, load_settings
from sandbox.scenarios import load_scenarios

BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
HIGH = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"


@pytest.fixture(autouse=True)
def _example_configs_only(monkeypatch, tmp_path):
    monkeypatch.setattr(sbx_registry, "REGISTRY_PATH", tmp_path / "no-local-models.yaml")
    monkeypatch.setattr(sbx_config, "WORKERS_PATH", tmp_path / "no-local-workers.yaml")
    monkeypatch.delenv("DAC_KUSTO_URL", raising=False)


class FakeClock:
    def __init__(self, start: datetime):
        self.t = start.timestamp()

    def time(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s

    def advance(self, s: float) -> None:
        self.t += s


class FakeKernel32:
    def __init__(self):
        self.calls: list[tuple[int, int]] = []     # (thread id, flags)

    def SetThreadExecutionState(self, flags):  # noqa: N802 (Win32 name)
        import threading
        self.calls.append((threading.get_ident(), flags))
        return 0x80000000


class FakeKeepAwake:
    def __init__(self):
        self.active = False
        self.starts = self.stops = 0

    def start(self):
        self.active = True
        self.starts += 1
        return True

    def stop(self):
        self.active = False
        self.stops += 1


class FakePopen:
    _next = 4000

    def __init__(self, argv, **kw):
        FakePopen._next += 1
        self.pid, self.argv, self.kw, self.rc, self.killed = FakePopen._next, list(argv), kw, None, False

    def poll(self):
        return self.rc

    def kill(self):
        self.killed, self.rc = True, -9


class Machine:
    """Everything the fake PC records."""

    def __init__(self, active=BALANCED, gpu="500, 8000"):
        self.active, self.gpu = active, gpu
        self.setactive: list[str] = []
        self.runs: list[list[str]] = []
        self.popens: list[FakePopen] = []
        self.post_rc: dict[str, int] = {}

    def run(self, argv, **kw):
        assert kw.get("shell") is False and isinstance(argv, list)
        self.runs.append(list(argv))
        if argv[0] == "powercfg" and argv[1] == "/getactivescheme":
            return SimpleNamespace(returncode=0, stdout=f"Power Scheme GUID: {self.active}  (Plan)\n", stderr="")
        if argv[0] == "powercfg":
            self.setactive.append(argv[2])
            self.active = argv[2]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[0] == "nvidia-smi":
            return SimpleNamespace(returncode=0 if self.gpu else 9, stdout=(self.gpu or "") + "\n", stderr="")
        step = argv[3] if len(argv) > 3 else ""
        return SimpleNamespace(returncode=self.post_rc.get(step, 0), stdout="ok", stderr="")

    def popen(self, argv, **kw):
        assert kw.get("shell") is False
        p = FakePopen(argv, **kw)
        self.popens.append(p)
        return p

    def launcher(self, root: Path, workers=("laptop", "desktop", "ci", "subscription")) -> Launcher:
        return Launcher(workers, cwd=root, run=self.run, popen=self.popen)


def make_http(tags: dict[str, list[str] | None]):
    """tags: host url -> installed model tags (None: host does not answer)."""
    calls = []

    def http(method, url, headers, body, timeout):
        calls.append((method, url))
        for host, models in tags.items():
            if url.startswith(host) and url.endswith("/api/tags"):
                return (200, {"models": [{"name": m} for m in models]}) if models is not None else (0, None)
        return 404, None
    http.calls = calls
    return http


HOSTS = {"laptop": "http://LAPTOP_HOST:11434", "desktop": "http://DESKTOP_HOST:11434"}
ALL_TAGS = {HOSTS["laptop"]: ["llama3.2:3b", "qwen2.5:7b"], HOSTS["desktop"]: ["llama3.1:8b"]}

PLAN = {
    "name": "default", "description": "test plan",
    "scenarios": ["h1_task_feasibility", "h4_explicit_rules"], "seeds": [1, 2],
    "machines": {"laptop": {"models": ["llama3_2_3b_q4"], "capacity_factor": 0.5},
                 "desktop": {"models": ["llama3_1_8b_q4"]}},
}


@pytest.fixture
def plans_dir(tmp_path):
    d = tmp_path / "plans"
    d.mkdir()
    (d / "default.yaml").write_text(yaml.safe_dump(PLAN), encoding="utf-8")
    return d


@pytest.fixture
def night_start():
    return datetime(2026, 11, 28, 23, 0)


@pytest.fixture
def cfg():
    c = load_config(CONFIG_EXAMPLE)
    c["power"]["switch_plan"] = True
    c["power"]["displays_off"] = True
    c["workers"]["recover_grace_seconds"] = 0
    return c


@pytest.fixture
def rig(tmp_path, plans_dir, cfg, night_start):
    """A controller wired to fakes. rig.tick() / rig.request() / rig.machine / rig.clock."""
    machine = Machine()
    clock = FakeClock(night_start)
    settings = dataclasses.replace(load_settings(WORKERS_EXAMPLE), queue=tmp_path / "sandbox-out" / "queue.db",
                                   results=tmp_path / "sandbox-out" / "results.jsonl", transcripts=tmp_path / "t")
    # These tests describe one-run-at-a-time machines; the example's parallel desktop has its own tests (test_nightops_slots.py).
    settings.workers = {n: dataclasses.replace(w, concurrency=1, throughput_factor=1.0, ollama_num_parallel=None) for n, w in settings.workers.items()}
    registry = load_registry(EXAMPLE_PATH)
    registry.hosts.update(HOSTS)
    http = make_http(ALL_TAGS)
    ka = FakeKeepAwake()
    display = []
    killed = []
    ctrl = Controller(cfg, tmp_path, machine.launcher(tmp_path), clock, http=http, keepawake=ka, registry=registry,
                      settings=settings, scenarios=load_scenarios(), lineup=yaml.safe_load((Path(sbx_config.PKG_DIR) / "model-lineup.yaml").read_text(encoding="utf-8")),
                      plans_dir=plans_dir, display_off=lambda: display.append(1) or True,
                      proc_matches=lambda pid, tok: False, kill_pid=lambda pid, tok: killed.append(pid) or True,
                      log=lambda m: None, free_bytes=lambda p: 500e9)
    from nightops import api
    r = SimpleNamespace(ctrl=ctrl, machine=machine, clock=clock, http=http, ka=ka, display=display, killed=killed,
                        root=tmp_path, plans_dir=plans_dir, settings=settings, registry=registry, cfg=cfg)
    r.request = lambda action="start", source="console", by="tester", plan="default", until="07:00": (
        (api.request_mode("away", source, by, plan=plan, until=until, out=ctrl.out, plans_dir=plans_dir,
                          now=datetime.fromtimestamp(clock.time())) if until else
         api.request_start(plan, source, by, out=ctrl.out, plans_dir=plans_dir, now=datetime.fromtimestamp(clock.time())))
        if action == "start" else api.request_stop(source, by, out=ctrl.out, now=datetime.fromtimestamp(clock.time())))
    r.status = lambda: json.loads((ctrl.out / "status.json").read_text(encoding="utf-8"))
    r.tick = lambda n=1: [ctrl.tick() for _ in range(n)]
    return r


# -- run modes: a fake desktop (windows and processes) so no real window is ever touched ------------------------------------

class FakeWin:
    """Stands in for nightops.apps.Win32. post_close() makes a program exit unless it is in `ignore` (asked to save, say)."""

    ME = "S-1-5-21-111-222-333-1001"

    def __init__(self):
        from nightops.apps import ProcInfo, Window
        self._P, self._W = ProcInfo, Window
        self.procs, self.wins, self.posted = {}, [], []
        self.ignore: set[int] = set()
        self.locked, self.ours_active = False, True
        self.parents: set[int] = {99999}

    def add(self, pid, exe, title="Window", args=(), cwd="C:\\Apps", user=None, session=1, rss=100.0, args_known=True):
        self.procs[pid] = self._P(pid=pid, exe=exe, user_sid=self.ME if user is None else user, session=session, rss_mb=rss,
                                  args=list(args) if args_known else None, cwd=cwd, token=f"t{pid}")
        self.wins.append(self._W(hwnd=1000 + pid, pid=pid, title=title))
        return 1000 + pid

    def windows(self):
        return [w for w in self.wins if w.pid in self.procs]

    def info(self, pid):
        return self.procs.get(pid)

    def post_close(self, hwnd):
        self.posted.append(hwnd)
        pid = hwnd - 1000
        if pid not in self.ignore:
            self.procs.pop(pid, None)
        return True

    def alive(self, pid, token):
        return pid in self.procs

    def own_sid(self):
        return self.ME

    def own_session(self):
        return 1

    def ancestors(self):
        return set(self.parents)

    def session_state(self):
        return {"locked": self.locked, "ours_active": self.ours_active}


def make_manager(win, launcher=None, roots=("C:\\dev\\repo",), **kw):
    from nightops.apps import AppManager
    t = [0.0]
    kw.setdefault("sleep", lambda s: t.__setitem__(0, t[0] + s))
    kw.setdefault("monotonic", lambda: t[0])
    kw.setdefault("exists", lambda p: True)
    kw.setdefault("now", lambda: "2026-11-28T23:00:05+00:00")
    return AppManager(win, list(roots), launcher, **kw)


def write_allowlist(path, exes):
    path.write_text(yaml.safe_dump({"apps": [{"exe": e} for e in exes]}), encoding="utf-8")
    return path
