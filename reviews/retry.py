"""Retry: requeue work through the sandbox's own queue API, linked to the review item that asked for it.

Modes
  same_seed   put the same job back. The queue and results file key a job by scenario, condition, model and seed,
              so this only works for a job that FAILED (it is reset to pending). A finished job already has a
              result under that key and the sandbox would drop a second one; use new_seeds or other_model then.
  new_seeds   N new seeds (above the highest seed already used for that cell), same model.
  other_model the same cell and seeds on another registry model.
Experiment items apply the mode to every cell of the grid. Rule items cannot be retried here (re-run the tests).
"""

from __future__ import annotations

from sandbox.backends.registry import load_registry
from sandbox.queue import JobQueue
from sandbox.scenarios import JobSpec, expand, load_scenarios

from .items import exp_id
from .sources import Sources
from .store import ReviewError, ReviewStore

MODES = ("same_seed", "new_seeds", "other_model")
MAX_NEW_SEEDS = 20


def _registry(src: Sources):
    return load_registry(src.registry_path)


def _cells(src: Sources, item: dict) -> list[dict]:
    results = src.results()
    if item["type"] == "run":
        return [r for r in results if r["job_id"] == item["job_id"]]
    if item["type"] == "experiment":
        return [r for r in results if exp_id(r["scenario"], r["version"]) == item["id"]]
    raise ReviewError("only run and experiment items can be retried; re-run rule tests from the Rules page")


def _specs_for(src: Sources, queue: JobQueue, cells: list[dict], mode: str, n: int, model: str | None, reg) -> list[tuple[JobSpec, str, str]]:
    scenarios = load_scenarios()
    used: dict[tuple, int] = {}
    for r in src.results():
        k = (r["scenario"], r["condition"], r["model"])
        used[k] = max(used.get(k, 0), r["seed"])
    for scenario, condition, m, top in queue.db.execute("SELECT scenario, condition, model, MAX(seed) FROM jobs GROUP BY scenario, condition, model"):
        k = (scenario, condition, m)
        used[k] = max(used.get(k, 0), top)  # seeds already queued count as used, so two clicks never ask for the same seeds
    out: list[tuple[JobSpec, str, str]] = []
    seen_cells: set[tuple] = set()
    for c in cells:
        scen = scenarios.get(c["scenario"])
        if scen is None:
            raise ReviewError(f"scenario {c['scenario']} is no longer in the repository")
        target = model if mode == "other_model" else c["model"]
        spec_m = reg.models.get(target)
        if spec_m is None:
            raise ReviewError(f"model {target!r} is not in the registry")
        if mode == "new_seeds":
            key = (c["scenario"], c["condition"], c["model"])
            if key in seen_cells:
                continue
            seen_cells.add(key)
            top = used.get(key, 0)
            seeds = [top + i for i in range(1, n + 1)]
        else:
            seeds = [c["seed"]]
        for spec in expand(scen, [target], seeds, [target]):
            if spec.condition == c["condition"]:
                out.append((spec, spec_m.host, spec_m.backend))
    return out


def retry_item(src: Sources, store: ReviewStore, item: dict, mode: str, n: int = 3, model: str | None = None, author: str = "local") -> dict:
    if mode not in MODES:
        raise ReviewError(f"mode must be one of {', '.join(MODES)}")
    if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_NEW_SEEDS:
        raise ReviewError(f"n must be a whole number from 1 to {MAX_NEW_SEEDS}")
    reg = _registry(src)
    if mode == "other_model" and not (isinstance(model, str) and model in reg.models):
        raise ReviewError("choose a model from the registry")
    cells = _cells(src, item)
    if not cells:
        raise ReviewError("this item has no stored result to retry")
    queue = JobQueue(src.queue_path)
    try:
        if mode == "same_seed":
            reset = []
            for c in cells:
                row = queue.get(c["job_id"])
                if row and row["status"] == "failed":
                    queue.db.execute("UPDATE jobs SET status='pending', attempts=0, error=NULL, worker=NULL WHERE job_id=? AND status='failed'", (c["job_id"],))
                    reset.append(c["job_id"])
            if not reset:
                raise ReviewError("the same seed already has a finished result and the sandbox keys results by seed, so it cannot be recorded twice; "
                                  "retry with new seeds or another model")
            jobs, added, existing = reset, len(reset), 0
        else:
            specs = _specs_for(src, queue, cells, mode, n, model, reg)
            added, existing = queue.enqueue(specs)
            jobs = [s.job_id for s, _, _ in specs]
        counts = queue.counts()
    finally:
        queue.close()
    store.record_retry(item["id"], mode, jobs, f"model={model}" if mode == "other_model" else f"n={n}" if mode == "new_seeds" else "", author)
    return {"mode": mode, "jobs": jobs, "added": added, "already_queued": existing, "queue": counts}


def requeue_failed(src: Sources) -> dict:
    """Reset every failed job to pending (the sandbox page's button)."""
    queue = JobQueue(src.queue_path)
    try:
        cur = queue.db.execute("UPDATE jobs SET status='pending', attempts=0, error=NULL, worker=NULL WHERE status='failed'")
        return {"requeued": cur.rowcount, "queue": queue.counts()}
    finally:
        queue.close()
