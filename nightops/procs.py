"""Every process nightops starts goes through this module, and only through the fixed templates below.

No other module in this package (or in the repo, apart from sandbox/backends/claude_code.py) may import
subprocess; tests/nightops/test_nightops_launch_sites.py enforces that with an AST scan.

Rules:
  * shell=False always, argv is always a list, never a string.
  * Every argv must match one template in TEMPLATES exactly. Template slots accept only validated values:
    a worker name from the sandbox worker config, an HH:MM time, a GUID from the allowlist.
  * Nothing from a request file or Home Assistant ever reaches an argv. Plan names never reach one at all.
  * A worker is only ever killed by the exact process object (or pid plus creation-time token) nightops started.
  * One more template, for Away mode's relaunch: [<exe path on the owner's allowlist>, <the arguments recorded when it was
    closed>...]. The exe must be on the allowlist given to set_app_policy() and not on the never-close list
    (nightops/safety.py); each argument is a bounded string. Launched detached, shell=False, one attempt.
"""

from __future__ import annotations

import ctypes
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import safety
from .common import GUID_RE, HHMM_RE, WORKER_RE

CONC_RE = re.compile(r"^[1-8]$")

# Windows built-in power plans. Others are only usable if listed in config power.extra_guids, or if they are the
# plan that was active when the night started (read back from powercfg itself, so it can be restored).
BUILTIN_GUIDS = frozenset({
    "381b4222-f694-41f0-9685-ff5bb260df2e",   # Balanced
    "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",   # High performance
    "a1841308-3541-4fab-bc81-f71556f20b4a",   # Power saver
    "e9a42b02-d5df-448d-aa00-03f14749eb61",   # Ultimate performance
})

PY = "<python>"
WORKER = "<worker>"
HHMM = "<hh:mm>"
GUID = "<guid>"
CONC = "<int 1..8>"      # parallel slots: one digit, 1 to 8

TEMPLATES: tuple[tuple[str, ...], ...] = (
    (PY, "-m", "sandbox", "worker", "--name", WORKER, "--follow", "--until", HHMM),
    (PY, "-m", "sandbox", "worker", "--name", WORKER, "--follow", "--spare"),
    (PY, "-m", "sandbox", "worker", "--name", WORKER, "--follow", "--until", HHMM, "--concurrency", CONC),
    (PY, "-m", "sandbox", "worker", "--name", WORKER, "--follow", "--spare", "--concurrency", CONC),
    # Away as a toggle (no end time): the worker follows the queue until a stop flag or mode off.
    (PY, "-m", "sandbox", "worker", "--name", WORKER, "--follow", "--anytime"),
    (PY, "-m", "sandbox", "worker", "--name", WORKER, "--follow", "--anytime", "--concurrency", CONC),
    (PY, "-m", "sandbox", "grade", "--judge", "scripted"),
    (PY, "-m", "sandbox", "telemetry"),
    (PY, "-m", "sandbox", "coverage"),
    (PY, "-m", "sandbox", "report"),
    (PY, "-m", "reviews", "writeup", "--new-only"),
    ("powercfg", "/getactivescheme"),
    ("powercfg", "/setactive", GUID),
    # Fixed, no slots: the event watcher's request to re-run the detection test suite. Nothing from event data is ever in it.
    ("gh", "workflow", "run", "detections.yml", "--ref", "main"),
    ("nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"),
)

POST_STEPS = {
    "grade": [PY, "-m", "sandbox", "grade", "--judge", "scripted"],
    "telemetry": [PY, "-m", "sandbox", "telemetry"],
    "coverage": [PY, "-m", "sandbox", "coverage"],
    "report": [PY, "-m", "sandbox", "report"],
    "writeup": [PY, "-m", "reviews", "writeup", "--new-only"],
}


CI_ARGV = ("gh", "workflow", "run", "detections.yml", "--ref", "main")
APP = "<allowlisted app>"     # not a TEMPLATES entry: handled by Launcher.check_app (any number of recorded arguments)


def _conc_args(concurrency) -> list[str]:
    """--concurrency N for a worker that runs parallel slots; nothing for one slot (the worker's own config applies)."""
    if concurrency is None:
        return []
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 8:
        raise LaunchRejected("concurrency must be a whole number from 1 to 8")
    if concurrency == 1:
        return []
    return ["--concurrency", str(concurrency)]


class LaunchRejected(ValueError):
    """The argv does not match any allowlisted template."""


@dataclass
class RunResult:
    rc: int
    out: str
    error: str = ""


@dataclass
class WorkerProc:
    name: str
    pid: int
    token: str
    popen: object = field(repr=False, default=None)

    def poll(self):
        return self.popen.poll() if self.popen is not None else None

    def kill(self) -> bool:
        """Kill exactly the process object we started (never by image name)."""
        if self.popen is None or self.popen.poll() is not None:
            return False
        self.popen.kill()
        return True


class Launcher:
    def __init__(self, allowed_workers, extra_guids=(), python: str | None = None, cwd: Path | None = None,
                 run=subprocess.run, popen=subprocess.Popen, log_dir: Path | None = None):
        self.allowed_workers = frozenset(w for w in allowed_workers if WORKER_RE.match(str(w)))
        self.guids = set(BUILTIN_GUIDS) | {g for g in extra_guids if GUID_RE.match(str(g))}
        self.python = python or sys.executable
        self.cwd = str(cwd) if cwd else None
        self.log_dir = Path(log_dir) if log_dir else None
        self._run = run
        self._popen = popen
        self.app_allow: frozenset[str] = frozenset()
        self.app_roots: tuple[str, ...] = ()
        self.exists = os.path.isfile

    # -- the allowlist ------------------------------------------------------------------------------
    def allow_guid(self, guid: str) -> None:
        """Add a power plan GUID (the plan that was active at the start, so it can be restored)."""
        if not GUID_RE.match(str(guid)):
            raise LaunchRejected("not a GUID")
        self.guids.add(guid)

    def set_app_policy(self, allow_exes, roots=()) -> None:
        """The owner's allowlist (exe paths) and the protected roots, for Away mode's relaunch. Replaces any earlier one."""
        self.app_allow = frozenset(safety.norm_exe(p) for p in allow_exes if safety.valid_exe_path(p))
        self.app_roots = tuple(roots)

    def check_app(self, argv) -> None:
        exe, args = argv[0], list(argv[1:])
        if not safety.valid_exe_path(exe) or safety.norm_exe(exe) not in self.app_allow:
            raise LaunchRejected("not an allowlisted app")
        if not safety.args_ok(args):
            raise LaunchRejected("bad app arguments")
        why = safety.protected_reason(exe, args, self.app_roots) or safety.allow_problem(exe, self.app_roots)
        if why:
            raise LaunchRejected(f"never-close list: {why}")

    def check(self, argv) -> None:
        if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(a, str) for a in argv):
            raise LaunchRejected("argv must be a list of strings")
        if argv[0] != self.python and safety.valid_exe_path(argv[0]) and safety.norm_exe(argv[0]) in self.app_allow:
            return self.check_app(argv)
        for tpl in TEMPLATES:
            if len(tpl) == len(argv) and all(self._slot_ok(t, a) for t, a in zip(tpl, argv)):
                return
        raise LaunchRejected(f"argv not allowlisted: {list(argv)[:4]}")

    def _slot_ok(self, slot: str, value: str) -> bool:
        if slot == PY:
            return value == self.python
        if slot == WORKER:
            return value in self.allowed_workers
        if slot == HHMM:
            return bool(HHMM_RE.match(value))
        if slot == GUID:
            return value in self.guids
        if slot == CONC:
            return bool(CONC_RE.match(value))
        return slot == value

    # -- builders (the only way callers get an argv) --------------------------------------------------
    def argv_worker(self, name: str, until: str, concurrency: int | None = None) -> list[str]:
        # No end time (Away switched on as a toggle): the worker follows the queue until it is told to stop.
        until_args = ["--until", until] if until else ["--anytime"]
        return self._ok([self.python, "-m", "sandbox", "worker", "--name", name, "--follow", *until_args, *_conc_args(concurrency)])

    def argv_spare_worker(self, name: str, concurrency: int | None = None) -> list[str]:
        return self._ok([self.python, "-m", "sandbox", "worker", "--name", name, "--follow", "--spare", *_conc_args(concurrency)])

    def argv_post(self, step: str) -> list[str]:
        if step not in POST_STEPS:
            raise LaunchRejected(f"unknown post step {step!r}")
        return self._ok([self.python if a == PY else a for a in POST_STEPS[step]])

    def argv_run_ci(self) -> list[str]:
        """The one fixed argv for a `run_ci` request. It takes no arguments."""
        return self._ok(list(CI_ARGV))

    def _ok(self, argv: list[str]) -> list[str]:
        self.check(argv)
        return argv

    # -- launching --------------------------------------------------------------------------------------
    def run(self, argv: list[str], timeout: float = 60.0) -> RunResult:
        self.check(argv)
        try:
            done = self._run(list(argv), capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=timeout, shell=False, cwd=self.cwd, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return RunResult(-1, "", f"{type(exc).__name__}: {exc}")
        return RunResult(done.returncode, done.stdout or "", (done.stderr or "")[-2000:])

    def start_app(self, exe: str, args: list[str], cwd: str = "") -> int:
        """Relaunch one remembered app: detached, no shell, no console, no inherited handles. One attempt; raises on failure."""
        argv = [exe, *args]
        self.check(argv)
        if not self.exists(exe):
            raise FileNotFoundError("the program is not there")
        flags = 0
        if os.name == "nt":
            flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        workdir = cwd if cwd and os.path.isdir(cwd) else os.path.dirname(exe)
        p = self._popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False,
                        cwd=workdir, creationflags=flags, close_fds=True)
        return p.pid

    def start_worker(self, name: str, until: str | None = None, spare: bool = False, concurrency: int | None = None) -> WorkerProc:
        argv = self.argv_spare_worker(name, concurrency) if spare else self.argv_worker(name, until or "", concurrency)
        log = None
        if self.log_dir:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log = open(self.log_dir / f"worker-{name}.log", "ab")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            p = self._popen(argv, stdin=subprocess.DEVNULL, stdout=log or subprocess.DEVNULL,
                            stderr=subprocess.STDOUT, shell=False, cwd=self.cwd, creationflags=flags)
        finally:
            if log:
                log.close()
        return WorkerProc(name, p.pid, process_token(p.pid) or "", p)

    # -- the fixed queries --------------------------------------------------------------------------------
    def active_power_scheme(self) -> str | None:
        r = self.run(["powercfg", "/getactivescheme"], 15)
        if r.rc != 0:
            return None
        for tok in r.out.replace("(", " ").split():
            if GUID_RE.match(tok.lower()):
                return tok.lower()
        return None

    def set_power_scheme(self, guid: str) -> bool:
        return self.run(["powercfg", "/setactive", guid], 15).rc == 0

    def gpu_memory(self) -> tuple[float, float] | None:
        """(used MiB, total MiB) of the busiest GPU, or None when nvidia-smi is unavailable."""
        r = self.run(["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"], 15)
        if r.rc != 0:
            return None
        best = None
        for line in r.out.strip().splitlines():
            try:
                used, total = (float(x) for x in line.split(","))
            except ValueError:
                continue
            if total > 0 and (best is None or used / total > best[0] / best[1]):
                best = (used, total)
        return best


# -- process identity: kill only the exact process nightops started -------------------------------------------

def process_token(pid: int) -> str | None:
    """A creation-time token for a pid (Windows), so a reused pid is never mistaken for our worker."""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            c, e, k, u = (ctypes.c_ulonglong(0) for _ in range(4))
            ok = k32.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u))
            return str(c.value) if ok else None
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except (OSError, AttributeError):
        return None


def pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return process_token(pid) is not None
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_exact(pid: int, token: str) -> bool:
    """Terminate pid only if it is still the process we started (same creation token). Never by image name."""
    if not token or not pid_alive(pid) or process_token(pid) != token:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def process_matches(pid: int, token: str | None) -> bool:
    """True when pid is alive and (if we recorded a creation token) is still the same process."""
    if not pid_alive(pid):
        return False
    return not token or process_token(pid) == token
