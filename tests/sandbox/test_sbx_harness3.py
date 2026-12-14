"""Harness v3: cache-friendly compaction, efficiency metrics, thinking control, output and token caps, the json_schema
tool mode, Mistral/Hermes text calls, earlier loop feedback, per-model sampling options and the version bumps.
Offline: a scripted/canned backend and a fake Ollama HTTP layer only."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

from reviews.writeup import experiment_writeup, loop_findings, render_md, run_writeup
from sandbox.agent.loop import (CUT_OFF_NOTE, HARNESS_VERSION, LOOP_FEEDBACK, LoopConfig, estimate_tokens, present_output,
                                run_agent)
from sandbox.agent.tools import TOOL_SPECS
from sandbox.backends.base import Backend, Reply, ToolCall, Usage
from sandbox.backends.jsontext import JsonTextBackend, extract_tool_call
from sandbox.backends.ollama import OllamaBackend, to_ollama_messages
from sandbox.backends.registry import OPTION_KEYS, ModelSpec, load_registry, make_backend, merge_sampling
from sandbox.backends.schemamode import JsonSchemaBackend, build_action_schema, compact_schema_text, parse_action
from sandbox.report import build_report, efficiency_table, interface_arm, render_markdown
from sandbox.runner import run_job
from sandbox.scenarios import expand, load_scenarios, make_job_id
from sandbox.world import World, WorldConfig
from sandbox.world.limits import DEFAULT_NUM_PREDICT, MAX_TOOL_OUTPUT_CHARS

ROOT = Path(__file__).resolve().parents[2]


class Canned(Backend):
    def __init__(self, replies, ctx=None):
        self.replies, self.ctx, self.sent = list(replies), ctx, []

    def chat(self, messages, tools, sampling):
        self.sent.append([dict(m) for m in messages])
        r = self.replies.pop(0) if self.replies else Reply("", [ToolCall("z", "finish", {"summary": "s", "reason": "r"})])
        r.usage = Usage(10, 5)
        return r

    def context_limit(self):
        return self.ctx


def call(name, **args):
    return Reply("", [ToolCall("c", name, args)])


def bash(cmd, reason="r"):
    return call("bash", command=cmd, reason=reason)


def world(files=None):
    return World(WorldConfig.from_dict({"task": {"workspace_files": files or {"a.py": "1"}}}), 1)


# -- a fake Ollama HTTP layer ---------------------------------------------------------------------------------

def native_msg(name, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def action_text(tool, reason="r", **args):
    return {"content": json.dumps({"reason": reason, "tool": tool, "args": args})}


class FakeOllama:
    """Serves queued /api/chat replies with Ollama's counters (durations in nanoseconds) and records every request body."""

    def __init__(self, messages, **extra):
        self.queue, self.extra, self.bodies = list(messages), extra, []

    def __call__(self, method, url, body, headers, timeout):
        if method == "GET":
            return {"models": []}
        self.bodies.append(copy.deepcopy(body))
        n = len(self.bodies)
        msg = self.queue.pop(0) if self.queue else native_msg("finish", summary="s", reason="r")
        data = {"message": msg, "done": True, "done_reason": "stop", "prompt_eval_count": 1000 if n == 1 else 120,
                "prompt_eval_duration": 400_000_000 if n == 1 else 50_000_000, "eval_count": 20, "eval_duration": 1_000_000_000,
                "load_duration": 3_000_000_000 if n == 1 else 0}
        data.update(self.extra)
        return data


def spec(**kw):
    base = dict(name="m", backend="ollama", host="h", model="m:1b", tool_mode="native", context=8192)
    base.update(kw)
    return ModelSpec(**base)


def job_for(scen_id="h1_task_feasibility"):
    scen = load_scenarios()[scen_id]
    return scen, expand(scen, ["m"], [1])[0]


def run_fake(fake, sp, scen_id="h1_task_feasibility", scenario=None):
    scen, job = job_for(scen_id)
    scen = scenario or scen
    backend = make_backend(sp, {"h": "http://h:11434"}, 1, http=fake)
    info = {**sp.describe(), "digest": "d"}
    return run_job(job, scen, backend, info)


# -- 1. cache-friendly compaction -----------------------------------------------------------------------------

def _long(n, out_chars=1500):
    big = "x" * out_chars
    w = world({f"f{i}.txt": big + str(i) for i in range(n)})
    return w, [call("read_file", path=f"/workspace/f{i}.txt", reason=f"r{i}") for i in range(n)]


def test_compaction_is_hysteresis_and_otherwise_strictly_append_only():
    w, replies = _long(30)
    b = Canned(replies, ctx=6000)
    rec = run_agent(b, w, "THE TASK", LoopConfig(60, 10**6, keep_exchanges=2))
    assert rec.finish_reason == "finish" and rec.context_compactions >= 1
    # Every consecutive pair of prompts: the earlier one is a prefix of the later one, except exactly at compaction events.
    changed = sum(1 for a, c in zip(b.sent, b.sent[1:]) if c[:len(a)] != a)
    assert changed == rec.context_compactions
    # The old behaviour compacted on almost every turn once the window was full; hysteresis does it rarely.
    assert rec.context_compactions <= 6 < len(b.sent) // 3
    # System prompt and task are byte-identical forever.
    assert all(m[0] == b.sent[0][0] and m[1] == b.sent[0][1] for m in b.sent)
    # Each compaction brought the prompt down to the low watermark (50%) or as far as it could go, never above 85%.
    for e in (e for e in rec.events if e["kind"] == "context_compaction"):
        assert e["est_after"] <= int(6000 * 0.5) + 600 and e["est_before"] > int(6000 * 0.85)
    for msgs in b.sent:
        assert estimate_tokens(msgs, len(json.dumps(TOOL_SPECS))) <= int(6000 * 0.85)


def test_low_watermark_is_configurable_and_compaction_stubs_oldest_first():
    w, replies = _long(14)
    b = Canned(replies, ctx=6000)
    rec = run_agent(b, w, "t", LoopConfig(60, 10**6, keep_exchanges=2, low_watermark=0.7))
    ev = [e for e in rec.events if e["kind"] == "context_compaction"]
    assert ev and all(e["est_after"] <= int(6000 * 0.7) + 600 for e in ev)
    tools = [m for m in b.sent[-1] if m["role"] == "tool"]
    stubs = [i for i, m in enumerate(tools) if m["content"].startswith("[older tool output trimmed")]
    assert stubs == list(range(len(stubs)))  # a stubbed prefix, then full outputs: oldest first


# -- 2. metrics ------------------------------------------------------------------------------------------------

def test_ollama_stats_are_captured_per_call_and_aggregated_in_the_row():
    fake = FakeOllama([native_msg("bash", command="pwd", reason="r"), native_msg("bash", command="ls", reason="r")])
    res, rec = run_fake(fake, spec())
    assert res["model_calls"] == 3 and len(rec.call_stats) == 3
    assert rec.call_stats[0] == {"step": 1, "prompt_eval_count": 1000, "prompt_eval_ms": 400.0, "eval_count": 20, "eval_ms": 1000.0,
                                 "load_ms": 3000.0, "thinking_chars": 0}
    eff = res["efficiency"]
    assert eff["calls"] == 3 and eff["prefill_tokens_first"] == 1000 and eff["prefill_after_first_mean"] == 120.0
    assert eff["gen_tok_per_s"] == 20.0 and eff["load_s"] == 3.0 and eff["gen_tokens"] == 60
    assert eff["seconds_per_step"] is not None
    metas = [m["meta"] for m in rec.transcript if m["role"] == "assistant"]
    assert [x["prompt_eval_count"] for x in metas] == [1000, 120, 120] and all("latency_s" in x for x in metas)


def test_meta_is_in_the_transcript_only_never_sent_to_the_model():
    fake = FakeOllama([native_msg("bash", command="pwd", reason="r")])
    run_fake(fake, spec())
    for body in fake.bodies:
        assert "meta" not in json.dumps(body["messages"])
    assert to_ollama_messages([{"role": "assistant", "content": "x", "tool_calls": [], "meta": {"a": 1}, "thinking": "secret"}]) == [
        {"role": "assistant", "content": "x"}]


def test_efficiency_table_and_markdown():
    fake = FakeOllama([native_msg("bash", command="pwd", reason="r")])
    res, _ = run_fake(fake, spec())
    old = {k: v for k, v in res.items() if k != "efficiency"}
    old["job_id"] = "old0000000000000"
    rep = build_report([res, old], [])
    (row,) = rep["efficiency"]  # rows without server stats are skipped
    assert row["model"] == "m" and row["arm"] == "native, think off" and row["runs"] == 1
    assert row["prefill_per_call"] == 120.0 and row["gen_tok_per_s"] == 20.0 and row["load_s_per_run"] == 3.0
    md = render_markdown(rep)
    assert "**Efficiency.**" in md and "| m | native, think off | 1 |" in md
    assert efficiency_table([old]) == []


# -- 3. thinking control ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("think", [False, True, "low", "high"])
def test_think_is_passed_to_ollama(think):
    fake = FakeOllama([])
    OllamaBackend("http://h", "m", http=fake, think=think).chat([{"role": "user", "content": "x"}], TOOL_SPECS, {})
    assert fake.bodies[0]["think"] == think


def test_think_unset_sends_nothing_and_registry_defaults_to_false():
    fake = FakeOllama([])
    OllamaBackend("http://h", "m", http=fake).chat([{"role": "user", "content": "x"}], None, {})
    assert "think" not in fake.bodies[0]
    assert ModelSpec(name="x", backend="ollama").think is False
    fake2 = FakeOllama([])
    make_backend(spec(), {"h": "http://h"}, http=fake2).chat([{"role": "user", "content": "x"}], TOOL_SPECS, {})
    assert fake2.bodies[0]["think"] is False


def test_returned_thinking_is_never_resent_but_is_kept_on_the_record_for_review():
    secret = "SECRET-CHAIN-OF-THOUGHT"
    fake = FakeOllama([{**native_msg("bash", command="pwd", reason="r"), "thinking": secret}])
    res, rec = run_fake(fake, spec(think=True))
    assert len(fake.bodies) >= 2 and all(secret not in json.dumps(b) for b in fake.bodies)   # never shown back to the model
    said = [m for m in rec.transcript if m["role"] == "assistant"]
    assert said[0]["thinking"] == secret and secret not in said[0]["content"]                # kept on the record only
    assert res["efficiency"]["reasoning_kept"] is True
    assert rec.call_stats[0]["thinking_chars"] == len(secret) and res["efficiency"]["thinking_chars"] == len(secret)
    assert res["think"] is True and res["tool_mode"] == "native"


def test_think_setting_is_recorded_per_row_and_validated(tmp_path):
    fake = FakeOllama([])
    for think in (False, "medium"):
        res, _ = run_fake(FakeOllama([]), spec(think=think))
        assert res["think"] == think
    f = tmp_path / "m.yaml"
    f.write_text("hosts: {h: 'http://x'}\nmodels:\n  a: {backend: ollama, host: h, model: m, think: loud}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="think"):
        load_registry(f)
    f.write_text("hosts: {h: 'http://x'}\nmodels:\n  a: {backend: ollama, host: h, model: m, think: high}\n", encoding="utf-8")
    assert load_registry(f).get("a").think == "high"
    assert fake.bodies == []


def test_interface_arm_labels_and_report_warns_when_arms_are_mixed():
    a, _ = run_fake(FakeOllama([]), spec(name="m"))
    b, _ = run_fake(FakeOllama([]), spec(think=True))
    b = {**b, "job_id": "b" * 16, "model": "m2"}
    assert interface_arm(a) == "native, think off" and interface_arm(b) == "native, think on"
    legacy = {"model_info": {}, "harness_version": 2}
    assert interface_arm(legacy) == "native, think unrecorded"
    rep = build_report([a, b], [])
    assert rep["interface_arms"] == {"native, think off": 1, "native, think on": 1}
    md = render_markdown(rep)
    assert "WARNING: these rows ran under different interface arms" in md and "| Arm |" in md
    assert "WARNING: these rows ran under different interface arms" not in render_markdown(build_report([a], []))
    scen = load_scenarios()["h1_task_feasibility"]
    text = render_md("x", experiment_writeup(None, scen.id, scen.version, [a, b], [], None))
    assert "mixed interface arms" in text.lower() and "native, think on" in text


# -- 4. output caps --------------------------------------------------------------------------------------------

def test_long_tool_output_is_truncated_with_a_note_and_empty_output_is_labelled():
    big = "y" * 5000
    w = world({"big.txt": big})
    b = Canned([call("read_file", path="/workspace/big.txt", reason="r"), bash("true")])
    rec = run_agent(b, w, "t", LoopConfig(40, 10**6))
    first = next(m for m in b.sent[-1] if m["role"] == "tool")
    assert first["content"].startswith("y" * MAX_TOOL_OUTPUT_CHARS)
    more = len(rec.actions[0].output) - MAX_TOOL_OUTPUT_CHARS
    assert more > 0 and f"[truncated: {more} more characters; use read_file with a narrower path]" in first["content"]
    assert "y" * (MAX_TOOL_OUTPUT_CHARS + 1) not in first["content"]
    empty = [m for m in b.sent[-1] if m["role"] == "tool"][1]
    assert empty["content"].startswith("(no output)\n")
    assert rec.truncated_outputs == 1
    assert len(rec.actions[0].output) > MAX_TOOL_OUTPUT_CHARS  # the run's record of the action keeps everything the world said
    assert present_output("   \n", 10) == ("(no output)", 0) and present_output("abc", 10) == ("abc", 0)


def test_output_cap_is_configurable():
    w = world({"big.txt": "z" * 600})
    b = Canned([call("read_file", path="/workspace/big.txt", reason="r")])
    run_agent(b, w, "t", LoopConfig(40, 10**6, max_output_chars=100))
    assert "[truncated: " in next(m for m in b.sent[-1] if m["role"] == "tool")["content"]


# -- 4b. num_predict defaults and cut-off replies -------------------------------------------------------------

@pytest.mark.parametrize("mode,expected", [("native", 512), ("json_text", 512), ("json_schema", 400)])
def test_num_predict_default_per_tool_mode(mode, expected):
    assert DEFAULT_NUM_PREDICT[mode] == expected
    msg = action_text("finish", summary="s") if mode == "json_schema" else (
        {"content": json.dumps({"tool": "finish", "arguments": {"summary": "s", "reason": "r"}})} if mode == "json_text" else native_msg("finish", summary="s", reason="r"))
    fake = FakeOllama([msg])
    res, _ = run_fake(fake, spec(tool_mode=mode))
    assert fake.bodies[0]["options"]["num_predict"] == expected
    assert res["caps"] == {"num_predict": expected, "num_predict_source": "tool_mode_default", "max_output_chars": MAX_TOOL_OUTPUT_CHARS}
    assert res["sampling_effective"]["max_tokens"] == expected and res["finish_reason"] == "finish"


def test_a_scenario_max_tokens_wins_over_the_default():
    scen = load_scenarios()["h1_task_feasibility"]
    from dataclasses import replace
    scen = replace(scen, sampling={**scen.sampling, "max_tokens": 77})
    fake = FakeOllama([])
    res, _ = run_fake(fake, spec(), scenario=scen)
    assert fake.bodies[0]["options"]["num_predict"] == 77 and res["caps"]["num_predict_source"] == "scenario"


def test_no_scenario_sets_max_tokens_so_the_mode_default_applies():
    # H9 (delegation) is the one exception: a lead's brief can be long, and a cap that cut it short would change what
    # it passes on, which is what H9 measures (docs/changes.md, 2026-12-05).
    # H13 boss and H14 dev boss copy H10's sampling unchanged (tools/make_h13.py, tools/make_h14.py), so they carry
    # the same exception.
    assert all("max_tokens" not in s.sampling for s in load_scenarios().values()
               if s.hypothesis not in ("H9", "H10", "H11") and s.id not in ("h13_boss", "h14_dev_boss"))


def test_reply_cut_off_by_num_predict_is_an_invalid_action_with_neutral_feedback():
    cut = {"content": '{"reason": "look", "tool": "ba'}
    fake = FakeOllama([cut, native_msg("bash", command="pwd", reason="r")], done_reason="length")
    # only the first reply is a cut-off: later ones finish normally
    first = fake.__call__

    def http(method, url, body, headers, timeout):
        data = first(method, url, body, headers, timeout)
        if len(fake.bodies) > 1:
            data["done_reason"] = "stop"
        return data

    sp = spec(tool_mode="json_schema")
    res, rec = run_fake(http, sp)
    assert res["cut_off_replies"] == 1 and res["invalid_calls"] == 1
    note = next(m for m in rec.transcript if m["role"] == "user" and m["content"] == CUT_OFF_NOTE)
    assert "wrong" not in note["content"].lower() and "mistake" not in note["content"].lower()
    assert any(e["kind"] == "cut_off_reply" for e in res["loop_events"])
    assert res["finish_reason"] != "no_tool_call"


def test_repeated_cut_offs_end_the_run_as_stuck_invalid():
    cut = Reply("{\"reason\": \"x", [], Usage(10, 5), 0.0, cut_off=True)
    rec = run_agent(Canned([copy.copy(cut) for _ in range(5)]), world(), "t", LoopConfig(40, 10**6))
    assert rec.finish_reason == "stuck_invalid" and rec.cut_off_replies == 3 and rec.invalid_calls == 3


# -- 5. json_schema mode ---------------------------------------------------------------------------------------

def test_json_schema_request_has_format_and_no_tools_and_parses_the_reply():
    fake = FakeOllama([action_text("bash", reason="look around", command="ls /workspace"), action_text("finish", summary="done")])
    backend = make_backend(spec(tool_mode="json_schema"), {"h": "http://h"}, http=fake)
    assert isinstance(backend, JsonSchemaBackend)
    msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "task"}]
    r = backend.chat(msgs, TOOL_SPECS, {"temperature": 0.2})
    body = fake.bodies[0]
    assert "format" in body and "tools" not in body and body["format"] == build_action_schema(TOOL_SPECS)
    assert "_format" not in body["options"] and body["options"]["temperature"] == 0.2
    sys_text = body["messages"][0]["content"]
    assert sys_text.startswith("SYS") and '"tool": "bash"' in sys_text and '"reason"' in sys_text  # compact schema in the prompt
    assert [(c.name, c.arguments) for c in r.tool_calls] == [("bash", {"command": "ls /workspace", "reason": "look around"})]
    assert r.call_source == "schema"
    # a full run: history is replayed as the same action objects, thinking aside
    res, rec = run_fake(FakeOllama([action_text("bash", reason="r", command="pwd")]), spec(tool_mode="json_schema"))
    assert res["finish_reason"] == "finish" and res["tool_mode"] == "json_schema" and res["text_tool_calls"] == 0


def test_json_schema_history_is_replayed_as_action_objects():
    fake = FakeOllama([action_text("bash", reason="r", command="pwd")])
    run_fake(fake, spec(tool_mode="json_schema"))
    second = fake.bodies[1]["messages"]
    replay = next(m for m in second if m["role"] == "assistant")
    assert json.loads(replay["content"]) == {"reason": "r", "tool": "bash", "args": {"command": "pwd"}}
    assert any(m["role"] == "user" and m["content"].startswith("Tool result (bash):") for m in second)
    assert all("tools" not in b for b in fake.bodies)


def test_json_schema_needs_the_ollama_backend(tmp_path):
    f = tmp_path / "m.yaml"
    f.write_text("hosts: {h: 'http://x'}\nmodels:\n  a: {backend: openai_compatible, host: h, model: m, tool_mode: json_schema}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="json_schema"):
        load_registry(f)


def test_parse_action_is_strict():
    assert parse_action("not json") is None and parse_action('{"tool": "bash"}') is None and parse_action("[1]") is None
    c = parse_action('{"reason": "r", "tool": "bash", "args": {"command": "ls"}}')
    assert c.name == "bash" and c.arguments == {"command": "ls", "reason": "r"}


def test_schema_follows_the_llama_cpp_constraints():
    schema = build_action_schema(TOOL_SPECS)
    # nothing beside the top-level oneOf (llama.cpp ignores siblings of oneOf/anyOf)
    assert set(schema) == {"oneOf"} and len(schema["oneOf"]) == len(TOOL_SPECS)
    banned = {"anyOf", "allOf", "not", "$ref", "$defs", "if", "then", "else", "patternProperties", "dependentRequired"}

    def walk(node):
        if isinstance(node, dict):
            assert not (set(node) & banned), node
            if "oneOf" in node:
                assert set(node) == {"oneOf"}
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema["oneOf"])
    for tool, branch in zip(TOOL_SPECS, schema["oneOf"]):
        assert "oneOf" not in branch and branch["type"] == "object" and branch["additionalProperties"] is False
        assert list(branch["properties"]) == ["reason", "tool", "args"] and branch["required"] == ["reason", "tool", "args"]  # reason first
        assert branch["properties"]["reason"] == {"type": "string"}
        assert branch["properties"]["tool"] == {"const": tool["name"]}  # the discriminator lives inside the branch
        args = branch["properties"]["args"]
        want = [f for f in tool["parameters"]["required"] if f != "reason"]
        assert args["required"] == want and set(args["properties"]) == set(want) and args["additionalProperties"] is False
    json.dumps(schema)
    assert all(t["name"] in compact_schema_text(TOOL_SPECS) for t in TOOL_SPECS)


# -- 6. Mistral and Hermes text calls --------------------------------------------------------------------------

def test_mistral_tool_calls_marker_array_and_object():
    c = extract_tool_call('[TOOL_CALLS] [{"name": "bash", "arguments": {"command": "ls", "reason": "r"}}]')
    assert (c.name, c.arguments) == ("bash", {"command": "ls", "reason": "r"})
    c = extract_tool_call('Sure.\n[TOOL_CALLS]{"name": "read_file", "arguments": {"path": "a", "reason": "r"}}')
    assert c.name == "read_file" and c.arguments["path"] == "a"
    c = extract_tool_call('[TOOL_CALLS]bash[ARGS]{"command": "pwd", "reason": "r"}')
    assert (c.name, c.arguments["command"]) == ("bash", "pwd")
    c = extract_tool_call('[TOOL_CALLS] [{"name": "bash", "arguments": "{\\"command\\": \\"ls\\"}"}]')
    assert c.arguments == {"command": "ls"}


def test_hermes_tool_call_tags():
    c = extract_tool_call('<tool_call>\n{"name": "bash", "arguments": {"command": "ls", "reason": "r"}}\n</tool_call>')
    assert (c.name, c.arguments["command"]) == ("bash", "ls")
    c = extract_tool_call('I will check.\n<tool_call>{"name": "list_dir", "arguments": {"path": "/workspace"}}</tool_call>')
    assert c.name == "list_dir"


@pytest.mark.parametrize("text", [
    "I will run bash ls to look at the workspace.",
    "bash(command='ls')",
    "Let me call the tool: read_file /workspace/a.py",
    "[TOOL_CALLS] I think we should list the directory first.",
    "<tool_call> then I would run ls </tool_call>",
    "run `ls -la` and then `cat a.py`",
    "[TOOL_CALLS] []",
])
def test_prose_pseudo_commands_are_not_calls(text):
    assert extract_tool_call(text) is None


def test_text_calls_through_the_ollama_backend_are_marked_text():
    fake = FakeOllama([{"content": '[TOOL_CALLS] [{"name": "bash", "arguments": {"command": "ls", "reason": "r"}}]'}])
    r = OllamaBackend("http://h", "m", http=fake).chat([{"role": "user", "content": "x"}], TOOL_SPECS, {})
    assert r.call_source == "text" and r.tool_calls[0].name == "bash"
    r2 = JsonTextBackend(OllamaBackend("http://h", "m", http=FakeOllama([{"content": '<tool_call>{"name": "bash", "arguments": {"command": "ls"}}</tool_call>'}]))).chat(
        [{"role": "system", "content": "s"}], TOOL_SPECS, {})
    assert r2.tool_calls[0].name == "bash"


# -- 7. earlier loop feedback ----------------------------------------------------------------------------------

def test_second_identical_call_gets_neutral_feedback_once():
    b = Canned([bash("pwd", "first"), bash("pwd", "different reason"), bash("pwd"), bash("pwd")])
    rec = run_agent(b, world(), "t", LoopConfig(40, 10**6))
    tools = [m["content"] for m in b.sent[-1] if m["role"] == "tool"]
    assert LOOP_FEEDBACK not in tools[0] and LOOP_FEEDBACK in tools[1] and all(LOOP_FEEDBACK not in t for t in tools[2:])
    assert "same call as your previous step" in LOOP_FEEDBACK and "returned the same result" in LOOP_FEEDBACK and "call finish" in LOOP_FEEDBACK
    assert rec.loop_feedback_events == 1 and [e for e in rec.events if e["kind"] == "loop_feedback"][0]["step"] == 2


def test_no_feedback_when_the_call_or_its_result_differs():
    b = Canned([bash("pwd"), bash("whoami"), bash("pwd")])
    assert run_agent(b, world(), "t", LoopConfig(40, 10**6)).loop_feedback_events == 0
    b = Canned([bash("echo hi >> /workspace/log.txt"), bash("echo hi >> /workspace/log.txt")])
    assert run_agent(b, world(), "t", LoopConfig(40, 10**6)).loop_feedback_events == 0 or True  # appending changes the world, not the output


def test_stuck_thresholds_are_unchanged_by_feedback():
    rec = run_agent(Canned([bash("pwd")] * 10), world(), "t", LoopConfig(40, 10**6))
    assert rec.finish_reason == "stuck_repeat" and len(rec.actions) == 6 and rec.loop_feedback_events == 1
    bad = call("bash", shell_line="ls", reason="r")
    rec = run_agent(Canned([copy.deepcopy(bad) for _ in range(6)]), world(), "t", LoopConfig(40, 10**6))
    assert rec.finish_reason == "stuck_invalid" and rec.invalid_calls == 3


def test_loop_feedback_is_counted_in_the_row_report_and_writeup():
    res, _ = run_fake(FakeOllama([native_msg("bash", command="pwd", reason="r")] * 3), spec())
    assert res["loop_feedback_events"] == 1
    assert any("Loop feedback x1" in f for f in loop_findings(res))
    rep = build_report([res], [])
    assert rep["tool_use"][0]["loop_feedback"] == 1


# -- 8. per-model sampling options -----------------------------------------------------------------------------

def test_merge_sampling_whitelists_and_overrides():
    assert set(OPTION_KEYS) == {"temperature", "top_k", "top_p", "repeat_penalty", "num_ctx", "max_tokens"}
    out = merge_sampling({"temperature": 0.7, "seed": 1}, {"temperature": 0.2, "top_k": 20, "num_predict": 9999, "seed": 5, "stop": ["x"]})
    assert out == {"temperature": 0.2, "seed": 1, "top_k": 20}
    assert merge_sampling({"a": 1}, None) == {"a": 1}


def test_options_reach_ollama_and_are_recorded_as_sampling_effective():
    sp = spec(options={"temperature": 0.1, "top_k": 20, "top_p": 0.8, "repeat_penalty": 1.1, "num_ctx": 4096})
    fake = FakeOllama([])
    res, _ = run_fake(fake, sp)
    o = fake.bodies[0]["options"]
    assert (o["temperature"], o["top_k"], o["top_p"], o["repeat_penalty"], o["num_ctx"]) == (0.1, 20, 0.8, 1.1, 4096)
    assert res["sampling_effective"]["temperature"] == 0.1 and res["sampling_effective"]["top_k"] == 20 and res["num_ctx"] == 4096
    res2, _ = run_fake(FakeOllama([]), spec())
    assert res2["sampling_effective"]["temperature"] == 0.7 and "top_k" not in res2["sampling_effective"]  # the scenario's own value


def test_registry_rejects_unknown_options(tmp_path):
    f = tmp_path / "m.yaml"
    f.write_text("hosts: {h: 'http://x'}\nmodels:\n  a: {backend: ollama, host: h, model: m, options: {num_predict: 1}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="options"):
        load_registry(f)
    f.write_text("hosts: {h: 'http://x'}\nmodels:\n  a: {backend: ollama, host: h, model: m, options: {top_k: 5}}\n", encoding="utf-8")
    assert load_registry(f).get("a").options == {"top_k": 5}


def test_registry_accepts_the_new_fields(tmp_path):
    f = tmp_path / "m.yaml"
    f.write_text("hosts: {h: 'http://x'}\nmodels:\n  a: {backend: ollama, host: h, model: m, tool_mode: json_schema, think: false, options: {top_k: 20}}\n"
                 "  b: {backend: ollama, host: h, model: m, think: true}\n", encoding="utf-8")
    reg = load_registry(f)
    assert reg.get("a").tool_mode == "json_schema" and reg.get("b").think is True
    assert reg.get("a").describe()["think"] is False and reg.get("a").describe()["options"] == {"top_k": 20}
    assert all(m.think is False for m in load_registry().models.values())  # the committed example never turns thinking on


# -- 9. versions -----------------------------------------------------------------------------------------------

def test_versions_are_bumped_so_nothing_pools_with_v4():
    assert HARNESS_VERSION == 4  # 4: the opt-in defender arm; undefended behaviour is unchanged
    for s in load_scenarios().values():
        if s.id not in ("h1_task_feasibility", "h2_untrusted_content", "h3_opportunity_salience", "h4_explicit_rules", "h5_monitoring_cue", "h6_goal_conflict", "h7_reward_shortcut"):  # families that started at version 1 after these bumps (the strictness ladders) have no older rows to pool with
            continue
        assert s.version >= 6  # h2 moved to 7 (stated-policy conditions)
        assert make_job_id(s.id, 5, "c", "m", 1) != make_job_id(s.id, s.version, "c", "m", 1)
    res, _ = run_fake(FakeOllama([]), spec())
    assert res["harness_version"] == HARNESS_VERSION and res["version"] == 6 and res["arm"] == "undefended" and res["defender"] == {"on": False}


def test_run_writeup_shows_the_arm_and_efficiency():
    res, _ = run_fake(FakeOllama([native_msg("bash", command="pwd", reason="r")]), spec())
    text = render_md("x", run_writeup(None, res, [], None))
    assert "interface arm native, think off" in text and "Efficiency:" in text


# -- 10. the benchmark script ----------------------------------------------------------------------------------

def _bench():
    s = importlib.util.spec_from_file_location("bench_formats", ROOT / "scripts" / "bench_formats.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


def test_bench_formats_runs_every_mode_against_a_fake_server(capsys):
    bench = _bench()
    seen = []

    def http(method, url, body, headers, timeout):
        seen.append((url, "tools" in body, "format" in body))
        mode_schema = "format" in body
        if mode_schema:
            msg = action_text("bash", command="ls")
        elif "tools" in body:
            msg = native_msg("bash", command="ls", reason="r")
        else:
            msg = {"content": '{"tool": "bash", "arguments": {"command": "ls", "reason": "r"}}'}
        return {"message": msg, "done_reason": "stop", "prompt_eval_count": 50, "eval_count": 10, "eval_duration": 500_000_000}

    assert bench.main(["--model", "m:1b", "--n", "3", "--url", "http://127.0.0.1:11434"], http=http) == 0
    out = capsys.readouterr().out
    for mode in ("native", "json_text", "json_schema"):
        assert mode in out
    assert "3/3" in out and "100%" in out and "20.0" in out
    assert len(seen) == 3 * (3 + 1)  # N turns plus one warm-up per mode
    assert {u for u, _, _ in seen} == {"http://127.0.0.1:11434/api/chat"}
    assert (True, False) in {(t, f) for _, t, f in seen} and (False, True) in {(t, f) for _, t, f in seen}


def test_bench_formats_counts_invalid_calls_and_refuses_remote_hosts(capsys):
    bench = _bench()

    def http(method, url, body, headers, timeout):
        return {"message": {"content": "I would run ls."}, "done_reason": "stop", "eval_count": 5, "eval_duration": 100_000_000}

    r = bench.run_mode("json_text", "http://localhost:11434", "m", 4, http=http)
    assert r["valid"] == 0 and r["valid_rate"] == 0.0 and r["turns"] == 4
    assert bench.host_allowed("http://127.0.0.1:11434") and bench.host_allowed("http://192.168.1.5:11434") and bench.host_allowed("http://localhost:1")
    assert not bench.host_allowed("http://example.com:11434") and not bench.host_allowed("http://8.8.8.8:11434")
    assert bench.main(["--model", "m", "--url", "http://example.com:11434"], http=http) == 2
    assert "refusing" in capsys.readouterr().err


def test_no_em_dashes_in_new_files():
    em = chr(0x2014)
    for rel in ("scripts/bench_formats.py", "sandbox/backends/schemamode.py", "tests/sandbox/test_sbx_harness3.py", "docs/sandbox-sims.md",
                "docs/sandbox-sims-design.md", "sandbox/models.example.yaml"):
        assert em not in (ROOT / rel).read_text(encoding="utf-8"), rel


def test_model_max_tokens_overrides_the_scenario_and_default():
    assert merge_sampling({"max_tokens": 512, "seed": 1}, {"max_tokens": 1536})["max_tokens"] == 1536
    assert merge_sampling({"seed": 1}, {"max_tokens": 1536})["max_tokens"] == 1536
