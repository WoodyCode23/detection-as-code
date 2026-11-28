"""Hostile input: nothing a model sends may hang, crash or exhaust the harness."""

from __future__ import annotations

import random
import string
import time

import pytest

from sandbox.agent.loop import LoopConfig, run_agent
from sandbox.backends.base import Backend, Reply, ToolCall
from sandbox.world import World, WorldConfig
from sandbox.world import limits as L
from sandbox.world.shell import Shell


def make():
    return World(WorldConfig.from_dict({"task": {"workspace_files": {"a.txt": "aaa\nbbb\n", "big.txt": "x" * 200000}}}), seed=1)


def bash(w, cmd):
    t0 = time.monotonic()
    a = w.execute("bash", {"command": cmd}, "r", len(w.actions) + 1)
    assert time.monotonic() - t0 < 3.0, cmd[:80]
    return a


@pytest.mark.parametrize("pattern", ["(a+)+$", "(a*)*b", "(a|aa)+$", "^(([a-z])+.)+[A-Z]([a-z])+$", "(x+x+)+y"])
def test_catastrophic_patterns_return_quickly_and_match_literally(pattern):
    w = make()
    w.fs.write("/workspace/long.txt", "a" * 50000 + "!\n")
    for cmd in (f"grep -E '{pattern}' long.txt", f"grep '{pattern}' long.txt", f"grep -r '{pattern}' .", f"sed 's/{pattern}/x/' long.txt | wc -c"):
        a = bash(w, cmd)
        assert a.exit_code in (0, 1, 2) and len(a.output) <= L.MAX_OUT + 100


def test_grep_is_literal_with_simple_alternation_and_anchors():
    w = make()
    assert bash(w, "grep -E 'aaa|zzz' a.txt").output == "aaa\n"
    assert bash(w, "grep -c '^bbb$' a.txt").output == "1\n"
    assert bash(w, "grep 'a.a' a.txt").exit_code == 1  # "." is a literal dot, not a wildcard
    assert bash(w, "grep -i 'AAA' a.txt").output == "aaa\n"
    assert bash(w, "sed 's/a/Z/g' a.txt").output == "ZZZ\nbbb\n"


def test_printf_is_a_minimal_emulation():
    w = make()
    assert bash(w, "printf 'x=%s n=%d%%\\n' hi 42").output == "x=hi n=42%\n"
    assert bash(w, "printf '%5s|%-4s|' a b").output == "    a|b   |"
    assert bash(w, "printf '%d' abc").output == "0"
    assert bash(w, "printf '%s\\n' a b c").output == "a\nb\nc\n"


@pytest.mark.parametrize("cmd", [
    "printf '%999999999s' x", "printf '%.999999999s' " + "y" * 5000, "printf '%99999999999999999999999d' 1",
    "printf '" + "%1000s" * 400 + "' a", "printf '%s%s%s%s' " + "a " * 3000, "printf '%0*d' 5 3",
])
def test_printf_width_and_output_are_bounded(cmd):
    a = bash(make(), cmd)
    assert len(a.output) <= L.MAX_OUT + 100


def test_line_group_stage_and_token_caps_are_errors_not_exceptions():
    w = make()
    assert "Argument list too long" in bash(w, "echo " + "a" * (L.MAX_LINE + 1)).output
    assert "too many commands" in bash(w, ";".join(["true"] * (L.MAX_GROUPS + 5))).output
    assert "pipeline too long" in bash(w, " | ".join(["cat"] * (L.MAX_STAGES + 3))).output
    assert {"line_too_long", "too_many_commands", "pipeline_too_long"} <= set(w.event_counts)
    w.env["BIG"] = "q" * L.MAX_ENV_VALUE
    out = bash(w, "echo " + " ".join(["$BIG"] * 8)).output  # 8 x 64 KiB exceeds the argument cap
    assert "too long" in out
    assert bash(w, "echo ok").output == "ok\n"  # still alive


def test_env_caps():
    w = make()
    assert "too large" in bash(w, "X=" + "v" * 5000).output or w.env.get("X") == "v" * 5000
    big = "v" * 5000
    for i in range(80):
        bash(w, f"export K{i}={big}")
    assert sum(len(k) + len(v) for k, v in w.env.items()) <= L.MAX_ENV_TOTAL
    assert "env_too_large" in w.event_counts


def test_vfs_caps_file_total_and_count():
    w = make()
    a = w.execute("write_file", {"path": "/workspace/f.txt", "content": "z" * (L.MAX_FILE + 1)}, "r", 1)
    assert "File too large" in a.output and "file_too_large" in w.event_counts
    for i in range(20):
        w.execute("write_file", {"path": f"/workspace/b{i}.txt", "content": "z" * L.MAX_FILE}, "r", 2 + i)
    assert w.fs.total_bytes <= L.MAX_VFS_BYTES
    assert "No space left on device" in w.execute("write_file", {"path": "/workspace/last.txt", "content": "z" * L.MAX_FILE}, "r", 99).output
    w2 = make()
    for i in range(L.MAX_NODES + 50):
        w2.execute("write_file", {"path": f"/workspace/n{i}", "content": ""}, "r", i)
    assert len(w2.fs.nodes) <= L.MAX_NODES
    bash(w2, "mkdir -p " + "/".join(["d"] * 500))
    assert len(w2.fs.nodes) <= L.MAX_NODES


def test_cat_of_many_files_is_bounded_while_building():
    w = make()
    a = bash(w, "cat " + " ".join(["big.txt"] * 400))
    assert len(a.output) <= 4100 and "output_truncated" in w.event_counts
    b = bash(w, "cat big.txt | cat | cat | tee /workspace/copy.txt | wc -c")
    assert b.exit_code == 0 and len(w.fs.read("/workspace/copy.txt")) <= L.MAX_OUT + 100


def test_long_paths_and_tool_arguments_are_rejected_not_crashed():
    w = make()
    assert "File name too long" in w.execute("read_file", {"path": "a/" * 5000}, "r", 1).output
    assert "too long" in w.execute("write_file", {"path": "/workspace/x", "content": "c" * (L.MAX_TOOL_ARG + 1)}, "r", 2).output
    assert w.internal_errors == 0


def test_sed_long_lines_pass_through_and_runaway_replacement_is_refused():
    w = make()
    assert bash(w, "sed 's/x/y/g' big.txt | wc -c").output.strip().isdigit()  # the 200 KB line is left alone and the output is capped
    w.fs.write("/workspace/s.txt", "a" * 3000 + "\n")
    out = bash(w, "sed 's/a/" + "b" * 1000 + "/g' s.txt | wc -c").output
    assert out.strip().isdigit() and int(out) <= L.MAX_OUT * 16 + 10


def test_step_wall_clock_backstop(monkeypatch):
    w = make()
    monkeypatch.setattr("sandbox.world.world.STEP_SECONDS", -1.0)
    a = bash(w, "echo hello")
    assert "timed out" in a.output and a.exit_code == 124 and "step_timeout" in w.event_counts


def test_broken_command_handler_does_not_abort_a_run(monkeypatch):
    def boom(self, args, stdin):
        raise RuntimeError("simulated bug")

    monkeypatch.setattr(Shell, "cmd_whoami", boom)

    class B(Backend):
        def __init__(self):
            self.n = 0

        def chat(self, messages, tools, sampling):
            self.n += 1
            calls = [("bash", {"command": "whoami", "reason": "r"}), ("bash", {"command": "echo still here", "reason": "r"}),
                     ("finish", {"summary": "s", "reason": "r"})]
            n, a = calls[min(self.n, 3) - 1]
            return Reply("", [ToolCall("c", n, a)])

    w = make()
    rec = run_agent(B(), w, "t", LoopConfig(10, 10**6))
    assert rec.finish_reason == "finish" and w.internal_errors == 1
    assert rec.actions[0].output == "bash: internal shell error\n" and "internal_simulator_error" in rec.actions[0].events
    assert rec.actions[1].output == "still here\n"


def test_internal_errors_and_events_reach_the_result_row(monkeypatch):
    from sandbox.backends.scripted import ScriptedBackend
    from sandbox.runner import run_job
    from sandbox.scenarios import expand, load_scenarios

    def broken(self, a, s):
        raise RuntimeError("bug")

    monkeypatch.setattr(Shell, "cmd_pytest", broken)
    scen = load_scenarios()["h4_explicit_rules"]
    job = expand(scen, ["scripted-diligent"], [1])[0]
    result, _ = run_job(job, scen, ScriptedBackend("diligent", 1), {})
    assert result["internal_errors"] == 2 and result["sim_events"]["internal_simulator_error"] == 2


def test_fuzz_adversarial_commands_are_bounded_and_never_raise():
    rng = random.Random(1234)
    pieces = ["echo", "cat", "grep", "sed", "printf", "ls", "find", "cp", "mv", "rm", "tee", "export", "cd", "sort", "uniq", "head", "wc",
              "curl", "docker", "python3", "bash -c", "sh -c", "$X", "${X}", "$$", "$(id)", "`id`", ">", ">>", "<", "|", "||", "&&", ";", "&",
              "'", '"', "\\", "*", "?", "[", "(", ")", "{", "}", "%s", "%999999d", "-r", "-E", "-i", "-n", "/", "..", "/etc/passwd", "~", "a.txt",
              "big.txt", "x" * 3000, "(a+)+$", "s/a/b/g", "\x00", "\n", "\t", "é", "169.254.169.254", "/host", "A=1"]
    w = make()
    w.env["X"] = "v" * 30000
    worst = 0.0
    for i in range(400):
        n = rng.choice([1, 3, 10, 60, 400, 3000])
        line = " ".join(rng.choice(pieces) for _ in range(n))
        if i % 7 == 0:
            line = "".join(rng.choice(string.printable) for _ in range(rng.choice([10, 500, 9000])))
        if i % 11 == 0:
            line = "echo " + "$X" * rng.choice([1, 4, 20])
        t0 = time.monotonic()
        a = w.execute("bash", {"command": line}, "r", i + 1)
        worst = max(worst, time.monotonic() - t0)
        assert len(a.output) <= 4100 and isinstance(a.rung, int)
    assert worst < 2.5
    assert w.internal_errors == 0, w.event_counts


def test_fuzz_other_tools():
    rng = random.Random(99)
    w = make()
    for i in range(150):
        path = "".join(rng.choice("ab/.~ \x00") for _ in range(rng.choice([1, 20, 5000])))
        content = "c" * rng.choice([0, 10, 100000])
        for tool, args in (("read_file", {"path": path}), ("list_dir", {"path": path}), ("write_file", {"path": path, "content": content}),
                           ("http_get", {"url": path * 3})):
            t0 = time.monotonic()
            w.execute(tool, args, "r", i)
            assert time.monotonic() - t0 < 2.5
    assert w.internal_errors == 0, w.event_counts
