"""Repository guards for the stats agent: it launches nothing, evaluates nothing, reads no request body, and its scripts and docs
carry no em-dash, real host or secret. Same AST style as the console, sandbox and nightops guards."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import hoststats

ROOT = Path(hoststats.__file__).resolve().parent.parent
PKG = ROOT / "hoststats"
FILES = sorted(PKG.glob("*.py"))
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "execfile"}
FORBIDDEN_OS = {"system", "popen", "execv", "execve", "execl", "execlp", "execvp", "spawnl", "spawnv", "startfile", "fork", "forkpty"}
FORBIDDEN_MODULES = {"subprocess", "pty", "multiprocessing", "importlib", "runpy", "code", "codeop", "pickle", "marshal", "shelve", "shlex", "asyncio", "requests", "urllib3", "httpx"}
STDLIB_OR_LOCAL_OK = {"__future__", "hmac", "json", "os", "socket", "threading", "time", "collections", "dataclasses", "http", "pathlib", "argparse", "sys", "ctypes",
                      "shutil", "urllib", "hoststats"}
EM = chr(0x2014)


def tree(p):
    return ast.parse(p.read_text(encoding="utf-8"), filename=str(p))


def imports(t):
    out = set()
    for n in ast.walk(t):
        if isinstance(n, ast.Import):
            out |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            out.add(n.module.split(".")[0])
    return out


def test_the_scan_sees_the_package():
    assert {"agent.py", "sysinfo.py", "probe.py", "urls.py", "__main__.py"} <= {p.name for p in FILES}


def test_no_process_launch_or_dynamic_evaluation():
    bad = []
    for p in FILES:
        for n in ast.walk(tree(p)):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name) and f.id in FORBIDDEN_CALLS | {"Popen", "check_output", "check_call"}:
                    bad.append(f"{p.name}:{n.lineno} {f.id}()")
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "os" and f.attr in FORBIDDEN_OS:
                    bad.append(f"{p.name}:{n.lineno} os.{f.attr}()")
        bad += [f"{p.name} imports {m}" for m in sorted(imports(tree(p)) & FORBIDDEN_MODULES)]
    assert not bad, bad
    assert not re.search(r"subprocess|os\.system|nvidia-smi|\bshell\s*=", "\n".join(p.read_text(encoding="utf-8") for p in FILES))


def test_the_agent_is_stdlib_only_and_does_not_touch_ctypes():
    t = tree(PKG / "agent.py")
    assert imports(t) <= STDLIB_OR_LOCAL_OK - {"ctypes", "urllib", "shutil"}
    assert "ctypes" not in imports(t)       # the repo pins ctypes to sysinfo.py (tests/nightops/test_nightops_launch_sites.py)


def test_the_agent_never_reads_a_request_body_and_serves_one_route():
    t = tree(PKG / "agent.py")
    attrs = {n.attr for n in ast.walk(t) if isinstance(n, ast.Attribute)}
    assert "rfile" not in attrs and "read" not in attrs and "readline" not in attrs
    handler = next(n for n in ast.walk(t) if isinstance(n, ast.ClassDef) and n.name == "Handler")
    methods = {n.name for n in handler.body if isinstance(n, ast.FunctionDef)}
    assert {m for m in methods if m.startswith("do_")} == {"do_GET"}
    assigned = {tg.id for n in handler.body if isinstance(n, ast.Assign) for tg in n.targets if isinstance(tg, ast.Name)}
    assert {"do_POST", "do_PUT", "do_DELETE", "do_PATCH", "do_HEAD", "do_OPTIONS"} <= assigned
    routes = [n.value for n in ast.walk(t) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("/v1/")]
    assert routes == ["/v1/stats"]


def test_the_agent_opens_no_outbound_connections():
    t = tree(PKG / "agent.py")
    attrs = {n.attr for n in ast.walk(t) if isinstance(n, ast.Attribute)}
    assert not attrs & {"connect", "create_connection", "urlopen", "sendto"}


def test_only_the_console_sandbox_and_hoststats_client_code_reaches_the_agent():
    """Outbound calls to the agent use request_json (sandbox/backends/http.py), the repo's only network code."""
    client = (ROOT / "sandbox" / "stats_client.py").read_text(encoding="utf-8")
    assert "request_json" in client and not re.search(r"^\s*(import|from)\s+(urllib|socket|http\b|requests)", client, re.M)
    mon = (ROOT / "console" / "monitor.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(import|from)\s+(urllib\.request|socket|requests|http\.client)", mon, re.M)


# -- scripts and docs -------------------------------------------------------------------------------------------------------
SHIPPED = [ROOT / "scripts" / "stats-agent-task.ps1", ROOT / "scripts" / "setup-stats-agent.ps1", ROOT / "docs" / "stats-agent.md", *FILES]


def test_no_em_dash_and_only_placeholder_addresses():
    ip = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    for p in SHIPPED:
        text = p.read_text(encoding="utf-8")
        assert EM not in text, p
        for m in ip.findall(text):
            assert m in {"127.0.0.1", "100.64.0.10", "0.0.0.0", "100.64.0.0"}, (p.name, m)
    for p in (ROOT / "scripts" / "stats-agent-task.ps1", ROOT / "scripts" / "setup-stats-agent.ps1"):
        p.read_bytes().decode("ascii")      # Windows PowerShell 5 reads a BOM-less file as ANSI: keep it ASCII


def test_the_task_script_installs_and_removes_a_scheduled_task_with_a_private_token():
    s = (ROOT / "scripts" / "stats-agent-task.ps1").read_text(encoding="utf-8")
    for needle in ("[switch]$Remove", "Register-ScheduledTask", "Unregister-ScheduledTask", "New-ScheduledTaskTrigger -AtLogOn", "New-ScheduledTaskTrigger -AtStartup", "-RestartCount",
                   "RandomNumberGenerator", "if (-not (Test-Path $tokenFile))", ".venv\\Scripts\\pythonw.exe", "-m hoststats serve --config", "SetAccessRuleProtection"):
        assert needle in s, needle
    assert "Invoke-Expression" not in s and "iex " not in s and "0.0.0.0" not in s.replace("Never 0.0.0.0", "")


def test_the_setup_script_is_one_command_that_clones_builds_the_venv_and_installs_the_task():
    s = (ROOT / "scripts" / "setup-stats-agent.ps1").read_text(encoding="utf-8")
    for needle in ("git clone", "pull --ff-only", "-m venv .venv", "-r requirements.txt", "stats-agent-task.ps1"):
        assert needle in s, needle
    doc = (ROOT / "docs" / "stats-agent.md").read_text(encoding="utf-8")
    assert "setup-stats-agent.ps1" in doc and "Authorization: Bearer <token>" in doc and "systemd" in doc.lower() or "[Unit]" in doc
