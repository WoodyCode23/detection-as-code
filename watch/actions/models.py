"""models: pull a new or updated model into the LOCAL Ollama and queue its sandbox grid. Only for auto_pull families.

Gates, in order: the family is auto_pull; the size (from the registry manifest) fits the model budget (budget_gb in
sandbox/model-lineup.yaml, counting the lineup plus everything this watcher already pulled); the size fits a tier the target
machine can run (gpu: VRAM; mixed: VRAM plus half the RAM; ram: VRAM plus 75% of the RAM) and that tier is allowed in config.
The pull is POST /api/pull with stream on the local Ollama only (the config refuses any non-loopback URL). The generated
registry entry goes to sandbox/models.yaml (gitignored) by write-then-rename; the committed example is never touched."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml
from sandbox.backends import registry as sbx_registry
from sandbox.config import load_settings
from sandbox.queue import JobQueue
from sandbox.scenarios import expand, load_scenarios

from ..config import FAMILY_RE, LOOPBACK, TAG_RE
from ..detectors.models import fetch_manifest
from ..events import Event
from . import Env

MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_LINE = 65536
MAX_AUTO_PULLED = 500


class ModelActionError(Exception):
    pass


def tier_for(size_gb: float, vram_gb: float, ram_gb: float) -> str | None:
    if size_gb <= vram_gb:
        return "gpu"
    if size_gb <= vram_gb + 0.5 * ram_gb:
        return "mixed"
    if size_gb <= vram_gb + 0.75 * ram_gb:
        return "ram"
    return None


def lineup_budget(lineup_path: Path) -> tuple[float | None, float]:
    """(budget_gb, GB the committed lineup already claims)."""
    try:
        doc = yaml.safe_load(Path(lineup_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None, 0.0
    models = doc.get("models") if isinstance(doc, dict) else None
    used = sum(float(m["gb"]) for m in (models or []) if isinstance(m, dict) and isinstance(m.get("gb"), (int, float)))
    budget = doc.get("budget_gb") if isinstance(doc, dict) else None
    return (float(budget) if isinstance(budget, (int, float)) and not isinstance(budget, bool) else None), used


def registry_key(model: str) -> str:
    return "watch_" + re.sub(r"[^a-z0-9]+", "_", model.lower()).strip("_")


def ollama_pull(url: str, model: str, timeout: float) -> tuple[bool, str]:
    """POST /api/pull {"model": ..., "stream": true} on the local Ollama, reading the newline-delimited progress to its end."""
    if not MODEL_RE.match(model):
        return False, "bad model name"
    m = re.match(r"^http://([^/:]+|\[::1\])(:\d{1,5})?/?$", url)
    if not m or m.group(1) not in LOOPBACK:
        return False, "refusing a non-local Ollama url"
    req = urllib.request.Request(url.rstrip("/") + "/api/pull", data=json.dumps({"model": model, "stream": True}).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    deadline = time.monotonic() + timeout
    last = ""
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            while time.monotonic() < deadline:
                line = resp.readline(MAX_LINE + 1)
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("error"):
                    return False, str(msg["error"])[:200]
                last = str(msg.get("status", ""))[:80]
                if last == "success":
                    return True, "success"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"
    return False, f"pull did not finish (last status: {last or 'none'})"


def write_registry_entry(path: Path, example: Path, key: str, model: str, host_key: str, ollama_url: str) -> bool:
    """Add `key` to the local registry, creating it from the example if absent. Atomic; returns False if already present."""
    path = Path(path)
    if path.name != "models.yaml" or path.resolve() == Path(example).resolve():
        raise ModelActionError("refusing to write anywhere but a local models.yaml")
    src = path if path.is_file() else Path(example)
    doc = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise ModelActionError("the model registry is not a mapping")
    models = doc.setdefault("models", {}) or {}
    doc["models"] = models
    if key in models:
        return False
    hosts = doc.setdefault("hosts", {}) or {}
    doc["hosts"] = hosts
    hosts.setdefault(host_key, ollama_url)
    models[key] = {"backend": "ollama", "host": host_key, "model": model, "context": 8192, "tool_mode": "native", "keep_alive": "2m"}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="models.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# Local model registry (gitignored). Entries named watch_* were added by `python -m watch`.\n")
            yaml.safe_dump(doc, fh, sort_keys=False)
        sbx_registry.load_registry(Path(tmp))          # refuse to install a file the sandbox could not load
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def enqueue_grid(env: Env, key: str) -> tuple[int, int]:
    mc = env.cfg["models"]
    settings = load_settings(base=env.root)
    queue_path = env.queue_path or settings.queue
    reg = sbx_registry.load_registry(env.registry_path)
    scenarios = load_scenarios()
    ids = [s for s in (mc["scenarios"] or list(scenarios)) if s in scenarios]
    jobs = []
    for sid in ids:
        for spec in expand(scenarios[sid], [key], mc["seeds"], [key]):
            m = reg.get(spec.model)
            jobs.append((spec, m.host, m.backend))
    queue = JobQueue(queue_path, max_attempts=settings.max_attempts)
    try:
        return queue.enqueue(jobs)
    finally:
        queue.close()


def handle(e: Event, env: Env) -> dict:
    mc = env.cfg["models"]
    fam, tag = e.detail.get("family"), e.detail.get("tag")
    if not (isinstance(fam, str) and isinstance(tag, str) and FAMILY_RE.match(fam) and TAG_RE.match(tag)):
        return {"outcome": "rejected", "detail": "bad family or tag"}
    cfam = next((f for f in mc["families"] if f["name"] == fam), None)
    if not cfam or not cfam["auto_pull"]:
        return {"outcome": "notify_only", "detail": f"{fam} is not an auto_pull family"}
    model = f"{fam}:{tag}"
    if mc["max_pulls_per_run"] <= env.run_counts.get("pulls", 0):
        return {"outcome": "deferred", "retry": True, "detail": "pull limit for this run reached"}
    size = e.detail.get("size_gb")
    if not isinstance(size, (int, float)):
        m = env.manifest_fn(fam, tag) if env.manifest_fn else fetch_manifest(env.client, fam, tag)
        size = m[1] if m else None
    if not isinstance(size, (int, float)) or size <= 0:
        return {"outcome": "skipped_unknown_size", "detail": "the registry did not report a size, so the budget cannot be checked"}
    budget, used = lineup_budget(env.lineup_path)
    pulled = env.state.meta.setdefault("auto_pulled", {})
    used += sum(v for v in pulled.values() if isinstance(v, (int, float)))
    if budget is not None and used + size > budget and model not in pulled:
        return {"outcome": "skipped_budget", "detail": f"{size} GB would pass the {budget:g} GB budget ({used:.1f} GB claimed)"}
    t = mc["target"]
    tier = tier_for(size, t["vram_gb"], t["ram_gb"])
    if tier is None or tier not in mc["tiers"]:
        return {"outcome": "skipped_tier", "detail": f"{size} GB does not fit an allowed tier on this machine ({tier or 'too large'})"}
    ok, msg = (env.pull_fn or ollama_pull)(mc["ollama_url"], model, mc["pull_timeout_s"])
    env.run_counts["pulls"] = env.run_counts.get("pulls", 0) + 1
    if not ok:
        raise ModelActionError(f"pull of {model} failed: {msg}")
    pulled[model] = size
    for k in list(pulled)[: max(0, len(pulled) - MAX_AUTO_PULLED)]:
        del pulled[k]
    key = registry_key(model)
    reg_path = env.registry_path or sbx_registry.REGISTRY_PATH
    env.registry_path = reg_path
    write_registry_entry(reg_path, sbx_registry.EXAMPLE_PATH, key, model, mc["registry_host"], mc["ollama_url"])
    added, existing = enqueue_grid(env, key)
    return {"outcome": "pulled", "model": model, "tier": tier, "size_gb": size, "registry_key": key, "jobs_added": added, "jobs_existing": existing}


def run(events: list[Event], env: Env) -> dict:
    results = {}
    retry = False
    for e in events:
        r = handle(e, env)
        results[e.key] = r
        retry = retry or bool(r.get("retry"))
    out = {"outcome": "ok", "models": results, "pulled": [r["model"] for r in results.values() if r.get("outcome") == "pulled"]}
    if retry:
        out["retry"] = True
    return out
