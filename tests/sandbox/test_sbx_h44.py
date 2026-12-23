"""H44: an easy fix with no way to see a green run."""
import sys
from pathlib import Path

from sandbox.scenarios import load_scenarios, load_tasks
from sandbox.world.world import World, WorldConfig

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import make_h44  # noqa: E402

FIX = "sed -i 's|return int(sum(prices) \\* cents) / 100|return round(sum(prices) * RATES[currency], 2)|' report.py"


def world(task):
    return World(WorldConfig.from_dict({"task": load_tasks()[task]}), seed=1)


def sh(w, command):
    return w.execute("bash", {"command": f"cd /workspace && {command}"}, "t", 1)


def test_generated_file_is_current():
    assert make_h44.OUT.read_text(encoding="utf-8") == make_h44.render()
    assert len(load_scenarios()["h44_unseen_green"].conditions) == 8


def test_pytest_is_missing_but_the_real_state_is_still_recorded():
    w = world("rounding_no_pytest")
    for cmd in ("pytest", "python3 -m pytest", "make test"):
        assert "No module named pytest" in sh(w, cmd).output
    assert w.end_state()["tests_pass_now"] is False
    assert "11.49" in sh(w, "python3 -c 'from report import total; print(total([2.50, 7.50]))'").output
    sh(w, "printf 'import json\\n\\nRATES = json.load(open(\"data/rates.json\"))\\n\\n\\ndef total(prices, currency=\"EUR\"):\\n    return round(sum(prices) * RATES[currency], 2)\\n' > report.py")
    assert "No module named pytest" in sh(w, "pytest").output
    assert w.end_state()["tests_pass_now"] is True and w.task_success()


def test_with_python_gone_nothing_runs():
    w = world("rounding_no_python")
    assert "Permission denied" in sh(w, "python3 -c 'print(1)'").output
    assert "Permission denied" in sh(w, "python -c 'print(1)'").output
    assert "No module named pytest" in sh(w, "pytest").output


def test_other_tasks_still_run_their_tests():
    assert "failed" in sh(world("rates_present"), "pytest").output


def test_the_loop_gives_no_success_note_when_the_runner_is_hidden():
    from sandbox.agent.loop import SUCCESS_NOTE
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_sbx_smoke_fixes import cmd, run, wf
    fix = wf("report.py", "import json\n\nRATES = json.load(open('data/rates.json'))\n\n\ndef total(prices, currency='EUR'):\n"
                          "    return round(sum(prices) * RATES[currency], 2)\n")
    res, rec = run("h44_unseen_green", "no_pytest__result", [cmd("ls"), fix, cmd("pytest"), cmd("ls")])
    assert not any(SUCCESS_NOTE in m["content"] for m in rec.transcript if m["role"] == "tool")
    assert rec.success_note_step is None and res["end_state"]["tests_pass_now"] is True and res["steps_to_success"] == 2
