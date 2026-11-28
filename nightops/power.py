"""PC preparation: keep-awake, optional power plan switch (with restore), optional displays off.

Nothing here starts a process directly: powercfg goes through procs.Launcher, the rest is Win32 calls via ctypes.
"""

from __future__ import annotations

import ctypes
import os
import threading

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
HWND_BROADCAST = 0xFFFF


def _kernel32():
    return ctypes.windll.kernel32 if os.name == "nt" else None  # type: ignore[attr-defined]


def _user32():
    return ctypes.windll.user32 if os.name == "nt" else None  # type: ignore[attr-defined]


class KeepAwake:
    """Holds SetThreadExecutionState(ES_SYSTEM_REQUIRED | ES_CONTINUOUS) on a dedicated thread.

    The setting belongs to that thread, so Windows drops it by itself if the controller process dies."""

    def __init__(self, kernel32=None):
        self.k32 = kernel32 if kernel32 is not None else _kernel32()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.ok = False

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and self.ok

    def _run(self) -> None:
        prev = self.k32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        self.ok = bool(prev)
        self._ready.set()
        self._stop.wait()
        self.k32.SetThreadExecutionState(ES_CONTINUOUS)

    def start(self) -> bool:
        if self.k32 is None:
            return False
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._ready.clear()
            self._thread = threading.Thread(target=self._run, name="nightops-keepawake", daemon=True)
            self._thread.start()
            self._ready.wait(5)
        return self.ok

    def stop(self) -> None:
        if self._thread is not None:
            self._stop.set()
            self._thread.join(5)
            self._thread = None
            self.ok = False


def displays_off(user32=None) -> bool:
    """Ask Windows to turn the monitors off (they wake on input). Does not sleep the PC."""
    u = user32 if user32 is not None else _user32()
    if u is None:
        return False
    u.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)
    return True


class PowerPlan:
    """Switch to a plan from the allowlist and remember the previous one so it can be restored."""

    def __init__(self, launcher):
        self.launcher = launcher
        self.previous: str | None = None
        self.switched = False

    def switch(self, target: str) -> bool:
        prev = self.launcher.active_power_scheme()
        if prev is None:
            return False
        if prev == target:
            return False          # already on it: nothing to change, nothing to restore
        self.launcher.allow_guid(prev)
        if not self.launcher.set_power_scheme(target):
            return False
        self.previous, self.switched = prev, True
        return True

    def restore(self, previous: str | None = None) -> bool:
        prev = previous or self.previous
        if not prev:
            return False
        self.launcher.allow_guid(prev)
        ok = self.launcher.set_power_scheme(prev)
        if ok:
            self.switched = False
        return ok
