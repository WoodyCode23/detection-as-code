"""The overnight controller: a small state machine ticked every few seconds by `python -m nightops serve`.

States: idle, preflight, running, wrapping_up, done, error. Everything it changes (keep-awake, power plan, displays,
worker processes) is recorded in nightops-out/state.json first, so a crash or reboot is cleaned up on the next start.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from . import procs
from .api import MAX_REQUEST_BYTES, RequestError, default_status, validate_request
from .common import atomic_write_json, iso, next_occurrence, out_dir, read_json
from .plan import PlanError, load_plan, size_plan
from .power import KeepAwake, PowerPlan, displays_off
from .preflight import run_preflight
from .summary import build_summary


STALE_START_S = 2 * 3600


class ControllerBusy(RuntimeError):
    pass


class SystemClock:
    def time(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


@dataclass
class Event:
    ts: float
    action: str
    plan: str
    source: str
    by: str


class Controller:
    def __init__(self, cfg: dict, root: Path, launcher: procs.Launcher, clock=None, *, ha=None, http=None,
                 keepawake: KeepAwake | None = None, registry=None, settings=None, scenarios=None, lineup=None,
                 plans_dir: Path | None = None, display_off=displays_off, proc_matches=procs.process_matches,
                 kill_pid=procs.kill_exact, log=print, free_bytes=None):
        from .ha import http_json
        self.cfg = cfg
        self.root = Path(root)
        self.out = out_dir(self.root)
        self.launcher = launcher
        self.clock = clock or SystemClock()
        self.ha = ha
        self.http = http or http_json
        self.keepawake = keepawake or KeepAwake()
        self.power = PowerPlan(launcher)
        self._registry, self._settings, self._scenarios, self._lineup = registry, settings, scenarios, lineup
        self.plans_dir = plans_dir
        self.display_off = display_off
        self.proc_matches = proc_matches
        self.kill_pid = kill_pid
        self.log = log
        self.free_bytes = free_bytes
        self.mode = "idle"
        self.reason = ""
        self.since = ""
        self.source = ""
        self.plan_name = ""
        self.morning_report = ""
        self.until_iso = ""
        self._rows: list[dict] = []
        self.night: dict | None = None
        self.workers: dict[str, procs.WorkerProc] = {}
        self.worker_state: dict[str, str] = {}
        self.queue = None
        self.last_handled: float | None = None
        self.next_ha_poll = 0.0
        self.ha_issue = ""
        self.request_error = ""
        self._seen_request_error = ""
        self._mirrored = ""
        self._counts = {"planned": 0, "done": 0, "failed": 0}
        self._load_state()

    # -- lazy sandbox pieces ------------------------------------------------------------------------------------
    @property
    def registry(self):
        if self._registry is None:
            from sandbox.backends.registry import load_registry
            self._registry = load_registry()
        return self._registry

    @property
    def settings(self):
        if self._settings is None:
            from sandbox.config import load_settings
            self._settings = load_settings(base=self.root)
        return self._settings

    @property
    def scenarios(self):
        if self._scenarios is None:
            from sandbox.scenarios import load_scenarios
            self._scenarios = load_scenarios()
        return self._scenarios

    @property
    def lineup(self):
        if self._lineup is None:
            from sandbox import config as sbx_config
            p = sbx_config.PKG_DIR / "model-lineup.yaml"
            self._lineup = yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else {}
        return self._lineup

    def _results(self) -> list[dict]:
        from sandbox.results import results_store
        return list(results_store(self.settings.results).rows())

    # -- persistence ------------------------------------------------------------------------------------------------
    @property
    def flag_dir(self) -> Path:
        """Where `sandbox worker` looks for stop-<name>.flag: its own output folder."""
        return self.settings.results.parent

    @property
    def state_path(self) -> Path:
        return self.out / "state.json"

    def _load_state(self) -> None:
        st = read_json(self.state_path, {}) or {}
        self.last_handled = st.get("last_handled")

    def _save(self) -> None:
        atomic_write_json(self.state_path, {
            "controller_pid": os.getpid(), "controller_token": procs.process_token(os.getpid()) or "",
            "last_handled": self.last_handled, "night": self.night})

    def _write_status(self) -> None:
        st = default_status()
        n = self.night or {}
        st.update({"state": self.mode, "since": self.since, "until": self.until_iso,
                   "plan": self.plan_name, "source": self.source, "reason": self.reason,
                   "morning_report": self.morning_report,
                   "jobs": dict(self._counts), "workers": dict(self.worker_state),
                   "power": {"keep_awake": bool(self.keepawake.active), "plan_switched": bool(self.power.switched)}})
        atomic_write_json(self.out / "status.json", st)
        self._mirror(st)

    def _mirror(self, st: dict) -> None:
        if not self.ha:
            return
        j = st["jobs"]
        text = st["state"] if st["state"] in ("idle",) else f"{st['state']} {j['done']}/{j['planned']}"
        if st["until"] and st["state"] in ("running", "wrapping_up"):
            text += f" until {st['until'][11:16]}"
        if st["state"] == "error":
            text = ("error: " + st["reason"])[:200]
        if text != self._mirrored:
            self._mirrored = text
            self.ha.set_text(self.cfg["home_assistant"]["status_entity"], text)

    # -- crash recovery -------------------------------------------------------------------------------------------------
    def recover(self, sleep=None) -> list[str]:
        """Called once when `serve` starts. Refuses if another controller is alive; otherwise undoes an interrupted night."""
        st = read_json(self.state_path, {}) or {}
        pid, token = st.get("controller_pid"), st.get("controller_token", "")
        if isinstance(pid, int) and pid != os.getpid() and self.proc_matches(pid, token):
            raise ControllerBusy(f"another controller is running (pid {pid})")
        notes: list[str] = []
        night = st.get("night")
        if night:
            notes.append("recovered an interrupted night")
            for name in night.get("workers", {}):
                (self.flag_dir / f"stop-{name}.flag").write_text("stop\n", encoding="utf-8")
            grace = self.cfg["workers"]["recover_grace_seconds"]
            (sleep or self.clock.sleep)(grace)
            for name, w in night.get("workers", {}).items():
                if self.proc_matches(w["pid"], w.get("token", "")):
                    killed = self.kill_pid(w["pid"], w.get("token", ""))
                    notes.append(f"stopped orphaned worker {name} (pid {w['pid']})" if killed else
                                 f"worker {name} (pid {w['pid']}) still alive; asked it to stop with a stop file")
                (self.flag_dir / f"stop-{name}.flag").unlink(missing_ok=True)
            prev = night.get("prev_guid")
            if night.get("plan_switched") and prev:
                self.launcher.allow_guid(prev)
                ok = self.launcher.set_power_scheme(prev)
                notes.append("restored the power plan" if ok else "COULD NOT restore the power plan; run powercfg /setactive")
            self.night = None
            self.mode, self.reason = "error", "controller stopped during a night; " + "; ".join(notes)
            self.since = night.get("started", "")
            self.until_iso = night.get("until_iso", "")
            self.plan_name, self.source = night.get("plan", ""), night.get("source", "")
        self._save()
        self._write_status()
        return notes

    def shutdown(self) -> None:
        """Graceful exit of the controller while a night is on: workers finish their job and stop, PC settings are restored."""
        if self.night:
            self._restore_pc()
            for name in self.workers:          # after the restore (which clears flags): workers stop after their current job
                (self.flag_dir / f"stop-{name}.flag").write_text("stop\n", encoding="utf-8")
            self.night = None
            self.mode, self.reason = "error", "controller was stopped; workers asked to stop after their current job"
            self._save()
            self._write_status()

    # -- triggers ----------------------------------------------------------------------------------------------------------
    def _request_event(self, now: float) -> Event | None:
        p = self.out / "request.json"
        try:
            with open(p, "rb") as fh:
                raw = fh.read(MAX_REQUEST_BYTES + 1)
        except OSError:
            return None
        try:
            r = validate_request(raw, now, self.plans_dir)
        except RequestError as exc:
            if str(exc) != self._seen_request_error:
                self._seen_request_error = str(exc)
                self.log(f"nightops: ignoring request file: {exc}")
            self.request_error = str(exc)
            return None
        self.request_error = ""
        self._seen_request_error = ""
        return Event(r["ts"], r["action"], r["plan"], r["source"], r["by"])

    def _ha_event(self, now: float) -> Event | None:
        h = self.cfg["home_assistant"]
        if not (self.ha and h["enabled"]) or now < self.next_ha_poll:
            return None
        self.next_ha_poll = now + h["poll_seconds"]
        res = self.ha.poll_switch(h["switch_entity"])
        if res.kind == "event":
            self.ha_issue = ""
            return Event(res.ts, res.action, h["plan"] if res.action == "start" else "", "home_assistant", "home_assistant")
        if res.kind == "auth_error":
            self.next_ha_poll = now + max(h["poll_seconds"], 300)     # do not hammer HA with a rejected token
        if res.kind != "unavailable" or self.ha_issue != res.detail:
            self.log(f"nightops: Home Assistant poll: {res.kind} {res.detail}")
        self.ha_issue = f"{res.kind}: {res.detail}"
        return None

    def _schedule_event(self, now: float) -> Event | None:
        a = self.cfg["auto_start"]
        if not a["enabled"]:
            return None
        h, m = (int(x) for x in a["time"].split(":"))
        today = datetime.fromtimestamp(now).replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
        occ = today if today <= now else today - 86400
        if now >= next_occurrence(occ, self.cfg["end_time"]):
            return None                      # the night that started at `occ` is already over
        return Event(occ, "start", a["plan"], "schedule", "schedule")

    def _latest_event(self, now: float) -> Event | None:
        evs = [e for e in (self._request_event(now), self._ha_event(now), self._schedule_event(now)) if e]
        # A start older than this is a leftover (an old request file, a helper left on): ignore it. Stops are harmless.
        evs = [e for e in evs if e.action == "stop" or e.source == "schedule" or e.ts > now - STALE_START_S]
        evs = [e for e in evs if e.ts > (self.last_handled or 0)]
        return max(evs, key=lambda e: (e.ts, e.action == "stop")) if evs else None

    # -- the tick ------------------------------------------------------------------------------------------------------------------
    def tick(self) -> None:
        now = self.clock.time()
        ev = self._latest_event(now)
        if ev:
            self.last_handled = ev.ts
            self._save()
            self._handle(ev, now)
        if self.mode in ("running", "wrapping_up"):
            self._advance(now)
            self._write_status()

    def _handle(self, ev: Event, now: float) -> None:
        busy = self.mode in ("preflight", "running", "wrapping_up")
        if ev.action == "start":
            if busy:
                self.log(f"nightops: start from {ev.source} ignored, a night is already {self.mode}")
                return
            self._start(ev, now)
        elif self.mode == "running":
            self._begin_wrap(now, f"stopped by {ev.source} ({ev.by})")

    # -- starting a night ------------------------------------------------------------------------------------------------------------
    def _fail(self, reason: str) -> None:
        self.mode, self.reason = "error", reason
        self.night = None
        self.log(f"nightops: not starting: {reason}")
        self._save()
        self._write_status()
        self._notify(f"Overnight run did not start: {reason}")

    def _start(self, ev: Event, now: float) -> None:
        self.mode, self.reason, self.morning_report = "preflight", "", ""
        self.since, self.source, self.plan_name = iso(now), ev.source, ev.plan
        self.until_iso = iso(next_occurrence(now, self.cfg["end_time"]))
        self._counts = {"planned": 0, "done": 0, "failed": 0}
        self.worker_state = {}
        self._write_status()
        try:
            plan = load_plan(ev.plan, self.plans_dir)
        except PlanError as exc:
            return self._fail(str(exc))
        until_ts = next_occurrence(now, self.cfg["end_time"])
        pf = run_preflight(self.cfg, plan, self.registry, self.settings, self.launcher, self.http, now, until_ts, self.free_bytes)
        if not pf.ok:
            return self._fail("preflight: " + "; ".join(pf.failures))
        results = self._results()
        sizing = size_plan(plan, self.registry, self.settings, self.scenarios, until_ts - now, results, self.lineup,
                           self.cfg["sizing"], pf.missing_models, pf.unreachable_workers)
        jobs = sizing.all_jobs()
        if not jobs:
            why = "; ".join(f"{a}: {b}" for a, b in sizing.dropped) or "everything in the plan is already done"
            return self._fail(f"nothing to run tonight ({why})")

        night = {"id": f"{int(now)}", "plan": plan.name, "source": ev.source, "by": ev.by, "started": iso(now),
                 "until_ts": until_ts, "until_iso": iso(until_ts), "until_hhmm": self.cfg["end_time"],
                 "job_ids": [j.spec.job_id for j in jobs], "workers": {}, "prev_guid": None, "plan_switched": False,
                 "keep_awake": False, "displays_off": False, "phase": "running", "wrap_started": None, "deadline": None,
                 "dropped": [list(d) for d in sizing.dropped] + [[m, "not downloaded"] for m in sorted(pf.missing_models)
                                                                  if not any(d[0] == m for d in sizing.dropped)],
                 "trimmed": {w: m.trimmed for w, m in sizing.machines.items()}, "warnings": pf.warnings}
        self.night = night
        self._counts["planned"] = len(jobs)
        self._save()                                   # recorded before anything is changed
        try:
            self._prepare_pc()
            self._enqueue(jobs)
            self._start_workers(sizing)
        except Exception as exc:                        # roll back the PC and any worker already started
            self.log(f"nightops: start failed: {type(exc).__name__}: {exc}")
            self._stop_workers_now()
            self._restore_pc()
            self.night = None
            return self._fail(f"start failed: {type(exc).__name__}: {exc}")
        self.mode = "running"
        self._save()
        self._write_status()

    def _prepare_pc(self) -> None:
        n, p = self.night, self.cfg["power"]
        if p["keep_awake"]:
            n["keep_awake"] = self.keepawake.start()
        if p["switch_plan"]:
            if self.power.switch(p["plan_guid"]):
                n["plan_switched"], n["prev_guid"] = True, self.power.previous
            self._save()
        if p["displays_off"]:
            n["displays_off"] = bool(self.display_off())
        self._save()

    def _enqueue(self, jobs) -> None:
        from sandbox.queue import JobQueue
        self.queue = JobQueue(self.settings.queue, max_attempts=self.settings.max_attempts)
        self.queue.enqueue([(j.spec, j.host, j.backend) for j in jobs])

    def _start_workers(self, sizing) -> None:
        self.flag_dir.mkdir(parents=True, exist_ok=True)
        until = self.cfg["end_time"]
        for name, mp in sizing.machines.items():
            if not mp.jobs:
                continue
            (self.flag_dir / f"stop-{name}.flag").unlink(missing_ok=True)
            try:
                w = self.launcher.start_worker(name, until)
            except (OSError, procs.LaunchRejected) as exc:
                self.worker_state[name] = f"failed to start: {exc}"[:80]
                continue
            self.workers[name] = w
            self.worker_state[name] = "running"
            self.night["workers"][name] = {"pid": w.pid, "token": w.token}
            self._save()
        if not self.workers:
            raise RuntimeError("no worker could be started")

    # -- running -----------------------------------------------------------------------------------------------------------------------------
    def _snapshot(self) -> None:
        ids = set(self.night["job_ids"])
        rows = [dict(r) for r in self.queue.db.execute("SELECT job_id, status, worker, model, host FROM jobs")]
        self._rows = rows
        mine = [r for r in rows if r["job_id"] in ids]
        self._counts = {"planned": len(ids), "done": sum(r["status"] == "done" for r in mine),
                        "failed": sum(r["status"] == "failed" for r in mine)}
        running = {r["worker"] for r in rows if r["status"] == "running"}
        pending_hosts = {r["host"] for r in rows if r["status"] == "pending"}
        for name, w in self.workers.items():
            if w.poll() is not None or self.worker_state.get(name) in ("killed",):
                continue
            kind = self.settings.workers[name].kind
            idle = name not in running and bool(set(self.settings.workers[name].hosts) & pending_hosts)
            self.worker_state[name] = "yielding" if (kind == "shared_ollama" and idle) else "running"

    def _reap(self) -> bool:
        """Record exits; True when every worker has exited."""
        for name, w in self.workers.items():
            rc = w.poll()
            if rc is not None and self.worker_state.get(name) not in ("killed", "stopped", "finished") \
                    and not str(self.worker_state.get(name, "")).startswith("failed"):
                self.worker_state[name] = "finished" if rc == 0 else f"failed (exit {rc})"
        return all(w.poll() is not None for w in self.workers.values())

    def _advance(self, now: float) -> None:
        self._snapshot()
        all_exited = self._reap()
        if self.mode == "running":
            if all_exited:
                self._begin_wrap(now, "all workers finished")
            elif now >= self.night["until_ts"]:
                self._begin_wrap(now, "end time reached")
        if self.mode == "wrapping_up" and (all_exited or now >= self.night["deadline"]):
            self._finalize(now)

    def _begin_wrap(self, now: float, why: str) -> None:
        self.mode = "wrapping_up"
        self.reason = why
        n = self.night
        n["phase"], n["wrap_started"] = "wrapping_up", now
        n["deadline"] = now + self.cfg["workers"]["hard_deadline_minutes"] * 60
        for name in self.workers:
            (self.flag_dir / f"stop-{name}.flag").write_text("stop\n", encoding="utf-8")
        self._save()
        self._write_status()

    def _stop_workers_now(self) -> None:
        for name, w in self.workers.items():
            if w.kill():
                self.worker_state[name] = "killed"
                self._requeue_running(name)

    def _requeue_running(self, worker: str) -> None:
        if self.queue is None:
            return
        for r in list(self.queue.db.execute("SELECT job_id FROM jobs WHERE status='running' AND worker=?", (worker,))):
            self.queue.release(r["job_id"])

    def _restore_pc(self) -> None:
        n = self.night or {}
        self.keepawake.stop()
        if n.get("plan_switched"):
            ok = self.power.restore(n.get("prev_guid"))
            if not ok:
                n["restore_failed"] = True
        for name in list(self.workers):
            (self.flag_dir / f"stop-{name}.flag").unlink(missing_ok=True)

    # -- the morning ----------------------------------------------------------------------------------------------------------------------------
    def _finalize(self, now: float) -> None:
        n = self.night
        deadline_hit = any(w.poll() is None for w in self.workers.values())
        self._stop_workers_now()
        self._reap()
        self._snapshot()
        self._restore_pc()
        steps = self._post_process()
        notes = list(n.get("warnings", []))
        if deadline_hit:
            notes.append("a worker was still busy at the hard deadline and was stopped; its job went back to the queue")
        md, facts = build_summary(n, self._results(), self._rows, steps, [tuple(d) for d in n["dropped"]], n["trimmed"],
                                  self.worker_state, self.cfg["post"]["review_min_rung"], iso(now), notes)
        path = self.out / f"morning-{datetime.fromtimestamp(now).strftime('%Y-%m-%d')}.md"
        path.write_bytes(md.encode("utf-8"))
        self.morning_report = str(path)
        self.mode = "done"
        self.night = None
        if self.queue:
            self.queue.close()
            self.queue = None
        self.workers = {}
        self._save()
        self._write_status()
        self._notify(f"Overnight run done: {facts['runs']} runs, {facts['to_review']} items to review")
        h = self.cfg["home_assistant"]
        if self.ha and h["turn_off_when_done"]:
            self.ha.turn_off(h["switch_entity"])
            self.last_handled = max(self.last_handled or 0, self.clock.time())
            self._save()

    def _post_process(self) -> list[dict]:
        steps = []
        timeout = self.cfg["post"]["timeout_seconds"]
        for step in ("grade", "telemetry", "coverage", "report", "writeup"):
            if step == "coverage" and not os.environ.get("DAC_KUSTO_URL"):
                steps.append({"step": step, "outcome": "skipped", "detail": "DAC_KUSTO_URL not set, no emulator"})
                continue
            if step == "writeup":
                import importlib.util
                if importlib.util.find_spec("reviews") is None:
                    steps.append({"step": "reviews writeup", "outcome": "skipped", "detail": "reviews module not installed"})
                    continue
            r = self.launcher.run(self.launcher.argv_post(step), timeout)
            steps.append({"step": "reviews writeup" if step == "writeup" else f"sandbox {step}",
                          "outcome": "ok" if r.rc == 0 else "failed",
                          "detail": "" if r.rc == 0 else (r.error or r.out)[-160:].replace("\n", " ")})
        return steps

    def _notify(self, message: str) -> None:
        svc = self.cfg["home_assistant"]["notify_service"]
        if self.ha and svc:
            self.ha.notify(svc, message)
