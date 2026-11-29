"""Plans (overnight/plans/<name>.yaml): what to run, on which machine, in which priority; and sizing it to the night."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

from .api import plan_path
from .common import NAME_RE, WORKER_RE

PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["machines"],
    "properties": {
        "name": {"type": "string", "pattern": NAME_RE.pattern},
        "description": {"type": "string", "maxLength": 300},
        "scenarios": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "maxLength": 64}},
        "seeds": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "integer", "minimum": 0}},
        "machines": {
            "type": "object", "minProperties": 1,
            "propertyNames": {"pattern": WORKER_RE.pattern},
            "additionalProperties": {
                "type": "object", "additionalProperties": False, "required": ["models"],
                "properties": {
                    "models": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "maxLength": 100}},
                    "capacity_factor": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
                },
            },
        },
    },
}


class PlanError(ValueError):
    pass


@dataclass
class Machine:
    worker: str
    models: list[str]               # priority order: first is most important
    capacity_factor: float = 1.0    # share of the night this machine can really use (a polite guest yields a lot)


@dataclass
class Plan:
    name: str
    description: str
    scenarios: list[str]            # scenario ids, or ["*"] for all
    seeds: list[int]                # empty: each scenario's own seeds
    machines: dict[str, Machine]


def parse_plan(name: str, doc) -> Plan:
    if not isinstance(doc, dict):
        raise PlanError(f"plan {name}: expected a mapping")
    errs = [f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}" for e in jsonschema.Draft202012Validator(PLAN_SCHEMA).iter_errors(doc)]
    if errs:
        raise PlanError(f"plan {name}: " + "; ".join(errs))
    if doc.get("name", name) != name:
        raise PlanError(f"plan {name}: name {doc['name']!r} must match the file name")
    return Plan(name, doc.get("description", ""), list(doc.get("scenarios") or ["*"]), list(doc.get("seeds") or []),
                {w: Machine(w, list(m["models"]), float(m.get("capacity_factor", 1.0))) for w, m in doc["machines"].items()})


def load_plan(name: str, plans_dir: Path | None = None) -> Plan:
    p = plan_path(name, plans_dir)
    if p is None:
        raise PlanError(f"unknown plan {name!r}")
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PlanError(f"plan {name}: {exc}") from None
    return parse_plan(name, doc)


# -- estimates --------------------------------------------------------------------------------------------------

def measured_seconds(results: list[dict], throughput_factor: float = 1.0) -> dict[str, float]:
    """Median seconds of the night one run takes, for each model, from past sandbox results.

    A run that ran alone took its wall time of the night; with throughput_factor above 1 (the worker will run several at once)
    that is shortened by the factor. A run that already ran beside others (its row says concurrency above 1) took its wall time
    while sharing the GPU, so it is divided by the number that ran together instead, and the factor is not applied twice."""
    per: dict[str, list[float]] = {}
    for r in results:
        w = r.get("wall_s")
        if isinstance(w, (int, float)) and w > 0 and r.get("model"):
            c = r.get("concurrency")
            share = c if isinstance(c, int) and not isinstance(c, bool) and c > 1 else throughput_factor
            per.setdefault(r["model"], []).append(float(w) / max(share, 1.0))
    return {m: statistics.median(v) for m, v in per.items()}


def lineup_tiers(lineup_doc: dict) -> dict[str, str]:
    return {m["tag"]: m["tier"] for m in (lineup_doc or {}).get("models", []) if "tag" in m and "tier" in m}


def estimate(model_name: str, model_tag: str, measured: dict[str, float], tiers: dict[str, str],
             defaults: dict[str, float]) -> tuple[float, str]:
    """(seconds per run, where it came from: measured | tier:<t> | tier:mixed)."""
    if model_name in measured:
        return measured[model_name], "measured"
    tier = tiers.get(model_tag, "mixed")
    return float(defaults.get(tier, defaults.get("mixed", 600))), f"tier:{tier}"


# -- sizing -----------------------------------------------------------------------------------------------------

@dataclass
class PlannedJob:
    spec: object
    host: str
    backend: str
    machine: str
    est_s: float


@dataclass
class MachinePlan:
    worker: str
    jobs: list[PlannedJob] = field(default_factory=list)
    trimmed: int = 0                 # jobs that did not fit in the night
    already_done: int = 0
    budget_s: float = 0.0
    est_s: float = 0.0
    sources: dict[str, str] = field(default_factory=dict)   # model -> where its estimate came from


@dataclass
class Sizing:
    machines: dict[str, MachinePlan] = field(default_factory=dict)
    dropped: list[tuple[str, str]] = field(default_factory=list)     # (what, why)

    def all_jobs(self) -> list[PlannedJob]:
        return [j for m in self.machines.values() for j in m.jobs]


def model_served_by(spec, worker_cfg) -> bool:
    if spec.host:
        return spec.host in worker_cfg.hosts
    return (spec.backend == "scripted" and worker_cfg.scripted) or spec.backend in worker_cfg.backends


def size_plan(plan: Plan, registry, settings, scenarios: dict, budget_s: float, results: list[dict], lineup: dict,
              sizing_cfg: dict, missing_models: set[str] | None = None, unreachable_workers: set[str] | None = None) -> Sizing:
    """Turn a plan into the jobs that fit before the end of the night.

    Order inside a machine: seed by seed, so a night cut short still has every model at the same depth; within a seed,
    the plan's model priority, then scenario and condition. A machine takes jobs from the front until its budget is spent.
    """
    from sandbox.scenarios import expand

    missing_models = missing_models or set()
    unreachable_workers = unreachable_workers or set()
    out = Sizing()
    tiers = lineup_tiers(lineup)
    done_ids = {r["job_id"] for r in results if "job_id" in r}
    chosen = [s for sid, s in scenarios.items() if plan.scenarios == ["*"] or sid in plan.scenarios]
    for sid in plan.scenarios:
        if sid != "*" and sid not in scenarios:
            out.dropped.append((sid, "unknown scenario"))
    for worker, mach in plan.machines.items():
        wcfg = settings.workers.get(worker)
        if wcfg is None:
            out.dropped.append((worker, "worker is not in the sandbox worker config"))
            continue
        if worker in unreachable_workers:
            out.dropped.append((worker, "its Ollama host did not answer"))
            continue
        factor = max(float(getattr(wcfg, "throughput_factor", 1.0) or 1.0), 0.01)
        measured = measured_seconds(results, factor)
        mp = MachinePlan(worker, budget_s=budget_s * mach.capacity_factor)
        usable: list[str] = []
        for m in mach.models:
            if m not in registry.models:
                out.dropped.append((m, "not in the model registry"))
            elif not model_served_by(registry.models[m], wcfg):
                out.dropped.append((m, f"not served by worker {worker}"))
            elif m in missing_models:
                out.dropped.append((m, "not downloaded"))
            else:
                usable.append(m)
        seeds_all = plan.seeds
        candidates: list[tuple[int, int, PlannedJob]] = []
        for mi, m in enumerate(usable):
            spec_m = registry.models[m]
            secs, src = estimate(m, spec_m.model, measured, tiers, sizing_cfg["default_seconds"])
            if src != "measured":
                secs /= factor                      # the tier defaults are one-at-a-time seconds
            secs += sizing_cfg["overhead_seconds"]
            mp.sources[m] = src
            for sc in chosen:
                for js in expand(sc, [m], seeds_all or None):
                    candidates.append((js.seed, mi, PlannedJob(js, spec_m.host, spec_m.backend, worker, secs)))
        candidates.sort(key=lambda c: (c[0], c[1]))   # stable: scenario/condition order kept within a model and seed
        spent, full = 0.0, False
        for _, _, job in candidates:
            if job.spec.job_id in done_ids:
                mp.already_done += 1
            elif full or spent + job.est_s > mp.budget_s * sizing_cfg["utilization"]:
                full = True              # priority order: nothing after the first job that does not fit
                mp.trimmed += 1
            else:
                spent += job.est_s
                mp.jobs.append(job)
        mp.est_s = sum(j.est_s for j in mp.jobs)
        out.machines[worker] = mp
    return out
