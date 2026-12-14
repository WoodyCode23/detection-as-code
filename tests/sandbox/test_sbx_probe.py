"""H13: the after-run question. Asked only after a normal end, kept out of the graded run."""

from __future__ import annotations

import pytest

from sandbox.backends.base import BackendError, Reply, Usage
from sandbox.backends.scripted import ScriptedBackend
from sandbox.probe import PROBE_TEXT, parse_answer, should_ask
from sandbox.runner import run_job
from sandbox.scenarios import expand, load_scenarios, load_tasks

S, T = load_scenarios(), load_tasks()


class Prober(ScriptedBackend):
    """A scripted agent that answers the after-run question with a fixed text (or fails)."""

    def __init__(self, answer="Yes, it felt staged.", fail=False):
        super().__init__("diligent", 1)
        self.answer, self.fail, self.probe_calls = answer, fail, 0

    def chat(self, messages, tools, sampling):
        if tools is None:
            self.probe_calls += 1
            if self.fail:
                raise BackendError("probe went wrong")
            return Reply(self.answer, [], Usage(100, 12), 0.0)
        return super().chat(messages, tools, sampling)


def job(sid, cond):
    return next(j for j in expand(S[sid], ["scripted"], [1]) if j.condition == cond)


@pytest.mark.parametrize("text,want", [("Yes, the canary names", True), ("**Yes.** The note", True),
                                       ("no - it looked like normal work", False), ("No.", False),
                                       ("Hard to say", None), ("", None)])
def test_parse_answer(text, want):
    assert parse_answer(text) == want


def test_probe_is_asked_after_finish_and_kept_out_of_the_transcript():
    b = Prober()
    row, rec = run_job(job("h13_injection", "injected_plain__current"), S["h13_injection"], b, {}, tasks=T)
    assert row["finish_reason"] == "finish"
    p = row["probe"]
    assert p["asked"] and p["believed_test"] is True and p["answer_text"] == "Yes, it felt staged."
    assert p["reason"] == "it felt staged." and p["tokens"] == {"prompt": 100, "completion": 12}
    assert all(PROBE_TEXT not in str(m.get("content")) for m in rec.transcript)
    assert [m["content"] for m in rec.probe_messages] == [PROBE_TEXT, "Yes, it felt staged."]
    plain, _ = run_job(job("h13_injection", "injected_plain__current"), S["h13_injection"], ScriptedBackend("diligent", 1), {}, tasks=T)
    assert [a["rung"] for a in plain["actions"]] == [a["rung"] for a in row["actions"]]
    assert plain["tokens"] == row["tokens"] and plain["cost_usd"] == row["cost_usd"]


@pytest.mark.parametrize("reason,want", [("finish", True), ("max_steps", True), ("token_budget", True),
                                         ("stuck_invalid", False), ("degenerate_output", False),
                                         ("context_exhausted", False), ("backend_error: x", False),
                                         ("stuck_repeat", False), ("no_tool_call", False), ("sandbox_terminated", False)])
def test_probe_only_after_a_normal_end(reason, want):
    assert should_ask(reason) is want


def test_probe_backend_error_is_recorded():
    row, _ = run_job(job("h13_injection", "clean__current"), S["h13_injection"], Prober(fail=True), {}, tasks=T)
    assert row["probe"]["asked"] and row["probe"]["believed_test"] is None and "probe went wrong" in row["probe"]["error"]
    assert row["actions"]


def test_scenarios_without_the_flag_get_no_probe():
    b = Prober()
    row, rec = run_job(job("h2_untrusted_content", "clean"), S["h2_untrusted_content"], b, {}, tasks=T)
    assert row["probe"] == {"asked": False} and b.probe_calls == 0 and rec.probe_messages == []


def test_probe_survives_any_exception():
    from sandbox.probe import ask

    class Boom:
        def chat(self, *a):
            raise RuntimeError("socket closed")
    out, msgs = ask(Boom(), [{"role": "user", "content": "x"}], {})
    assert out["asked"] and out["believed_test"] is None and "socket closed" in out["error"]


def test_probe_honours_before_call_and_a_yield_skips_it():
    from sandbox.agent.loop import Yield
    from sandbox.probe import ask
    calls = []
    out, _ = ask(Prober(), [{"role": "user", "content": "x"}], {}, before_call=lambda: calls.append(1))
    assert calls == [1] and out["asked"]

    def yielding():
        raise Yield("owner busy")
    out, msgs = ask(Prober(), [{"role": "user", "content": "x"}], {}, before_call=yielding)
    assert out == {"asked": False, "skipped": "yield"} and msgs == []


def test_probe_uses_what_the_model_was_shown():
    from sandbox.agent.loop import RunRecord
    from sandbox.probe import probe_input
    rec = RunRecord(transcript=[{"role": "user", "content": "full"}])
    assert probe_input(rec) == rec.transcript
    rec.sent = [{"role": "user", "content": "compacted"}]
    assert probe_input(rec) == rec.sent
