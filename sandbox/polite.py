"""A polite guest on a shared Ollama server.

The laptop's Ollama is shared with other workloads, and they ALWAYS take priority. Rules this class enforces:

  1. Read-only first: it only asks /api/ps (which models are resident) before and during a job.
  2. If a model it did not load is resident, or the server answers slowly, it yields: sleep, retry.
  3. It never unloads a model it did not load, and never sends an explicit unload for one.
     Our own requests carry a short keep_alive, so a model we loaded leaves memory by itself.
  4. Quiet hours: no work at all inside configured windows, and a running job stops at the next step.
  5. After a job it waits (cooldown) so the other client can take the GPU back.

What /api/ps cannot show: a client using the same model name that we loaded ourselves. With
share_loaded_model false (the default) a resident copy of our model that we did not load also makes
us yield, so another client's model is never touched. Waits use jitter so two guests do not retry in step.
"""

from __future__ import annotations

import json
import random
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .agent.loop import Yield
from .backends.base import BackendError
from .backends.http import request_json
from .clock import SystemClock, TimeWindow, parse_windows
from .live import write_atomic

_KEEP_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s*(ms|s|m|h)?$")
_KEEP_UNIT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, None: 1}


def keepalive_seconds(text, default: float = 300.0) -> float | None:
    """Ollama's keep_alive ("5m", "30m", "1h", 300, -1) in seconds. None means it never expires (negative values)."""
    if isinstance(text, (int, float)):
        return None if text < 0 else float(text)
    m = _KEEP_RE.match(str(text or "").strip())
    if not m:
        return default
    n = float(m.group(1))
    return None if n < 0 else n * _KEEP_UNIT[m.group(2)]


LOAD_GRACE_S = 180.0   # how long a fresh claim survives without Ollama listing the model (a big model can take a while to load)


class LoadStore:
    """The models THIS worker loaded, kept in a small file so a restart still knows them.

    Entry: {model, host, loaded_at (epoch), keep_alive_s (null = never expires)}. A resident model counts as ours only
    while a recorded load for the same host is inside its keep_alive window. Entries go when Ollama stops listing the
    model. A model is never ours just because its name looks familiar."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _read(self) -> list[dict]:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        rows = doc.get("loads") if isinstance(doc, dict) else None
        out = []
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and isinstance(r.get("model"), str) and isinstance(r.get("host"), str)                     and isinstance(r.get("loaded_at"), (int, float)) and (r.get("keep_alive_s") is None or isinstance(r.get("keep_alive_s"), (int, float))):
                out.append({"model": r["model"], "host": r["host"], "loaded_at": float(r["loaded_at"]), "keep_alive_s": r.get("keep_alive_s"),
                            "seen": bool(r.get("seen", True))})
        return out

    def _write(self, rows: list[dict]) -> None:
        try:
            write_atomic(self.path, {"loads": rows})
        except OSError:
            pass

    @staticmethod
    def _valid(r: dict, now: float) -> bool:
        ka = r["keep_alive_s"]
        return ka is None or now < r["loaded_at"] + ka

    def live_models(self, host: str, now: float) -> set[str]:
        return {r["model"] for r in self._read() if r["host"] == host and self._valid(r, now)}

    def record(self, host: str, model: str, now: float, keep_alive_s: float | None, seen: bool = True) -> None:
        rows = [r for r in self._read() if not (r["host"] == host and r["model"] == model)]
        rows.append({"model": model, "host": host, "loaded_at": now, "keep_alive_s": keep_alive_s, "seen": seen})
        self._write(rows)

    def touch(self, host: str, model: str, now: float) -> None:
        rows, hit = self._read(), False
        for r in rows:
            if r["host"] == host and r["model"] == model and self._valid(r, now):
                r["loaded_at"], hit = now, True
        if hit:
            self._write(rows)

    def prune(self, host: str, resident: set[str], now: float) -> None:
        """Drop entries for this host whose model is no longer listed, or whose window has passed."""
        rows = self._read()
        # A claim made just before our first call is not listed until the model has loaded: give it LOAD_GRACE_S.
        keep, changed = [], False
        for r in rows:
            if r["host"] != host:
                keep.append(r); continue
            if r["model"] in resident and self._valid(r, now):
                if not r["seen"]:
                    r = {**r, "seen": True}; changed = True
                keep.append(r)
            elif r["model"] not in resident and not r["seen"] and now - r["loaded_at"] < LOAD_GRACE_S:
                keep.append(r)          # claimed before our first call, still loading
            else:
                changed = True
        if changed:
            self._write(keep)

    def forget(self, host: str, model: str) -> None:
        rows = self._read()
        keep = [r for r in rows if not (r["host"] == host and r["model"] == model)]
        if len(keep) != len(rows):
            self._write(keep)


@dataclass
class PoliteConfig:
    quiet_hours: list[str] = field(default_factory=list)
    poll_seconds: float = 30
    settle_seconds: float = 5
    cooldown_seconds: float = 20
    busy_latency_seconds: float = 3
    max_wait_seconds: float = 0  # 0 = wait forever
    share_loaded_model: bool = False
    jitter: float = 0.5  # each wait is poll_seconds * (1 + random 0..jitter)
    # Only used when the worker has a `stats:` agent and use_for_headroom is on (see docs/stats-agent.md): also yield when the
    # machine's GPU memory or GPU load is taken by a program other than Ollama. Without an agent reading these do nothing.
    other_vram_gb: float = 2.0
    other_gpu_util_pct: float = 60.0
    # Spare capacity mode only (Away ignores it): also yield while someone is using the machine, from the agent's
    # input-idle reading. 0 turns it off.
    input_idle_minutes: float = 10.0

    @classmethod
    def from_dict(cls, d: dict | None) -> PoliteConfig:
        d = d or {}
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown polite settings: {', '.join(sorted(unknown))}")
        return cls(**d)


@dataclass
class Turn:
    ok: bool
    waited_s: float
    reason: str = ""


class PoliteGuest:
    def __init__(self, host: str, cfg: PoliteConfig, http: Callable = request_json, clock=None, rng: random.Random | None = None,
                 store: LoadStore | None = None, stats=None):
        self.host = host.rstrip("/")
        self.cfg = cfg
        self.http = http
        self.clock = clock or SystemClock()
        self.rng = rng or random.Random()
        self.quiet: list[TimeWindow] = parse_windows(cfg.quiet_hours)
        self.store = store
        self.stats = stats          # optional: () -> hoststats.probe.HostSample | None, the remote machine's own numbers
        self._ps_vram_gb = 0.0      # GPU memory held by every model /api/ps listed on the last look
        self.loaded_by_us: set[str] = set()
        self._touched = 0.0
        # Parallel slots share one guest. Its bookkeeping is guarded by a lock, and a model the slots are all about to
        # use counts as ours from the start (in_use), so the second slot does not mistake the first slot's model,
        # which is loading right now, for another client's.
        self._lock = threading.RLock()
        self.in_use: dict[str, int] = {}
        if store is not None:
            self.loaded_by_us = store.live_models(self.host, self._wall())

    def _wall(self) -> float:
        return self.clock.now().timestamp()

    # -- observations ---------------------------------------------------
    def resident(self) -> tuple[list[str], float]:
        """Names of resident models, and how long the call took. Read-only."""
        t0 = self.clock.monotonic()
        data = self.http("GET", f"{self.host}/api/ps", None, None, 10.0)
        took = self.clock.monotonic() - t0
        names = [m.get("name") or m.get("model") or "?" for m in data.get("models", [])]
        try:
            self._ps_vram_gb = sum(max(float(m.get("size_vram") or 0), 0.0) for m in data.get("models", [])) / 1024**3
        except (TypeError, ValueError):
            self._ps_vram_gb = 0.0
        # Forget models that have left memory, so a later client's copy is never mistaken for ours.
        with self._lock:
            if self.store is not None:
                now = self._wall()
                self.loaded_by_us = self.store.live_models(self.host, now) & set(names)
                self.store.prune(self.host, set(names), now)
            else:
                self.loaded_by_us &= set(names)
        return names, took

    def begin_use(self, model: str) -> None:
        with self._lock:
            self.in_use[model] = self.in_use.get(model, 0) + 1

    def end_use(self, model: str) -> None:
        with self._lock:
            n = self.in_use.get(model, 0) - 1
            if n > 0:
                self.in_use[model] = n
            else:
                self.in_use.pop(model, None)

    def is_in_use(self, model: str) -> bool:
        with self._lock:
            return self.in_use.get(model, 0) > 0

    def in_quiet_hours(self) -> TimeWindow | None:
        now = self.clock.now()
        return next((w for w in self.quiet if w.contains(now)), None)

    def _foreign(self, names: list[str], model: str) -> list[str]:
        out = []
        for n in names:
            if n in self.loaded_by_us or self.in_use.get(n):
                continue
            if n == model and self.cfg.share_loaded_model:
                continue
            out.append(n)
        return out

    def blocker(self, model: str) -> str:
        """Why we must not use the GPU right now, or '' when it is fine."""
        if self.in_quiet_hours():
            return "quiet hours"
        try:
            names, took = self.resident()
        except BackendError as exc:
            return f"cannot read /api/ps: {exc}"
        foreign = self._foreign(names, model)
        if foreign:
            return "another client's model is loaded: " + ", ".join(foreign)
        if took > self.cfg.busy_latency_seconds:
            return f"server is busy (/api/ps took {took:.1f}s)"
        return self._agent_blocker()

    def _agent_blocker(self) -> str:
        """With the machine's own numbers (stats agent): is a program other than Ollama using the GPU? '' when the agent
        is off, does not answer, or has no GPU reading, so the guard then behaves exactly as it did without one."""
        if self.stats is None:
            return ""
        try:
            s = self.stats()
        except Exception:
            return ""
        if s is None:
            return ""
        if getattr(self, "mode", "spare") == "spare" and self.cfg.input_idle_minutes > 0 and s.idle_s is not None \
                and s.idle_s < self.cfg.input_idle_minutes * 60:
            return f"the machine is in use (keyboard or mouse in the last {self.cfg.input_idle_minutes:g} minutes)"
        if s.vram_used_gb is not None:
            ours = max(self._ps_vram_gb, getattr(s, "ollama_vram_gb", None) or 0.0)  # /api/ps under-reports some models
            other = max(s.vram_used_gb - ours, 0.0)
            if other > self.cfg.other_vram_gb:
                return f"another program is using {other:.1f} GB of GPU memory"
        if s.gpu_util is not None and s.gpu_util > self.cfg.other_gpu_util_pct and not self.in_use:
            return f"the GPU is {s.gpu_util:.0f}% busy with another program"
        return ""

    # -- the entry points the worker uses --------------------------------
    def wait_for_turn(self, model: str, on_wait=None, should_stop=None) -> Turn:
        """Block until the GPU is ours to use, or give up after max_wait_seconds (or when should_stop() says so).
        on_wait(reason, seconds_until_next_check) is called before every sleep, so a monitor can show the wait."""
        waited = 0.0
        while True:
            if should_stop is not None and should_stop():
                return Turn(False, waited, "stop requested")
            reason = self.blocker(model)
            if not reason:
                # Settle: look again a few seconds later, so we do not race a request that is just starting.
                self.clock.sleep(self.cfg.settle_seconds)
                waited += self.cfg.settle_seconds
                reason = self.blocker(model)
                if not reason:
                    return Turn(True, waited)
            if self.cfg.max_wait_seconds and waited >= self.cfg.max_wait_seconds:
                return Turn(False, waited, reason)
            step = self.cfg.poll_seconds * (1 + self.rng.uniform(0, self.cfg.jitter))
            w = self.in_quiet_hours()
            if w:  # no point polling every 30 s through a whole quiet day
                step = max(step, min(w.seconds_until_end(self.clock.now()), 600))
            if on_wait:
                on_wait(reason, step)
            self.clock.sleep(step)
            waited += step

    def check_during(self, model: str) -> None:
        """Called before every model call of a running job. Raises Yield if we should step aside."""
        reason = self.blocker(model)
        if reason:
            raise Yield(reason)
        self.touch(model)

    def touch(self, model: str, every_s: float = 30.0) -> None:
        """Our model was just used: its keep_alive window starts again (Ollama does the same on every request)."""
        with self._lock:
            if self.store is None or model not in self.loaded_by_us:
                return
            now = self._wall()
            if now - self._touched >= every_s:
                self._touched = now
                self.store.touch(self.host, model, now)

    def claim_load(self, model: str, resident_before: list[str], keep_alive_s: float | None = 300.0) -> None:
        """Before our first call: if the model is not resident, the call we are about to make loads it, so it is ours.
        Recording it up front (not after the first reply) means nothing that stops a job early, a spare-mode yield or a
        sibling slot looking at /api/ps while the model loads, can leave our own model looking like a stranger's. If the
        call fails, the entry is dropped as soon as Ollama no longer lists the model."""
        if model in resident_before:
            return
        with self._lock:
            self.loaded_by_us.add(model)
            if self.store is not None:
                self.store.record(self.host, model, self._wall(), keep_alive_s, seen=False)

    def note_started(self, model: str, resident_before: list[str], keep_alive_s: float | None = 300.0) -> None:
        """After the first model call: if our model was not resident before and is now, we loaded it.

        (It used to require that NOTHING was resident before. On a machine that switches models, the previous model of
        ours is often still resident, so every later load went unrecorded, and after a restart the worker waited out the
        full keep_alive of its own model as if another client had loaded it.)"""
        if model not in resident_before:
            try:
                names, _ = self.resident()
            except BackendError:
                return
            if model in names:
                with self._lock:
                    self.loaded_by_us.add(model)
                    if self.store is not None:
                        self.store.record(self.host, model, self._wall(), keep_alive_s)

    def release(self, model: str, alone: bool = True) -> bool:
        """Unload a model, but only one we loaded. By default only if nothing else is resident (the shared laptop leaves
        a model to expire when another client is also loaded); a worker that is leaving the owner's PC passes
        alone=False and gives its own model back regardless. Never a model we did not load. Returns True if sent."""
        if model not in self.loaded_by_us:
            return False
        try:
            names, _ = self.resident()
        except BackendError:
            return False
        if model not in names or (alone and names != [model]):
            return False
        try:
            self.http("POST", f"{self.host}/api/generate", {"model": model, "keep_alive": 0}, None, 30.0)
        except BackendError:
            return False
        with self._lock:
            self.loaded_by_us.discard(model)
            if self.store is not None:
                self.store.forget(self.host, model)
        return True
