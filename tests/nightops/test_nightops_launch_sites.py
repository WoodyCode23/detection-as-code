"""Repo-wide: the only places that can start a process are nightops/procs.py and sandbox/backends/claude_code.py.

Also checks the shipped config, plan and Home Assistant examples carry no secret, no real hostnames and no em-dashes."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml

import nightops

ROOT = Path(nightops.__file__).resolve().parent.parent
ALLOWED = {ROOT / "nightops" / "procs.py", ROOT / "sandbox" / "backends" / "claude_code.py"}
SKIP_DIRS = {".venv", ".git", "tests", "node_modules", "__pycache__", "build"}
OS_LAUNCH = {"system", "popen", "execv", "execve", "execl", "execlp", "execvp", "spawnl", "spawnv", "spawnve", "spawnvp", "startfile", "fork", "forkpty"}
LAUNCH_MODULES = {"subprocess", "pty", "multiprocessing", "asyncio.subprocess"}


def source_files():
    for p in ROOT.rglob("*.py"):
        if not (set(p.relative_to(ROOT).parts) & SKIP_DIRS):
            yield p


def tree(p):
    return ast.parse(p.read_text(encoding="utf-8"), filename=str(p))


def test_the_scan_sees_the_repo():
    names = {p.name for p in source_files()}
    assert {"procs.py", "claude_code.py", "controller.py", "engine.py"} <= names


def test_only_two_files_import_a_process_launching_module():
    bad = []
    for p in source_files():
        if p in ALLOWED:
            continue
        for n in ast.walk(tree(p)):
            mods = []
            if isinstance(n, ast.Import):
                mods = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                mods = [n.module]
            bad += [f"{p.relative_to(ROOT)} imports {m}" for m in mods if m.split(".")[0] in {"subprocess", "pty", "multiprocessing"}]
    assert not bad, bad


def test_no_launch_call_sites_outside_the_two_allowed_files():
    bad = []
    for p in source_files():
        if p in ALLOWED:
            continue
        for n in ast.walk(tree(p)):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                    if f.value.id == "subprocess" or (f.value.id == "os" and f.attr in OS_LAUNCH):
                        bad.append(f"{p.relative_to(ROOT)}:{n.lineno} {f.value.id}.{f.attr}")
                if isinstance(f, ast.Name) and f.id in {"Popen", "check_output", "check_call", "system"}:
                    bad.append(f"{p.relative_to(ROOT)}:{n.lineno} {f.id}")
    assert not bad, bad


def test_launch_calls_in_procs_are_list_argv_never_shell():
    calls = [n for n in ast.walk(tree(ALLOWED_PROCS)) if isinstance(n, ast.Call)]
    for n in calls:
        for kw in n.keywords:
            if kw.arg == "shell":
                assert isinstance(kw.value, ast.Constant) and kw.value.value is False
    text = ALLOWED_PROCS.read_text(encoding="utf-8")
    assert "shell=True" not in text and "os.system" not in text
    assert text.count("shell=False") >= 2                       # run() and the worker Popen


ALLOWED_PROCS = ROOT / "nightops" / "procs.py"


CTYPES_USERS = {"nightops/procs.py", "nightops/power.py", "nightops/apps.py", "hoststats/sysinfo.py"}


def test_ctypes_is_used_by_exactly_these_files_repo_wide():
    """procs (process identity), power (keep-awake), apps (window enumeration and WM_CLOSE), hoststats (host measurement)."""
    users = set()
    for p in source_files():
        if any(isinstance(n, (ast.Import, ast.ImportFrom)) and "ctypes" in ast.dump(n) for n in ast.walk(tree(p))):
            users.add(p.relative_to(ROOT).as_posix())
    assert users == CTYPES_USERS


def _code_words(p):
    """Every identifier, attribute and string constant in a file except docstrings."""
    t = tree(p)
    doc_ids = set()
    for n in ast.walk(t):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body and isinstance(n.body[0], ast.Expr)                 and isinstance(getattr(n.body[0], "value", None), ast.Constant):
            doc_ids.add(id(n.body[0].value))
    words = set()
    for n in ast.walk(t):
        if isinstance(n, ast.Attribute):
            words.add(n.attr.lower())
        elif isinstance(n, ast.Name):
            words.add(n.id.lower())
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in doc_ids:
            words.add(n.value.lower())
    return words


def test_apps_module_closes_politely_and_never_kills():
    p = ROOT / "nightops" / "apps.py"
    words = _code_words(p)
    assert {"postmessagew", "wm_close", "enumwindows"} <= words
    banned = {"terminateprocess", "taskkill", "wmic", "win32_process", "powershell", "subprocess", "kill", "terminate", "system",
              "popen", "shellexecutew", "createprocessw", "winexec", "startfile"}
    assert not words & banned


def test_hoststats_only_reads():
    names = {n.attr for n in ast.walk(tree(ROOT / "hoststats" / "sysinfo.py")) if isinstance(n, ast.Attribute)}
    assert names >= {"GlobalMemoryStatusEx", "GetSystemTimes", "GetLastInputInfo"}
    assert not names & {"CreateProcessW", "ShellExecuteW", "WinExec", "TerminateProcess", "PostMessageW", "SendMessageW", "LoadLibraryW", "VirtualAlloc", "CreateRemoteThread"}
    assert "nvidia-smi" not in (ROOT / "hoststats" / "sysinfo.py").read_text(encoding="utf-8")


def test_the_sandbox_package_still_launches_nothing_except_claude_code():
    for p in (ROOT / "sandbox").rglob("*.py"):
        if p == ROOT / "sandbox" / "backends" / "claude_code.py":
            continue
        assert "subprocess" not in p.read_text(encoding="utf-8"), p


# -- shipped files --------------------------------------------------------------------------------------------------------

def _committed(paths):
    """Only files that can be committed: the real config and local plans are gitignored and hold real hosts."""
    from dac.hygiene import gitignore_patterns, is_ignored

    pats = gitignore_patterns(ROOT)
    return [q for q in paths if not is_ignored(q.relative_to(ROOT).as_posix(), pats)]


SHIPPED = _committed([*sorted((ROOT / "nightops").glob("*.py")), *sorted((ROOT / "overnight").rglob("*.yaml")),
                      ROOT / "docs" / "overnight.md", ROOT / "scripts" / "nightops-task.ps1"])


@pytest.mark.parametrize("p", SHIPPED, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_em_dashes_and_no_secrets(p):
    text = p.read_text(encoding="utf-8")
    assert "—" not in text
    assert not re.search(r"eyJ[A-Za-z0-9_-]{20,}", text)                 # a JWT-looking token (HA long-lived tokens are JWTs)
    assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b(?!\.)", text.replace("127.0.0.1", "")) or p.suffix == ".py"


def test_example_files_parse_and_use_placeholders_only():
    cfg = yaml.safe_load((ROOT / "overnight" / "config.example.yaml").read_text(encoding="utf-8"))
    assert cfg["home_assistant"]["base_url"] == "http://HOME_ASSISTANT_HOST:8123" and cfg["home_assistant"]["enabled"] is False
    assert cfg["auto_start"]["enabled"] is False and "token" not in {k for k in cfg["home_assistant"] if k not in {"token_env", "token_file"}}
    ha = yaml.safe_load((ROOT / "overnight" / "home-assistant.example.yaml").read_text(encoding="utf-8"))
    assert "pc_overnight_models" in ha["input_boolean"] and "pc_overnight_status" in ha["input_text"]
    trig = ha["automation"][0]["triggers"][0]
    assert trig["event_data"]["command_class_name"] == "Central Scene"


def test_example_config_loads_and_unknown_keys_are_rejected(tmp_path):
    from nightops.config import CONFIG_EXAMPLE, ConfigError, ha_token, load_config
    cfg = load_config(CONFIG_EXAMPLE)
    assert cfg["end_time"] == "07:00" and cfg["power"]["switch_plan"] is False
    bad = tmp_path / "c.yaml"
    for text in ("surprise: 1\n", "end_time: '7am'\n", "power: {plan_guid: 'not-a-guid'}\n", "gpu: {busy_action: explode}\n",
                 "home_assistant: {switch_entity: 'x; y'}\n"):
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(bad)
    tokfile = tmp_path / "tok"
    tokfile.write_text("abc123\n", encoding="utf-8")
    cfg["home_assistant"]["token_file"] = str(tokfile)
    assert ha_token(cfg, env={}) == "abc123" and ha_token(cfg, env={"NIGHTOPS_HA_TOKEN": "envtok"}) == "envtok"


def test_local_files_are_gitignored():
    ig = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for line in ("overnight/config.yaml", "overnight/apps.yaml", "overnight/plans/local/", "nightops-out/"):
        assert line in ig
