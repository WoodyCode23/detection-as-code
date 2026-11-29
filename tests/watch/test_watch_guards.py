"""Safety rails: no process launching in watch/, strict config, HTTPS-to-known-hosts only, no em dashes, gitignore."""

import ast
import re
from pathlib import Path

import pytest
import yaml
from watch_helpers import FakeClient, make_config  # noqa: F401
from intel.http import FetchError
from watch import config as wconfig
from watch.http import KNOWN_HOSTS, GuardedClient, source_hosts

ROOT = Path(__file__).resolve().parents[2]
WATCH = ROOT / "watch"
SOURCES = sorted(WATCH.rglob("*.py"))
LAUNCHERS = {"subprocess", "pty", "multiprocessing", "ctypes", "asyncio"}
OS_LAUNCH = {"system", "popen", "execv", "execve", "execl", "execlp", "execvp", "spawnl", "spawnv", "spawnve", "spawnvp", "startfile", "fork", "forkpty"}


def test_the_scan_sees_the_package():
    assert {p.name for p in SOURCES} >= {"runner.py", "kev.py", "ci.py", "models.py", "notify.py", "triage.py"}


def test_watch_never_imports_or_calls_anything_that_launches_a_process():
    bad = []
    for p in SOURCES:
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Import):
                bad += [f"{p.name}: import {a.name}" for a in n.names if a.name.split(".")[0] in LAUNCHERS]
            elif isinstance(n, ast.ImportFrom) and n.module:
                if n.module.split(".")[0] in LAUNCHERS or n.module in ("nightops.procs",) or (n.module == "nightops" and any(a.name == "procs" for a in n.names)):
                    bad.append(f"{p.name}: from {n.module}")
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name):
                if n.func.value.id == "os" and n.func.attr in OS_LAUNCH:
                    bad.append(f"{p.name}:{n.lineno} os.{n.func.attr}")
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in {"Popen", "system", "eval", "exec"}:
                bad.append(f"{p.name}:{n.lineno} {n.func.id}")
    assert not bad, bad


def test_the_process_launch_allowlist_is_unchanged_in_shape():
    """The repo-wide guard (tests/nightops/test_nightops_launch_sites.py) still names exactly these two files."""
    from nightops import procs
    names = {Path(p).name for p in ("nightops/procs.py", "sandbox/backends/claude_code.py")}
    guard = (ROOT / "tests" / "nightops" / "test_nightops_launch_sites.py").read_text(encoding="utf-8")
    assert 'ALLOWED = {ROOT / "nightops" / "procs.py", ROOT / "sandbox" / "backends" / "claude_code.py"}' in guard and names
    gh = [t for t in procs.TEMPLATES if t and t[0] == "gh"]
    assert gh == [("gh", "workflow", "run", "detections.yml", "--ref", "main")]           # the only new template, with no slots


def test_every_url_in_the_code_is_https_on_a_known_host():
    hosts = set()
    for p in SOURCES:
        for m in re.finditer(r"https?://([A-Za-z0-9.\-\[\]:]+)", p.read_text(encoding="utf-8")):
            hosts.add(m.group(0).split("//")[0] + "//" + m.group(1))
    insecure = {h for h in hosts if h.startswith("http://")}
    assert insecure <= {"http://127.0.0.1:11434", "http://127.0.0.1"} or all(h.startswith("http://127.0.0.1") or "localhost" in h or "::1" in h for h in insecure), insecure
    web = {h.split("//")[1] for h in hosts if h.startswith("https://")}
    assert web <= KNOWN_HOSTS | {"example.org", "api.github.com"}, web - KNOWN_HOSTS


def test_guarded_client_refuses_other_hosts_schemes_and_userinfo():
    inner = FakeClient([("", {"ok": 1})])
    g = GuardedClient(inner, extra_hosts=["data.example-state.gov"])
    assert g.get_json("https://www.cisa.gov/x") == {"ok": 1}
    assert g.get_json("https://data.example-state.gov/resource/a.json") == {"ok": 1}
    for url in ("http://www.cisa.gov/x", "https://evil.test/x", "https://www.cisa.gov.evil.test/x", "https://user:pw@www.cisa.gov/x", "ftp://www.cisa.gov/x", "https:///x"):
        with pytest.raises(FetchError):
            g.get_json(url)
        with pytest.raises(FetchError):
            g.get_text(url)
        with pytest.raises(FetchError):
            g.post_json(url, {})
    assert source_hosts({"sources": [{"domain": "Data.X.gov"}, {"domain": "off.gov", "enabled": False}, {"id": "no domain"}]}) == {"data.x.gov"}


def test_example_config_loads_and_is_strict(tmp_path):
    cfg = wconfig.load_config(wconfig.CONFIG_EXAMPLE)
    assert cfg["interval_minutes"] == 60 and set(cfg["policy"]) == set(wconfig.KINDS) and cfg["models"]["ollama_url"] == "http://127.0.0.1:11434"
    bad = tmp_path / "c.yaml"
    for text in ("surprise: 1\n", "thresholds: {cvss_min: 11}\n", "interval_minutes: 1\n", "policy: {made_up: {actions: []}}\n",
                 "policy: {kev_new: {actions: [rm]}}\n", "policy: {kev_new: {min_severity: loud}}\n",
                 "models: {ollama_url: 'http://192.0.2.7:11434'}\n", "models: {ollama_url: 'https://registry.ollama.ai'}\n", "models: {ollama_url: 'http://127.0.0.1.evil.test:11434'}\n",
                 "models: {families: [{name: '../etc'}]}\n", "models: {families: [{name: Qwen}]}\n", "models: {families: [{name: a, auto_pull: yes please}]}\n",
                 "models: {families: [{name: a, extra: 1}]}\n", "models: {families: [{name: a}, {name: a}]}\n", "models: {tag_source: ftp}\n",
                 "models: {tiers: [moon]}\n", "models: {seeds: []}\n", "models: {registry_host: 'a b'}\n"):
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(wconfig.ConfigError):
            wconfig.load_config(bad)
    ok = tmp_path / "ok.yaml"
    ok.write_text("models: {ollama_url: 'http://localhost:11434', families: [{name: gemma4, auto_pull: true, track: ['e4b']}]}\n", encoding="utf-8")
    assert wconfig.load_config(ok)["models"]["families"][0]["track"] == ["e4b"]


def test_local_files_are_gitignored_and_shipped_files_are_clean():
    ig = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for line in ("watch/config.yaml", "watch-out/", "sandbox/models.yaml"):
        assert line in ig.splitlines()
    shipped = [*WATCH.rglob("*.py"), WATCH / "config.example.yaml", ROOT / "docs" / "watch.md", ROOT / "scripts" / "watch-task.ps1",
               *Path(__file__).parent.glob("*.py"), *(ROOT / "tests" / "fixtures" / "watch").glob("*"), ROOT / "nightops" / "procs.py", ROOT / "nightops" / "api.py",
               ROOT / "reviews" / "intel.py"]
    for p in shipped:
        text = p.read_text(encoding="utf-8")
        assert chr(0x2014) not in text, p
        assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b(?!\.)", text.replace("127.0.0.1", "").replace("0.0.0.0", "")) or p.suffix in (".py", ".json"), p
        assert not re.search(r"eyJ[A-Za-z0-9_-]{20,}", text), p
