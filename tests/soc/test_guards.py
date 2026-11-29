"""Repository guards for the virtual security team: no process launches, no eval, no sockets of its own, no dashes the repo forbids,
no AI attribution, nothing that names a real organisation, and no real endpoint reachable from a test."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import company
import soc

ROOT = Path(soc.__file__).resolve().parents[1]
PKGS = [Path(soc.__file__).resolve().parent, Path(company.__file__).resolve().parent]
PY = sorted(p for pkg in PKGS for p in pkg.rglob("*.py"))
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "execfile"}
FORBIDDEN_OS = {"system", "popen", "execv", "execve", "execl", "execlp", "execvp", "spawnl", "spawnv", "startfile", "fork", "forkpty"}
FORBIDDEN_MODULES = {"subprocess", "pty", "multiprocessing", "ctypes", "importlib", "runpy", "code", "codeop", "pickle", "marshal", "shelve", "shlex"}
NETWORK = {"socket", "urllib", "http", "requests", "ftplib", "smtplib", "telnetlib", "asyncio", "ssl", "xmlrpc", "httpx", "aiohttp"}


def tree(p):
    return ast.parse(p.read_text(encoding="utf-8"), filename=str(p))


def imports(t):
    mods = set()
    for n in ast.walk(t):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            mods.add(n.module)
    return mods


def test_files_found():
    assert len(PY) >= 20


def test_no_process_launch_no_dynamic_evaluation():
    bad = []
    for p in PY:
        for n in ast.walk(tree(p)):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name) and f.id in FORBIDDEN_CALLS:
                    bad.append(f"{p.name}:{n.lineno} {f.id}()")
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "os" and f.attr in FORBIDDEN_OS:
                    bad.append(f"{p.name}:{n.lineno} os.{f.attr}()")
        bad += [f"{p.name} imports {m}" for m in imports(tree(p)) if m.split(".")[0] in FORBIDDEN_MODULES]
    assert not bad, bad
    pat = re.compile(r"subprocess|os\.system|os\.popen|\beval\(|\bexec\(|\bPopen\b|shell\s*=\s*True")
    assert not [f"{p.name}:{i}" for p in PY for i, l in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if pat.search(l)]


def test_no_network_code_of_their_own():
    """Outbound calls come only from the packages they use: intel.http (public feeds) and the sandbox Ollama backend."""
    bad = [f"{p.name} imports {m}" for p in PY for m in sorted(imports(tree(p))) if m.split(".")[0] in NETWORK]
    assert not bad, bad
    allowed_clients = {"intel.http", "sandbox.backends.ollama", "sandbox.backends.registry", "sandbox.backends.base"}
    sandbox_or_intel = {m for p in PY for m in imports(tree(p)) if m.startswith(("intel", "sandbox"))}
    assert {m for m in sandbox_or_intel if m.startswith("sandbox.backends")} <= allowed_clients


def test_sql_is_parameterised():
    for p in PY:
        for n in ast.walk(tree(p)):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("execute", "executescript"):
                a = n.args[0] if n.args else None
                assert isinstance(a, ast.Constant) or (isinstance(a, ast.Name) and a.id.isupper()), f"{p.name}:{n.lineno}: build SQL from constants only"


def test_no_em_dashes_and_no_ai_attribution_anywhere_in_the_new_files():
    files = [p for pkg in PKGS for p in pkg.rglob("*") if p.is_file() and p.suffix in {".py", ".md", ".yaml", ".json", ".example"} and "__pycache__" not in p.parts]
    files += [ROOT / "docs" / "soc-agents.md", ROOT / "README.md", ROOT / "console" / "static" / "js" / "cases.js", ROOT / "reviews" / "cases.py", ROOT / "reviews" / "grades.py",
              ROOT / "tests" / "console" / "test_cases.py", *(ROOT / "tests" / "soc").glob("*.py")]
    em = "\u2014"
    for p in files:
        text = p.read_text(encoding="utf-8")
        assert em not in text, p
        assert p.name in ("test_guards.py", "README.md") or not re.search(r"co-authored-by|generated with|claude code", text, re.I), p


def test_nothing_in_the_company_names_a_real_organisation_or_machine():
    text = (ROOT / "company" / "profile.yaml").read_text(encoding="utf-8")
    assert not re.search(r"https?://", text) and not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text)
    assert set(re.findall(r"[\w.-]+@[\w.-]+", text)) and all(m.endswith(".example") for m in re.findall(r"[\w.-]+@[\w.-]+", text))
    cfg = (ROOT / "soc" / "config.example.yaml").read_text(encoding="utf-8")
    assert set(re.findall(r"http://[^\s#]+", cfg)) == {"http://127.0.0.1:11434"}


def test_fixtures_are_synthetic_and_carry_no_exploit_material():
    fx = ROOT / "soc" / "fixtures"
    for p in fx.rglob("*.json"):
        t = p.read_text(encoding="utf-8")
        assert "SYNTHETIC" in t or "synthetic" in t.lower(), p
        assert "http://" not in t and "exploit-db" not in t.lower() and "github.com" not in t.lower()  # no pointer to exploit code
    for p in (fx / "nvd").glob("*.json"):
        assert re.fullmatch(r"CVE-2025-900\d\d\.json", p.name)


def test_the_example_config_and_gitignore_keep_real_state_out_of_the_repo():
    ig = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "soc/config.yaml" in ig and "soc-out/" in ig
    # A real soc/config.yaml may exist on the owner's machine; it must be ignored by git so it never reaches the repo.
    from dac.hygiene import gitignore_patterns, is_ignored
    pats = gitignore_patterns(ROOT)
    assert is_ignored("soc/config.yaml", pats) and is_ignored("soc-out/cases/x/facts.json", pats)
