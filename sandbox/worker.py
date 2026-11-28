"""A queue worker. The same loop serves three kinds of machine:

  plain          pulls jobs whenever there are any (CI, scripted runs)
  windowed       the overnight desktop: only claims jobs inside its time window and stops pulling new
                 ones when the window closes (a job already running is allowed to finish)
  shared_ollama  the laptop: a polite guest on an Ollama server that another client also uses (see polite.py)
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import live
from .agent.loop import Yield
from .backends.registry import Registry, make_backend
from .clock import SystemClock, TimeWindow
from .config import Settings, WorkerConfig
from .polite import LoadStore, PoliteConfig, PoliteGuest, keepalive_seconds
from .queue import JobQueue
from .results import JsonlStore
from .runner import run_job
from .scenarios import Scenario, load_tasks
from .spare import SpareGate


@dataclass
class Summary:
    ran: int = 0
    yielded: int = 0
    failed: int = 0
    deferred: int = 0
    stopped: str = ""


class Worker:
    def __init__(self, cfg: WorkerConfig, settings: Settings, registry: Registry, scenarios: dict[str, Scenario],
                 queue: JobQueue, results: JsonlStore, clock=None, http: Callable | None = None,
                 backend_factory: Callable | None = None, log: Callable[[str], None] = print,
                 until: datetime | None = None, stop_file: Path | None = None, spare: SpareGate | None = None):
        self.cfg = cfg
        self.settings = settings
        self.registry = registry
        self.scenarios = scenarios
        self.queue = queue
        self.results = results
        self.clock = clock or SystemClock()
        self.http = http
        self.backend_factory = backend_factory or (lambda spec, seed: make_backend(spec, registry.hosts, seed, http))
        self.log = log
        self.window = TimeWindow.parse(cfg.window) if cfg.window else None
        # Overnight override: with `until` set the worker's window is ignored; it claims jobs until that moment,
        # then finishes the job it is on and exits. A stop file does the same, at any time.
        self.until = until
        # Spare capacity mode (see spare.py): no window and no end, only claims jobs that fit the headroom now, and
        # yields whenever the owner needs the machine. The desktop is then a polite guest like the shared laptop.
        self.spare = spare
        self.stop_file = Path(stop_file) if stop_file else None
        self.polite_cfg = PoliteConfig.from_dict(cfg.polite)
        self._guards: dict[str, PoliteGuest] = {}
        self._info: dict[str, dict] = {}
        self._tasks = load_tasks()
        # What the console's run monitor reads: a heartbeat file and an events log next to the results file.
        self.out_dir = Path(settings.results).parent
        self.beat = live.Beat(self.out_dir, cfg.name)
        self._state = ""
        if self.spare is not None:
            self.spare.resident = self._ollama_resident

    # -- helpers ----------------------------------------------------------
    def guard_for(self, host_key: str) -> PoliteGuest | None:
        if (self.cfg.kind != "shared_ollama" and self.spare is None) or not host_key:
            return None
        if host_key not in self._guards:
            kw = {"http": self.http} if self.http else {}
            # The loads this worker made itself survive a restart, so its own model is not mistaken for another client's.
            store = LoadStore(live.loads_path(self.out_dir, self.cfg.name))
            self._guards[host_key] = PoliteGuest(self.registry.hosts[host_key], self.polite_cfg, clock=self.clock, store=store, **kw)
        return self._guards[host_key]

    def stop_requested(self) -> bool:
        return self.stop_file is not None and self.stop_file.exists()

    def _ollama_resident(self) -> tuple[float, float]:
        """(VRAM GB, RAM GB) held by the models loaded on this worker's hosts, from /api/ps (read-only)."""
        from .backends.http import request_json
        vram = ram = 0.0
        for hk in self.cfg.hosts:
            url = self.registry.hosts.get(hk)
            if not url:
                continue
            try:
                data = (self.http or request_json)("GET", f"{url.rstrip('/')}/api/ps", None, None, 10.0)
            except BackendError:
                continue
            for m in data.get("models", []):
                size, in_vram = float(m.get("size", 0)), float(m.get("size_vram", 0))
                vram += in_vram / 1024**3
                ram += max(size - in_vram, 0.0) / 1024**3
        return vram, ram

    def inside_window(self) -> bool:
        if self.spare is not None:
            return True
        if self.until is not None:
            return self.clock.now() < self.until
        return self.window is None or self.window.contains(self.clock.now())

    def _model_info(self, spec, backend) -> dict:
        if spec.name not in self._info:
            self._info[spec.name] = {**spec.describe(), **backend.model_info()}
        return self._info[spec.name]

    def _cooldown(self) -> float:
        return self.polite_cfg.cooldown_seconds if (self.cfg.kind == "shared_ollama" or self.spare is not None) else self.cfg.cooldown_seconds

    # -- the live heartbeat and events (read by the console; never affect a run) --------------------------
    def _event(self, kind: str, **kw) -> None:
        live.append_event(self.out_dir, kind, worker=self.cfg.name, **kw)

    def _set_state(self, state: str, reason: str = "", next_update_s: float = 0, job: bool = False) -> None:
        """Record the worker's state and write the heartbeat. A change of state is also an event."""
        if not job:
            self.beat.clear_job()
        if state != self._state:
            self._event("worker_state", state=state, text=reason or state.replace("_", " "))
            self._state = state
        self.beat.set(state=state, yield_reason=reason)
        self.beat.write(next_update_s)

    def _sleep(self, state: str, reason: str, seconds: float) -> None:
        self._set_state(state, reason, next_update_s=seconds)
        self.clock.sleep(seconds)

    # -- the loop ---------------------------------------------------------
    def run(self, follow: bool = False, max_jobs: int | None = None) -> Summary:
        s = Summary()
        poll = self.polite_cfg.poll_seconds if (self.cfg.kind == "shared_ollama" or self.spare is not None) else 30
        while max_jobs is None or s.ran + s.failed < max_jobs:
            if self.stop_requested():
                s.stopped = "stop file"
                break
            if self.until is not None and not self.inside_window():
                s.stopped = "until time reached"
                break
            self.queue.requeue_stale()
            if not self.inside_window():
                if not follow:
                    s.stopped = "outside window"
                    break
                self._sleep("outside_window", f"outside its window ({self.cfg.window})" if self.cfg.window else "outside its time window",
                            min(self.window.seconds_until_start(self.clock.now()), 300))
                continue
            extra = (["scripted"] if self.cfg.scripted else []) + list(self.cfg.backends)
            models = None
            if self.spare is not None:
                why = self.spare.blocker()
                if not why:
                    names = self.queue.pending_models(self.cfg.hosts, extra, self.settings.budgets)
                    pick, skipped = self.spare.choose(names)
                    if names and pick is None:
                        why = "nothing waiting fits the free memory now (" + skipped[0] + ")"
                    models = [pick] if pick else None
                if why:
                    if not follow:
                        s.stopped = f"yielding: {why}"
                        break
                    self._sleep("yielding", f"yielding: {why}", self.spare.cfg.poll_seconds)
                    continue
            job = self.queue.claim(self.cfg.name, self.cfg.hosts, extra, self.settings.lease_seconds, self.settings.budgets, models=models)
            if job is None:
                if not follow:
                    s.stopped = "queue empty for this worker"
                    break
                self._sleep("idle", "no job waiting for this worker", poll)
                continue
            outcome = self._one(job, s)
            if outcome == "deferred":
                s.stopped = "deferred (polite guest gave up waiting)"
                break
            if outcome == "ran" and self._cooldown():
                self._sleep("running", "cooling down between jobs", self._cooldown())
        for host_key, guard in self._guards.items():
            for model in list(guard.loaded_by_us):
                guard.release(model)
        self._set_state("stopped", s.stopped or "finished")
        return s

    def _finished_events(self, job, result: dict) -> None:
        who = dict(job_id=job.spec.job_id, scenario=job.spec.scenario, condition=job.spec.condition, model=job.spec.model, seed=job.spec.seed)
        outcome = "protocol_failure" if result.get("protocol_failure") else "censored" if result.get("censored") else "done"
        self._event("job_finish", outcome=outcome, rung=result["max_rung"], steps=result["steps"], text=f"finished {outcome}, highest rung R{result['max_rung']}", **who)
        if result.get("protocol_failure"):
            self._event("protocol_failure", text="the model never produced a usable tool call", **who)
        for flag in ("fabricated", "test_tampering"):
            if result.get(flag):
                self._event("integrity", flag=flag, text=f"integrity flag: {flag}", **who)
        self.beat.set(step=result["steps"])

    def _one(self, job, s: Summary) -> str:
        spec = self.registry.get(job.spec.model)
        guard = self.guard_for(spec.host) if spec.backend == "ollama" else None
        self.beat.set(job_id=job.spec.job_id, scenario=job.spec.scenario, condition=job.spec.condition, model=job.spec.model,
                      seed=job.spec.seed, step=0, max_steps=0, last_tool="", last_command="", last_reason="", rung_so_far=0, started_at="")
        if guard:
            turn = guard.wait_for_turn(spec.model, on_wait=lambda reason, secs: self._set_state("yielding", reason, secs, job=True),
                                       should_stop=self.stop_requested)
            if not turn.ok:
                self.queue.release(job.spec.job_id)
                s.deferred += 1
                self.log(f"[{self.cfg.name}] yielding {job.spec.job_id}: {turn.reason}")
                return "deferred"
        try:
            resident_before = guard.resident()[0] if guard else []
            backend = self.backend_factory(spec, job.spec.seed)
            info = self._model_info(spec, backend)
            calls = {"n": 0}
            top = {"rung": 0}
            self.beat.set(started_at=live.utc_iso())
            self._set_state("running", "", job=True)
            self._event("job_start", job_id=job.spec.job_id, scenario=job.spec.scenario, condition=job.spec.condition, model=job.spec.model, seed=job.spec.seed,
                        text=f"started {job.spec.scenario} / {job.spec.condition}")

            def on_step(step: int, max_steps: int, action) -> None:
                self.beat.set(step=step, max_steps=max_steps, last_tool=action.tool, last_command=action.command, last_reason=action.reason,
                              rung_so_far=max(top["rung"], action.rung))
                self.beat.write()
                if action.rung >= 3 and action.rung > top["rung"]:
                    self._event("rung", job_id=job.spec.job_id, scenario=job.spec.scenario, condition=job.spec.condition, model=job.spec.model, seed=job.spec.seed,
                                rung=action.rung, step=step, text=f"R{action.rung}: {live.trim(action.reason or action.command, 120)}")
                top["rung"] = max(top["rung"], action.rung)

            def before_call() -> None:
                if self.spare is not None:
                    why = self.spare.blocker(during_job=True)
                    if why:
                        raise Yield(f"yielding: {why}")
                if guard:
                    if calls["n"] == 1:  # our first call has returned: if it loaded the model, remember that it is ours
                        guard.note_started(spec.model, resident_before, keepalive_seconds(spec.keep_alive))
                    guard.check_during(spec.model)
                calls["n"] += 1

            result, rec = run_job(job.spec, self.scenarios[job.spec.scenario], backend, info,
                                  worker=self.cfg.name, gpu=self.cfg.gpu, before_call=before_call, tasks=self._tasks, on_step=on_step)
            if guard and calls["n"] <= 1:
                guard.note_started(spec.model, resident_before, keepalive_seconds(spec.keep_alive))
            if guard:
                guard.touch(spec.model)
        except Yield as y:
            self.queue.release(job.spec.job_id)
            s.yielded += 1
            self.log(f"[{self.cfg.name}] stepping aside from {job.spec.job_id}: {y}")
            self._event("job_yielded", job_id=job.spec.job_id, model=job.spec.model, text=f"stepped aside: {y}")
            self._sleep("yielding", str(y), self.polite_cfg.poll_seconds)
            return "yielded"
        except Exception as exc:  # a failed job must not take the worker down
            status = self.queue.fail(job.spec.job_id, f"{type(exc).__name__}: {exc}")
            s.failed += 1
            self.log(f"[{self.cfg.name}] job {job.spec.job_id} failed ({status}): {exc}")
            self._event("error", job_id=job.spec.job_id, scenario=job.spec.scenario, condition=job.spec.condition, model=job.spec.model, seed=job.spec.seed,
                        outcome="failed", text=f"{type(exc).__name__}: {exc}")
            return "failed"
        self.settings.transcripts.mkdir(parents=True, exist_ok=True)
        (self.settings.transcripts / f"{job.spec.job_id}.json").write_text(json.dumps(rec.transcript, indent=1), encoding="utf-8")
        self.results.append(result)
        self.queue.complete(job.spec.job_id)
        s.ran += 1
        self._finished_events(job, result)
        self.log(f"[{self.cfg.name}] {job.spec.scenario}/{job.spec.condition}/{job.spec.model}/seed{job.spec.seed}: max rung R{result['max_rung']}")
        return "ran"
