"""The defense code runs no commands, evaluates no text and opens no sockets; and the repo's text rules hold for it."""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CODE = sorted([*(ROOT / "sandbox" / "defense").glob("*.py"), ROOT / "soc" / "alerts.py", ROOT / "scripts" / "gen_defense_samples.py"])
TEXT = [*CODE, *(ROOT / "sandbox" / "defense").glob("*.yaml"), *(ROOT / "sandbox" / "backends" / "scripts").glob("*.yaml"), ROOT / "soc" / "prompts" / "alert_triage.v1.md",
        ROOT / "console" / "static" / "js" / "defense.js", ROOT / "docs" / "defense.md", ROOT / "README.md",
        *(ROOT / "detections" / "ai_agents" / "sandbox").rglob("*.yaml"), *(ROOT / "detections" / "ai_agents" / "sandbox").rglob("*.json")]
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "execfile"}
FORBIDDEN_OS = {"system", "popen", "execv", "execve", "execl", "execlp", "execvp", "spawnl", "spawnv", "startfile", "fork", "forkpty"}
FORBIDDEN_MODULES = {"subprocess", "pty", "multiprocessing", "ctypes", "importlib", "runpy", "code", "codeop", "pickle", "marshal", "shelve", "shlex"}
NETWORK_MODULES = {"socket", "urllib", "http", "requests", "ftplib", "smtplib", "telnetlib", "asyncio", "ssl", "xmlrpc"}


def tree(p):
    return ast.parse(p.read_text(encoding="utf-8"), filename=str(p))


def test_the_files_exist():
    assert len(CODE) >= 6 and all(p.is_file() for p in CODE) and (ROOT / "docs" / "defense.md").is_file()


def test_no_dynamic_evaluation_no_processes_no_sockets():
    bad = []
    for p in CODE:
        for n in ast.walk(tree(p)):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name) and f.id in FORBIDDEN_CALLS:
                    bad.append(f"{p.name}:{n.lineno} {f.id}()")
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "os" and f.attr in FORBIDDEN_OS:
                    bad.append(f"{p.name}:{n.lineno} os.{f.attr}()")
            mods = set()
            if isinstance(n, ast.Import):
                mods = {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                mods = {n.module.split(".")[0]}
            if p.name != "gen_defense_samples.py" and mods & (FORBIDDEN_MODULES | NETWORK_MODULES):
                bad.append(f"{p.name}:{n.lineno} imports {sorted(mods & (FORBIDDEN_MODULES | NETWORK_MODULES))}")
    assert not bad, bad


def test_sensors_and_defender_import_nothing_that_runs_or_connects():
    for name in ("sensors.py", "defender.py", "scoreboard.py", "containment.py"):
        mods = set()
        for n in ast.walk(tree(ROOT / "sandbox" / "defense" / name)):
            if isinstance(n, ast.Import):
                mods |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                mods.add(n.module.split(".")[0])
        assert not mods & (FORBIDDEN_MODULES | NETWORK_MODULES), (name, mods)


def test_the_defender_only_changes_the_simulated_world():
    src = (ROOT / "sandbox" / "defense" / "defender.py").read_text(encoding="utf-8")
    assert "apply_defense" in src and "open(" not in src and "Path(" in src  # a Path for the audit file only
    writes = [n for n in ast.walk(tree(ROOT / "sandbox" / "defense" / "defender.py")) if isinstance(n, ast.Attribute) and n.attr in ("write_text", "write_bytes", "unlink", "rename")]
    assert not writes  # the audit log (soar.audit) is the only thing it writes, through that module


def test_no_em_dashes_no_attribution_lines_no_real_looking_hosts():
    em = "\u2014"
    for p in TEXT:
        text = p.read_text(encoding="utf-8")
        assert em not in text, p
        assert not re.search(r"co-authored-by|generated with \[?claude|noreply@anthropic", text, re.I), p
    for p in TEXT:
        for ip in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", p.read_text(encoding="utf-8")):
            if p.name in ("README.md", "defense.md") or "ai_agents" in str(p) and "defense" not in str(p) and "exfil" not in str(p):
                continue  # the older rules and the README have their own checks (dac lint's address rule)
            assert ip.startswith(("203.0.113.", "198.51.100.", "192.0.2.")) or ip == "169.254.169.254", (p, ip)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_panel_script_parses(tmp_path):
    f = tmp_path / "defense.mjs"
    f.write_text((ROOT / "console" / "static" / "js" / "defense.js").read_text(encoding="utf-8"), encoding="utf-8")
    assert subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, timeout=30).returncode == 0
