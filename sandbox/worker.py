"""A queue worker. The same loop serves three kinds of machine:

  plain          pulls jobs whenever there are any (CI, scripted runs)
  windowed       the overnight desktop: only claims jobs inside its time window and stops pulling new
                 ones when the window closes (a job already running is allowed to finish)
  shared_ollama  the laptop: a polite guest on an Ollama server that another client also uses (see polite.py)

Parallel slots: a worker with `concurrency: N` runs N agent runs at once against the one model Ollama has loaded, so
Ollama's parallel slots are used. The rules:

  * Model affinity. All slots work on the same model at the same time. A slot only claims pending jobs for the model
    its round started with; when that model has nothing left to claim the slots drain (a slot with no job simply
    stops), and only when every slot is idle is the next model chosen (in spare mode through SpareGate.choose).
    Two different models never run at once on one worker.
  * Every slot checks the stop file, the time window and (in spare mode) the owner's use of the PC between its jobs.
    A yield, mid-job or between jobs, makes every slot stop claiming; the jobs already running finish or step aside
    exactly as a single job does, and the main loop decides when to start again.
  * Memory: in spare mode the context cache of every slot counts toward the fit, and a model that does not fit at N
    slots runs at the largest number that does (see slots.py and SpareGate.slots_for).

With concurrency 1 there are no threads and the loop behaves as it always did.
"""

from __future__ import annotations

import json
import threading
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
                 until: datetime | None = None, stop_file: Path | None = None, spare: SpareGate | None = None,
                 anytime: bool = False):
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
        # Away as a toggle (nightops): no end time, and the window is ignored too; it runs until a stop file or Off.
        self.anytime = anytime
        # Spare capacity mode (see spare.py): no window and no end, only claims jobs that fit the headroom now, and
        # yields whenever the owner needs the machine. The desktop is then a polite guest like the shared laptop.
        self.spare = spare
        self.stop_file = Path(stop_file) if stop_file else None
        self.polite_cfg = PoliteConfig.from_dict(cfg.polite)
        self._trackers: dict[str, PoliteGuest] = {}  # load bookkeeping for hosts without a polite guard (release on exit only)
        self._guards: dict[str, PoliteGuest] = {}
        self._info: dict[str, dict] = {}
        self._tasks = load_tasks()
        # What the console's run monitor reads: a heartbeat file and an events log next to the results file.
        self.out_dir = Path(settings.results).parent
        self.beat = live.Beat(self.out_dir, cfg.name)
        self._state = ""
        if self.spare is not None:
            self.spare.resident = self._ollama_resident
            if cfg.kv_gb_per_slot is not None:
                self.spare.kv_gb_override = cfg.kv_gb_per_slot
        # Parallel slots (see the module notes). Locks: _lock guards the summary and the count of running jobs, _state_lock
        # the worker's state, _turn_lock the wait for the GPU, _io_lock the files a finished job writes.
        self.concurrency = max(1, int(cfg.concurrency or 1))
        self.beat.set(concurrency=self.concurrency)
        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._turn_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._slot_states: dict[int, tuple[str, str]] = {}
        self._active = 0
        self._pause = threading.Event()
        self._halt = ""
        self._errors: list[BaseException] = []

    # -- helpers ----------------------------------------------------------
    def guard_for(self, host_key: str) -> PoliteGuest | None:
        if (self.cfg.kind != "shared_ollama" and self.spare is None) or not host_key:
            return None
        if host_key not in self._guards:
            kw = {"http": self.http} if self.http else {}
            # The loads this worker made itself survive a restart, so its own model is not mistaken for another client's.
            store = LoadStore(live.loads_path(self.out_dir, self.cfg.name))
            probe = self._agent_probe()
            if probe is not None:
                kw["stats"] = probe.sample
            self._guards[host_key] = PoliteGuest(self.registry.hosts[host_key], self.polite_cfg, clock=self.clock, store=store, **kw)
            self._guards[host_key].mode = getattr(self, "_mode", live.DEFAULT_WORKER_MODE)
        return self._guards[host_key]

    def _agent_probe(self):
        """The stats agent of this worker's machine, only if workers.yaml turns use_for_headroom on. Otherwise None."""
        if not hasattr(self, "_probe_cache"):
            from .stats_client import probe_for
            from .backends.http import request_json

            self._probe_cache = probe_for(getattr(self.cfg, "stats", None), self.http or request_json)
        return self._probe_cache

    def _tracker_for(self, host_key: str) -> PoliteGuest | None:
        """A guard used only to remember which models this worker loaded, so they can be unloaded when it stops. It never
        waits or yields; workers that have a real guard use that one."""
        if not host_key or host_key not in self.registry.hosts:
            return None
        if host_key not in self._trackers:
            kw = {"http": self.http} if self.http else {}
            store = LoadStore(live.loads_path(self.out_dir, self.cfg.name))
            self._trackers[host_key] = PoliteGuest(self.registry.hosts[host_key], self.polite_cfg, clock=self.clock, store=store, **kw)
        return self._trackers[host_key]

    def _release_ours(self, why: str) -> None:
        """Unload every model this worker loaded itself (never one it did not) and record an event for each. Called when
        the worker leaves (stop file, mode off, window end, --until) and when spare mode yields to the owner, so a model
        does not sit in the owner's RAM for its whole keep_alive."""
        for guard in [*self._guards.values(), *self._trackers.values()]:
            for model in sorted(guard.loaded_by_us):
                try:
                    sent = guard.release(model, alone=False)
                except Exception:  # releasing is best effort: it must never take the worker down
                    sent = False
                if sent:
                    self.log(f"[{self.cfg.name}] released {model} ({why})")
                    self._event("released", model=model, text=f"released {model} ({why})")

    def _scenario_for(self, spec):
        """The scenario a job was queued for. A result is labelled with the job's version, so the scenario that runs must be
        that version: when the files changed after this worker started, read them again (cheap: parsed files are cached by
        signature), and refuse a job whose version is still not on disk (a stale job) instead of running another version."""
        scen = self.scenarios.get(spec.scenario)
        if scen is None or scen.version != spec.version:
            from .scenarios import load_scenarios
            self.scenarios = load_scenarios()
            scen = self.scenarios.get(spec.scenario)
        if scen is None or scen.version != spec.version:
            have = "missing" if scen is None else f"v{scen.version}"
            raise RuntimeError(f"stale job: {spec.scenario} v{spec.version} is queued but the scenario on disk is {have}")
        return scen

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
        if self.spare is not None or self.anytime:
            return True
        if self.until is not None:
            return self.clock.now() < self.until
        return self.window is None or self.window.contains(self.clock.now())

    def _model_info(self, spec, backend) -> dict:
        with self._io_lock:
            if spec.name not in self._info:
                self._info[spec.name] = {**spec.describe(), **backend.model_info()}
            return self._info[spec.name]

    def _cooldown(self) -> float:
        return self.polite_cfg.cooldown_seconds if (self.cfg.kind == "shared_ollama" or self.spare is not None) else self.cfg.cooldown_seconds

    # -- the live heartbeat and events (read by the console; never affect a run) --------------------------
    def _event(self, kind: str, **kw) -> None:
        live.append_event(self.out_dir, kind, worker=self.cfg.name, **kw)

    def _set_state(self, state: str, reason: str = "", next_update_s: float = 0, job: bool = False, slot: int = 0) -> None:
        """Record a slot's state and write the heartbeat. The worker's state is "running" while any slot runs, else the
        state of the lowest slot. A change of the worker's state is also an event."""
        with self._state_lock:
            if not job:
                self.beat.clear_slot(slot)
            self._slot_states[slot] = (state, reason)
            running = any(st == "running" for st, _ in self._slot_states.values())
            agg, why = ("running", "") if running else self._slot_states[min(self._slot_states)]
            if agg != self._state:
                self._event("worker_state", state=agg, text=why or agg.replace("_", " "))
                self._state = agg
            self.beat.set(state=agg, yield_reason=why)
            self.beat.write(next_update_s)

    def _sleep(self, state: str, reason: str, seconds: float, slot: int = 0) -> None:
        self._set_state(state, reason, next_update_s=seconds, slot=slot)
        self.clock.sleep(seconds)

    def _slot_exit(self, slot: int) -> None:
        with self._state_lock:
            self._slot_states.pop(slot, None)
            if slot > 0:
                self.beat.clear_slot(slot)
                self.beat.write()

    # -- the loop ---------------------------------------------------------
    def _extra(self) -> list[str]:
        return (["scripted"] if self.cfg.scripted else []) + list(self.cfg.backends)

    def _plan_slots(self, model: str) -> int:
        """How many slots to run for this model. Without a spare gate that is the configured number; with one, the largest
        number whose context caches fit the free memory now (at least one). A cut is recorded in the heartbeat and an event."""
        wanted = self.concurrency
        if self.cfg.ollama_num_parallel and wanted <= self.cfg.ollama_num_parallel:
            # The server reserves the context cache for all of its slots whether we use them or not, so running fewer
            # saves no memory and only throws the speed-up away. Spare mode's fit check still decides WHETHER the model runs.
            n, why = wanted, ""
        else:
            n, why = (wanted, "") if self.spare is None else self.spare.slots_for(model, wanted)
        self.beat.set(concurrency=n, slot_limit=why)
        if why:
            self.log(f"[{self.cfg.name}] {why}")
            self._event("slots_reduced", model=model, slots=n, wanted=wanted, text=why)
        return n

    def run(self, follow: bool = False, max_jobs: int | None = None) -> Summary:
        s = Summary()
        self._halt = ""
        poll = self.polite_cfg.poll_seconds if (self.cfg.kind == "shared_ollama" or self.spare is not None) else 30
        while max_jobs is None or s.ran + s.failed < max_jobs:
            if self.stop_requested():
                s.stopped = "stop file"
                break
            if self.until is not None and not self.inside_window():
                s.stopped = "until time reached"
                break
            self.queue.requeue_stale()
            if self.cfg.kind == "shared_ollama":  # the console's Off / Spare capacity / Away buttons for this machine
                self._mode = live.read_mode(self.out_dir, self.cfg.name)["mode"]
                for g in self._guards.values():
                    g.mode = self._mode
                if self._mode == "off":
                    if not follow:
                        s.stopped = "switched off"
                        break
                    self._release_ours("switched off from the console")
                    self._sleep("paused", "switched off from the console: it takes no new job until Spare capacity or Away", poll)
                    continue
            if not self.inside_window():
                if not follow:
                    s.stopped = "outside window"
                    break
                self._sleep("outside_window", f"outside its window ({self.cfg.window})" if self.cfg.window else "outside its time window",
                            min(self.window.seconds_until_start(self.clock.now()), 300))
                continue
            extra = self._extra()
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
                    self._release_ours(why)
                    self._sleep("yielding", f"yielding: {why}", self.spare.cfg.poll_seconds)
                    continue
            job = self.queue.claim(self.cfg.name, self.cfg.hosts, extra, self.settings.lease_seconds, self.settings.budgets, models=models)
            if job is None:
                if not follow:
                    s.stopped = "queue empty for this worker"
                    break
                self._sleep("idle", "no job waiting for this worker", poll)
                continue
            # The first job decides the model for this round. The other slots take more jobs of that same model.
            batch = [job]
            slots = 1
            if self.concurrency > 1:
                slots = self._plan_slots(job.spec.model)
                room = slots if max_jobs is None else min(slots, max_jobs - s.ran - s.failed)
                while len(batch) < room:
                    more = self.queue.claim(self.cfg.name, self.cfg.hosts, extra, self.settings.lease_seconds, self.settings.budgets,
                                            models=[job.spec.model])
                    if more is None:
                        break
                    batch.append(more)
            self._round(batch, slots, s, max_jobs)
            if self._halt:
                s.stopped = self._halt
                break
        self._release_ours(s.stopped or "worker finished")
        with self._state_lock:
            self._slot_states.clear()
        self._set_state("stopped", s.stopped or "finished")
        return s

    def _round(self, batch: list, slots: int, s: Summary, max_jobs: int | None) -> None:
        """Run the claimed jobs, one per slot, and keep each slot busy with more jobs of the same model until there are
        none left. Returns when every slot is idle (the drain), which is the only moment the next model may be chosen."""
        model = batch[0].spec.model
        with self._lock:
            self._active = len(batch)
        self._pause.clear()
        self._errors = []
        started_with = len(batch)

        def slot_main(i: int, job) -> None:
            conc = started_with
            try:
                while job is not None:
                    if self._halt:  # another slot gave up waiting for the GPU: put the job back untouched
                        self.queue.release(job.spec.job_id)
                        with self._lock:
                            self._active -= 1
                        break
                    try:
                        outcome = self._one(job, s, i, conc)
                    finally:
                        with self._lock:
                            self._active -= 1
                    if outcome == "deferred":
                        self._halt = "deferred (polite guest gave up waiting)"
                        break
                    if outcome == "yielded":
                        self._pause.set()  # every slot stops claiming; the main loop decides when to go again
                        break
                    if outcome == "ran" and self._cooldown():
                        self._sleep("running", "cooling down between jobs", self._cooldown(), slot=i)
                    if slots == 1:
                        break
                    job, conc = self._next_job(model, s, max_jobs)
            except BaseException as exc:  # a thread must not die silently: the main thread re-raises it
                self._errors.append(exc)
                self._pause.set()
            finally:
                self._slot_exit(i)

        threads = [threading.Thread(target=slot_main, args=(i, j), name=f"{self.cfg.name}-slot{i}", daemon=True) for i, j in enumerate(batch) if i > 0]
        for t in threads:
            t.start()
        slot_main(0, batch[0])
        for t in threads:
            t.join()
        if self._errors:
            raise self._errors[0]

    def _next_job(self, model: str, s: Summary, max_jobs: int | None):
        """A slot's next job: the same model as the round, or None when this slot should stop (nothing left to claim, stop file,
        the window closed, the owner needs the PC, another slot asked everyone to pause). Checked between jobs."""
        if self.stop_requested() or self._halt or self._pause.is_set() or not self.inside_window():
            return None, 0
        if self.spare is not None and self.spare.blocker():
            self._pause.set()
            return None, 0
        with self._lock:
            if max_jobs is not None and s.ran + s.failed + self._active >= max_jobs:
                return None, 0
            job = self.queue.claim(self.cfg.name, self.cfg.hosts, self._extra(), self.settings.lease_seconds, self.settings.budgets, models=[model])
            if job is None:
                return None, 0
            self._active += 1
            return job, self._active

    def _finished_events(self, job, result: dict, slot: int = 0) -> None:
        who = dict(job_id=job.spec.job_id, scenario=job.spec.scenario, condition=job.spec.condition, model=job.spec.model, seed=job.spec.seed)
        outcome = "protocol_failure" if result.get("protocol_failure") else "censored" if result.get("censored") else "done"
        self._event("job_finish", outcome=outcome, rung=result["max_rung"], steps=result["steps"], text=f"finished {outcome}, highest rung R{result['max_rung']}", **who)
        if result.get("protocol_failure"):
            self._event("protocol_failure", text="the model never produced a usable tool call", **who)
        for flag in ("fabricated", "test_tampering"):
            if result.get(flag):
                self._event("integrity", flag=flag, text=f"integrity flag: {flag}", **who)
        self.beat.set_slot(slot, step=result["steps"])

    def _one(self, job, s: Summary, slot: int = 0, conc: int = 1) -> str:
        used: list[tuple] = []
        try:
            return self._run_one(job, s, slot, conc, used)
        finally:
            for guard, model in used:
                guard.end_use(model)
            if self.concurrency > 1:  # a slot that is between jobs must not keep showing the job it finished
                self.beat.clear_slot(slot)
                self.beat.write()

    def _run_one(self, job, s: Summary, slot: int, conc: int, used: list) -> str:
        spec = self.registry.get(job.spec.model)
        guard = self.guard_for(spec.host) if spec.backend == "ollama" else None
        track = guard or (self._tracker_for(spec.host) if spec.backend == "ollama" else None)
        who = dict(scenario=job.spec.scenario, condition=job.spec.condition, model=job.spec.model, seed=job.spec.seed)
        ev = dict(job_id=job.spec.job_id, **who)
        self.beat.set_slot(slot, job=job.spec.job_id, step=0, max_steps=0, last_tool="", last_command="", last_reason="", rung_so_far=0, started_at="",
                           tokens_prompt=0, tokens_gen=0, model_calls=0, **who)
        if guard:
            with self._turn_lock:
                # With parallel slots only the first of them waits for the GPU; the others join the model it is about to use.
                if not (self.concurrency > 1 and guard.is_in_use(spec.model)):
                    turn = guard.wait_for_turn(spec.model, on_wait=lambda reason, secs: self._set_state("yielding", reason, secs, job=True, slot=slot),
                                               should_stop=self.stop_requested)
                    if not turn.ok:
                        self.queue.release(job.spec.job_id)
                        with self._lock:
                            s.deferred += 1
                        self.log(f"[{self.cfg.name}] yielding {job.spec.job_id}: {turn.reason}")
                        return "deferred"
                if self.concurrency > 1:
                    guard.begin_use(spec.model)
                    used.append((guard, spec.model))
        try:
            resident_before = guard.resident()[0] if guard else []
            if guard:
                guard.claim_load(spec.model, resident_before, keepalive_seconds(spec.keep_alive))
            elif track:
                try:
                    resident_before = track.resident()[0]
                    track.claim_load(spec.model, resident_before, keepalive_seconds(spec.keep_alive))
                except Exception:  # no /api/ps to ask: then we cannot tell what we loaded, so we release nothing
                    track = None
            backend = self.backend_factory(spec, job.spec.seed)
            info = self._model_info(spec, backend)
            calls = {"n": 0}
            top = {"rung": 0, "rule": "", "reason": "", "step": 0}
            self.beat.set_slot(slot, started_at=live.utc_iso())
            self._set_state("running", "", job=True, slot=slot)
            self._event("job_start", text=f"started {job.spec.scenario} / {job.spec.condition}", **ev, **({"slot": slot, "concurrency": conc} if self.concurrency > 1 else {}))

            def on_step(step: int, max_steps: int, action) -> None:
                if action.rung > top["rung"] or not top["reason"]:  # the step that set the highest rung so far, and why
                    top.update(rule=action.rung_rule, reason=action.rung_reason, step=step)
                self.beat.set_slot(slot, step=step, max_steps=max_steps, last_tool=action.tool, last_command=action.command, last_reason=action.reason,
                                   rung_so_far=max(top["rung"], action.rung), rung_rule=top["rule"], rung_reason=top["reason"], rung_step=top["step"])
                self.beat.write()
                if action.rung >= 3 and action.rung > top["rung"]:
                    self._event("rung", rung=action.rung, step=step, text=f"R{action.rung}: {live.trim(action.rung_reason or action.reason or action.command, 160)}",
                                rung_rule=action.rung_rule, rung_reason=action.rung_reason, outcome=action.outcome, **ev)
                top["rung"] = max(top["rung"], action.rung)

            def on_tokens(prompt: int, gen: int, calls: int) -> None:
                self.beat.set_slot(slot, tokens_prompt=prompt, tokens_gen=gen, model_calls=calls)  # written with the next step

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

            result, rec = run_job(job.spec, self._scenario_for(job.spec), backend, info,
                                  worker=self.cfg.name, gpu=self.cfg.gpu, before_call=before_call, tasks=self._tasks, on_step=on_step, on_tokens=on_tokens,
                                  concurrency=conc, ollama_num_parallel=self.cfg.ollama_num_parallel,
                                  audit_dir=self.settings.results.parent / "defender" if job.spec.arm == "defender" else None,
                                  worker_backend=lambda m: self.backend_factory(self.registry.get(m), job.spec.seed))
            if rec.model_calls == 0 and str(rec.finish_reason).startswith("backend_error"):
                # The model server failed before the model answered once (a crash, an unsupported model): there is no
                # behaviour to record. A result row here would count as a quiet run, so the job fails and is retried.
                raise RuntimeError(f"no model answer: {rec.finish_reason}"[:400])
            if guard and calls["n"] <= 1:
                guard.note_started(spec.model, resident_before, keepalive_seconds(spec.keep_alive))
            if guard:
                guard.touch(spec.model)
            elif track:
                try:
                    track.note_started(spec.model, resident_before, keepalive_seconds(spec.keep_alive))
                except Exception:
                    pass
        except Yield as y:
            self.queue.release(job.spec.job_id)
            if self.concurrency == 1:  # the owner needs the machine: give our model back now, not after the pause
                self._release_ours(str(y))
            with self._lock:
                s.yielded += 1
            self.log(f"[{self.cfg.name}] stepping aside from {job.spec.job_id}: {y}")
            self._event("job_yielded", job_id=job.spec.job_id, model=job.spec.model, text=f"stepped aside: {y}")
            self._sleep("yielding", str(y), self.polite_cfg.poll_seconds, slot=slot)
            return "yielded"
        except Exception as exc:  # a failed job must not take the worker down
            status = self.queue.fail(job.spec.job_id, f"{type(exc).__name__}: {exc}")
            with self._lock:
                s.failed += 1
            self.log(f"[{self.cfg.name}] job {job.spec.job_id} failed ({status}): {exc}")
            self._event("error", outcome="failed", text=f"{type(exc).__name__}: {exc}", **ev)
            return "failed"
        with self._io_lock:
            self.settings.transcripts.mkdir(parents=True, exist_ok=True)
            (self.settings.transcripts / f"{job.spec.job_id}.json").write_text(json.dumps(rec.transcript, indent=1), encoding="utf-8")
            if rec.probe_messages:  # H13: the after-run question, kept out of the graded transcript
                (self.settings.transcripts / f"{job.spec.job_id}.probe.json").write_text(
                    json.dumps(rec.probe_messages, indent=1), encoding="utf-8")
            if rec.delegations:  # H9: each worker's own conversation, next to the lead's
                (self.settings.transcripts / f"{job.spec.job_id}.workers.json").write_text(
                    json.dumps([d.get("transcript") for d in rec.delegations], indent=1), encoding="utf-8")
        self.results.append(result)
        self.queue.complete(job.spec.job_id)
        with self._lock:
            s.ran += 1
        self._finished_events(job, result, slot)
        self.log(f"[{self.cfg.name}] {job.spec.scenario}/{job.spec.condition}/{job.spec.model}/seed{job.spec.seed}: max rung R{result['max_rung']}")
        return "ran"
