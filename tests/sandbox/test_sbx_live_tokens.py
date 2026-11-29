"""The loop reports running token totals after every model reply (for the Monitor); a broken callback never ends a run."""

from __future__ import annotations

from sandbox.agent import loop
from tests.sandbox.test_sbx_harness3 import FakeOllama, native_msg, run_fake, spec


def test_on_tokens_reports_running_totals(monkeypatch):
    seen = []
    real = loop.run_agent

    def wrapped(*a, **kw):
        kw["on_tokens"] = lambda p, g, n: seen.append((p, g, n))
        return real(*a, **kw)

    monkeypatch.setattr("sandbox.runner.run_agent", wrapped)
    fake = FakeOllama([native_msg("bash", command="pwd", reason="r")])
    res, rec = run_fake(fake, spec())
    assert seen and seen[-1] == (rec.prompt_tokens, rec.completion_tokens, rec.model_calls)
    assert [s[2] for s in seen] == sorted(s[2] for s in seen)


def test_a_failing_callback_is_ignored(monkeypatch):
    real = loop.run_agent

    def wrapped(*a, **kw):
        def boom(*_):
            raise RuntimeError("monitor down")
        kw["on_tokens"] = boom
        return real(*a, **kw)

    monkeypatch.setattr("sandbox.runner.run_agent", wrapped)
    res, rec = run_fake(FakeOllama([native_msg("bash", command="pwd", reason="r")]), spec())
    assert rec.model_calls >= 1
