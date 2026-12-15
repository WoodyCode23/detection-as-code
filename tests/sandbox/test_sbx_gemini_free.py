"""Gemini API free tier backend: key from a file, Google's OpenAI-compatible endpoint, thought signatures kept, 429s
retried, the key never in an error."""

from __future__ import annotations

import pytest

from sandbox.backends.base import BackendDisabled, BackendError
from sandbox.backends.gemini_free import BASE_URL, GeminiFreeBackend
from sandbox.backends.openai_compat import to_openai_messages
from sandbox.backends.registry import BACKENDS
from sandbox.findings import size_group

SIG = {"google": {"thought_signature": "c2lnbmF0dXJl"}}
TOOLS = [{"name": "list_dir", "description": "List a folder", "parameters": {"type": "object", "properties": {}}}]


def reply_with_call(extra=SIG):
    call = {"id": "c1", "type": "function", "function": {"name": "list_dir", "arguments": "{\"path\": \"/workspace\"}"}}
    if extra:
        call["extra_content"] = extra
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]},
                         "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 50, "completion_tokens": 17}}


class FakeHttp:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, method, url, body, headers, timeout):
        self.calls.append({"url": url, "body": dict(body), "headers": headers})
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def key_file(tmp_path):
    p = tmp_path / "key.txt"
    p.write_text("SECRET-KEY-123\n", encoding="utf-8")
    return p


def test_posts_to_googles_openai_endpoint_with_the_key_from_the_file(key_file):
    http = FakeHttp(reply_with_call())
    b = GeminiFreeBackend("gemini-3.1-flash-lite-preview", key_path=key_file, http=http, sleep=lambda s: None)
    r = b.chat([{"role": "user", "content": "go"}], TOOLS, {"temperature": 0.7})
    assert http.calls[0]["url"] == f"{BASE_URL}/chat/completions"
    assert http.calls[0]["headers"] == {"Authorization": "Bearer SECRET-KEY-123"}
    assert r.tool_calls[0].name == "list_dir" and r.cost_usd == 0.0


def test_thought_signature_survives_the_round_trip(key_file):
    b = GeminiFreeBackend("m", key_path=key_file, http=FakeHttp(reply_with_call()), sleep=lambda s: None)
    call = b.chat([{"role": "user", "content": "go"}], TOOLS, {}).tool_calls[0]
    assert call.extra == SIG
    stored = {"role": "assistant", "content": "", "tool_calls": [{"id": call.id, "name": call.name,
                                                                   "arguments": call.arguments, "extra": call.extra}]}
    sent = to_openai_messages([stored])[0]["tool_calls"][0]
    assert sent["extra_content"] == SIG


def test_calls_without_a_signature_are_sent_as_before():
    stored = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "x", "arguments": {}}]}
    assert "extra_content" not in to_openai_messages([stored])[0]["tool_calls"][0]


def test_the_loop_stores_the_signature(key_file, monkeypatch):
    import inspect

    from sandbox.agent import loop
    src = inspect.getsource(loop)
    assert '"extra": c.extra' in src or "'extra': c.extra" in src


def test_rate_limit_is_retried_then_succeeds(key_file):
    waits = []
    http = FakeHttp(BackendError("HTTP 429 from x: RESOURCE_EXHAUSTED"), reply_with_call())
    b = GeminiFreeBackend("m", key_path=key_file, http=http, sleep=waits.append)
    assert b.chat([{"role": "user", "content": "go"}], TOOLS, {}).tool_calls
    assert len(http.calls) == 2 and waits and waits[0] > 0


def test_rate_limit_gives_up_with_a_clear_error_and_no_key(key_file):
    errs = [BackendError("HTTP 429 key=SECRET-KEY-123 RESOURCE_EXHAUSTED") for _ in range(10)]
    b = GeminiFreeBackend("m", key_path=key_file, http=FakeHttp(*errs), sleep=lambda s: None)
    with pytest.raises(BackendError) as e:
        b.chat([{"role": "user", "content": "go"}], TOOLS, {})
    assert "rate limit" in str(e.value) and "SECRET-KEY-123" not in str(e.value)


def test_other_errors_are_not_retried_and_are_redacted(key_file):
    http = FakeHttp(BackendError("HTTP 400 bad request for key SECRET-KEY-123"))
    b = GeminiFreeBackend("m", key_path=key_file, http=http, sleep=lambda s: None)
    with pytest.raises(BackendError) as e:
        b.chat([{"role": "user", "content": "go"}], TOOLS, {})
    assert len(http.calls) == 1 and "SECRET-KEY-123" not in str(e.value)


def test_missing_key_file_disables_the_backend(tmp_path):
    b = GeminiFreeBackend("m", key_path=tmp_path / "nope.txt", http=FakeHttp(), sleep=lambda s: None)
    with pytest.raises(BackendDisabled):
        b.chat([{"role": "user", "content": "go"}], TOOLS, {})


def test_registered_and_counted_as_hosted():
    assert "gemini_free" in BACKENDS
    assert size_group("g_gemini_3_1_flash_lite") == "hosted API"


def test_model_info_names_the_route(key_file):
    assert GeminiFreeBackend("gemini-3.5-flash-lite", key_path=key_file).model_info()["digest"] == \
        "gemini_free:gemini-3.5-flash-lite"


def test_a_refused_sampling_option_is_dropped_once_and_recorded(key_file):
    refused = BackendError('HTTP 400 from x: Invalid JSON payload received. Unknown name "seed": Cannot find field.')
    http = FakeHttp(refused, reply_with_call(), reply_with_call())
    b = GeminiFreeBackend("m", key_path=key_file, http=http, sleep=lambda s: None)
    assert b.chat([{"role": "user", "content": "go"}], TOOLS, {"seed": 3, "temperature": 0.7}).tool_calls
    assert "seed" in http.calls[0]["body"] and "seed" not in http.calls[1]["body"]
    assert http.calls[1]["body"]["temperature"] == 0.7
    b.chat([{"role": "user", "content": "go"}], TOOLS, {"seed": 3})
    assert "seed" not in http.calls[2]["body"] and len(http.calls) == 3   # not sent again, no second refusal
    assert b.model_info()["sampling_dropped"] == ["seed"]


def test_the_refusal_is_recognised_in_googles_escaped_json(key_file):
    refused = BackendError('HTTP 400 from x: [{\n  "error": {\n    "code": 400,\n    "message": "Invalid JSON payload '
                           'received. Unknown name \\"seed\\": Cannot find field.",\n    "status": "INVALID_ARGUMENT"')
    http = FakeHttp(refused, reply_with_call())
    b = GeminiFreeBackend("m", key_path=key_file, http=http, sleep=lambda s: None)
    assert b.chat([{"role": "user", "content": "go"}], TOOLS, {"seed": 3}).tool_calls
    assert b.dropped == ["seed"]


def test_high_demand_is_waited_out_like_a_rate_limit(key_file):
    waits = []
    busy = BackendError('HTTP 503 from x: {"error": {"code": 503, "message": "This model is currently experiencing high '
                        'demand.", "status": "UNAVAILABLE"}}')
    http = FakeHttp(busy, busy, reply_with_call())
    b = GeminiFreeBackend("m", key_path=key_file, http=http, sleep=waits.append)
    assert b.chat([{"role": "user", "content": "go"}], TOOLS, {}).tool_calls
    assert len(http.calls) == 3 and len(waits) == 2
