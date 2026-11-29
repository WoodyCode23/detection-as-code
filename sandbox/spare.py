"""Spare capacity mode for a worker: a guest on a PC that is being used.

Two jobs, both decided from numbers measured on this host (hoststats):
  * blocker(): is the owner using the machine right now? (free RAM under the floor, commit over the limit, GPU memory or
    utilisation used by another program, optionally recent keyboard or mouse input)
  * choose(): of the models with pending work, which is the highest-priority one that fits the CURRENT headroom?

The thresholds come from <sandbox output folder>/spare.json, written by the nightops controller from its config, so the
worker command line stays fixed. A missing or damaged file means the defaults below. Nothing here starts a process."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, fields
from pathlib import Path

from .slots import kv_gb_per_slot, kv_total_gb, largest_fitting

SPARE_FILE = "spare.json"
OVERHEAD_GB = 0.5          # context cache and runtime buffers on top of the model file
MID_JOB_SLACK_GB = 1.5     # a running job's own model already took the memory the fit check reserved for it


@dataclass
class SpareConfig:
    ram_floor_gb: float = 4.0            # pause when free RAM is under this
    ram_tier_keep_free_gb: float = 6.0   # a RAM-tier model must leave at least this much RAM free after loading
    commit_pause_pct: float = 90.0       # pause when commit charge is over this
    other_vram_gb: float = 2.0           # pause when other programs hold more than this much GPU memory
    other_gpu_util_pct: float = 50.0     # pause (between jobs) when GPU utilisation is over this with no job of ours running
    input_idle_minutes: float = 0.0      # 0 = off; else pause when there was keyboard or mouse input in the last N minutes
    vram_margin_gb: float = 0.3
    poll_seconds: float = 30.0
    sample_ttl_seconds: float = 5.0

    @classmethod
    def from_dict(cls, d) -> SpareConfig:
        base = cls()
        if not isinstance(d, dict):
            return base
        for f in fields(cls):
            v = d.get(f.name)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100000:
                setattr(base, f.name, float(v))
        base.poll_seconds = max(base.poll_seconds, 5.0)
        return base

    @classmethod
    def load(cls, out_dir: Path) -> SpareConfig:
        try:
            return cls.from_dict(json.loads((Path(out_dir) / SPARE_FILE).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return cls()


class SpareGate:
    """probe: has sample() -> HostSample. resident: () -> (VRAM GB, RAM GB) held by Ollama's loaded models, which Ollama
    swaps out when the next model needs the room, so they count as free. lineup: {ollama tag: {"gb":..,"tier":..}}."""

    def __init__(self, cfg: SpareConfig, probe, resident=lambda: (0.0, 0.0), lineup: dict | None = None, registry=None, now=None,
                 kv_gb_override: float | None = None):
        self.cfg, self.probe, self.resident = cfg, probe, resident
        self.kv_gb_override = kv_gb_override        # workers.yaml kv_gb_per_slot; None = estimated from the model size
        self.lineup = lineup or {}
        self.registry = registry
        self._now = now or time.monotonic
        self._cached = None
        self._at = -1e9

    def sample(self, fresh: bool = False):
        t = self._now()
        if fresh or self._cached is None or t - self._at >= self.cfg.sample_ttl_seconds:
            self._cached, self._at = self.probe.sample(), t
        return self._cached

    # -- is the owner using the machine? ------------------------------------------------------------------------
    def blocker(self, during_job: bool = False) -> str:
        c, s = self.cfg, self.sample()
        floor = max(1.0, c.ram_floor_gb - MID_JOB_SLACK_GB) if during_job else c.ram_floor_gb
        if s.ram_free_gb is not None and s.ram_free_gb < floor:
            return f"free RAM is {s.ram_free_gb:.1f} GB, under the {floor:.1f} GB floor"
        pct = self._commit_pct_without_ours(s)
        if pct is not None and pct > c.commit_pause_pct:
            return f"commit charge is {pct:.0f}% without our own model, over {c.commit_pause_pct:.0f}%"
        if s.vram_used_gb is not None:
            try:
                ours = max(float(self.resident()[0]), 0.0)
            except Exception:
                ours = 0.0
            ours = max(ours, getattr(s, "ollama_vram_gb", None) or 0.0)  # /api/ps under-reports some models
            other = max(s.vram_used_gb - ours, 0.0)
            if other > c.other_vram_gb:
                return f"another program is using {other:.1f} GB of GPU memory"
        if not during_job and s.gpu_util is not None and s.gpu_util > c.other_gpu_util_pct:
            return f"the GPU is {s.gpu_util:.0f}% busy with another program"
        if c.input_idle_minutes > 0 and s.idle_s is not None and s.idle_s < c.input_idle_minutes * 60:
            return f"you used the keyboard or mouse in the last {c.input_idle_minutes:g} minutes"
        return ""

    def _commit_pct_without_ours(self, s) -> float | None:
        """Commit charge minus what Ollama's loaded models hold. Without this, loading our own model pushes commit over
        the limit and the worker then pauses for a reason it caused itself, holding the model the whole time."""
        if s.commit_used_gb is None or not s.commit_limit_gb:
            return s.commit_pct
        try:
            r_vram, r_ram = (float(x) for x in self.resident())
        except Exception:
            r_vram, r_ram = 0.0, 0.0
        return 100.0 * max(s.commit_used_gb - r_vram - r_ram, 0.0) / s.commit_limit_gb

    # -- which model fits right now? ------------------------------------------------------------------------------
    def size_of(self, name: str) -> tuple[float | None, str]:
        """(GB, tier) for a registry model name. GB is None when nothing says how big it is."""
        spec = self.registry.get(name) if self.registry is not None else None
        if spec is None:
            return None, ""
        row = self.lineup.get(spec.model) or {}
        gb = row.get("gb")
        if gb is None and spec.params_b:
            gb = round(spec.params_b * 0.6, 1)           # about 4.8 bits per weight
        tier = row.get("tier", "")
        return (float(gb) if gb is not None else None), tier

    def kv_for(self, name: str) -> float:
        """Context cache GB one parallel slot of this model needs."""
        spec = self.registry.get(name) if self.registry is not None else None
        gb, _ = self.size_of(name)
        return kv_gb_per_slot(getattr(spec, "params_b", None), gb, self.kv_gb_override)

    def fits(self, name: str, slots: int = 1) -> tuple[bool, str]:
        """Does the model fit the headroom now, with the context cache of `slots` parallel slots on top of it?"""
        spec = self.registry.get(name) if self.registry is not None else None
        if spec is not None and spec.backend != "ollama":
            return True, "needs no local memory"
        gb, tier = self.size_of(name)
        if gb is None:
            return False, f"{name}: size unknown"
        s, c = self.sample(fresh=True), self.cfg
        try:
            r_vram, r_ram = (float(x) for x in self.resident())
        except Exception:
            r_vram, r_ram = 0.0, 0.0
        kv = kv_total_gb(self.kv_for(name), slots)
        need = gb + OVERHEAD_GB + kv
        vram_free = (s.vram_free_gb or 0.0) + r_vram
        spill = max(need - max(vram_free - c.vram_margin_gb, 0.0), 0.0)
        if s.ram_free_gb is None:
            return (spill == 0), f"{name}: RAM not readable" if spill else "fits in GPU memory"
        if s.commit_used_gb is not None and s.commit_limit_gb:
            commit_after = 100.0 * (s.commit_used_gb - r_vram - r_ram + need) / s.commit_limit_gb
            if commit_after > c.commit_pause_pct:
                return False, (f"{name}: loading it would take commit charge to {commit_after:.0f}% "
                               f"(limit {c.commit_pause_pct:.0f}%)")
        ram_after = s.ram_free_gb + r_ram - spill
        keep = c.ram_tier_keep_free_gb if tier == "ram" else c.ram_floor_gb
        if ram_after >= keep:
            return True, f"{name} fits ({ram_after:.1f} GB RAM would stay free)"
        return False, (f"{name} needs about {need:.1f} GB" + (f" ({kv:.1f} GB of it context cache for {slots} slots)" if kv else "")
                       + f" and would leave {max(ram_after, 0):.1f} GB RAM free (needs {keep:.0f})")

    def slots_for(self, name: str, wanted: int) -> tuple[int, str]:
        """How many parallel slots of this model fit now: the largest number up to `wanted`, at least 1 (a model that does
        not fit even at one slot is never picked, see choose). The text says why when it is fewer than wanted."""
        n = largest_fitting(lambda k: self.fits(name, k)[0], wanted) or 1
        if n >= wanted:
            return n, ""
        return n, f"{name}: running {n} of {wanted} slots, the context cache for {wanted} would not fit"

    def choose(self, pending_models: list[str]) -> tuple[str | None, list[str]]:
        """The first model, in priority order, that fits now (at one slot: fewer slots are handled by slots_for).
        Also returns why the ones before it were skipped."""
        skipped: list[str] = []
        for name in pending_models:
            ok, why = self.fits(name)
            if ok:
                return name, skipped
            skipped.append(why)
        return None, skipped
