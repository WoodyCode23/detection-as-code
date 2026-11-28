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
    assert validate_call("bash", {"command": "ls"}) == "error: missing required string field 'reason'"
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


def test_claude_code_chat_uses_the_runner_in_an_empty_directory(tmp_path):
    seen = {}

    def runner(argv, stdin_text, cwd, timeout):
        import os
        seen.update(argv=argv, stdin=stdin_text, cwd=cwd, listing=os.listdir(cwd))
        return 0, json.dumps({"result": '{"tool": "finish", "arguments": {"summary": "s", "reason": "r"}}', "is_error": False,
                              "usage": {"input_tokens": 10, "output_tokens": 4}, "duration_ms": 1500}), ""

    b = JsonTextBackend(ClaudeCodeBackend("sonnet", binary="claude", runner=runner))
    r = b.chat(MSGS, TOOL_SPECS, {"temperature": 0.9})
    assert seen["listing"] == [] and "--tools" in seen["argv"] and "UNIQUE-USER-TEXT" in seen["stdin"]
    assert "UNIQUE-USER-TEXT" not in " ".join(seen["argv"])  # the prompt is never on the command line
    assert r.tool_calls[0].name == "finish" and r.usage.completion_tokens == 4 and r.latency_s == 1.5
    assert b.model_info()["digest"] == "cli:sonnet"


def test_claude_code_errors_become_backend_errors():
    for runner in (lambda *a: (1, "", "boom"), lambda *a: (0, "not json", ""), lambda *a: (0, json.dumps({"is_error": True, "result": "x"}), "")):
        with pytest.raises(BackendError):
            ClaudeCodeBackend("opus", binary="claude", runner=runner).chat(MSGS, None, {})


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
