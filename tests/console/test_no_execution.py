"""The console and reviews packages run no commands and evaluate no text (AST check, like the sandbox's own)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import console
import reviews

PKGS = [Path(console.__file__).resolve().parent, Path(reviews.__file__).resolve().parent]
FILES = sorted(p for pkg in PKGS for p in pkg.rglob("*.py"))

FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "execfile"}
FORBIDDEN_OS = {"system", "popen", "execv", "execve", "execl", "execlp", "execvp", "spawnl", "spawnv", "startfile", "fork", "forkpty"}
FORBIDDEN_MODULES = {"subprocess", "pty", "multiprocessing", "ctypes", "importlib", "runpy", "code", "codeop", "pickle", "marshal", "shelve", "shlex"}
NETWORK_MODULES = {"socket", "urllib", "requests", "ftplib", "smtplib", "telnetlib", "asyncio", "ssl", "xmlrpc"}


def _tree(p):
    return ast.parse(p.read_text(encoding="utf-8"), filename=str(p))


def _imports(tree):
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            mods.add(n.module.split(".")[0])
    return mods


def test_files_found():
    assert len(FILES) >= 15


def test_no_dynamic_evaluation_or_process_calls():
    bad = []
    for p in FILES:
        for n in ast.walk(_tree(p)):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name) and f.id in FORBIDDEN_CALLS:
                    bad.append(f"{p.name}:{n.lineno} {f.id}()")
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "os" and f.attr in FORBIDDEN_OS:
                    bad.append(f"{p.name}:{n.lineno} os.{f.attr}()")
    assert not bad, bad


def test_text_grep():
    pat = re.compile(r"subprocess|os\.system|os\.popen|\beval\(|\bexec\(|\bPopen\b|shell\s*=\s*True")
    hits = [f"{p.name}:{i}: {line.strip()}" for p in FILES for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if pat.search(line)]
    assert not hits, hits


# The one exception: sysstats.py reads this computer's memory, CPU and GPU numbers through ctypes (GlobalMemoryStatusEx,
# GetSystemTimes, NVML). It is the only file that may import ctypes, and it may not import anything else on the list.
CTYPES_USER = Path(console.__file__).resolve().parent / "sysstats.py"


def test_forbidden_modules_not_imported():
    bad = []
    for p in FILES:
        allowed = {"ctypes"} if p == CTYPES_USER else set()
        bad += [f"{p.name} imports {m}" for m in sorted((_imports(_tree(p)) & FORBIDDEN_MODULES) - allowed)]
    assert not bad, bad


def test_ctypes_is_used_only_by_sysstats_and_only_for_read_only_system_information():
    users = [p.name for p in FILES if "ctypes" in _imports(_tree(p))]
    assert users == ["sysstats.py"]
    t = _tree(CTYPES_USER)
    names = {n.attr for n in ast.walk(t) if isinstance(n, ast.Attribute)}
    assert names >= {"GlobalMemoryStatusEx", "GetSystemTimes"}
    assert not names & {"CreateProcessW", "ShellExecuteW", "WinExec", "system", "popen", "LoadLibraryW", "VirtualAlloc", "CreateRemoteThread"}
    assert "nvidia-smi" not in CTYPES_USER.read_text(encoding="utf-8")  # no shelling out to a tool, ever


def _full_names(tree):
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            names.add(n.module)
            names |= {f"{n.module}.{a.name}" for a in n.names}
    return names


def test_these_packages_open_no_sockets_themselves():
    """Outbound calls come only from the underlying packages (intel feeds, the emulator client, Ollama /api/ps).
    urllib.parse (string handling) and http.server (the console's own listener) are the only allowed relatives."""
    bad = []
    for p in FILES:
        for m in sorted(_full_names(_tree(p))):
            top = m.split(".")[0]
            if top in NETWORK_MODULES - {"urllib"} or m.startswith(("urllib.request", "urllib.error", "http.client", "http.cookies")):
                bad.append(f"{p.name} imports {m}")
    assert not bad, bad


def test_sql_is_parameterised():
    for p in FILES:
        for n in ast.walk(_tree(p)):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("execute", "executescript"):
                first = n.args[0] if n.args else None
                assert isinstance(first, ast.Constant), f"{p.name}:{n.lineno}: build SQL from constants only"


def test_no_dash_characters_the_repo_forbids():
    em = "—"
    for pkg in PKGS:
        for p in pkg.rglob("*"):
            if p.is_file() and p.suffix in {".py", ".js", ".css", ".html", ".json", ".webmanifest", ".svg"}:
                assert em not in p.read_text(encoding="utf-8"), p
    for doc in (Path(console.__file__).resolve().parents[1] / "docs" / "console.md", Path(console.__file__).resolve().parents[1] / "README.md"):
        if doc.is_file():
            assert em not in doc.read_text(encoding="utf-8"), doc
