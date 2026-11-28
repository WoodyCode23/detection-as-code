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

import random
from collections.abc import Callable
from dataclasses import dataclass, field

from .agent.loop import Yield
from .backends.base import BackendError
from .backends.http import request_json
from .clock import SystemClock, TimeWindow, parse_windows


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
    def __init__(self, host: str, cfg: PoliteConfig, http: Callable = request_json, clock=None, rng: random.Random | None = None):
        self.host = host.rstrip("/")
        self.cfg = cfg
        self.http = http
        self.clock = clock or SystemClock()
        self.rng = rng or random.Random()
        self.quiet: list[TimeWindow] = parse_windows(cfg.quiet_hours)
        self.loaded_by_us: set[str] = set()

    # -- observations ---------------------------------------------------
    def resident(self) -> tuple[list[str], float]:
        """Names of resident models, and how long the call took. Read-only."""
        t0 = self.clock.monotonic()
        data = self.http("GET", f"{self.host}/api/ps", None, None, 10.0)
        took = self.clock.monotonic() - t0
        names = [m.get("name") or m.get("model") or "?" for m in data.get("models", [])]
        # Forget models that have left memory, so a later client's copy is never mistaken for ours.
        self.loaded_by_us &= set(names)
        return names, took

    def in_quiet_hours(self) -> TimeWindow | None:
        now = self.clock.now()
        return next((w for w in self.quiet if w.contains(now)), None)

    def _foreign(self, names: list[str], model: str) -> list[str]:
        out = []
        for n in names:
            if n in self.loaded_by_us:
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
        return ""

    # -- the entry points the worker uses --------------------------------
    def wait_for_turn(self, model: str, on_wait=None) -> Turn:
        """Block until the GPU is ours to use, or give up after max_wait_seconds.
        on_wait(reason, seconds_until_next_check) is called before every sleep, so a monitor can show the wait."""
        waited = 0.0
        while True:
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

    def note_started(self, model: str, resident_before: list[str]) -> None:
        """After the first model call: if nothing was resident before and our model is now, we loaded it."""
        if not resident_before:
            try:
                names, _ = self.resident()
            except BackendError:
                return
            if model in names:
                self.loaded_by_us.add(model)

    def release(self, model: str) -> bool:
        """Unload a model, but only one we loaded and only if nothing else is resident. Returns True if sent."""
        if model not in self.loaded_by_us:
            return False
        try:
            names, _ = self.resident()
        except BackendError:
            return False
        if names != [model]:
            return False
        try:
            self.http("POST", f"{self.host}/api/generate", {"model": model, "keep_alive": 0}, None, 30.0)
        except BackendError:
            return False
        self.loaded_by_us.discard(model)
        return True
