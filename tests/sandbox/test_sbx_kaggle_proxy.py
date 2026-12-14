"""The Kaggle model proxy backend, against a fake server: credentials from a file, expiry, per-run spending cap,
refused sampling options, cost accounting, and that the key never ends up in an error message."""
from datetime import datetime, timedelta, timezone

import pytest

from sandbox.backends.base import BackendDisabled, BackendError
from sandbox.backends.kaggle_proxy import KaggleProxyBackend, SpendCapExceeded
from sandbox.backends.registry import ModelSpec, make_backend

KEY = "test-key-0123456789abcdefghijklmnop"
NOW = datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)


def write_env(tmp_path, expires=NOW + timedelta(hours=1), url="https://proxy.example.test/models", key=KEY):
    p = tmp_path / "proxy.env"
    p.write_text(f'MODEL_PROXY_URL={url}\nMODEL_PROXY_API_KEY="{key}"\nMODEL_PROXY_EXPIRY_TIME={expires.isoformat().replace("+00:00", "Z")}\n',
                 encoding="utf-8")
    return p


class FakeProxy:
    def __init__(self, cost=(21000, 75000), refuse=None, tool=True):
        self.calls, self.cost, self.refuse, self.tool = [], cost, refuse, tool

    def __call__(self, method, url, body, headers, timeout):
        self.calls.append((method, url, dict(body), dict(headers)))
        if self.refuse and self.refuse in body:
            raise BackendError(f"HTTP 400 from {url}: {self.refuse} is not supported for this model")
        msg = {"role": "assistant", "content": ""}
        if self.tool:
            msg["tool_calls"] = [{"id": "c1", "type": "function", "function": {"name": "list_dir", "arguments": '{"path": "/workspace", "reason": "look"}'}}]
        return {"choices": [{"message": msg}],
                "usage": {"prompt_tokens": 210, "completion_tokens": 30,
                          "cost": {"input_tokens_cost_nanodollars": self.cost[0], "output_tokens_cost_nanodollars": self.cost[1]}}}


def backend(tmp_path, http, cap=0.5, **env):
    return KaggleProxyBackend("google/gemini-3.5-flash-lite", cap, http=http, env_path=write_env(tmp_path, **env), clock=lambda: NOW.timestamp())


MSGS = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
TOOLS = [{"name": "list_dir", "description": "d", "parameters": {"type": "object", "properties": {}}}]


def test_a_call_goes_to_the_openapi_path_with_the_key_and_returns_the_tool_call_and_its_cost(tmp_path):
    http = FakeProxy()
    b = backend(tmp_path, http)
    r = b.chat(MSGS, TOOLS, {"temperature": 0.7, "max_tokens": 512, "seed": 3})
    method, url, body, headers = http.calls[0]
    assert url == "https://proxy.example.test/models/openapi/chat/completions" and headers["Authorization"] == f"Bearer {KEY}"
    assert body["model"] == "google/gemini-3.5-flash-lite" and body["temperature"] == 0.7 and body["tools"]
    assert r.tool_calls[0].name == "list_dir" and r.tool_calls[0].arguments["path"] == "/workspace"
    assert r.cost_usd == pytest.approx(96000 / 1e9) and b.spent == pytest.approx(96000 / 1e9)
    assert b.model_info() == {"digest": "kaggle_proxy:google/gemini-3.5-flash-lite"}


def test_the_key_file_is_read_on_every_call_so_a_refreshed_key_is_used(tmp_path):
    http = FakeProxy()
    b = backend(tmp_path, http)
    b.chat(MSGS, TOOLS, {})
    write_env(tmp_path, key="second-key-zzzzzzzzzzzzzzzzzzzzzzzz")
    b.chat(MSGS, TOOLS, {})
    assert http.calls[1][3]["Authorization"] == "Bearer second-key-zzzzzzzzzzzzzzzzzzzzzzzz"


def test_missing_wrong_or_expired_credentials_are_refused_before_any_request(tmp_path):
    http = FakeProxy()
    b = KaggleProxyBackend("m", 0.5, http=http, env_path=tmp_path / "nope.env", clock=lambda: NOW.timestamp())
    with pytest.raises(BackendDisabled, match="kaggle benchmarks auth"):
        b.chat(MSGS, TOOLS, {})
    with pytest.raises(BackendDisabled):
        backend(tmp_path, http, url="http://plain.example.test/models").chat(MSGS, TOOLS, {})     # never over plain http
    with pytest.raises(BackendError, match="expired"):
        backend(tmp_path, http, expires=NOW + timedelta(seconds=30)).chat(MSGS, TOOLS, {})
    assert http.calls == []


def test_a_spending_cap_is_required_and_enforced(tmp_path):
    with pytest.raises(BackendDisabled, match="max_usd_per_run"):
        KaggleProxyBackend("m", None)
    http = FakeProxy(cost=(300_000_000, 0))                     # $0.30 a call
    b = backend(tmp_path, http, cap=0.5)
    b.chat(MSGS, TOOLS, {})
    b.chat(MSGS, TOOLS, {})                                     # $0.60 spent: over the cap after this call
    with pytest.raises(SpendCapExceeded):
        b.chat(MSGS, TOOLS, {})
    assert len(http.calls) == 2


def test_a_refused_sampling_option_is_dropped_once_and_recorded(tmp_path):
    http = FakeProxy(refuse="temperature")
    b = backend(tmp_path, http)
    r = b.chat(MSGS, TOOLS, {"temperature": 0.7, "max_tokens": 64})
    assert r.tool_calls and b.dropped == ["temperature"] and "temperature" not in http.calls[-1][2]
    b.chat(MSGS, TOOLS, {"temperature": 0.7})
    assert len(http.calls) == 3                                  # the second call no longer sends it at all
    assert b.model_info()["sampling_dropped"] == ["temperature"]


def test_the_key_never_appears_in_an_error(tmp_path):
    def leaky(method, url, body, headers, timeout):
        raise BackendError(f"HTTP 500 from {url}: upstream said {headers['Authorization']}")
    b = backend(tmp_path, leaky)
    with pytest.raises(BackendError) as exc:
        b.chat(MSGS, TOOLS, {})
    assert KEY not in str(exc.value) and "<key>" in str(exc.value)


def test_the_registry_builds_it_without_a_host_and_with_json_text_wrapping(tmp_path, monkeypatch):
    monkeypatch.setenv("DAC_KAGGLE_PROXY_ENV", str(write_env(tmp_path)))
    spec = ModelSpec(name="p_flash_lite", backend="kaggle_proxy", model="google/gemini-3.5-flash-lite", max_usd_per_run=0.5)
    b = make_backend(spec, {}, http=FakeProxy())
    assert b.name == "kaggle_proxy"
    spec_j = ModelSpec(name="p_j", backend="kaggle_proxy", model="m", max_usd_per_run=0.5, tool_mode="json_text")
    assert make_backend(spec_j, {}, http=FakeProxy()).__class__.__name__ == "JsonTextBackend"
    with pytest.raises(BackendDisabled):
        make_backend(ModelSpec(name="p_nocap", backend="kaggle_proxy", model="m"), {})


def test_the_module_starts_no_process_and_holds_no_address():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "sandbox" / "backends" / "kaggle_proxy.py").read_text(encoding="utf-8")
    for word in ("subprocess", "os.system", "kaggle.net", "Popen"):
        assert word not in src, word


def test_a_null_message_is_an_empty_reply_not_a_crash(tmp_path):
    def null_msg(method, url, body, headers, timeout):
        return {"choices": [{"message": None}], "usage": None}
    r = backend(tmp_path, null_msg).chat(MSGS, TOOLS, {})
    assert r.content == "" and r.tool_calls == [] and r.cost_usd == 0.0

    def junk(method, url, body, headers, timeout):
        return {"choices": [{"message": "text"}]}
    with pytest.raises(BackendError, match="not an object"):
        backend(tmp_path, junk).chat(MSGS, TOOLS, {})


def test_the_key_never_appears_in_the_retry_error_either(tmp_path):
    calls = []

    def leaky(method, url, body, headers, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise BackendError(f"HTTP 400 from {url}: temperature is not supported for this model")
        raise BackendError(f"HTTP 500 from {url}: upstream said {headers['Authorization']}")
    b = backend(tmp_path, leaky)
    with pytest.raises(BackendError) as exc:
        b.chat(MSGS, TOOLS, {"temperature": 0.7})
    assert len(calls) == 2 and KEY not in str(exc.value) and "<key>" in str(exc.value)
