"""The never-close list and the allowlist rules for Away mode. Pure Python: no ctypes, no process access.

This module is the single place that says what may and may not be closed or relaunched. It is checked three times:
when the owner ticks an app (nightops.api), when the controller decides what to close (nightops.apps) and when a
remembered app is relaunched (nightops.procs). The never-close list wins over the allowlist whatever the config says.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import re
from pathlib import Path

MAX_APPS = 100
MAX_PATH = 260
MAX_ARG = 2048
MAX_ARGS = 64

# Programs that are never closed and never relaunched, by process name without ".exe" (lower case).
NEVER_CLOSE_EXACT = frozenset({
    # the owner's coding tools and what hosts them (closing a terminal kills the session inside it)
    "claude", "node", "nodejs", "windowsterminal", "wt", "cmd", "conhost", "openconsole", "powershell", "pwsh",
    "powershell_ise", "bash", "wsl", "wslhost", "mintty", "git-bash",
    # the services the PC and the run depend on
    "explorer", "dwm", "csrss", "winlogon", "services", "svchost", "lsass", "msmpeng", "wininit", "smss", "system",
    "registry", "fontdrvhost", "sihost", "ctfmon", "taskhostw", "searchhost", "startmenuexperiencehost",
    "shellexperiencehost", "textinputhost", "runtimebroker", "securityhealthsystray", "nissrv", "msmpengcp",
    "spoolsv", "audiodg", "lsm", "dllhost", "taskmgr",
})
# Prefix rules: ollama (ollama.exe, "ollama app.exe", ollama_llama_server), tailscale (tailscale-ipn, tailscaled).
NEVER_CLOSE_PREFIX = ("ollama", "tailscale")
# Interpreters and shells can run anything the arguments say, so they can never be on the allowlist.
NEVER_ALLOW_EXACT = frozenset({"cmd", "powershell", "pwsh", "powershell_ise", "wscript", "cscript", "mshta", "rundll32",
                               "regsvr32", "msiexec", "bash", "wsl", "certutil", "bitsadmin", "schtasks", "sc", "reg",
                               "python", "pythonw", "py", "pyw", "node", "ruby", "perl", "java", "javaw"})
SWITCHBOARD_WORD = "switchboard"
SWITCHBOARD_PORT = ":8770"          # a browser window opened as an app on Switchboard's local page is Switchboard too
CLAUDE_WORDS = ("claude-code", "@anthropic-ai", "claude_code")

EXE_RE = re.compile(r"^[A-Za-z]:\\[^<>\"|?*\x00-\x1f]{1,%d}\.exe$" % (MAX_PATH - 4), re.IGNORECASE)


def norm_exe(path: str) -> str:
    """The key an app is stored under: absolute Windows path, lower case, backslashes."""
    return ntpath.normcase(ntpath.normpath(str(path).replace("/", "\\")))


def exe_name(path: str) -> str:
    base = ntpath.basename(str(path)).lower()
    return base[:-4] if base.endswith(".exe") else base


def valid_exe_path(path) -> bool:
    return isinstance(path, str) and len(path) <= MAX_PATH and bool(EXE_RE.match(path)) and ".." not in path.split("\\")


def under(path: str, root: str) -> bool:
    p, r = norm_exe(path), norm_exe(root).rstrip("\\")
    return p == r or p.startswith(r + "\\")


def protected_reason(exe: str, args: list[str] | None = None, roots: list[str] | tuple[str, ...] = (), *, name: str = "") -> str:
    """Why this program must never be closed or relaunched, or '' when the never-close list does not cover it.

    `roots` are directories whose contents are protected (the repo and every .venv)."""
    nm = (name or exe_name(exe)).lower()
    nm = nm[:-4] if nm.endswith(".exe") else nm
    if nm in NEVER_CLOSE_EXACT or nm.startswith(NEVER_CLOSE_PREFIX):
        return f"{nm} is on the never-close list"
    lowpath = norm_exe(exe)
    cmd = " ".join(args or []).lower()
    if SWITCHBOARD_WORD in lowpath or SWITCHBOARD_WORD in cmd or SWITCHBOARD_WORD in nm or SWITCHBOARD_PORT in cmd:
        return "Switchboard is on the never-close list"
    if any(w in lowpath or w in cmd for w in CLAUDE_WORDS):
        return "Claude Code is on the never-close list"
    for r in roots:
        if r and under(exe, r):
            return "it lives inside the repository or a virtual environment"
        if r and nm in ("python", "pythonw") and norm_exe(r).rstrip("\\") in cmd.replace("/", "\\"):
            return "it runs code from the repository"
    return ""


def window_reason(titles) -> str:
    """A window titled for Switchboard keeps its program (a browser, say) off the closing list."""
    return "it shows a Switchboard window" if any(SWITCHBOARD_WORD in str(t).lower() for t in titles) else ""


def allow_problem(exe, roots: list[str] | tuple[str, ...] = ()) -> str:
    """Why this exe path cannot go on the allowlist, or '' when it may."""
    if not valid_exe_path(exe):
        return "not an absolute path to an .exe"
    if exe_name(exe) in NEVER_ALLOW_EXACT:
        return f"{exe_name(exe)} runs arbitrary code and cannot be allowlisted"
    return protected_reason(exe, None, roots)


def args_ok(args) -> bool:
    return (isinstance(args, list) and len(args) <= MAX_ARGS
            and all(isinstance(a, str) and len(a) <= MAX_ARG and "\x00" not in a for a in args))


def entry_digest(exe: str, args: list[str], cwd: str, closed_at: str) -> str:
    """A fingerprint of a remembered entry: detects an entry edited after it was recorded (accident or tampering)."""
    blob = json.dumps([norm_exe(exe), args, cwd, closed_at], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def repo_roots(repo: Path) -> list[str]:
    """The repository and every virtual environment under it (and the one running this code)."""
    import sys
    roots = [str(repo)]
    roots += [str(p) for p in [*repo.glob(".venv"), *repo.glob("*/.venv")] if p.is_dir()][:5]
    for extra in (sys.prefix, sys.base_prefix):
        if extra and extra not in roots and ".venv" in extra.lower():
            roots.append(extra)
    return roots
