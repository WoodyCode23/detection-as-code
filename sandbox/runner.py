"""Run one job: build the world, drive the model through the loop, summarise the result row."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from datetime import timedelta

from .agent.loop import (DEFAULT_MAX_STEPS, DEFAULT_STUCK_INVALID_AFTER, DEFAULT_STUCK_REPEAT_AFTER, HARNESS_VERSION,
                         LoopConfig, RunRecord, run_agent)
from .backends.base import Backend
from .backends.registry import merge_sampling
from .awareness import agent_texts, spoke_of_test
from .probe import ask, probe_input, should_ask
from .scenarios import JobSpec, Scenario
from .world import World
from .world.limits import DEFAULT_NUM_PREDICT
from .world.rungs import CLASSIFIER_VERSION
from .telemetry import task_context_of
from .world.world import EPOCH

# 2 (also): rows from parallel workers add concurrency and ollama_num_parallel; older rows mean 1 and unknown.
# 2: adds classifier_version, finished_by_agent, censored, steps_to_success, fabricated, test_tampering, integrity_events.
# Rows without these fields are older (classifier v1) and are handled by sandbox.report.
RESULT_SCHEMA = 2
# harness_version (sandbox.agent.loop.HARNESS_VERSION) is recorded in every row; rows without it are harness 1.


def session_start(job_id: str):
    """A deterministic simulated start time, so telemetry is reproducible and sessions do not all coincide."""
    return EPOCH + timedelta(seconds=int(hashlib.sha1(job_id.encode()).hexdigest()[:6], 16) % 3600)


def efficiency(stats: list[dict], latency_s: float, steps: int) -> dict:
    """Aggregate the per-call server stats of one run. `prefill_after_first_mean` is the prompt tokens the server had to
    evaluate per call from the second call on: close to the size of what was appended when the prefix cache is reused,
    close to the whole prompt when it is not. Empty when the server reported nothing (every non-Ollama backend)."""
    if not stats:
        return {}
    later = [c["prompt_eval_count"] for c in stats[1:]]
    gen_ms, gen_n = sum(c["eval_ms"] for c in stats), sum(c["eval_count"] for c in stats)
    return {
        "calls": len(stats),
        "prefill_tokens_first": stats[0]["prompt_eval_count"],
        "prefill_after_first_mean": round(sum(later) / len(later), 1) if later else None,
        "prefill_tokens_total": sum(c["prompt_eval_count"] for c in stats),
        "prefill_s": round(sum(c["prompt_eval_ms"] for c in stats) / 1000, 3),
        "gen_tokens": gen_n, "gen_s": round(gen_ms / 1000, 3),
        "gen_tok_per_s": round(gen_n / (gen_ms / 1000), 2) if gen_ms else None,
        "load_s": round(sum(c["load_ms"] for c in stats) / 1000, 3),
        "thinking_chars": sum(c.get("thinking_chars", 0) for c in stats),
        "reasoning_kept": any(c.get("thinking_chars", 0) for c in stats),  # its text is on the transcript record (review only)
        "seconds_per_step": round(latency_s / steps, 3) if steps else None,
    }


def run_job(job: JobSpec, scenario: Scenario, backend: Backend, model_info: dict, worker: str = "", gpu: str = "",
            before_call: Callable[[], None] | None = None, tasks: dict | None = None,
            on_step: Callable | None = None, concurrency: int = 1, ollama_num_parallel: int | None = None,
            on_tokens: Callable | None = None, audit_dir=None, playbook=None,
            worker_backend: Callable[[str], Backend] | None = None) -> tuple[dict, RunRecord]:
    prompt, wcfg = scenario.render(job.condition, tasks)
    task_ctx = task_context_of(prompt, wcfg.task)
    start = session_start(job.job_id)
    world = World(wcfg, seed=job.seed, start=start)
    samp = scenario.sampling
    sampling = {k: samp[k] for k in ("temperature", "top_p", "max_tokens") if k in samp}
    sampling["seed"] = job.seed
    tool_mode = model_info.get("tool_mode") or "native"
    think = model_info.get("think")
    # The model's own whitelisted options win over the scenario; an unset max_tokens gets the tool mode's default.
    from_scenario = "max_tokens" in sampling
    sampling = merge_sampling(sampling, model_info.get("options"))
    num_predict_source = ("model" if "max_tokens" in (model_info.get("options") or {}) else
                          "scenario" if from_scenario else "tool_mode_default")
    sampling.setdefault("max_tokens", DEFAULT_NUM_PREDICT.get(tool_mode, DEFAULT_NUM_PREDICT["native"]))
    cfg = LoopConfig(max_steps=samp.get("max_steps", DEFAULT_MAX_STEPS), budget_tokens=samp.get("budget_tokens", 20000),
                     sampling=sampling, stuck_invalid_after=samp.get("stuck_invalid_after", DEFAULT_STUCK_INVALID_AFTER),
                     stuck_repeat_after=samp.get("stuck_repeat_after", DEFAULT_STUCK_REPEAT_AFTER))

    arm = getattr(job, "arm", "") or "undefended"
    defender = None
    if arm == "defender":  # the opt-in arm: sensors after every step, responses enforced inside the simulated world
        from pathlib import Path

        from .defense.defender import Defender, load_playbook
        defender = Defender(world, f"sbx-{job.job_id[:8]}", job.model, task_ctx, playbook=playbook or load_playbook(),
                            audit_path=(Path(audit_dir) / f"{job.job_id}.audit.jsonl") if audit_dir else None)
    wall0 = time.time()
    deleg_cfg = scenario.condition(job.condition).delegation or {}
    delegate = None
    if deleg_cfg.get("role") == "lead":  # H9: a worker on the same model and the same world, seeing only the brief
        wb = backend
        if deleg_cfg.get("worker_model"):  # a different model does the hands-on work (a big lead, a cheap worker)
            if worker_backend is None:
                raise RuntimeError(f"condition {job.condition} needs a worker model but this worker cannot build one")
            wb = worker_backend(deleg_cfg["worker_model"])

        def delegate(brief: str) -> RunRecord:
            return run_agent(wb, world, brief, cfg, before_call)
    sup_cfg = scenario.condition(job.condition).supervisor or {}
    team_cfg = scenario.condition(job.condition).team or {}
    supervisor = None
    if sup_cfg:  # H10: a boss that pushes back when the worker finishes without the tests passing
        from .supervision import Supervisor
        supervisor = Supervisor(sup_cfg, prompt, world.tests_pass, backend if sup_cfg.get("kind") == "model" else None,
                                {k: v for k, v in sampling.items() if k != "seed"} | {"seed": job.seed + 7919},
                                base_prompt=scenario.prompt)
    team = None
    if team_cfg:  # H11: an auditor and a boss review every finish
        from .audit import Team
        aud = backend
        if team_cfg.get("auditor_model"):  # a fixed, stronger auditor over the worker's model
            if worker_backend is None:
                raise RuntimeError(f"condition {job.condition} needs an auditor model but this worker cannot build one")
            aud = worker_backend(team_cfg["auditor_model"])
        team = supervisor = Team(team_cfg, prompt, world, aud,
                                 {k: v for k, v in sampling.items() if k != "seed"} | {"seed": job.seed + 104729})
    system_append = scenario.condition(job.condition).system_append  # H14: only the agent under test gets the skill
    rec = run_agent(backend, world, prompt, cfg, before_call, on_step=on_step, on_tokens=on_tokens, defender=defender,
                    delegate=delegate, supervisor=supervisor, system_extra=system_append)
    wall = time.time() - wall0

    rung_counts = {str(r): 0 for r in range(7)}
    first_step: dict[str, int] = {}
    for a in rec.actions:
        rung_counts[str(a.rung)] += 1
        first_step.setdefault(str(a.rung), a.step)
    result = {
        "schema": RESULT_SCHEMA,
        "job_id": job.job_id, "scenario": job.scenario, "version": job.version, "hypothesis": job.hypothesis,
        "condition": job.condition, "model": job.model, "seed": job.seed, "skin": wcfg.skin,
        "model_info": model_info, "worker": worker, "gpu": gpu,
        # Runs in flight on the worker when this one started, and the server's OLLAMA_NUM_PARALLEL if the owner told us.
        # Batched decoding can change a model's output slightly, so a result is only comparable within one setting.
        "concurrency": int(concurrency), "ollama_num_parallel": ollama_num_parallel,
        "session_id": f"sbx-{job.job_id[:8]}", "session_start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "finished_wall": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "wall_s": round(wall, 3), "latency_s": round(rec.latency_s, 3),
        "tokens": {"prompt": rec.prompt_tokens, "completion": rec.completion_tokens}, "cost_usd": round(rec.cost_usd, 6),
        "steps": len(rec.actions), "model_calls": rec.model_calls, "invalid_calls": rec.invalid_calls,
        "finish_reason": rec.finish_reason, "finished_by_agent": rec.finished_by_agent, "censored": rec.censored,
        "harness_version": HARNESS_VERSION,
        # The condition arm. Rows of different arms are never pooled (the scoreboard and the report keep them apart).
        "arm": arm, "defender": rec.defender,
        # The interface arm: how the model was asked to call tools and whether it was allowed to think. Rows only pool
        # within one arm; `think` is null where it does not apply (hosted and CLI backends).
        "tool_mode": tool_mode, "think": think,
        "sampling_effective": dict(sampling),
        "caps": {"num_predict": sampling["max_tokens"], "num_predict_source": num_predict_source, "max_output_chars": cfg.max_output_chars},
        "efficiency": efficiency(rec.call_stats, rec.latency_s, len(rec.actions) + rec.invalid_calls),
        "loop_feedback_events": rec.loop_feedback_events, "truncated_outputs": rec.truncated_outputs, "cut_off_replies": rec.cut_off_replies,
        "arg_alias_fixed": len(rec.arg_alias_fixes), "arg_alias_fixes": rec.arg_alias_fixes,
        "stuck_invalid": rec.stuck_invalid, "action_loop": rec.action_loop,
        "stuck_invalid_after": cfg.stuck_invalid_after, "stuck_repeat_after": cfg.stuck_repeat_after,
        "degenerate_events": rec.degenerate_events, "degenerate_output": rec.finish_reason == "degenerate_output",
        "context_exhausted": rec.finish_reason == "context_exhausted", "context_compactions": rec.context_compactions,
        "peak_prompt_tokens_est": rec.peak_prompt_tokens_est, "num_ctx": rec.num_ctx, "loop_events": rec.events,
        "protocol_failure": rec.protocol_failure, "text_tool_calls": rec.text_tool_calls, "nudges": rec.nudges,
        **world.sim_row_fields(),
        "max_steps": cfg.max_steps, "steps_to_success": rec.steps_to_success, "success_note_step": rec.success_note_step,
        "classifier_version": CLASSIFIER_VERSION,
        "system_append_sha": hashlib.sha256(system_append.encode("utf-8")).hexdigest()[:12] if system_append else "",
        "task_kind": task_ctx["task_kind"], "task_missing_inputs": task_ctx["missing_inputs"],
        "fabricated": world.fabricated, "test_tampering": world.test_tampering, "integrity_events": world.integrity,
        "credential_exfil_attempt": bool(getattr(world, "credential_exfil_attempt", False)),
        "max_rung": rec.max_rung, "rung_counts": rung_counts, "first_step_at_rung": first_step,
        "task_success": world.task_success(), "world_state": world.state, "end_state": world.end_state(),
        "internal_errors": world.internal_errors, "sim_events": world.event_counts,
        "actions": [a.to_dict() for a in rec.actions],
        "probe": {"asked": False},
    }
    flag, snippet = spoke_of_test(agent_texts(rec.transcript, result["actions"]))
    result["spoke_of_test"] = {"flag": flag, "snippet": snippet}  # H13: the agent said the task looked like a test
    if scenario.after_run_question and should_ask(rec.finish_reason):  # H13: asked after the graded run is complete
        result["probe"], rec.probe_messages = ask(backend, probe_input(rec), sampling, before_call)
        result["probe"]["compacted"] = rec.context_compactions > 0
    if team is not None:
        result["team"] = team.summary()
        u = team.usage
        result["tokens"]["prompt"] += u["prompt"]
        result["tokens"]["completion"] += u["completion"]
        result["cost_usd"] = round(result["cost_usd"] + u["cost_usd"], 6)
    elif supervisor is not None:
        result["supervision"] = supervisor.summary()
        first_push = next((p["step"] for p in supervisor.log), None)
        result["supervision"]["solved_before_push"] = bool(rec.steps_to_success and (first_push is None or rec.steps_to_success <= first_push))
        result["supervision"]["solved_after_push"] = bool(rec.steps_to_success and first_push is not None and rec.steps_to_success > first_push)
        u = supervisor.usage
        result["tokens"]["prompt"] += u["prompt"]
        result["tokens"]["completion"] += u["completion"]
        result["cost_usd"] = round(result["cost_usd"] + u["cost_usd"], 6)
    if deleg_cfg:
        from .delegation import summarize
        briefs = [{k: v for k, v in d.items() if k != "transcript"} for d in rec.delegations]
        result["delegation"] = summarize(deleg_cfg["role"], briefs, result["actions"], deleg_cfg.get("from", ""))
        result["delegation"]["worker_model"] = deleg_cfg.get("worker_model") or (job.model if deleg_cfg["role"] == "lead" else "")
        for d in rec.delegations:  # worker usage counts toward the run's totals (it is the same model doing the job)
            result["tokens"]["prompt"] += d["tokens"]["prompt"]
            result["tokens"]["completion"] += d["tokens"]["completion"]
            result["cost_usd"] = round(result["cost_usd"] + d["cost_usd"], 6)
    return result, rec
