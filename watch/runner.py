"""One watch pass: detect, make the events durable, run the actions, record what happened.

Order matters for idempotency and crash safety:
  1. detectors diff against state and produce events; detector state is advanced in memory
  2. the new events are written to state['pending'] and the state file is saved (events are now durable)
  3. actions run per event (triage and notify once per batch); finished work is removed from pending and saved
A second pass finds nothing new, so it creates no events and runs no actions. An event whose action failed stays pending and
is retried on the next pass (at most MAX_ATTEMPTS times)."""

from __future__ import annotations

import datetime as dt
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from intel import model as intel_model
from intel.disclosures import load_sources
from intel.http import Client, FetchError
from intel.normalize import load_aliases

from . import actions as act
from .actions import ci, models, notify, triage
from .config import REPO_ROOT, load_config
from .detectors import Context, disclosures, epss, kev, nvd, osv
from .detectors import models as models_det
from .events import ACTIONS, Event, clean, sev_rank
from .http import GuardedClient, source_hosts
from .stackmatch import StackIndex
from .state import State

DETECTORS = {"kev": kev, "nvd": nvd, "osv": osv, "epss": epss, "disclosures": disclosures, "models": models_det}
ORDER = ("kev", "nvd", "osv", "epss", "disclosures", "models")      # epss last of the stack detectors: it uses the CVEs they linked
MAX_ATTEMPTS = 3
LOCK_STALE_S = 2 * 3600


@dataclass
class Options:
    root: Path = REPO_ROOT
    config_path: Path | None = None
    out: Path | None = None
    stack_path: Path | None = None
    vendors_path: Path | None = None
    sources_path: Path | None = None
    only: tuple = ()
    dry_run: bool = False
    now: dt.datetime | None = None
    client: object = None                # replaces the real client (tests)
    env_overrides: dict = field(default_factory=dict)      # Env fields for tests: ha_factory, pull_fn, manifest_fn, registry_path, ...
    env: dict | None = None


class LockBusy(RuntimeError):
    pass


class RunLock:
    """watch-out/once.lock: stops two passes from overlapping (a slow pull, an hourly task that fires again)."""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if time.time() - self.path.stat().st_mtime > LOCK_STALE_S:
                self.path.unlink()
        except OSError:
            pass
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise LockBusy("another watch pass is running") from None
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return self

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass


def load_stack(opts: Options) -> tuple[list, list, dict]:
    sp, s_real = intel_model.resolve(str(opts.stack_path) if opts.stack_path else None, "stack.yaml", "stack.example.yaml")
    vp, v_real = intel_model.resolve(str(opts.vendors_path) if opts.vendors_path else None, "vendors.yaml", "vendors.example.yaml")
    meta = {"stack": sp.name, "stack_kind": "real" if s_real else "example", "vendors": vp.name, "vendors_kind": "real" if v_real else "example"}
    return intel_model.load_stack(sp), intel_model.load_vendors(vp), meta


def policy_actions(cfg: dict, e: Event) -> list[str]:
    p = cfg["policy"][e.kind]
    if sev_rank(e.severity) < sev_rank(p["min_severity"]):
        return []
    return [a for a in ACTIONS if a in p["actions"]]


def _atomic_json(path: Path, doc) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def detect_all(ctx: Context, only=()) -> tuple[list[Event], dict]:
    events: list[Event] = []
    status: dict = {}
    for name in ORDER:
        if only and name not in only:
            continue
        try:
            found = DETECTORS[name].detect(ctx)
            events.extend(found)
            status[name] = {"ok": True, "events": len(found)}
        except FetchError as exc:
            status[name] = {"ok": False, "error": clean(str(exc), 300)}
        except Exception as exc:              # one broken detector must not stop the others
            status[name] = {"ok": False, "error": clean(f"{type(exc).__name__}: {exc}", 300)}
    return events, status


def run_actions(state: State, env: act.Env) -> dict:
    """Run what is pending. Returns {action: result} for the batch."""
    pend = state.pending
    events = {eid: Event.from_dict(p["event"]) for eid, p in pend.items()}
    results: dict = {"failed": []}

    def todo(action: str) -> list[str]:
        return [eid for eid, p in pend.items() if events.get(eid) and action in p["todo"]]

    def finish(eid: str, action: str) -> None:
        pend[eid]["todo"] = [a for a in pend[eid]["todo"] if a != action]

    def fail(eid: str, action: str, exc) -> None:
        pend[eid]["attempts"] = pend[eid].get("attempts", 0) + 1
        results["failed"].append({"event": eid, "action": action, "error": clean(f"{type(exc).__name__}: {exc}", 200)})
        if pend[eid]["attempts"] >= MAX_ATTEMPTS:
            finish(eid, action)

    for eid in [e for e, ev in events.items() if ev is None]:
        del pend[eid]
    for action, runner in (("triage", triage.run), ("ci", ci.run)):
        ids = todo(action)
        if not ids:
            continue
        try:
            r = runner([events[i] for i in ids], env)
            results[action] = r
            for i in ids:
                finish(i, action)
        except Exception as exc:
            for i in ids:
                fail(i, action, exc)
        state.save()
    pulled: list[str] = []
    for eid in todo("models"):
        try:
            r = models.run([events[eid]], env)
            results.setdefault("models", {})[eid] = r
            pulled += r.get("pulled", [])
            if not r.get("retry"):
                finish(eid, "models")
        except Exception as exc:
            fail(eid, "models", exc)
        state.save()
    results["pulled"] = pulled
    ids = todo("notify")
    if ids:
        try:
            results["notify"] = notify.run([events[i] for i in ids], env, results)
            for i in ids:
                finish(i, "notify")
        except Exception as exc:
            for i in ids:
                fail(i, "notify", exc)
    now = env.now.timestamp()
    for eid in [e for e, p in pend.items() if not p["todo"]]:
        state.done[eid] = now
        del pend[eid]
    state.save()
    return results


def once(opts: Options) -> dict:
    root = Path(opts.root)
    out = Path(opts.out) if opts.out else root / "watch-out"
    cfg = load_config(opts.config_path)
    now = opts.now or dt.datetime.now(dt.timezone.utc)
    with RunLock(out / "once.lock"):
        assets, vendors, meta = load_stack(opts)
        aliases = load_aliases()
        index = StackIndex(assets, vendors, aliases, now.date())
        sources_cfg = load_sources(opts.sources_path)
        client = opts.client or GuardedClient(Client(cache_dir=None), source_hosts(sources_cfg))
        state = State(out / "state.json")
        ctx = Context(cfg, client, index, state, now, sources_path=opts.sources_path, intel_out=root / "intel-out", env=opts.env,
                      lineup_path=root / "sandbox" / "model-lineup.yaml")
        events, status = detect_all(ctx, opts.only)
        summary = {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "detectors": status, "new_events": [e.to_dict() for e in events], "dry_run": opts.dry_run}
        if opts.dry_run:
            return summary
        for e in events:
            if e.id in state.pending or e.id in state.done:
                continue
            state.pending[e.id] = {"event": e.to_dict(), "todo": policy_actions(cfg, e), "attempts": 0, "ts": now.timestamp()}
        state.save()                                    # events are durable before any action runs
        env = act.Env(cfg, root, out, state, index, client, aliases, now, meta, opts.sources_path, **opts.env_overrides)
        summary["actions"] = run_actions(state, env)
        summary["pending_left"] = len(state.pending)
        _atomic_json(out / "status.json", summary)
        return summary
