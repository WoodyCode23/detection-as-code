"""Preflight: every check must pass or the night does not start (and nothing on the PC has been touched)."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

MIN_MINUTES_LEFT = 10


@dataclass
class Preflight:
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    missing_models: set[str] = field(default_factory=set)
    unreachable_workers: set[str] = field(default_factory=set)

    @property
    def ok(self) -> bool:
        return not self.failures


def _have(tags: set[str], wanted: str) -> bool:
    bare = {t[:-7] if t.endswith(":latest") else t for t in tags}
    return wanted in tags or (wanted[:-7] if wanted.endswith(":latest") else wanted) in bare


def run_preflight(cfg: dict, plan, registry, settings, launcher, http, now: float, until_ts: float, free_bytes=None) -> Preflight:
    pf = Preflight()
    hours = (until_ts - now) / 3600
    if hours > cfg["max_hours"]:
        pf.failures.append(f"end_time {cfg['end_time']} is {hours:.1f} hours away (limit {cfg['max_hours']}); refusing a night that long")
    elif (until_ts - now) < MIN_MINUTES_LEFT * 60:
        pf.failures.append(f"only {(until_ts - now) / 60:.0f} minutes until end_time {cfg['end_time']}")

    # Ollama answers, and the plan's models are downloaded. Hosts are read from the registry, never from a request.
    tags_by_host: dict[str, set[str] | None] = {}
    for worker, mach in plan.machines.items():
        wcfg = settings.workers.get(worker)
        if wcfg is None:
            continue
        local = worker in cfg["ollama"]["local_workers"]
        for hk in wcfg.hosts:
            url = registry.hosts.get(hk)
            if not url:
                continue
            if hk not in tags_by_host:
                status, doc = http("GET", url.rstrip("/") + "/api/tags", {}, None, 10.0)
                tags_by_host[hk] = ({m.get("name", "") for m in doc.get("models", []) if isinstance(m, dict)}
                                    if status == 200 and isinstance(doc, dict) else None)
            tags = tags_by_host[hk]
            if tags is None:
                if local:
                    pf.failures.append(f"Ollama for worker {worker} ({hk}) does not answer")
                else:
                    pf.unreachable_workers.add(worker)
                    pf.warnings.append(f"Ollama for worker {worker} ({hk}) does not answer; its models are skipped tonight")
                continue
            for m in mach.models:
                spec = registry.models.get(m)
                if spec and spec.backend == "ollama" and spec.host == hk and not _have(tags, spec.model):
                    pf.missing_models.add(m)

    models_dir = cfg["ollama"]["models_dir"]
    if models_dir:
        try:
            free = free_bytes(models_dir) if free_bytes else shutil.disk_usage(Path(models_dir)).free
        except OSError:
            pf.failures.append(f"cannot read free space of {models_dir}")
        else:
            if free / 1e9 < cfg["ollama"]["min_free_gb"]:
                pf.failures.append(f"model folder has {free / 1e9:.0f} GB free; need {cfg['ollama']['min_free_gb']} GB")

    mem = launcher.gpu_memory()
    if mem is None:
        pf.warnings.append("nvidia-smi not available: GPU busy check skipped")
    elif mem[0] / mem[1] > cfg["gpu"]["busy_fraction"]:
        msg = f"GPU is {mem[0] / mem[1]:.0%} used by something else (threshold {cfg['gpu']['busy_fraction']:.0%})"
        (pf.failures if cfg["gpu"]["busy_action"] == "block" else pf.warnings).append(msg)
    return pf
