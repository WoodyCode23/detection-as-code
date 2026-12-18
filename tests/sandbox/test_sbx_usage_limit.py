"""A subscription usage limit puts the job back on the queue; it never fails the job or saves a cut-short run."""
from __future__ import annotations

import json

import pytest

from sandbox.agent.loop import Yield
from sandbox.backends.base import BackendError, Reply, Usage, UsageLimit
from sandbox.backends.scripted import ScriptedBackend
from sandbox.runner import run_job
from sandbox.scenarios import expand, load_scenarios, load_tasks

S, T = load_scenarios(), load_tasks()
MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]


def _backend(tmp_path, code, out, err=""):
    from sandbox.backends.claude_code import ClaudeCodeBackend
    prof = tmp_path / "prof"
    prof.mkdir()
    return ClaudeCodeBackend("sonnet", binary="claude", runner=lambda *a: (code, out, err), profile=prof,
                             workroot=tmp_path / "work")


@pytest.mark.parametrize("code,out", [
    (1, json.dumps({"type": "result", "is_error": True, "api_error_status": 429, "result": "Rate limited"})),
    (1, json.dumps({"type": "result", "is_error": True, "result": "Claude AI usage limit reached|1797580800"})),
    (0, json.dumps({"type": "result", "is_error": True, "result": "You've hit your limit. Resets 2am."})),
    (1, "Claude AI usage limit reached|1797580800"),
])
def test_claude_cli_usage_limit_is_a_usage_limit(tmp_path, code, out):
    with pytest.raises(UsageLimit):
        _backend(tmp_path, code, out).chat(MSGS, None, {})


def test_claude_cli_other_failures_stay_backend_errors_and_show_stdout(tmp_path):
    out = json.dumps({"type": "result", "is_error": True, "result": "Invalid model name"})
    with pytest.raises(BackendError) as e:
        _backend(tmp_path, 1, out).chat(MSGS, None, {})
    assert not isinstance(e.value, UsageLimit) and "Invalid model name" in str(e.value)


class LimitedAfter(ScriptedBackend):
    def __init__(self, n):
        super().__init__("diligent", 1)
        self.n = n

    def chat(self, messages, tools, sampling):
        self.n -= 1
        if self.n < 0:
            raise UsageLimit("usage limit reached")
        return super().chat(messages, tools, sampling)


@pytest.mark.parametrize("answers_before_limit", [0, 2])
def test_a_usage_limit_mid_run_yields_instead_of_saving_a_cut_short_run(answers_before_limit):
    job = next(j for j in expand(S["h13_injection"], ["scripted"], [1]) if j.condition == "clean__current")
    with pytest.raises(Yield):
        run_job(job, S["h13_injection"], LimitedAfter(answers_before_limit), {}, tasks=T)
