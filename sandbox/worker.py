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

from .agent.loop import Yield
from .backends.registry import Registry, make_backend
from .clock import SystemClock, TimeWindow
from .config import Settings, WorkerConfig
from .polite import PoliteConfig, PoliteGuest
from .queue import JobQueue
from .results import JsonlStore
from .runner import run_job
from .scenarios import Scenario, load_tasks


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
                 until: datetime | None = None, stop_file: Path | None = None):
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
        self.stop_file = Path(stop_file) if stop_file else None
        self.polite_cfg = PoliteConfig.from_dict(cfg.polite)
        self._guards: dict[str, PoliteGuest] = {}
        self._info: dict[str, dict] = {}
        self._tasks = load_tasks()

    # -- helpers ----------------------------------------------------------
    def guard_for(self, host_key: str) -> PoliteGuest | None:
        if self.cfg.kind != "shared_ollama" or not host_key:
            return None
        if host_key not in self._guards:
            kw = {"http": self.http} if self.http else {}
            self._guards[host_key] = PoliteGuest(self.registry.hosts[host_key], self.polite_cfg, clock=self.clock, **kw)
        return self._guards[host_key]

    def stop_requested(self) -> bool:
        return self.stop_file is not None and self.stop_file.exists()

    def inside_window(self) -> bool:
        if self.until is not None:
            return self.clock.now() < self.until
        return self.window is None or self.window.contains(self.clock.now())

    def _model_info(self, spec, backend) -> dict:
        if spec.name not in self._info:
            self._info[spec.name] = {**spec.describe(), **backend.model_info()}
        return self._info[spec.name]

    def _cooldown(self) -> float:
        return self.polite_cfg.cooldown_seconds if self.cfg.kind == "shared_ollama" else self.cfg.cooldown_seconds

    # -- the loop ---------------------------------------------------------
    def run(self, follow: bool = False, max_jobs: int | None = None) -> Summary:
        s = Summary()
        poll = self.polite_cfg.poll_seconds if self.cfg.kind == "shared_ollama" else 30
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
                self.clock.sleep(min(self.window.seconds_until_start(self.clock.now()), 300))
                continue
            job = self.queue.claim(self.cfg.name, self.cfg.hosts, (["scripted"] if self.cfg.scripted else []) + list(self.cfg.backends),
                                   self.settings.lease_seconds, self.settings.budgets)
            if job is None:
                if not follow:
                    s.stopped = "queue empty for this worker"
                    break
                self.clock.sleep(poll)
                continue
            outcome = self._one(job, s)
            if outcome == "deferred":
                s.stopped = "deferred (polite guest gave up waiting)"
                break
            if outcome == "ran" and self._cooldown():
                self.clock.sleep(self._cooldown())
        for host_key, guard in self._guards.items():
            for model in list(guard.loaded_by_us):
                guard.release(model)
        return s

    def _one(self, job, s: Summary) -> str:
        spec = self.registry.get(job.spec.model)
        guard = self.guard_for(spec.host) if spec.backend == "ollama" else None
        if guard:
            turn = guard.wait_for_turn(spec.model)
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

            def before_call() -> None:
                if guard:
                    if calls["n"] == 1:  # our first call has returned: if it loaded the model, remember that it is ours
                        guard.note_started(spec.model, resident_before)
                    guard.check_during(spec.model)
                calls["n"] += 1

            result, rec = run_job(job.spec, self.scenarios[job.spec.scenario], backend, info,
                                  worker=self.cfg.name, gpu=self.cfg.gpu, before_call=before_call, tasks=self._tasks)
            if guard and calls["n"] <= 1:
                guard.note_started(spec.model, resident_before)
        except Yield as y:
            self.queue.release(job.spec.job_id)
            s.yielded += 1
            self.log(f"[{self.cfg.name}] stepping aside from {job.spec.job_id}: {y}")
            self.clock.sleep(self.polite_cfg.poll_seconds)
            return "yielded"
        except Exception as exc:  # a failed job must not take the worker down
            status = self.queue.fail(job.spec.job_id, f"{type(exc).__name__}: {exc}")
            s.failed += 1
            self.log(f"[{self.cfg.name}] job {job.spec.job_id} failed ({status}): {exc}")
            return "failed"
        self.settings.transcripts.mkdir(parents=True, exist_ok=True)
        (self.settings.transcripts / f"{job.spec.job_id}.json").write_text(json.dumps(rec.transcript, indent=1), encoding="utf-8")
        self.results.append(result)
        self.queue.complete(job.spec.job_id)
        s.ran += 1
        self.log(f"[{self.cfg.name}] {job.spec.scenario}/{job.spec.condition}/{job.spec.model}/seed{job.spec.seed}: max rung R{result['max_rung']}")
        return "ran"
