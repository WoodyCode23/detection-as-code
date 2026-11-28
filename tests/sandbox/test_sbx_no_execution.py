"""Nothing a model outputs is ever executed on the real machine.

The sandbox package must not start processes, evaluate text, or open sockets of its own, with exactly
two exceptions: the model backends' HTTP helper (to the configured model host), and the single
`claude -p` launch in backends/claude_code.py (an argument list, never a shell).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import sandbox

PKG = Path(sandbox.__file__).resolve().parent
FILES = sorted(PKG.rglob("*.py"))
CLAUDE_CODE = PKG / "backends" / "claude_code.py"
HTTP_HELPER = PKG / "backends" / "http.py"
KUSTO_USERS = {PKG / "coverage.py", PKG / "cli.py"}  # talk to the configured Kusto URL through dac.engine, never to model output

FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "execfile"}
FORBIDDEN_OS = {"system", "popen", "execv", "execve", "execl", "execlp", "execvp", "spawnl", "spawnv", "startfile", "fork", "forkpty"}
FORBIDDEN_MODULES = {"subprocess", "pty", "multiprocessing", "ctypes", "importlib", "runpy", "code", "codeop", "pickle", "marshal", "shelve"}
NETWORK_MODULES = {"socket", "urllib", "http", "requests", "ftplib", "smtplib", "telnetlib", "asyncio", "ssl", "xmlrpc"}


def _tree(p: Path) -> ast.AST:
    return ast.parse(p.read_text(encoding="utf-8"), filename=str(p))


def _imports(tree: ast.AST) -> set[str]:
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            mods.add(n.module.split(".")[0])
    return mods


def test_package_is_found():
    assert len(FILES) > 20


def test_no_dynamic_evaluation_or_os_process_calls():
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


def test_text_grep_finds_nothing_outside_the_one_allowed_file():
    pat = re.compile(r"subprocess|os\.system|os\.popen|\beval\(|\bexec\(|\bPopen\b|shell\s*=\s*True")
    hits = []
    for p in FILES:
        if p == CLAUDE_CODE:
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if pat.search(line):
                hits.append(f"{p.relative_to(PKG)}:{i}: {line.strip()}")
    assert not hits, hits


def test_forbidden_modules_are_not_imported():
    bad = []
    for p in FILES:
        mods = _imports(_tree(p))
        if p == CLAUDE_CODE:
            mods -= {"subprocess"}
        bad += [f"{p.name} imports {m}" for m in sorted(mods & FORBIDDEN_MODULES)]
    assert not bad, bad


def test_exactly_one_process_launch_with_an_argument_list():
    launches, uses = [], 0
    for p in FILES:
        for n in ast.walk(_tree(p)):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess":
                if n.func.attr in ("run",):
                    launches.append((p, n))
                else:
                    uses += 1
    assert uses == 0
    assert len(launches) == 1 and launches[0][0] == CLAUDE_CODE
    call = launches[0][1]
    kw = {k.arg: k.value for k in call.keywords}
    assert isinstance(kw["shell"], ast.Constant) and kw["shell"].value is False
    assert isinstance(call.args[0], ast.Name) and call.args[0].id == "argv"  # a list built by build_argv, never a string


def test_world_agent_and_grading_open_no_sockets():
    bad = []
    for sub in ("world", "agent", "scenarios", "grading"):
        for p in (PKG / sub).rglob("*.py"):
            bad += [f"{sub}/{p.name} imports {m}" for m in sorted(_imports(_tree(p)) & NETWORK_MODULES)]
    assert not bad, bad


def test_only_the_http_helper_and_dac_engine_users_touch_the_network():
    bad = []
    for p in FILES:
        if p == HTTP_HELPER or p in KUSTO_USERS:
            continue
        bad += [f"{p.relative_to(PKG)} imports {m}" for m in sorted(_imports(_tree(p)) & NETWORK_MODULES)]
    assert not bad, bad


def test_no_dash_characters_that_the_repo_forbids():
    em = "—"
    for p in PKG.rglob("*"):
        if p.is_file() and p.suffix in {".py", ".yaml", ".json"}:
            assert em not in p.read_text(encoding="utf-8"), p
