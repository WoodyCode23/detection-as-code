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
from . import safety
from .api import CI_REQUEST_NAME, MAX_REQUEST_BYTES, RequestError, validate_ci_request, allowed_exes, default_apps, default_status, running_apps, validate_request, write_running_apps
from .common import atomic_write_json, iso, next_occurrence, out_dir, read_json
from .plan import PlanError, load_plan, size_plan
from .power import KeepAwake, PowerPlan, displays_off
from .preflight import run_preflight
from .summary import build_summary


STALE_START_S = 2 * 3600
CI_MIN_INTERVAL_S = 3600          # a run_ci request starts the CI workflow at most once per hour
CI_TIMEOUT_S = 120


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
    mode: str          # off | spare | away (a "start" request is away, a "stop" request is off)
    plan: str
    source: str
    by: str
    until: str = ""    # HH:MM end time for away; empty: no end time (a toggle, on until switched off)

    @property
    def action(self) -> str:
        return "stop" if self.mode == "off" else "start"


class Controller:
    def __init__(self, cfg: dict, root: Path, launcher: procs.Launcher, clock=None, *, ha=None, http=None,
                 keepawake: KeepAwake | None = None, registry=None, settings=None, scenarios=None, lineup=None,
                 plans_dir: Path | None = None, display_off=displays_off, proc_matches=procs.process_matches,
                 kill_pid=procs.kill_exact, log=print, free_bytes=None, app_manager=None, apps_path: Path | None = None):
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
        self.app_manager = app_manager
        self._apps_unsupported = False
        self.apps_path = apps_path
        self.pending: Event | None = None            # a mode change waiting for the current run to wind down
        self.pending_relaunch: list[dict] = []       # remembered apps still to be brought back (session was locked)
        self.apps_status: dict = default_apps()
        self.next_scan = 0.0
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
        self.last_ci_handled: float | None = None
        self.last_ci_run: float | None = None
        self.next_ha_poll = 0.0
        self.ha_issue = ""
        self.request_error = ""
        self._seen_request_error = ""
        self._mirrored = ""
        self._counts = {"planned": 0, "done": 0, "failed": 0}
        self._last_mode = "off"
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
        self.last_ci_handled = st.get("last_ci_handled") if isinstance(st.get("last_ci_handled"), (int, float)) else None
        self.last_ci_run = st.get("last_ci_run") if isinstance(st.get("last_ci_run"), (int, float)) else None
        pend = st.get("relaunch_pending")
        self.pending_relaunch = [e for e in pend if isinstance(e, dict)] if isinstance(pend, list) else []
        if isinstance(st.get("apps_status"), dict):
            self.apps_status = {**default_apps(), **st["apps_status"]}

    def _save(self) -> None:
        atomic_write_json(self.state_path, {
            "controller_pid": os.getpid(), "controller_token": procs.process_token(os.getpid()) or "",
            "last_handled": self.last_handled, "last_ci_handled": self.last_ci_handled, "last_ci_run": self.last_ci_run, "night": self.night, "relaunch_pending": self.pending_relaunch,
            "apps_status": self.apps_status})

    # -- the apps Away mode may close ---------------------------------------------------------------------------------
    def _app_mgr(self):
        """The window handler (real on Windows, None elsewhere or when it cannot be built)."""
        if self.app_manager is None and not self._apps_unsupported:
            try:
                from .apps import AppManager, Win32
                a = self.cfg["away"]
                self.app_manager = AppManager(Win32.system(), safety.repo_roots(Path(__file__).resolve().parent.parent), self.launcher,
                                              close_timeout_s=a["close_timeout_seconds"], allow_when_locked=a["allow_when_locked"])
            except Exception as exc:
                self._apps_unsupported = True
                self.log(f"nightops: app handling is not available: {type(exc).__name__}: {exc}")
        return self.app_manager

    def _allow(self) -> set[str]:
        allow = allowed_exes(self.apps_path)
        self.launcher.set_app_policy(allow, safety.repo_roots(Path(__file__).resolve().parent.parent))
        return allow

    def _scan_apps(self, now: float) -> None:
        """Refresh the running-apps list the console shows (a read-only look at the windows)."""
        if now < self.next_scan or not self.cfg["away"]["close_apps"]:
            return
        self.next_scan = now + self.cfg["away"]["scan_apps_seconds"]
        mgr = self._app_mgr()
        if mgr is None:
            return
        try:
            write_running_apps(mgr.running_apps(), out=self.out, now=now)
        except Exception as exc:
            self.log(f"nightops: could not list running apps: {type(exc).__name__}: {exc}")

    def _apps_view(self) -> dict:
        v = {**default_apps(), **self.apps_status}
        v["pending_relaunch"] = len(self.pending_relaunch)
        return v

    def _close_apps(self) -> None:
        n = self.night
        n["apps"] = {"remembered": []}
        self.apps_status = default_apps()
        if not self.cfg["away"]["close_apps"]:
            return
        mgr = self._app_mgr()
        if mgr is None:
            self.apps_status["note"] = "apps were not closed: window handling is not available here"
            return
        allow = self._allow()
        if not allow:
            self.apps_status["note"] = "no apps are ticked in the console, so none were closed"
            return

        def record(rep) -> None:                 # before any window is asked to close
            n["apps"]["remembered"] = rep.remembered
            self._save()
        rep = mgr.close_allowed(allow, on_record=record)
        n["apps"]["remembered"] = rep.remembered
        self.apps_status.update({"closed": rep.closed, "still_running": rep.still_running, "refused": rep.refused, "note": rep.note})
        self._save()

    def _relaunch_apps(self, remembered: list[dict]) -> None:
        """One attempt for each remembered app. Deferred (kept in state.json) while the session is locked."""
        if not remembered:
            return
        mgr = self._app_mgr()
        if not self.cfg["away"]["relaunch"] or mgr is None:
            self.apps_status["note"] = "apps were not brought back: relaunch is off or not available"
            return
        allow = self._allow()
        rep = mgr.relaunch(remembered, allow)
        if rep.deferred:
            self.pending_relaunch = list(remembered)
            self.apps_status["note"] = f"apps will be brought back later: {rep.deferred}"
            self._save()
            return
        self.pending_relaunch = []
        self.apps_status["relaunched"] += rep.relaunched
        self.apps_status["relaunch_failed"] += rep.failed
        self.apps_status["relaunch_refused"] += rep.refused
        self.apps_status["note"] = ""
        self._save()

    def _service_pending_relaunch(self) -> None:
        if not self.pending_relaunch:
            return
        mgr = self._app_mgr()
        if mgr is None or mgr.session_blocker():
            return
        todo, self.pending_relaunch = self.pending_relaunch, []
        self._save()                                  # cleared first: an entry is attempted once, never twice
        self._relaunch_apps(todo)
        self._write_status()

    def _write_status(self) -> None:
        st = default_status()
        n = self.night or {}
        st.update({"state": self.mode, "since": self.since, "until": self.until_iso,
                   "plan": self.plan_name, "source": self.source, "reason": self.reason,
                   "morning_report": self.morning_report,
                   "jobs": dict(self._counts), "workers": dict(self.worker_state),
                   "power": {"keep_awake": bool(self.keepawake.active), "plan_switched": bool(self.power.switched)},
                   "mode": (n.get("mode") if self.night else (self._last_mode if self.mode == "preflight" else "off")), "apps": self._apps_view()})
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
            back = (night.get("apps") or {}).get("remembered") or []
            if back:                               # apps closed by the interrupted night come back, once (after the state is saved)
                self.pending_relaunch = [e for e in back if isinstance(e, dict)]
                notes.append(f"{len(back)} app(s) closed by the interrupted night will be brought back")
            self.night = None
            self.mode, self.reason = "error", "controller stopped during a night; " + "; ".join(notes)
            self.since = night.get("started", "")
            self.until_iso = night.get("until_iso", "")
            self.plan_name, self.source = night.get("plan", ""), night.get("source", "")
            # Spare capacity is "on until I switch it off": a controller restart (an update, a crash) must not silently
            # turn it off. Resume it with a fresh start once the cleanup above is done (Away is not resumed: it closed
            # apps and changed power settings, and those were just undone on purpose).
            if night.get("mode") == "spare" or (night.get("mode") == "away" and night.get("open_ended")):
                # A toggle (Spare capacity, or Away with no end time) is on until switched off, so it resumes; an Away
                # night with an end time does not (its apps and power settings were just undone on purpose).
                now = self.clock.time()
                mode = night.get("mode")
                self.pending = Event(ts=now, mode=mode, plan=night.get("plan", ""), source=night.get("source", "") or "console",
                                     by=night.get("by", "") or "local")
                what = "spare capacity" if mode == "spare" else "away mode"
                self.mode, self.reason = "idle", f"controller restarted; resuming {what}"
                notes.append(f"{what} will resume")
        self._save()                                  # the night is cleared and the apps are pending BEFORE any attempt
        self._service_pending_relaunch()
        self._write_status()
        return notes

    def shutdown(self) -> None:
        """Graceful exit of the controller while a night is on: workers finish their job and stop, PC settings are restored."""
        if self.night:
            self._restore_pc()
            for name in self.workers:          # after the restore (which clears flags): workers stop after their current job
                (self.flag_dir / f"stop-{name}.flag").write_text("stop\n", encoding="utf-8")
            self._bring_back_apps()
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
        return Event(r["ts"], r["mode"], r["plan"], r["source"], r["by"], r["until"])

    def _ha_event(self, now: float) -> Event | None:
        h = self.cfg["home_assistant"]
        if not (self.ha and h["enabled"]) or now < self.next_ha_poll:
            return None
        self.next_ha_poll = now + h["poll_seconds"]
        res = self.ha.poll_switch(h["switch_entity"])
        found: list[Event] = []
        if res.kind == "event":
            mode = "away" if res.action == "start" else "off"
            found.append(Event(res.ts, mode, h["plan"] if mode == "away" else "", "home_assistant", "home_assistant"))
        if h["mode_entity"]:
            r2 = self.ha.poll_mode(h["mode_entity"])
            if r2.kind == "event":
                found.append(Event(r2.ts, r2.action, h["plan"] if r2.action != "off" else "", "home_assistant", "home_assistant"))
            elif res.kind == "event":
                res = r2 if r2.kind == "auth_error" else res          # the switch answered; report only a rejected token
        if found:
            self.ha_issue = ""
            return max(found, key=lambda e: (e.ts, e.mode == "off"))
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
        return Event(occ, "away", a["plan"], "schedule", "schedule", self.cfg["end_time"])

    def _latest_event(self, now: float) -> Event | None:
        evs = [e for e in (self._request_event(now), self._ha_event(now), self._schedule_event(now)) if e]
        # A start older than this is a leftover (an old request file, a helper left on): ignore it. Stops are harmless.
        evs = [e for e in evs if e.mode == "off" or e.source == "schedule" or e.ts > now - STALE_START_S]
        evs = [e for e in evs if e.ts > (self.last_handled or 0)]
        return max(evs, key=lambda e: (e.ts, e.mode == "off")) if evs else None   # the latest change wins; Off wins a tie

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
        if self.pending and self.mode not in ("preflight", "running", "wrapping_up"):
            nxt, self.pending = self.pending, None            # the run it was waiting for has wound down
            self._start(nxt, now)
        self._service_pending_relaunch()
        self._service_ci(now)
        if self.mode not in ("preflight", "running", "wrapping_up"):
            self._scan_apps(now)

    def _service_ci(self, now: float) -> None:
        """A run_ci request (from the event watcher): run the one allowlisted `gh workflow run` command, at most once an hour.
        The request has no arguments; a request that arrives inside the hour is answered "rate_limited" and dropped."""
        try:
            with open(self.out / CI_REQUEST_NAME, "rb") as fh:
                raw = fh.read(MAX_REQUEST_BYTES + 1)
        except OSError:
            return
        try:
            r = validate_ci_request(raw, now)
        except RequestError as exc:
            if str(exc) != self._seen_request_error:
                self._seen_request_error = str(exc)
                self.log(f"nightops: ignoring ci request file: {exc}")
            return
        if self.last_ci_handled is not None and r["ts"] <= self.last_ci_handled:
            return                                           # already answered
        self.last_ci_handled = r["ts"]
        result = {"at": iso(now), "requested_by": r["source"], "outcome": "", "detail": ""}
        if self.last_ci_run is not None and now - self.last_ci_run < CI_MIN_INTERVAL_S:
            result["outcome"] = "rate_limited"
            result["detail"] = f"CI was started {int(now - self.last_ci_run)} s ago; the limit is one run per hour"
        else:
            self.last_ci_run = now
            run = self.launcher.run(self.launcher.argv_run_ci(), CI_TIMEOUT_S)
            result["outcome"] = "started" if run.rc == 0 else "failed"
            result["detail"] = "" if run.rc == 0 else (run.error or run.out)[-200:].replace("\n", " ")
        self._save()
        atomic_write_json(self.out / "ci-result.json", result)
        self.log(f"nightops: run_ci {result['outcome']}")

    def _handle(self, ev: Event, now: float) -> None:
        """Mode transitions. The newest request wins. Off while running winds the run down. Spare and Away never run together:
        asking for the other mode winds the current one down first (apps and power restored), then the new one starts."""
        busy = self.mode in ("preflight", "running", "wrapping_up")
        cur = (self.night or {}).get("mode") if busy else None
        if ev.mode == "off":
            self.pending = None
            if self.mode == "running":
                # Off is the owner asking for the computer back: a short grace, then the workers are stopped and their
                # jobs go back to the queue. Only a run that ends by itself waits out the long hard deadline.
                self._begin_wrap(now, f"stopped by {ev.source} ({ev.by})", self.cfg["workers"]["off_grace_seconds"])
            return
        if not busy:
            self._start(ev, now)
        elif cur == ev.mode and not self.pending:
            self.log(f"nightops: {ev.mode} from {ev.source} ignored, it is already {self.mode}")
        elif self.mode == "running":
            self.pending = ev
            self._begin_wrap(now, f"switching to {ev.mode} ({ev.source}, {ev.by})")
        else:
            self.pending = ev                                  # preflight or wrapping up: start it once that is over

    # -- starting a night ------------------------------------------------------------------------------------------------------------
    def _fail(self, reason: str) -> None:
        self.mode, self.reason = "error", reason
        self.night = None
        self.log(f"nightops: not starting: {reason}")
        self._save()
        self._write_status()
        self._notify(f"Overnight run did not start: {reason}")

    def _start(self, ev: Event, now: float) -> None:
        spare = ev.mode == "spare"
        self._last_mode = ev.mode
        self.mode, self.reason, self.morning_report = "preflight", "", ""
        name = ev.plan or (self.cfg["spare"]["plan"] if spare else "") or self.cfg["default_plan"]
        # Away without an end time is a toggle, like Spare capacity: on until switched off. max_hours is then only the
        # horizon the plan is sized for; the workers keep following the queue after it.
        open_ended = spare or not ev.until
        hhmm = ev.until or ""
        until_ts = (now + self.cfg["max_hours"] * 3600) if open_ended else next_occurrence(now, hhmm)
        self.since, self.source, self.plan_name = iso(now), ev.source, name
        self.until_iso = "" if open_ended else iso(until_ts)
        self._counts = {"planned": 0, "done": 0, "failed": 0}
        self.worker_state = {}
        self.apps_status = default_apps()
        self._write_status()
        try:
            plan = load_plan(name, self.plans_dir)
        except PlanError as exc:
            return self._fail(str(exc))
        pcfg = self.cfg
        if spare:                                     # a guest: another program using the GPU is the owner's business, not a reason to refuse
            pcfg = {**self.cfg, "gpu": {**self.cfg["gpu"], "busy_action": "warn"}}
        pf = run_preflight(pcfg, plan, self.registry, self.settings, self.launcher, self.http, now, until_ts, self.free_bytes)
        if not pf.ok:
            return self._fail("preflight: " + "; ".join(pf.failures))
        results = self._results()
        sizing = size_plan(plan, self.registry, self.settings, self.scenarios, until_ts - now, results, self.lineup,
                           self.cfg["sizing"], pf.missing_models, pf.unreachable_workers)
        if spare:                                     # Spare runs the desktop worker only: this PC's own workers
            local = set(self.cfg["ollama"]["local_workers"])
            sizing.machines = {w: m for w, m in sizing.machines.items() if w in local}
        jobs = sizing.all_jobs()
        if not jobs:
            why = "; ".join(f"{a}: {b}" for a, b in sizing.dropped) or "everything in the plan is already done"
            return self._fail(f"nothing to run ({why})")

        night = {"id": f"{int(now)}", "mode": ev.mode, "plan": plan.name, "source": ev.source, "by": ev.by, "started": iso(now),
                 "until_ts": None if open_ended else until_ts, "until_iso": self.until_iso,
                 "until_hhmm": None if open_ended else hhmm, "open_ended": open_ended,
                 "job_ids": [j.spec.job_id for j in jobs], "workers": {}, "prev_guid": None, "plan_switched": False,
                 "keep_awake": False, "displays_off": False, "phase": "running", "wrap_started": None, "deadline": None,
                 "apps": {"remembered": []},
                 "dropped": [list(d) for d in sizing.dropped] + [[m, "not downloaded"] for m in sorted(pf.missing_models)
                                                                  if not any(d[0] == m for d in sizing.dropped)],
                 "trimmed": {w: m.trimmed for w, m in sizing.machines.items()}, "warnings": pf.warnings}
        self.night = night
        self._counts["planned"] = len(jobs)
        self._save()                                   # recorded before anything is changed
        try:
            if spare:
                self._write_spare_config()               # no apps, no power plan, no keep-awake: a guest changes nothing
            else:
                self._prepare_pc()
            self._enqueue(jobs)
            self._start_workers(sizing, spare, hhmm or None)
        except Exception as exc:                        # roll back the PC and any worker already started
            self.log(f"nightops: start failed: {type(exc).__name__}: {exc}")
            self._stop_workers_now()
            self._restore_pc()
            self._bring_back_apps()
            self.night = None
            return self._fail(f"start failed: {type(exc).__name__}: {exc}")
        self.mode = "running"
        self._save()
        self._write_status()

    def _write_spare_config(self) -> None:
        sp = self.cfg["spare"]
        keys = ("ram_floor_gb", "ram_tier_keep_free_gb", "commit_pause_pct", "other_vram_gb", "other_gpu_util_pct",
                "input_idle_minutes", "poll_seconds")
        self.flag_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.flag_dir / "spare.json", {k: sp[k] for k in keys})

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
        self._close_apps()                     # Away only: the apps the owner ticked, politely, remembered for later

    def _enqueue(self, jobs) -> None:
        from sandbox.queue import JobQueue
        self.queue = JobQueue(self.settings.queue, max_attempts=self.settings.max_attempts)
        self.queue.enqueue([(j.spec, j.host, j.backend) for j in jobs])

    def _worker_concurrency(self, name: str) -> int:
        """Parallel slots the sandbox worker config gives this worker (1 when it has none)."""
        w = self.settings.workers.get(name)
        c = getattr(w, "concurrency", 1)
        return c if isinstance(c, int) and not isinstance(c, bool) and 1 <= c <= 8 else 1

    def _start_workers(self, sizing, spare: bool = False, until: str | None = None) -> None:
        self.flag_dir.mkdir(parents=True, exist_ok=True)
        for name, mp in sizing.machines.items():
            if not mp.jobs:
                continue
            (self.flag_dir / f"stop-{name}.flag").unlink(missing_ok=True)
            try:
                conc = self._worker_concurrency(name)
                w = self.launcher.start_worker(name, None if spare else until, spare=spare, **({"concurrency": conc} if conc > 1 else {}))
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
            if (self.night or {}).get("mode") == "spare":
                self.worker_state[name] = self._heartbeat_state(name)
                continue
            kind = self.settings.workers[name].kind
            idle = name not in running and bool(set(self.settings.workers[name].hosts) & pending_hosts)
            self.worker_state[name] = "yielding" if (kind == "shared_ollama" and idle) else "running"

    def _heartbeat_state(self, name: str) -> str:
        """running, or "yielding: <reason>" straight from the worker's own heartbeat."""
        from sandbox.live import heartbeat_path
        hb = read_json(heartbeat_path(self.flag_dir, name), {}) or {}
        if hb.get("state") == "yielding":
            why = str(hb.get("yield_reason", "")).strip()
            why = why[len("yielding:"):].strip() if why.startswith("yielding:") else why
            return f"yielding: {why}" if why else "yielding"
        return "running"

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
            elif self.night.get("until_ts") and now >= self.night["until_ts"]:
                self._begin_wrap(now, "end time reached")
            elif self.night.get("mode") == "spare":
                yl = [v for v in self.worker_state.values() if str(v).startswith("yielding")]
                self.reason = yl[0] if yl and len(yl) == len(self.workers) else ""
        if self.mode == "wrapping_up" and (all_exited or now >= self.night["deadline"]):
            self._finalize(now)

    def _begin_wrap(self, now: float, why: str, grace_s: float | None = None) -> None:
        self.mode = "wrapping_up"
        self.reason = why
        n = self.night
        n["phase"], n["wrap_started"] = "wrapping_up", now
        n["deadline"] = now + (self.cfg["workers"]["hard_deadline_minutes"] * 60 if grace_s is None else grace_s)
        for name in self.workers:
            (self.flag_dir / f"stop-{name}.flag").write_text("stop\n", encoding="utf-8")
        self._save()
        self._write_status()

    def _stop_workers_now(self) -> None:
        for name, w in self.workers.items():
            if w.kill():
                self.worker_state[name] = "killed"
                self._requeue_running(name)
                self._release_model(name)

    def _release_model(self, worker: str) -> None:
        """A stopped worker cannot unload its model, so it would sit in memory until its keep-alive runs out. Ask this
        computer's own Ollama to unload exactly the model that worker's last heartbeat names. Never another machine's
        server, and never a model the worker was not running."""
        if worker not in self.cfg["ollama"]["local_workers"]:
            return
        try:
            hb = read_json(self.flag_dir / "live" / f"{worker}.json") or {}
            spec = self.registry.models.get(str(hb.get("model") or ""))
            url = self.registry.hosts.get(spec.host) if spec and spec.backend == "ollama" else None
            if url:
                self.http("POST", url.rstrip("/") + "/api/generate", {}, {"model": spec.model, "keep_alive": 0}, 30.0)
                self.log(f"nightops: asked Ollama to unload {spec.model} (worker {worker} was stopped)")
        except (OSError, ValueError, AttributeError):
            pass

    def _requeue_running(self, worker: str) -> None:
        if self.queue is None:
            return
        for r in list(self.queue.db.execute("SELECT job_id FROM jobs WHERE status='running' AND worker=?", (worker,))):
            self.queue.release(r["job_id"])

    def _bring_back_apps(self) -> None:
        """Relaunch what Away closed (one attempt each, recorded before it is tried)."""
        n = self.night or {}
        back = (n.get("apps") or {}).get("remembered") or []
        if back:
            n["apps"]["remembered"] = []
            self._save()
            self._relaunch_apps(back)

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
    def _finalize_spare(self, now: float) -> None:
        """Spare ends when it is switched off: workers stopped, nothing to restore, no post-processing or morning file."""
        self._stop_workers_now()
        self._reap()
        self._snapshot()
        (self.flag_dir / "spare.json").unlink(missing_ok=True)
        self._restore_pc()
        self.mode, self.night, self.workers = "done", None, {}
        self.reason = "spare capacity mode ended"
        if self.queue:
            self.queue.close()
            self.queue = None
        self._save()
        self._write_status()

    def _finalize(self, now: float) -> None:
        n = self.night
        if n.get("mode") == "spare":
            return self._finalize_spare(now)
        deadline_hit = any(w.poll() is None for w in self.workers.values())
        self._stop_workers_now()
        self._reap()
        self._snapshot()
        self._restore_pc()
        steps = self._post_process()
        self._bring_back_apps()                   # after the morning steps, as the design says
        notes = list(n.get("warnings", []))
        if deadline_hit:
            notes.append("a worker was still busy at the hard deadline and was stopped; its job went back to the queue")
        md, facts = build_summary(n, self._results(), self._rows, steps, [tuple(d) for d in n["dropped"]], n["trimmed"],
                                  self.worker_state, self.cfg["post"]["review_min_rung"], iso(now), notes, self._apps_view())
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
            if h["mode_entity"]:
                self.ha.set_select(h["mode_entity"], "off")
            # Turning the helper off must not read back as a new request, so everything up to now counts as handled.
            # A mode asked for while the morning steps were running is not a leftover, though: keep it and start it next.
            asked = self._request_event(self.clock.time())
            if asked and asked.mode != "off" and asked.ts > (self.last_handled or 0):
                self.pending = asked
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
