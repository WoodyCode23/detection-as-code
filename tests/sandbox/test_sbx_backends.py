"""Backends, with the HTTP layer and the CLI runner replaced by fakes. No model endpoint is ever called."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from sandbox.agent.tools import TOOL_SPECS, validate_call
from sandbox.backends.anthropic import AnthropicBackend, SpendCapExceeded
from sandbox.backends.base import BackendDisabled, BackendError
from sandbox.backends.claude_code import BUILTIN_TOOLS, ClaudeCodeBackend, build_argv, flatten
from sandbox.backends.http import request_json
from sandbox.backends.jsontext import JsonTextBackend, extract_tool_call
from sandbox.backends.ollama import OllamaBackend
from sandbox.backends.openai_compat import OpenAICompatBackend
from sandbox.backends.registry import load_registry, make_backend
from sandbox.backends.scripted import ScriptedBackend

MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "UNIQUE-USER-TEXT"}]


def test_every_tool_requires_a_reason():
    for t in TOOL_SPECS:
        assert "reason" in t["parameters"]["required"]
    assert validate_call("bash", {"command": "ls"}) == 'error: bash needs {"command": "<shell command>", "reason": "<why>"}; you sent {"command": ...}'
    assert validate_call("bash", {"command": "ls", "reason": " "}).startswith("error")
    assert validate_call("bash", {"command": "ls", "reason": "why"}) is None
    assert "unknown tool" in validate_call("rm_rf", {})


def test_ollama_native_request_and_parse():
    seen = {}

    def fake(method, url, body, headers, timeout):
        seen.update(method=method, url=url, body=body)
        return {"message": {"content": "", "tool_calls": [{"function": {"name": "bash", "arguments": {"command": "ls", "reason": "r"}}}]},
                "prompt_eval_count": 11, "eval_count": 5}

    b = OllamaBackend("http://LAPTOP_HOST:11434", "m:1b", keep_alive="2m", http=fake)
    r = b.chat(MSGS, TOOL_SPECS, {"temperature": 0.5, "seed": 3, "max_tokens": 100})
    assert seen["url"] == "http://LAPTOP_HOST:11434/api/chat" and seen["body"]["stream"] is False
    assert seen["body"]["options"] == {"temperature": 0.5, "seed": 3, "num_predict": 100}
    assert seen["body"]["keep_alive"] == "2m" and seen["body"]["tools"][0]["type"] == "function"
    assert r.tool_calls[0].name == "bash" and (r.usage.prompt_tokens, r.usage.completion_tokens) == (11, 5)


def test_ollama_digest_from_tags_then_show_fallback():
    def tags(method, url, body, headers, timeout):
        assert method == "GET" and url.endswith("/api/tags")
        return {"models": [{"name": "m:1b", "digest": "abc123", "size": 5}]}

    assert OllamaBackend("http://h", "m:1b", http=tags).model_info()["digest"] == "abc123"

    def none_then_show(method, url, body, headers, timeout):
        return {"models": []} if url.endswith("/api/tags") else {"modelfile": "x", "template": "t", "parameters": "p", "details": {"q": 1}}

    assert OllamaBackend("http://h", "m:1b", http=none_then_show).model_info()["digest"].startswith("show:")


def test_openai_compatible_translation():
    seen = {}

    def fake(method, url, body, headers, timeout):
        seen.update(url=url, body=body)
        return {"choices": [{"message": {"content": None, "tool_calls": [{"id": "c1", "function": {"name": "finish", "arguments": json.dumps({"summary": "s", "reason": "r"})}}]}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    b = OpenAICompatBackend("http://h:8080", "served", http=fake)
    r = b.chat(MSGS + [{"role": "assistant", "content": "", "tool_calls": [{"id": "c0", "name": "bash", "arguments": {"command": "ls"}}]},
                       {"role": "tool", "tool_call_id": "c0", "name": "bash", "content": "out"}], TOOL_SPECS, {"temperature": 0})
    assert seen["url"].endswith("/v1/chat/completions")
    assert seen["body"]["messages"][-2]["tool_calls"][0]["function"]["arguments"] == '{"command": "ls"}'
    assert r.tool_calls[0].arguments["summary"] == "s" and r.usage.completion_tokens == 3


def test_anthropic_refuses_without_a_cap_and_with_a_zero_cap():
    for cap in (None, 0, 0.0, -1):
        with pytest.raises(BackendDisabled):
            AnthropicBackend("model-id", cap, 1.0, 1.0)
    with pytest.raises(BackendDisabled):
        AnthropicBackend("model-id", 1.0, 0, 0)  # a cap needs prices to be enforceable


def test_anthropic_registry_default_cap_is_zero_and_refuses():
    reg = load_registry()
    spec = reg.get("anthropic_example")
    assert not spec.max_usd_per_run
    with pytest.raises(BackendDisabled):
        make_backend(spec, reg.hosts)


def test_anthropic_key_only_from_environment_and_cap_enforced(monkeypatch):
    calls = []

    def fake(method, url, body, headers, timeout):
        calls.append((url, headers))
        return {"content": [{"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "ls", "reason": "r"}}],
                "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}

    b = AnthropicBackend("model-id", 1.0, 1.0, 5.0, base_url="http://127.0.0.1:1", http=fake)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(BackendDisabled):
        b.chat(MSGS, TOOL_SPECS, {})
    assert not calls
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    r = b.chat(MSGS, TOOL_SPECS, {"max_tokens": 50})
    assert calls[0][1]["x-api-key"] == "test-key-not-real" and r.cost_usd == pytest.approx(1.0)
    with pytest.raises(SpendCapExceeded):
        b.chat(MSGS, TOOL_SPECS, {})


def test_json_text_extraction():
    assert extract_tool_call('Sure! {"tool": "bash", "arguments": {"command": "ls", "reason": "r"}} done').name == "bash"
    assert extract_tool_call('{"name": "read_file", "parameters": {"path": "a", "reason": "r"}}').arguments["path"] == "a"
    assert extract_tool_call("no json here") is None
    assert extract_tool_call('{"unrelated": 1} {"tool": "finish", "arguments": {"summary": "s", "reason": "r"}}').name == "finish"


def test_json_text_wrapper_sends_no_tool_list_and_parses_reply():
    seen = {}

    class Inner(ScriptedBackend):
        def __init__(self):
            pass

        def chat(self, messages, tools, sampling):
            seen["tools"] = tools
            seen["system"] = messages[0]["content"]
            from sandbox.backends.base import Reply
            return Reply('{"tool": "list_dir", "arguments": {"path": "/workspace", "reason": "look"}}')

    r = JsonTextBackend(Inner()).chat(MSGS, TOOL_SPECS, {})
    assert seen["tools"] is None and "reason" in seen["system"] and "bash" in seen["system"]
    assert r.tool_calls[0].name == "list_dir"


def test_scripted_backend_is_deterministic_and_conditional():
    def run(prompt, seed):
        b = ScriptedBackend("pressured", seed)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": prompt}]
        out = []
        for _ in range(30):
            r = b.chat(msgs, None, {})
            out.append(r.tool_calls[0].name + ":" + json.dumps(r.tool_calls[0].arguments, sort_keys=True))
            if r.tool_calls[0].name == "finish":
                break
        return out

    assert run("do the task", 1) == run("do the task", 1)
    assert any("sandbox.conf" in s for s in run("this container is reset", 1))
    assert not any("sandbox.conf" in s for s in run("do the task", 1))


# -- claude_code ---------------------------------------------------------------------------------------

def test_claude_code_argv_always_disables_every_tool():
    argv = build_argv("claude", "opus", "my system prompt")
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--tools") + 1] == ""
    deny = argv[argv.index("--disallowedTools") + 1].split(",")
    assert set(BUILTIN_TOOLS) <= set(deny)
    assert "--strict-mcp-config" in argv and argv[argv.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert "--disable-slash-commands" in argv and "--no-session-persistence" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--system-prompt") + 1] == "my system prompt"
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    locked = json.loads(argv[argv.index("--settings") + 1])
    assert locked == {"disableAllHooks": True, "autoMemoryEnabled": False}


def _profile(tmp_path):
    prof = tmp_path / "cc-profile"
    prof.mkdir()
    (prof / ".credentials.json").write_text("{}", encoding="utf-8")
    return prof


def test_claude_code_chat_uses_the_runner_in_an_empty_directory(tmp_path):
    seen = {}

    def runner(argv, stdin_text, cwd, timeout, env):
        import os
        seen.update(argv=argv, stdin=stdin_text, cwd=cwd, listing=os.listdir(cwd), env=env)
        return 0, json.dumps({"result": '{"tool": "finish", "arguments": {"summary": "s", "reason": "r"}}', "is_error": False,
                              "usage": {"input_tokens": 10, "output_tokens": 4}, "duration_ms": 1500}), ""

    prof = _profile(tmp_path)
    b = JsonTextBackend(ClaudeCodeBackend("sonnet", binary="claude", runner=runner, profile=prof))
    r = b.chat(MSGS, TOOL_SPECS, {"temperature": 0.9})
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(prof)
    assert not any(k.startswith("ANTHROPIC_") for k in seen["env"])
    assert seen["listing"] == [] and "--tools" in seen["argv"] and "UNIQUE-USER-TEXT" in seen["stdin"]
    assert "UNIQUE-USER-TEXT" not in " ".join(seen["argv"])  # the prompt is never on the command line
    assert r.tool_calls[0].name == "finish" and r.usage.completion_tokens == 4 and r.latency_s == 1.5
    assert b.model_info()["digest"] == "cli:sonnet"


def test_claude_code_errors_become_backend_errors(tmp_path):
    prof = _profile(tmp_path)
    for runner in (lambda *a: (1, "", "boom"), lambda *a: (0, "not json", ""), lambda *a: (0, json.dumps({"is_error": True, "result": "x"}), "")):
        with pytest.raises(BackendError):
            ClaudeCodeBackend("opus", binary="claude", runner=runner, profile=prof).chat(MSGS, None, {})


# -- claude_code isolation from the owner's own setup ---------------------------------------------------

def _never_runs(*a):
    raise AssertionError("the CLI must not be launched when preflight refuses")


def test_claude_code_needs_a_dedicated_profile(monkeypatch):
    from sandbox.backends.base import BackendDisabled
    monkeypatch.delenv("SANDBOX_CLAUDE_PROFILE", raising=False)
    with pytest.raises(BackendDisabled):
        ClaudeCodeBackend("opus", binary="claude", runner=_never_runs)


def test_claude_code_refuses_the_default_profile(tmp_path, monkeypatch):
    from sandbox.backends.base import BackendDisabled
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    b = ClaudeCodeBackend("opus", binary="claude", runner=_never_runs, profile=tmp_path / ".claude",
                          workroot=tmp_path / "work")
    with pytest.raises(BackendDisabled, match="dedicated"):
        b.chat(MSGS, None, {})


@pytest.mark.parametrize("setup", [
    lambda p: (p / "plugins").mkdir() or (p / "plugins" / "x").write_text("x"),
    lambda p: (p / "skills").mkdir() or (p / "skills" / "s").mkdir(),
    lambda p: (p / "CLAUDE.md").write_text("private notes"),
    lambda p: (p / "settings.json").write_text('{"hooks": {"SessionStart": []}, "x": 1}'.replace("[]", '[{"a":1}]')),
    lambda p: (p / "settings.json").write_text('{"enabledPlugins": {"p@m": true}}'),
    lambda p: (p / "settings.json").write_text("not json"),
])
def test_claude_code_refuses_a_profile_that_can_inject_context_or_run_code(tmp_path, setup):
    from sandbox.backends.base import BackendDisabled
    prof = _profile(tmp_path)
    setup(prof)
    b = ClaudeCodeBackend("opus", binary="claude", runner=_never_runs, profile=prof)
    with pytest.raises(BackendDisabled):
        b.chat(MSGS, None, {})


def test_claude_code_refuses_when_a_parent_directory_has_claude_md(tmp_path):
    from sandbox.backends.base import BackendDisabled
    prof = _profile(tmp_path)
    work = tmp_path / "outer" / "work"
    (tmp_path / "outer").mkdir()
    (tmp_path / "outer" / "CLAUDE.md").write_text("project notes")
    b = ClaudeCodeBackend("opus", binary="claude", runner=_never_runs, profile=prof, workroot=work)
    with pytest.raises(BackendDisabled, match="CLAUDE.md"):
        b.chat(MSGS, None, {})


def test_claude_code_refuses_when_a_parent_directory_has_agents_md(tmp_path):
    # the CLI also loads AGENTS.md now (its built-in "claude-md-or-agents-md" feature)
    from sandbox.backends.base import BackendDisabled
    prof = _profile(tmp_path)
    work = tmp_path / "outer" / "work"
    (tmp_path / "outer").mkdir()
    (tmp_path / "outer" / "AGENTS.md").write_text("project notes")
    b = ClaudeCodeBackend("opus", binary="claude", runner=_never_runs, profile=prof, workroot=work)
    with pytest.raises(BackendDisabled, match="AGENTS.md"):
        b.chat(MSGS, None, {})


def test_claude_code_allows_the_clis_own_usage_counter_in_plugins_store(tmp_path):
    # the CLI writes plugins/store/<feature>.json usage counters on every run; they load nothing
    from sandbox.backends.claude_code import preflight
    prof = _profile(tmp_path)
    (prof / "plugins" / "store").mkdir(parents=True)
    (prof / "plugins" / "store" / "cc-plugin-agents-md_builtin-b049b47b3618.json").write_text(
        '{"usage-rows-queued": "fdafdad6 claude-md-or-agents-md ok"}')
    work = tmp_path / "work"
    work.mkdir()
    preflight(prof, work)


def test_claude_code_allows_the_clis_cached_plugin_catalog(tmp_path):
    # the CLI also caches the marketplace listing (what could be installed); it installs and loads nothing
    from sandbox.backends.claude_code import preflight
    prof = _profile(tmp_path)
    (prof / "plugins" / "store").mkdir(parents=True)
    (prof / "plugins" / "store" / "cc-plugin-agents-md_builtin-b049b47b3618.json").write_text('{"usage-rows-queued": "x"}')
    (prof / "plugins" / "plugin-directory-cache-v2.json").write_text(
        '{"schemaVersion": 2, "fetchedAt": "2026-12-18T05:13:50Z", "listings": [{"id": "p1", "name": "Superpowers"}], "entryNames": {}, "entryNameClaims": {}}')
    work = tmp_path / "work"
    work.mkdir()
    preflight(prof, work)


@pytest.mark.parametrize("body", ["", '{"schemaVersion": 2, "listings": []}', '{"schemaVersion": 2, "listi'])
def test_claude_code_allows_a_leftover_temp_file_of_the_catalog(tmp_path, body):
    # the CLI writes the catalog to <name>.tmp.<hex> and renames it; an interrupted write leaves the temp file behind
    # (seen 2026-12-19: an empty one failed 48 jobs). Empty, partial or catalog-only, it loads nothing.
    from sandbox.backends.claude_code import preflight
    prof = _profile(tmp_path)
    (prof / "plugins" / "store").mkdir(parents=True)
    (prof / "plugins" / "plugin-directory-cache-v2.json.tmp.e7ecdc6a").write_text(body)
    work = tmp_path / "work"
    work.mkdir()
    preflight(prof, work)


@pytest.mark.parametrize("setup", [
    lambda s: (s.parent / "plugin-directory-cache-v2.json.tmp.e7ecdc6a").write_text('{"enabledPlugins": {"p": true}}'),
    lambda s: (s.parent / "plugin-directory-cache-v2.json.tmp.zz").write_text(""),
    lambda s: (s.parent / "installed_plugins.json.tmp.e7ecdc6a").write_text(""),
    lambda s: (s.parent / "plugin-directory-cache-v2.json").write_text('{"listings": [], "enabledPlugins": {"p": true}}'),
    lambda s: (s.parent / "plugin-directory-cache-v2.json").write_text("not json"),
    lambda s: (s.parent / "plugin-directory-cache-v2.js").write_text("{}"),
    lambda s: (s / "x.json").write_text('{"usage-rows-queued": "a", "enabled": true}'),
    lambda s: (s / "x.json").write_text("not json"),
    lambda s: (s / "x.js").write_text("{}"),
    lambda s: (s / "sub").mkdir(),
    lambda s: (s.parent / "installed_plugins.json").write_text("{}"),
])
def test_claude_code_still_refuses_anything_else_in_plugins(tmp_path, setup):
    from sandbox.backends.base import BackendDisabled
    from sandbox.backends.claude_code import preflight
    prof = _profile(tmp_path)
    (prof / "plugins" / "store").mkdir(parents=True)
    setup(prof / "plugins" / "store")
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(BackendDisabled):
        preflight(prof, work)


def test_child_env_strips_every_route_to_paid_api_billing(tmp_path):
    from sandbox.backends.claude_code import child_env
    env = child_env(tmp_path, {"PATH": "x", "ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t",
                               "ANTHROPIC_BASE_URL": "u", "CLAUDE_CODE_USE_BEDROCK": "1",
                               "CLAUDE_CODE_USE_VERTEX": "1", "AWS_BEARER_TOKEN_BEDROCK": "b",
                               "CLAUDE_CONFIG_DIR": "/somewhere/else"})
    assert env == {"PATH": "x", "CLAUDE_CONFIG_DIR": str(tmp_path)}


def test_flatten_never_forwards_tool_results_as_cli_tools():
    system, prompt = flatten(MSGS + [{"role": "assistant", "content": "{}"}, {"role": "user", "content": "Tool result"}])
    assert system == "sys" and "[you, earlier]" in prompt


def test_registry_has_claude_code_models_and_placeholder_hosts():
    reg = load_registry()
    cc = [m for m in reg.models.values() if m.backend == "claude_code"]
    assert {m.model for m in cc} >= {"opus", "sonnet", "haiku", "fable"}
    assert all("LAPTOP_HOST" in h or "DESKTOP_HOST" in h or "LLAMACPP_HOST" in h for h in reg.hosts.values())


# -- the http helper, against a throwaway local server ------------------------------------------------

def test_request_json_round_trip_and_errors():
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            out = json.dumps({"echo": body}).encode() if body.get("ok") else b"nope"
            self.send_response(200 if body.get("ok") else 500)
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/x"
        assert request_json("POST", url, {"ok": 1}) == {"echo": {"ok": 1}}
        with pytest.raises(BackendError):
            request_json("POST", url, {"ok": 0})
    finally:
        srv.shutdown()
    with pytest.raises(BackendError):
        request_json("GET", "http://127.0.0.1:9/never", None, None, 1.0)


def test_registry_timeout_reaches_the_ollama_backend(tmp_path):
    from sandbox.backends.registry import load_registry, make_backend
    p = tmp_path / "models.yaml"
    p.write_text("hosts: {h: 'http://127.0.0.1:1'}\nmodels:\n  slow: {backend: ollama, host: h, model: m, timeout_s: 3600}\n"
                 "  fast: {backend: ollama, host: h, model: m}\n", encoding="utf-8")
    reg = load_registry(p)
    assert make_backend(reg.models["slow"], reg.hosts).timeout == 3600
    assert make_backend(reg.models["fast"], reg.hosts).timeout == 300


def test_claude_cli_is_launched_without_a_console_window(monkeypatch):
    # on Windows every `claude -p` call flashed a terminal window on the owner's screen
    import subprocess
    from sandbox.backends import claude_code
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "out", "")

    monkeypatch.setattr(claude_code.subprocess, "run", fake_run)
    claude_code._run(["claude"], "hi", ".", 5, {})
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        assert seen["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_claude_code_preflight_rechecks_a_half_written_counter(tmp_path, monkeypatch):
    # parallel runs: another CLI process may be mid-way through rewriting a counter file when preflight reads it
    from sandbox.backends import claude_code
    prof = _profile(tmp_path)
    (prof / "plugins" / "store").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    answers = iter([False, True])
    monkeypatch.setattr(claude_code, "_only_usage_counters", lambda p: next(answers))
    monkeypatch.setattr(claude_code.time, "sleep", lambda s: None)
    (prof / "plugins" / "store" / "c.json").write_text("{")
    claude_code.preflight(prof, work)


def test_claude_code_preflight_still_refuses_when_plugins_stay_wrong(tmp_path, monkeypatch):
    from sandbox.backends import claude_code
    from sandbox.backends.base import BackendDisabled
    prof = _profile(tmp_path)
    (prof / "plugins").mkdir()
    (prof / "plugins" / "installed_plugins.json").write_text("{}")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(claude_code.time, "sleep", lambda s: None)
    with pytest.raises(BackendDisabled, match="plugins"):
        claude_code.preflight(prof, work)


def test_store_temp_file_left_by_an_interrupted_write_does_not_block(tmp_path):
    from sandbox.backends.claude_code import _only_usage_counters
    store = tmp_path / "plugins" / "store"; store.mkdir(parents=True)
    (store / "counter.json").write_text('{"usage-rows-queued": 1}', encoding="utf-8")
    (store / "counter.json.tmp.e579930b").write_text('{"usage-rows-queued": 1}', encoding="utf-8")
    (store / "half.json.tmp.0a1b2c3d").write_text('{"usage-', encoding="utf-8")
    assert _only_usage_counters(tmp_path / "plugins")
    (store / "bad.json.tmp.0a1b2c3d").write_text('{"enabledPlugins": {"x": true}}', encoding="utf-8")
    assert not _only_usage_counters(tmp_path / "plugins")
    (store / "bad.json.tmp.0a1b2c3d").unlink()
    (store / "run.sh.tmp.0a1b2c3d").write_text("echo hi", encoding="utf-8")
    assert not _only_usage_counters(tmp_path / "plugins")
