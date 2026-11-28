"""Away mode's window handling: list the running GUI apps, close the ticked ones politely, remember them, relaunch them.

This module and nightops/power.py, nightops/procs.py and hoststats/ are the only ctypes users in the repo. Rules:
  * Close politely only: WM_CLOSE posted to a program's own top-level windows (user32 EnumWindows, PostMessageW).
    There is no TerminateProcess here, nothing is killed, and nothing is ever matched by image name alone.
  * A program is touched only if its exe path is on the owner's allowlist AND it is not on the never-close list
    (nightops/safety.py). The never-close list wins. A process of another user or of SYSTEM is never touched.
  * A program that has not exited after the timeout is left running and reported as "still running (did not close)".
  * Nothing is closed or relaunched while the owner's session is locked or another user is active, unless configured.
  * Relaunch goes through nightops/procs.py (one allowlisted argv template, shell=False). This module starts nothing.
  * No WMI, no PowerShell, no taskkill: the command line comes from the process's own memory (NtQueryInformationProcess),
    and falls back to the exe path with no arguments when it cannot be read.
"""

from __future__ import annotations

import ctypes
import os
import time
from dataclasses import dataclass, field
from datetime import datetime

from . import safety

WM_CLOSE = 0x0010
GW_OWNER = 4
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
TOKEN_QUERY = 0x0008
DESKTOP_SWITCHDESKTOP = 0x0100
TH32CS_SNAPPROCESS = 0x2
MAX_CMDLINE_BYTES = 32768
MAX_SAME_EXE = 10


@dataclass
class Window:
    hwnd: int
    pid: int
    title: str


@dataclass
class ProcInfo:
    pid: int
    exe: str
    user_sid: str = ""
    session: int = -1
    rss_mb: float = 0.0
    args: list[str] | None = None     # None: could not be read (fall back to the exe path with no arguments)
    cwd: str = ""
    token: str = ""

    @property
    def name(self) -> str:
        return safety.exe_name(self.exe)


class _PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint), ("PageFaultCount", ctypes.c_uint), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


class _PBI(ctypes.Structure):
    _fields_ = [("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p), ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_void_p), ("Reserved3", ctypes.c_void_p)]


class _ProcEntry(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_uint), ("cntUsage", ctypes.c_uint), ("th32ProcessID", ctypes.c_uint),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", ctypes.c_uint), ("cntThreads", ctypes.c_uint),
                ("th32ParentProcessID", ctypes.c_uint), ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_uint),
                ("szExeFile", ctypes.c_wchar * 260)]


def _hex(value) -> int:
    return int(value) if value else 0


class Win32:
    """Thin, read-mostly wrapper over user32 / kernel32. Pass fakes in tests; Win32.system() uses the real libraries."""

    def __init__(self, user32=None, kernel32=None, advapi32=None, shell32=None, dwmapi=None, ntdll=None):
        self.user32, self.kernel32, self.advapi32 = user32, kernel32, advapi32
        self.shell32, self.dwmapi, self.ntdll = shell32, dwmapi, ntdll
        self._cbtype = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)

    @classmethod
    def system(cls) -> Win32:
        if os.name != "nt":
            raise OSError("window handling needs Windows")
        w = ctypes.windll  # type: ignore[attr-defined]
        c = ctypes
        u, k, a, s, d, n = w.user32, w.kernel32, w.advapi32, w.shell32, w.dwmapi, w.ntdll
        vp = c.c_void_p
        u.EnumWindows.argtypes = [vp, vp]
        u.IsWindowVisible.argtypes = [vp]
        u.GetWindowTextLengthW.argtypes = [vp]
        u.GetWindowTextW.argtypes = [vp, c.c_wchar_p, c.c_int]
        u.GetWindowThreadProcessId.argtypes = [vp, c.POINTER(c.c_uint)]
        u.GetWindow.argtypes, u.GetWindow.restype = [vp, c.c_uint], vp
        u.GetWindowLongW.argtypes = [vp, c.c_int]
        u.PostMessageW.argtypes = [vp, c.c_uint, vp, vp]
        u.OpenInputDesktop.argtypes, u.OpenInputDesktop.restype = [c.c_uint, c.c_int, c.c_uint], vp
        u.CloseDesktop.argtypes = [vp]
        k.OpenProcess.argtypes, k.OpenProcess.restype = [c.c_uint, c.c_int, c.c_uint], vp
        k.CloseHandle.argtypes = [vp]
        k.QueryFullProcessImageNameW.argtypes = [vp, c.c_uint, c.c_wchar_p, c.POINTER(c.c_uint)]
        k.K32GetProcessMemoryInfo.argtypes = [vp, c.POINTER(_PMC), c.c_uint]
        k.ReadProcessMemory.argtypes = [vp, vp, vp, c.c_size_t, c.POINTER(c.c_size_t)]
        k.ProcessIdToSessionId.argtypes = [c.c_uint, c.POINTER(c.c_uint)]
        k.GetCurrentProcess.restype = vp
        k.CreateToolhelp32Snapshot.argtypes, k.CreateToolhelp32Snapshot.restype = [c.c_uint, c.c_uint], vp
        k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [vp, c.POINTER(_ProcEntry)]
        k.LocalFree.argtypes, k.LocalFree.restype = [vp], vp
        a.OpenProcessToken.argtypes = [vp, c.c_uint, c.POINTER(vp)]
        a.GetTokenInformation.argtypes = [vp, c.c_int, vp, c.c_uint, c.POINTER(c.c_uint)]
        a.ConvertSidToStringSidW.argtypes = [vp, c.POINTER(c.c_wchar_p)]
        s.CommandLineToArgvW.argtypes, s.CommandLineToArgvW.restype = [c.c_wchar_p, c.POINTER(c.c_int)], c.POINTER(c.c_wchar_p)
        n.NtQueryInformationProcess.argtypes = [vp, c.c_int, vp, c.c_uint, c.POINTER(c.c_uint)]
        return cls(u, k, a, s, d, n)

    # -- windows -----------------------------------------------------------------------------------------------------
    def windows(self) -> list[Window]:
        """Visible, titled, unowned top-level windows that are not tool windows or cloaked (hidden UWP shells)."""
        u, out = self.user32, []

        def visit(hwnd, _lparam) -> int:
            hwnd = _hex(hwnd)
            try:
                if not u.IsWindowVisible(hwnd) or u.GetWindow(hwnd, GW_OWNER):
                    return 1
                if u.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
                    return 1
                if self._cloaked(hwnd):
                    return 1
                n = u.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return 1
                buf = ctypes.create_unicode_buffer(min(n, 512) + 1)
                u.GetWindowTextW(hwnd, buf, len(buf))
                pid = ctypes.c_uint(0)
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value and buf.value.strip():
                    out.append(Window(hwnd, int(pid.value), buf.value.strip()[:200]))
            except Exception:
                pass
            return 1

        cb = self._cbtype(visit)
        u.EnumWindows(cb, 0)
        return out

    def _cloaked(self, hwnd: int) -> bool:
        if self.dwmapi is None:
            return False
        try:
            v = ctypes.c_int(0)
            if self.dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(v), ctypes.sizeof(v)) == 0:
                return bool(v.value)
        except Exception:
            pass
        return False

    def post_close(self, hwnd: int) -> bool:
        """Ask one window to close (what the X button does). The program may ask to save, or refuse."""
        return bool(self.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))

    # -- processes ------------------------------------------------------------------------------------------------------
    def _open(self, pid: int, access: int):
        h = self.kernel32.OpenProcess(access, False, int(pid))
        return h or None

    def user_sid_of_handle(self, h) -> str:
        ht = ctypes.c_void_p()
        if not self.advapi32.OpenProcessToken(h, TOKEN_QUERY, ctypes.byref(ht)):
            return ""
        try:
            need = ctypes.c_uint(0)
            self.advapi32.GetTokenInformation(ht, 1, None, 0, ctypes.byref(need))
            buf = ctypes.create_string_buffer(max(need.value, 64))
            if not self.advapi32.GetTokenInformation(ht, 1, buf, len(buf), ctypes.byref(need)):
                return ""
            sid_ptr = ctypes.c_void_p.from_buffer(buf).value
            s = ctypes.c_wchar_p()
            if not self.advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(s)):
                return ""
            text = s.value or ""
            self.kernel32.LocalFree(ctypes.cast(s, ctypes.c_void_p))
            return text
        finally:
            self.kernel32.CloseHandle(ht)

    def own_sid(self) -> str:
        return self.user_sid_of_handle(self.kernel32.GetCurrentProcess())

    def own_session(self) -> int:
        sid = ctypes.c_uint(0)
        self.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
        return int(sid.value)

    def info(self, pid: int) -> ProcInfo | None:
        k = self.kernel32
        h = self._open(pid, PROCESS_QUERY_LIMITED_INFORMATION)
        if h is None:
            return None
        try:
            size = ctypes.c_uint(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return None
            info = ProcInfo(pid=int(pid), exe=buf.value, user_sid=self.user_sid_of_handle(h))
            sess = ctypes.c_uint(0)
            if k.ProcessIdToSessionId(int(pid), ctypes.byref(sess)):
                info.session = int(sess.value)
            pmc = _PMC()
            pmc.cb = ctypes.sizeof(_PMC)
            if k.K32GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                info.rss_mb = round(pmc.WorkingSetSize / 1024**2, 1)
            from .procs import process_token
            info.token = process_token(int(pid)) or ""
        finally:
            k.CloseHandle(h)
        info.args, info.cwd = self._cmdline_and_cwd(pid)
        return info

    def _read_unicode_string(self, h, address: int) -> str | None:
        k = self.kernel32
        hdr = ctypes.create_string_buffer(16)          # UNICODE_STRING on 64-bit: Length, MaximumLength, pad, Buffer
        got = ctypes.c_size_t(0)
        if not k.ReadProcessMemory(h, address, hdr, 16, ctypes.byref(got)) or got.value != 16:
            return None
        length = int.from_bytes(hdr.raw[0:2], "little")
        ptr = int.from_bytes(hdr.raw[8:16], "little")
        if length == 0 or length > MAX_CMDLINE_BYTES or not ptr:
            return "" if length == 0 else None
        data = ctypes.create_string_buffer(length)
        if not k.ReadProcessMemory(h, ptr, data, length, ctypes.byref(got)) or got.value != length:
            return None
        return data.raw.decode("utf-16-le", "replace")

    def _cmdline_and_cwd(self, pid: int) -> tuple[list[str] | None, str]:
        """The program's own arguments (argv[1:]) and working directory, read from its PEB. (None, '') when not readable."""
        if ctypes.sizeof(ctypes.c_void_p) != 8 or self.ntdll is None:
            return None, ""
        k = self.kernel32
        h = self._open(pid, PROCESS_QUERY_INFORMATION | PROCESS_VM_READ)
        if h is None:
            return None, ""
        try:
            pbi, ret = _PBI(), ctypes.c_uint(0)
            if self.ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret)) != 0 or not pbi.PebBaseAddress:
                return None, ""
            got, pp = ctypes.c_size_t(0), ctypes.create_string_buffer(8)
            if not k.ReadProcessMemory(h, pbi.PebBaseAddress + 0x20, pp, 8, ctypes.byref(got)):   # PEB.ProcessParameters
                return None, ""
            params = int.from_bytes(pp.raw, "little")
            if not params:
                return None, ""
            cmd = self._read_unicode_string(h, params + 0x70)        # RTL_USER_PROCESS_PARAMETERS.CommandLine
            cwd = self._read_unicode_string(h, params + 0x38) or ""   # CurrentDirectory.DosPath
            if cmd is None:
                return None, cwd
            return self._split(cmd)[1:], cwd
        finally:
            k.CloseHandle(h)

    def _split(self, cmdline: str) -> list[str]:
        argc = ctypes.c_int(0)
        argv = self.shell32.CommandLineToArgvW(cmdline, ctypes.byref(argc))
        if not argv:
            return [cmdline]
        try:
            return [argv[i] for i in range(min(argc.value, safety.MAX_ARGS + 1))]
        finally:
            self.kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))

    def alive(self, pid: int, token: str) -> bool:
        from .procs import process_matches
        return process_matches(pid, token)

    def ancestors(self) -> set[int]:
        """This process and its parents (the terminal and the tools that started the controller)."""
        k = self.kernel32
        snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        parents: dict[int, int] = {}
        try:
            e = _ProcEntry()
            e.dwSize = ctypes.sizeof(_ProcEntry)
            ok = k.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                parents[int(e.th32ProcessID)] = int(e.th32ParentProcessID)
                ok = k.Process32NextW(snap, ctypes.byref(e))
        finally:
            k.CloseHandle(snap)
        out, pid = set(), os.getpid()
        while pid and pid not in out and len(out) < 32:
            out.add(pid)
            pid = parents.get(pid, 0)
        return out

    # -- the owner's session ---------------------------------------------------------------------------------------------------
    def session_state(self) -> dict:
        """{"locked": bool, "ours_active": bool}. Locked: the input desktop cannot be opened (lock screen, UAC, other desktop)."""
        locked = False
        try:
            d = self.user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
            if d:
                self.user32.CloseDesktop(d)
            else:
                locked = True
        except Exception:
            locked = False
        try:
            ours_active = int(self.kernel32.WTSGetActiveConsoleSessionId()) == self.own_session()
        except Exception:
            ours_active = True
        return {"locked": locked, "ours_active": ours_active}


# ===================================================================================================================
@dataclass
class CloseReport:
    closed: list[dict] = field(default_factory=list)
    still_running: list[dict] = field(default_factory=list)
    refused: list[dict] = field(default_factory=list)       # allowlisted but protected, or not safe to touch
    remembered: list[dict] = field(default_factory=list)    # exactly what to relaunch later
    note: str = ""


@dataclass
class RelaunchReport:
    relaunched: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    refused: list[dict] = field(default_factory=list)
    deferred: str = ""


class AppManager:
    def __init__(self, win, roots: list[str], launcher=None, *, close_timeout_s: float = 20.0, allow_when_locked: bool = False,
                 sleep=time.sleep, monotonic=time.monotonic, now=None, exists=os.path.isfile, own_pids=None, own_sid: str | None = None,
                 own_session: int | None = None):
        self.win, self.roots, self.launcher = win, list(roots), launcher
        self.timeout, self.allow_locked = close_timeout_s, allow_when_locked
        self._sleep, self._mono = sleep, monotonic
        self._now = now or (lambda: datetime.now().astimezone().isoformat(timespec="seconds"))
        self._exists = exists
        self._own_pids = own_pids
        self._own_sid, self._own_session = own_sid, own_session

    # -- what the console shows ---------------------------------------------------------------------------------------------
    def _me(self) -> tuple[str, int]:
        if self._own_sid is None:
            self._own_sid = self.win.own_sid()
        if self._own_session is None:
            self._own_session = self.win.own_session()
        return self._own_sid, self._own_session

    def _protected_pids(self) -> set[int]:
        if self._own_pids is None:
            try:
                self._own_pids = set(self.win.ancestors())
            except Exception:
                self._own_pids = {os.getpid()}
        return self._own_pids

    def refuse_reason(self, info: ProcInfo) -> str:
        """Why this process must not be touched whatever the allowlist says, or ''."""
        sid, session = self._me()
        if not sid or info.user_sid != sid:
            return "it belongs to another user or to the system"
        if info.session != session:
            return "it runs in another session"
        if info.pid in self._protected_pids():
            return "it is the controller or one of its parents"
        return safety.protected_reason(info.exe, info.args, self.roots)

    def running_apps(self) -> list[dict]:
        """The GUI apps the owner could tick: one row per exe path with its windows, summed memory and any protection."""
        by_pid: dict[int, list[Window]] = {}
        for w in self.win.windows():
            by_pid.setdefault(w.pid, []).append(w)
        rows: dict[str, dict] = {}
        for pid, wins in by_pid.items():
            info = self.win.info(pid)
            if info is None:
                continue
            key = safety.norm_exe(info.exe)
            row = rows.setdefault(key, {"exe": info.exe, "name": info.name, "title": wins[0].title, "ram_mb": 0.0, "windows": 0,
                                        "protected": ""})
            row["ram_mb"] = round(row["ram_mb"] + info.rss_mb, 1)
            row["windows"] += len(wins)
            row["protected"] = (row["protected"] or self.refuse_reason(info) or safety.window_reason(w.title for w in wins)
                                or safety.allow_problem(info.exe, self.roots))
        return sorted(rows.values(), key=lambda r: -r["ram_mb"])

    # -- the session gate ---------------------------------------------------------------------------------------------------------
    def session_blocker(self) -> str:
        if self.allow_locked:
            return ""
        st = self.win.session_state()
        if st.get("locked"):
            return "the session is locked"
        if not st.get("ours_active", True):
            return "another user is active on this PC"
        return ""

    # -- closing ----------------------------------------------------------------------------------------------------------------------
    def close_allowed(self, allow: set[str], on_record=None) -> CloseReport:
        """Close, politely, the running apps whose exe path is in `allow` (normalised paths).

        on_record(report) is called with the remembered list BEFORE any window is asked to close, so a crash in the next
        few seconds still leaves the controller knowing what to bring back."""
        rep = CloseReport()
        why = self.session_blocker()
        if why:
            rep.note = f"apps were not closed: {why}"
            return rep
        by_pid: dict[int, list[Window]] = {}
        for w in self.win.windows():
            by_pid.setdefault(w.pid, []).append(w)
        targets: list[tuple[ProcInfo, list[Window], dict]] = []
        per_exe: dict[str, int] = {}
        for pid, wins in by_pid.items():
            info = self.win.info(pid)
            if info is None or safety.norm_exe(info.exe) not in allow:
                continue
            reason = self.refuse_reason(info) or safety.window_reason(w.title for w in wins)
            if reason:
                rep.refused.append({"name": info.name, "exe": info.exe, "reason": reason})
                continue
            key = safety.norm_exe(info.exe)
            per_exe[key] = per_exe.get(key, 0) + 1
            if per_exe[key] > MAX_SAME_EXE:
                continue
            closed_at = self._now()
            args = list(info.args) if info.args is not None and safety.args_ok(info.args) else []
            entry = {"exe": info.exe, "name": info.name, "args": args, "args_known": info.args is not None,
                     "cwd": info.cwd, "closed_at": closed_at, "digest": safety.entry_digest(info.exe, args, info.cwd, closed_at)}
            targets.append((info, wins, entry))
        if not targets:
            return rep
        rep.remembered = [t[2] for t in targets]
        if on_record:
            on_record(rep)
        for _info, wins, _entry in targets:
            for w in wins:
                self.win.post_close(w.hwnd)
        deadline = self._mono() + self.timeout
        pending = list(targets)
        while pending and self._mono() < deadline:
            pending = [t for t in pending if self.win.alive(t[0].pid, t[0].token)]
            if pending:
                self._sleep(0.5)
        gone_ids = {id(t) for t in pending}
        keep = []
        for t in targets:
            info, _wins, entry = t
            if id(t) in gone_ids:
                rep.still_running.append({"name": info.name, "exe": info.exe, "reason": "still running (did not close)"})
            else:
                rep.closed.append({"name": info.name, "exe": info.exe, "closed_at": entry["closed_at"]})
                keep.append(entry)
        rep.remembered = keep            # an app that did not close is still open: nothing to bring back
        return rep

    # -- relaunching -----------------------------------------------------------------------------------------------------------------
    def entry_problem(self, entry, allow: set[str]) -> str:
        """Why a remembered entry must not be relaunched, or ''. Anything not exactly as recorded is refused."""
        if not isinstance(entry, dict):
            return "not an entry"
        exe, args, cwd, at, dig = entry.get("exe"), entry.get("args"), entry.get("cwd", ""), entry.get("closed_at", ""), entry.get("digest")
        if not safety.valid_exe_path(exe):
            return "bad exe path"
        if not safety.args_ok(args) or not isinstance(cwd, str) or not isinstance(at, str):
            return "bad arguments"
        if dig != safety.entry_digest(exe, args, cwd, at):
            return "the entry was changed after it was recorded"
        if safety.norm_exe(exe) not in allow:
            return "no longer on the allowlist"
        prot = safety.protected_reason(exe, args, self.roots)
        if prot:
            return prot
        if not self._exists(exe):
            return "the program is not there any more"
        return ""

    def relaunch(self, remembered: list, allow: set[str]) -> RelaunchReport:
        """One attempt per remembered entry, through nightops.procs (allowlisted argv template, shell=False)."""
        rep = RelaunchReport()
        why = self.session_blocker()
        if why:
            rep.deferred = why
            return rep
        for e in remembered:
            name = e.get("name", "?") if isinstance(e, dict) else "?"
            problem = self.entry_problem(e, allow)
            if problem:
                rep.refused.append({"name": name, "reason": problem})
                continue
            try:
                self.launcher.start_app(e["exe"], e["args"], e.get("cwd", ""))
                rep.relaunched.append({"name": name, "exe": e["exe"]})
            except Exception as exc:                       # one attempt, result recorded
                rep.failed.append({"name": name, "reason": f"{type(exc).__name__}: {exc}"[:160]})
        return rep
