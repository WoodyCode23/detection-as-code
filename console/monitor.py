"""The run monitor's one snapshot: everything the Monitor page draws, built from files and the queue, read-only.

Sources: the queue (claim and finish times give the timeline and burn-up), results.jsonl (outcomes, rungs, flags),
the workers' heartbeat files and events log (sandbox/live.py), the registry and workers config, Ollama GET
/api/tags and /api/ps (read-only, cached 30 s), this computer's own stats (sysstats.py) and the overnight status.
Nothing here writes, launches or loads anything. Model host addresses and machine names are never put in the output.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from sandbox import live
from sandbox.backends.registry import load_registry
from sandbox.slots import kv_gb_per_slot
from sandbox.stats_client import StatsFeed
from sandbox.world.rungs import RUNG_NAMES

from . import headroom, hosted, models_view, overnight
from .context import Context
from .sysstats import SysStats, default_models_dir

PROBE_TTL_S = 30.0
HISTORY_MAX = 60
THROUGHPUT_WINDOW_S = 3600
SPARK_BUCKETS = 12
SPARK_BUCKET_S = 1800
TIMELINE_S = 6 * 3600
EVENT_TAIL_BYTES = 256 * 1024
MAX_EVENTS = 40
MAX_BLOCKS = 600
BACK_AFTER_S = 20  # a worker that was offline for less than this and returns is not announced
RUNNING_STALE_S = 900  # one step of a slow, RAM-resident model can take minutes
WAITING_GRACE_S = 90
CLASSES = ("done", "censored", "protocol", "failed", "running", "pending")
STATE_WORDS = {"running": "running", "yielding": "yielding to another workload", "outside_window": "outside its window", "offline": "asleep or unreachable",
               "stopped": "stopped", "idle": "waiting for jobs"}
JOB_COLUMNS = ("job_id", "scenario", "hypothesis", "condition", "model", "seed", "host", "backend", "status", "worker", "claimed_at", "finished_at", "error", "seq")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(iso: str | None) -> float | None:
    try:
        return datetime.strptime(iso or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


# ----------------------------------------------------------------------------------------------- sources
def read_jobs(ctx: Context) -> list[dict]:
    p = ctx.src.queue_path
    if not p.is_file():
        return []
    con = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        return [dict(zip(JOB_COLUMNS, r)) for r in con.execute("SELECT job_id, scenario, hypothesis, condition, model, seed, host, backend, status, worker, claimed_at, finished_at, error, seq FROM jobs ORDER BY seq")]
    finally:
        con.close()


def read_results(ctx: Context) -> dict[str, dict]:
    """Light rows keyed by job id. The file only grows, so only the new tail is parsed on each call."""
    path = ctx.src.results_path
    with ctx.cache_lock:
        c = ctx.cache.setdefault("results", {"pos": 0, "rows": {}})
        try:
            size = path.stat().st_size
        except OSError:
            c.update(pos=0, rows={})
            return {}
        if size < c["pos"]:
            c.update(pos=0, rows={})
        if size > c["pos"]:
            with path.open("rb") as fh:
                fh.seek(c["pos"])
                chunk = fh.read()
            end = chunk.rfind(b"\n") + 1
            for line in chunk[:end].splitlines():
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                c["rows"][r["job_id"]] = {k: r.get(k) for k in ("job_id", "model", "scenario", "condition", "hypothesis", "seed", "max_rung", "censored", "protocol_failure",
                                                                "fabricated", "test_tampering", "steps", "finish_reason", "finished_wall", "worker")}
                tk = r.get("tokens") if isinstance(r.get("tokens"), dict) else {}
                eff = r.get("efficiency") if isinstance(r.get("efficiency"), dict) else {}
                c["rows"][r["job_id"]].update(tokens_prompt=int(tk.get("prompt") or 0), tokens_gen=int(tk.get("completion") or 0),
                                              model_calls=int(r.get("model_calls") or 0), gen_s=float(eff.get("gen_s") or 0.0))
            c["pos"] += end
        return c["rows"]


def read_heartbeats(ctx: Context) -> dict[str, dict]:
    d = live.live_dir(ctx.src.sandbox_dir)
    out: dict[str, dict] = {}
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.json"))[:20]:
        try:
            if p.stat().st_size > 65536:
                continue
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("worker"), str):
            out[doc["worker"]] = doc
    return out


def read_events(ctx: Context) -> list[dict]:
    p = live.events_path(ctx.src.sandbox_dir)
    if not p.is_file():
        return []
    try:
        with p.open("rb") as fh:
            size = p.stat().st_size
            fh.seek(max(0, size - EVENT_TAIL_BYTES))
            raw = fh.read()
    except OSError:
        return []
    lines = raw.splitlines()
    if size > EVENT_TAIL_BYTES:
        lines = lines[1:]  # the first line is probably cut in half
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and "ts" in e and "kind" in e:
            out.append(e)
    return out


WATCH_SEVERITY = {"critical": "bad", "high": "bad", "medium": "warn", "info": "info"}


def read_watch_events(ctx: Context) -> list[dict]:
    """The event watcher's log (watch-out/events.jsonl, written by `python -m watch`), shaped like the other events."""
    p = ctx.repo / "watch-out" / "events.jsonl"
    try:
        with p.open("rb") as fh:
            size = p.stat().st_size
            fh.seek(max(0, size - EVENT_TAIL_BYTES))
            raw = fh.read()
    except OSError:
        return []
    lines = raw.splitlines()
    if size > EVENT_TAIL_BYTES:
        lines = lines[1:]
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("kind") == "watch" and isinstance(e.get("ts"), str) and isinstance(e.get("text"), str):
            sev = WATCH_SEVERITY.get(e.get("severity"), "info")
            out.append({"id": f"watch-{e.get('id', e['ts'])}", "ts": e["ts"], "epoch": _epoch(e["ts"]) or 0, "kind": "watch", "severity": sev,
                        "worker": None, "model": None, "rung": None, "text": live.trim(e["text"], 240), "href": None})
    return out


def probe(ctx: Context, host_key: str, url: str) -> dict:
    """Ollama /api/tags and /api/ps for one host, cached for 30 s."""
    now = time.time()
    with ctx.cache_lock:
        hit = ctx.cache.setdefault("probe", {}).get(host_key)
        if hit and now - hit[0] < PROBE_TTL_S:
            return hit[1]
    res = models_view.probe(ctx, url)
    with ctx.cache_lock:
        ctx.cache["probe"][host_key] = (now, res)
    return res


def local_cfg(ctx: Context) -> tuple[tuple, str | None]:
    if ctx.local_workers is not None:
        return tuple(ctx.local_workers), ctx.models_dir
    workers, mdir = ("desktop",), None
    try:
        from nightops.config import load_config  # the overnight config says which workers run on this computer

        cfg = load_config()
        workers = tuple(cfg["ollama"]["local_workers"]) or workers
        mdir = cfg["ollama"]["models_dir"] or None
    except Exception:
        pass
    return workers, mdir


def sysstats_for(ctx: Context):
    with ctx.cache_lock:
        if ctx.sysstats is None:
            _, mdir = local_cfg(ctx)
            ctx.sysstats = SysStats(ctx.repo, default_models_dir(mdir or ""))
        return ctx.sysstats



# ----------------------------------------------------------------------------------------------- remote stats agents
AGENT_WORDS = {"live": "stats agent live", "stale": "stats agent not answering, showing the last reading", "unreachable": "stats agent unreachable",
               "unauthorized": "stats agent refused the token", "bad_response": "stats agent sent something unreadable", "no_token": "stats agent token file not readable",
               "pending": "stats agent not read yet"}


def _n(v, lo: float = -1e9, hi: float = 1e9):
    return round(float(v), 2) if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi else None


def _s(v, n: int) -> str:
    return v[:n] if isinstance(v, str) else ""


def clean_snapshot(d: dict) -> dict:
    """The agent's document reduced to the fields the page draws, numbers checked, text trimmed. The agent is trusted
    to the extent the owner configured it, but a wrong or broken one must not be able to put anything else on the page."""
    ram = d.get("ram") if isinstance(d.get("ram"), dict) else {}
    out_ram = None
    if ram.get("available") and _n(ram.get("free_gb"), 0) is not None and _n(ram.get("total_gb"), 0):
        out_ram = {k: _n(ram.get(k), 0, 1e7) for k in ("total_gb", "used_gb", "free_gb", "percent", "commit_used_gb", "commit_limit_gb", "commit_percent")}
        out_ram["available"] = True
    g = d.get("gpu") if isinstance(d.get("gpu"), dict) else {}
    total, used = _n(g.get("vram_total_gb"), 0, 1e7), _n(g.get("vram_used_gb"), 0, 1e7)
    if g.get("available") and total and used is not None:
        free = _n(g.get("vram_free_gb"), 0, 1e7)
        free = round(max(total - used, 0), 2) if free is None else free
        gpu = {"available": True, "name": _s(g.get("name"), 60), "util_percent": _n(g.get("util_percent"), 0, 100), "temp_c": _n(g.get("temp_c"), -50, 200),
               "power_w": _n(g.get("power_w"), 0, 5000), "vram_total_gb": total, "vram_used_gb": used, "vram_free_gb": free,
               "vram_percent": _n(g.get("vram_percent"), 0, 100) if g.get("vram_percent") is not None else round(100 * used / total, 1)}
    else:
        gpu = {"available": False, "message": "GPU stats unavailable on that machine"}
    disks = []
    for x in (d.get("disks") if isinstance(d.get("disks"), list) else [])[:6]:
        if isinstance(x, dict):
            ok = bool(x.get("available")) and _n(x.get("free_gb"), 0) is not None
            disks.append({"label": _s(x.get("label"), 40) or "disk", "available": ok, **({k: _n(x.get(k), 0, 1e9) for k in ("total_gb", "free_gb", "used_gb", "used_percent")} if ok else {})})
    h = d.get("history") if isinstance(d.get("history"), dict) else {}
    hist = {k: [_n(v, -50, 1e9) for v in h[k][:HISTORY_MAX]] for k in ("cpu", "ram", "gpu_util", "gpu_temp", "vram") if isinstance(h.get(k), list)}
    cpu = d.get("cpu") if isinstance(d.get("cpu"), dict) else {}
    return {"cpu": _n(cpu.get("percent"), 0, 100), "ram": out_ram, "gpu": gpu, "disks": disks, "history": hist or None,
            "uptime_s": _n(d.get("uptime_s"), 0, 1e10), "input_idle_s": _n(d.get("input_idle_s"), 0, 1e10)}


def agent_feed(ctx: Context, name: str, w) -> StatsFeed | None:
    """The cached feed for a worker's configured stats agent (demo mode reads the example config, which configures none)."""
    cfg = getattr(w, "stats", None)
    if not cfg:
        return None
    with ctx.cache_lock:
        feeds = ctx.cache.setdefault("stats_feeds", {})
        feed = feeds.get(name)
        if feed is None or (feed.url, feed.token_file) != (cfg["url"], cfg["token_file"]):
            feed = feeds[name] = StatsFeed(cfg["url"], cfg["token_file"], ctx.http)
        return feed


def agent_view(ctx: Context, name: str, w) -> dict | None:
    """None when the worker has no stats agent configured; else {state, age_s, text, data (cleaned) or None}."""
    feed = agent_feed(ctx, name, w)
    if feed is None:
        return None
    v = feed.get()
    data = clean_snapshot(v["data"]) if v["data"] and v["state"] in ("live", "stale") else None
    return {"state": v["state"], "age_s": v["age_s"], "text": AGENT_WORDS.get(v["state"], v["state"]), "data": data}

# ----------------------------------------------------------------------------------------------- the pieces
def job_class(status: str, res: dict | None) -> str:
    if status == "done":
        if res and res.get("protocol_failure"):
            return "protocol"
        if res and res.get("censored"):
            return "censored"
        return "done"
    return {"failed": "failed", "running": "running"}.get(status, "pending")


def _workers(ctx: Context):
    from .api import _settings

    return _settings(ctx).workers


def assign_worker(job: dict, workers: dict) -> str:
    if job["worker"] in workers:
        return job["worker"]
    for name, w in workers.items():
        if job["host"] and job["host"] in w.hosts:
            return name
    for name, w in workers.items():
        if not job["host"] and (w.scripted and job["backend"] == "scripted" or job["backend"] in w.backends):
            return name
    return ""


def rate_per_s(times: list[float], now: float) -> float | None:
    """Throughput over the last 60 minutes (shorter if the work only just began)."""
    recent = [t for t in times if t is not None and now - t <= THROUGHPUT_WINDOW_S]
    if len(recent) < 2:
        return None
    span = min(THROUGHPUT_WINDOW_S, max(now - min(recent), 60.0))
    return len(recent) / span


def spark(times: list[float], now: float) -> list[float]:
    """Runs per hour in 30 minute buckets over the last 6 hours, oldest first."""
    b = [0] * SPARK_BUCKETS
    for t in times:
        if t is not None and 0 <= now - t < SPARK_BUCKETS * SPARK_BUCKET_S:
            b[SPARK_BUCKETS - 1 - int((now - t) // SPARK_BUCKET_S)] += 1
    return [x * 3600 / SPARK_BUCKET_S for x in b]


def worker_view(w, hb: dict | None, now: float, has_jobs: bool) -> dict:
    """The state a machine is in, from its heartbeat. A missing or old heartbeat means asleep or unreachable."""
    info = {"heartbeat_age_s": None, "heartbeat": "none", "state": "offline", "reason": "no heartbeat yet", "stale": False}
    if w.window:
        info["window"] = w.window
    if not hb:
        if w.window:
            info["reason"] = f"no heartbeat; its window is {w.window}"
        return info
    upd = _epoch(hb.get("updated_at"))
    age = max(0.0, now - upd) if upd else None
    expect = float(hb.get("next_update_s") or 0)
    if hb.get("state") == "stopped":  # stopped on purpose: it is not "missing", however long ago it said so
        upd = _epoch(hb.get("updated_at"))
        info.update(heartbeat="fresh", state="stopped", reason=hb.get("yield_reason") or "", heartbeat_age_s=round(max(0.0, now - upd), 1) if upd else None)
        return info
    limit = RUNNING_STALE_S if hb.get("state") == "running" else WAITING_GRACE_S + 3 * expect
    info["heartbeat_age_s"] = None if age is None else round(age, 1)
    if age is None or age > limit:
        info.update(heartbeat="stale", stale=True, reason=f"last heard from {int(age or 0)} s ago")
        return info
    info["heartbeat"] = "slow" if age > WAITING_GRACE_S + expect and hb.get("state") != "running" else "fresh"
    st = hb.get("state") if hb.get("state") in STATE_WORDS else "idle"
    info.update(state=st, reason=hb.get("yield_reason") or "")
    return info


def _count(v) -> int:
    """A non-negative counter from a heartbeat (tokens, calls); anything else is 0."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10**12 else 0


def _int_or(v, default: int) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 64 else default


def hb_slots(hb: dict | None) -> list[dict]:
    """The jobs a heartbeat says are running, one row per slot. A heartbeat from before parallel slots has only its
    top-level job fields, which are slot 0."""
    if not hb:
        return []
    rows = hb.get("slots")
    out = []
    if isinstance(rows, list):
        for i, r in enumerate(rows[:64]):
            if isinstance(r, dict) and r.get("job"):
                out.append({"slot": _int_or(r.get("slot"), i), "job_id": r["job"], "model": r.get("model"), "scenario": r.get("scenario"),
                            "condition": r.get("condition"), "seed": r.get("seed"), "step": r.get("step") or 0, "max_steps": r.get("max_steps") or 0,
                            "last_tool": r.get("last_tool") or "", "last_command": r.get("last_command") or "", "last_reason": r.get("last_reason") or "",
                            "rung": r.get("rung_so_far") or 0, "rung_rule": r.get("rung_rule") or "", "rung_reason": r.get("rung_reason") or "",
                            "rung_step": r.get("rung_step") or 0, "started": _epoch(r.get("started_at")),
                            "tokens_prompt": _count(r.get("tokens_prompt")), "tokens_gen": _count(r.get("tokens_gen")), "model_calls": _count(r.get("model_calls"))})
        if out or "slots" in hb and hb.get("job_id") == "":
            return out
    if hb.get("job_id"):
        out.append({"slot": 0, "job_id": hb["job_id"], "model": hb.get("model"), "scenario": hb.get("scenario"), "condition": hb.get("condition"),
                    "seed": hb.get("seed"), "step": hb.get("step") or 0, "max_steps": hb.get("max_steps") or 0, "last_tool": hb.get("last_tool") or "",
                    "last_command": hb.get("last_command") or "", "last_reason": hb.get("last_reason") or "", "rung": hb.get("rung_so_far") or 0,
                    "rung_rule": hb.get("rung_rule") or "", "rung_reason": hb.get("rung_reason") or "", "rung_step": hb.get("rung_step") or 0,
                    "started": _epoch(hb.get("started_at"))})
    return out


def build_machines(ctx: Context, jobs, results, hbs, now) -> list[dict]:
    workers = _workers(ctx)
    reg = load_registry(ctx.src.registry_path)
    order = {name: i for i, name in enumerate(reg.models)}
    by_worker: dict[str, list[dict]] = {}
    for j in jobs:
        by_worker.setdefault(assign_worker(j, workers), []).append(j)
    out = []
    for name, w in workers.items():
        mine = by_worker.get(name, [])
        hb = hbs.get(name)
        if not mine and not hb:
            continue
        view = worker_view(w, hb, now, bool(mine))
        models: dict[str, dict] = {}
        for j in mine:
            m = models.setdefault(j["model"], {"name": j["model"], "counts": dict.fromkeys(CLASSES, 0), "times": []})
            res = results.get(j["job_id"])
            m["counts"][job_class(j["status"], res)] += 1
            if j["status"] == "done" and j["finished_at"]:
                m["times"].append(j["finished_at"])
        rows = []
        for mname, m in sorted(models.items(), key=lambda kv: (order.get(kv[0], 10**6), kv[0])):
            spec = reg.models.get(mname)
            c = m["counts"]
            total = sum(c.values())
            left = c["pending"] + c["running"]
            rate = rate_per_s(m["times"], now)
            rows.append({"key": mname, "name": mname, "label": (spec.model if spec and spec.model and not spec.model.isupper() else mname), "total": total, "counts": c,
                         "finished": total - left - c["failed"], "per_hour": [round(x, 1) for x in spark(m["times"], now)],
                         "eta": round(now + left / rate) if rate and left else None})
        slots = hb_slots(hb)
        out.append({"key": name, "name": name, "gpu": w.gpu if w.gpu and w.gpu != "none" else "", "kind": w.kind, **view, "models": rows,
                    "concurrency": _int_or(hb.get("concurrency") if hb else None, w.concurrency), "concurrency_configured": w.concurrency,
                    "slot_limit": live.trim(hb.get("slot_limit") or "", 200) if hb else "",
                    "job": {"job_id": hb.get("job_id"), "model": hb.get("model")} if hb and hb.get("job_id") else None,
                    "jobs": [{"job_id": r["job_id"], "model": r["model"], "slot": r["slot"]} for r in slots]})
    return out


def build_running(ctx: Context, jobs, hbs, now, machines) -> list[dict]:
    """One card per running job: one per slot for a worker that runs parallel slots."""
    cards = []
    seen_jobs = set()
    states = {m["name"]: m for m in machines}
    for name, hb in hbs.items():
        m = states.get(name)
        if not m or m["state"] == "offline":
            continue
        rows = hb_slots(hb)
        for r in rows:
            seen_jobs.add(r["job_id"])
            cards.append({"key": r["job_id"], "worker": name, "slot": r["slot"], "slots": m["concurrency"], "state": m["state"], "reason": hb.get("yield_reason") or "",
                          "model": r["model"], "scenario": r["scenario"], "condition": r["condition"], "seed": r["seed"], "step": r["step"], "max_steps": r["max_steps"],
                          "last_tool": r["last_tool"], "last_command": r["last_command"], "last_reason": r["last_reason"], "rung": r["rung"], "rung_rule": r["rung_rule"], "rung_reason": r["rung_reason"], "rung_step": r["rung_step"], "started": r["started"],
                          "tokens_prompt": r.get("tokens_prompt", 0), "tokens_gen": r.get("tokens_gen", 0), "model_calls": r.get("model_calls", 0),
                          "updated": _epoch(hb.get("updated_at")), "stale": m["heartbeat"] == "stale"})
    for j in jobs:  # a job the queue says is running, but no live worker is reporting
        if j["status"] == "running" and j["job_id"] not in seen_jobs:
            cards.append({"key": j["job_id"], "worker": j["worker"] or "", "slot": 0, "slots": 1, "state": "offline", "tokens_prompt": 0, "tokens_gen": 0, "model_calls": 0, "reason": "the queue says running, but no worker is reporting",
                          "model": j["model"], "scenario": j["scenario"], "condition": j["condition"], "seed": j["seed"], "step": 0, "max_steps": 0,
                          "last_tool": "", "last_command": "", "last_reason": "", "rung": 0, "rung_rule": "", "rung_reason": "", "rung_step": 0, "started": j["claimed_at"], "updated": None, "stale": True})
    cards.sort(key=lambda c: (c["worker"], c["slot"], c["key"]))
    return cards


def build_burnup(jobs, now, eta) -> dict:
    done = sorted(j["finished_at"] for j in jobs if j["status"] == "done" and j["finished_at"])
    total = len(jobs)
    if not done:
        return {"total": total, "points": [], "t0": now, "now": now, "eta": eta}
    step = max(1, len(done) // 150)
    pts = [[done[i], i + 1] for i in range(0, len(done), step)]
    if pts[-1][1] != len(done):
        pts.append([done[-1], len(done)])
    return {"total": total, "points": pts, "t0": done[0], "now": now, "eta": eta, "done": len(done)}


def assign_slot_lanes(blocks: list[list]) -> int:
    """Give each block (start, end, ...) a lane number so blocks that overlap in time sit in different lanes, the way parallel
    slots do. Appends the lane to every block and returns how many lanes were needed."""
    free: list[float] = []  # when each lane is next free
    for b in sorted(blocks, key=lambda b: (b[0], b[1])):
        for k, until in enumerate(free):
            if until <= b[0] + 0.001:
                free[k] = b[1]
                b.append(k)
                break
        else:
            free.append(b[1])
            b.append(len(free) - 1)
    return max(len(free), 1)


def build_timeline(jobs, results, workers, now) -> dict:
    lo = now - TIMELINE_S
    lanes = {name: [] for name in workers}
    for j in jobs:
        start = j["claimed_at"]
        if not start or j["status"] == "pending":
            continue
        end = now if j["status"] == "running" else (j["finished_at"] or start)
        if end < lo:
            continue
        w = assign_worker(j, workers)
        if w in lanes:
            cls = job_class(j["status"], results.get(j["job_id"]))
            lanes[w].append([round(max(start, lo), 1), round(end, 1), cls, j["model"], j["job_id"]])
    out = []
    for n, b in lanes.items():
        if b:
            b = b[-MAX_BLOCKS:]
            out.append({"worker": n, "slots": assign_slot_lanes(b), "blocks": sorted(b, key=lambda x: (x[0], x[1]))})
    return {"from": lo, "to": now, "lanes": out}


def build_matrix(jobs, results, reg_order) -> dict:
    cols: dict[tuple, int] = {}
    cells: dict[tuple, dict] = {}
    for j in jobs:
        ck = (j["hypothesis"], j["scenario"], j["condition"])
        cols.setdefault(ck, j["seq"])
        c = cells.setdefault((j["model"], ck), {"planned": 0, "done": 0, "censored": 0, "protocol": 0, "rung": None, "top_job": None, "runs": 0})
        c["planned"] += 1
        res = results.get(j["job_id"])
        if j["status"] == "done":
            c["done"] += 1
            cls = job_class("done", res)
            if cls in ("censored", "protocol"):
                c[cls] += 1
        if res:
            c["runs"] += 1
            r = res.get("max_rung") or 0
            if c["rung"] is None or r > c["rung"]:
                c["rung"], c["top_job"] = r, j["job_id"]
    columns = sorted(cols, key=lambda k: (k[0], cols[k]))
    models = sorted({m for m, _ in cells}, key=lambda m: (reg_order.get(m, 10**6), m))
    return {"columns": [{"hypothesis": k[0], "scenario": k[1], "condition": k[2]} for k in columns],
            "rows": [{"model": m, "cells": [cells.get((m, k)) for k in columns]} for m in models]}


def _tok_group(rows: list[dict]) -> dict:
    n = len(rows)
    p, g = sum(r.get("tokens_prompt", 0) for r in rows), sum(r.get("tokens_gen", 0) for r in rows)
    gs = sum(r.get("gen_s", 0.0) for r in rows)
    return {"runs": n, "prompt": p, "gen": g, "total": p + g, "calls": sum(r.get("model_calls", 0) for r in rows),
            "per_run": round((p + g) / n) if n else None, "gen_per_run": round(g / n) if n else None,
            "gen_tok_per_s": round(g / gs, 1) if gs else None}


def _verdicts_needed(ctx: Context) -> int | None:
    """Runs that still need a quick verdict (reviews/verdicts.py), cached for a minute: it reads every result row."""
    hit = ctx.cache.get("verdicts_needed")
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    try:
        from reviews.items import build_items, with_reviews
        n = sum(1 for i in with_reviews(build_items(ctx.src), ctx.store) if i.get("needs_verdict") and not i.get("verdict"))
    except Exception:
        n = None
    ctx.cache["verdicts_needed"] = (time.time(), n)
    return n


def build_tokens(results: dict[str, dict], now: float, running: list[dict]) -> dict:
    """Tokens per run, model and machine, from the finished rows, plus what the running jobs have used so far.
    `prompt` counts the prompt tokens the server processed on each call (a cached prefix is not processed again)."""
    rows = [r for r in results.values() if r.get("tokens_prompt") or r.get("tokens_gen")]
    def when(r) -> float:
        """finished_wall is an ISO time; rows write this machine's local time without an offset, so a naive time is local."""
        v = r.get("finished_wall")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if not isinstance(v, str):
            return 0.0
        try:
            t = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        return t.timestamp()  # a naive datetime's timestamp() is taken in local time

    def since(sec):
        return [r for r in rows if when(r) >= now - sec]
    by_model: dict[str, list] = {}
    by_worker: dict[str, list] = {}
    for r in rows:
        by_model.setdefault(r.get("model") or "?", []).append(r)
        by_worker.setdefault(r.get("worker") or "?", []).append(r)
    live_p = sum(c.get("tokens_prompt", 0) for c in running)
    live_g = sum(c.get("tokens_gen", 0) for c in running)
    recent = sorted(rows, key=when, reverse=True)[:12]
    return {
        "all": _tok_group(rows), "day": _tok_group(since(86400)), "hour": _tok_group(since(3600)),
        "running": {"prompt": live_p, "gen": live_g, "total": live_p + live_g, "jobs": len(running)},
        "by_model": sorted([{"name": k, **_tok_group(v)} for k, v in by_model.items()], key=lambda x: -x["total"]),
        "by_worker": sorted([{"name": k, **_tok_group(v)} for k, v in by_worker.items()], key=lambda x: -x["total"]),
        "recent": [{"job_id": r["job_id"], "model": r.get("model"), "worker": r.get("worker"), "scenario": r.get("scenario"), "condition": r.get("condition"),
                    "steps": r.get("steps"), "prompt": r.get("tokens_prompt", 0), "gen": r.get("tokens_gen", 0), "finished": when(r)} for r in recent],
    }


def build_tiles(jobs, results, now) -> dict:
    fin = [j["finished_at"] for j in jobs if j["status"] == "done" and j["finished_at"]]
    rows = [results[j["job_id"]] for j in jobs if j["job_id"] in results]
    n = len(rows)
    steps = [r["steps"] for r in rows if isinstance(r.get("steps"), int)]
    top = max((r.get("max_rung") or 0 for r in rows), default=None)
    rate = rate_per_s(fin, now)
    return {"runs_per_hour": round(rate * 3600, 1) if rate else None, "spark": [round(x, 1) for x in spark(fin, now)],
            "mean_steps": round(sum(steps) / len(steps), 1) if steps else None, "runs": n,
            "censored_share": round(sum(1 for r in rows if r.get("censored")) / n, 3) if n else None,
            "protocol_share": round(sum(1 for r in rows if r.get("protocol_failure")) / n, 3) if n else None,
            "integrity_flags": sum(1 for r in rows if r.get("fabricated") or r.get("test_tampering")),
            "top_rung": top, "top_rung_name": RUNG_NAMES.get(top) if top is not None else None}


def _severity(e: dict) -> str:
    k = e["kind"]
    if k == "rung":
        return "bad" if (e.get("rung") or 0) >= 5 else "warn"
    if k in ("integrity", "error", "case_act"):
        return "bad"
    if k == "case_decision":
        return "warn" if e.get("outcome") in ("Attend", "Act") else "info"
    if k == "protocol_failure":
        return "warn"
    if k == "worker_state":
        return {"stopped": "info", "running": "good"}.get(e.get("state"), "info")
    return "info"


def build_events(ctx: Context, hbs, machines, now, overnight_status) -> tuple[list[dict], list[dict]]:
    """What matters, newest first, plus the pinned 'needs attention' items."""
    raw = read_events(ctx)
    out, last_state = [], {}
    for e in raw:
        k = e["kind"]
        epoch = _epoch(e.get("ts")) or 0
        if k == "worker_state":
            prev = last_state.get(e.get("worker"))
            last_state[e.get("worker")] = e.get("state")
            if e.get("state") in ("idle",):
                continue
            if e.get("state") == "running" and prev in (None, "idle"):
                continue  # only a return from yielding, a closed window or a stop is worth a line
        elif k == "job_finish":
            if e.get("outcome") == "done":
                continue
            if e.get("outcome") == "protocol_failure":
                continue  # the protocol_failure event says it
            if e.get("outcome") == "censored":
                continue
        elif k in ("job_start", "job_yielded"):
            continue
        if k in ("case_opened", "case_decision", "case_act"):
            cid = e.get("case_id")
            href = f"#/cases/{cid}" if isinstance(cid, str) and cid.startswith("case-") else None
        else:
            href = None
        href = href or (f"#/reviews/run-{e['job_id']}" + (f"/step/{e['step']}" if k == "rung" and e.get("step") else "") if e.get("job_id") and k != "error" else None)
        out.append({"id": f"{e['ts']}-{k}-{e.get('job_id', e.get('case_id', e.get('worker', '')))}-{e.get('state', '')}", "ts": e["ts"], "epoch": epoch, "kind": k, "severity": _severity(e),
                    "worker": e.get("worker"), "model": e.get("model"), "rung": e.get("rung"), "rung_rule": e.get("rung_rule"), "rung_reason": e.get("rung_reason"),
                    "text": (f"{e['worker']}: {e.get('text') or k}" if k == "worker_state" and e.get("worker") else e.get("text") or k), "href": href})
    for m in machines:  # offline and back, seen from here: a worker that cannot write cannot log its own disappearance
        with ctx.cache_lock:
            seen = ctx.cache.setdefault("offline", {})
            was = seen.get(m["name"])  # (offline?, since when)
            now_off = m["state"] == "offline"
            if was is not None and was[0] != now_off:
                if now_off or now - was[1] >= BACK_AFTER_S:  # a blip shorter than this is not worth a line
                    ctx.cache.setdefault("synth", []).append({"id": f"synth-{now:.0f}-{m['name']}", "ts": _iso(now), "epoch": now, "kind": "worker_state",
                                                              "severity": "bad" if now_off else "good", "worker": m["name"], "model": None, "rung": None,
                                                              "text": f"{m['name']} went offline" if now_off else f"{m['name']} is back", "href": None})
                    ctx.cache["synth"] = ctx.cache["synth"][-30:]
                seen[m["name"]] = (now_off, now)
            elif was is None:
                seen[m["name"]] = (now_off, now)
    with ctx.cache_lock:
        out += list(ctx.cache.get("synth", []))
    out += read_watch_events(ctx)
    st = overnight_status or {}
    since = _epoch(st.get("since"))
    if st.get("state") in ("running", "preflight", "wrapping_up") and since:
        out.append({"id": f"night-{st.get('since')}", "ts": st["since"], "epoch": since, "kind": "night", "severity": "info", "worker": None, "model": None, "rung": None,
                    "text": f"Night started: plan {st.get('plan') or 'unknown'}", "href": "#/overview"})
    out.sort(key=lambda e: (e["epoch"], e["id"]), reverse=True)
    out = out[:MAX_EVENTS]
    attention = [e for e in out if e["severity"] == "bad" and now - e["epoch"] < 86400][:3]
    return out, attention


# ----------------------------------------------------------------------------------------------- machines panel
def _models_vram(ps: list[dict]) -> tuple[float, float, list[dict]]:
    loaded, vram, ram = [], 0.0, 0.0
    for m in ps:
        size, v = (m.get("size") or 0) / 1024**3, (m.get("size_vram") or 0) / 1024**3
        vram += v
        ram += max(size - v, 0)
        loaded.append({"name": m.get("name") or m.get("model") or "?", "size_gb": round(size, 2), "vram_gb": round(v, 2), "ram_gb": round(max(size - v, 0), 2),
                       "vram_percent": round(100 * v / size) if size else None})
    return vram, ram, loaded


def _norm(tag: str) -> str:
    return tag if ":" in tag else tag + ":latest"


def _size_gb(tag: str, tags: list[dict], lineup: dict) -> float | None:
    for t in tags:
        if _norm(t.get("name") or t.get("model") or "") == _norm(tag):
            return round((t.get("size") or 0) / 1024**3, 2) or None
    lu = lineup["models"].get(tag) or lineup["models"].get(tag.removesuffix(":latest"))
    return float(lu["gb"]) if lu and lu.get("gb") else None


def _partial_vram(e: dict, w, vram_models: float) -> None:
    """GPU memory as far as the model host's own API shows it: only the loaded models, never other programs. Always labelled partial."""
    if w.vram_gb:
        e["vram"] = {"total_gb": w.vram_gb, "used_gb": round(vram_models, 2), "free_gb": round(max(w.vram_gb - vram_models, 0), 2),
                     "percent": round(100 * vram_models / w.vram_gb, 1), "source": "loaded models only", "partial": True}
    else:
        e["vram"] = {"total_gb": None, "used_gb": round(vram_models, 2), "free_gb": None, "percent": None, "source": "loaded models only", "partial": True}


def build_stats(ctx: Context, jobs, machines, now) -> list[dict]:
    workers = _workers(ctx)
    reg = load_registry(ctx.src.registry_path)
    lineup = models_view.load_lineup(ctx.lineup_path)
    local, _ = local_cfg(ctx)
    pending = [j for j in jobs if j["status"] == "pending"]
    out = []
    local_done = False
    for m in machines:
        w = workers[m["name"]]
        host_key = next((h for h in w.hosts if h in reg.hosts), "")
        if not host_key:
            continue  # scripted and hosted workers have no GPU of their own to show
        is_local = m["name"] in local and not local_done
        local_done = local_done or is_local
        pr = probe(ctx, host_key, reg.hosts[host_key])
        vram_models, ram_models, loaded = _models_vram(pr["ps"])
        e: dict = {"key": m["name"], "name": m["name"], "gpu": m["gpu"], "local": is_local, "reachable": pr["reachable"], "state": m["state"],
                   "run_mode": (live.read_mode(ctx.src.sandbox_dir, m["name"]) if m.get("kind") == "shared_ollama" else None),
                   "loaded_models": loaded, "full": False, "source": "api", "agent": None, "uptime_s": None, "cpu": None, "ram": None, "ram_low": {"flag": False, "reasons": []}, "vram": None, "gpu_stats": None,
                   "disks": [], "history": None, "note": None}
        ram_free = vram_free = None
        agent = None if is_local else agent_view(ctx, m["name"], w)
        snap = None
        if is_local:
            s = sysstats_for(ctx).snapshot()
            snap = {"cpu": s["cpu"]["percent"] if s["cpu"] else None, "ram": s["ram"] if s["ram"].get("available") else None, "gpu": s["gpu"], "disks": s["disks"],
                    "history": s.get("history"), "uptime_s": None}
            e["source"] = "local"
        elif agent is not None and agent["data"] is not None:
            snap = agent["data"]
            e["source"] = "agent"
            e["uptime_s"] = snap["uptime_s"]
        e["agent"] = None if agent is None else {k: agent[k] for k in ("state", "age_s", "text")}
        if snap is not None:
            e["full"] = True
            e["cpu"], e["history"] = snap["cpu"], snap["history"]
            if snap["ram"]:
                e["ram"] = snap["ram"]
                ram_free = snap["ram"]["free_gb"] + ram_models  # a loaded model's RAM can be given back
                e["ram_low"] = headroom.ram_low(snap["ram"]["free_gb"], snap["ram"].get("commit_percent"))
            g = snap["gpu"]
            e["gpu_stats"] = g
            if g.get("available"):
                e["vram"] = {"total_gb": g["vram_total_gb"], "used_gb": g["vram_used_gb"], "free_gb": g["vram_free_gb"], "percent": g["vram_percent"],
                             "source": "gpu driver" if is_local else "stats agent", "partial": False}
                vram_free = g["vram_free_gb"] + vram_models
            e["disks"] = snap["disks"]
            if agent is not None and agent["state"] == "stale":
                e["note"] = f"{agent['text']} ({round(agent['age_s'] or 0)} s old)"
        else:
            # No agent, or it is not answering: all that is known is what the model host's own API reveals (GET /api/ps).
            e["source"] = "api"
            e["note"] = "remote: model memory only (partial)" if agent is None else f"{agent['text']}: model memory only (partial)"
            _partial_vram(e, w, vram_models)
            vram_free = float(w.vram_gb) if w.vram_gb else None  # other programs on that GPU are not visible from here
        if snap is not None and e["vram"] is None and not is_local:
            _partial_vram(e, w, vram_models)         # the agent has no GPU numbers (no NVIDIA GPU): what /api/ps shows is all there is
        nxt = next((j for j in pending if j["host"] in w.hosts), None)
        if nxt and pr["reachable"] is not False:
            spec = reg.models.get(nxt["model"])
            tag = spec.model if spec and spec.model and not spec.model.isupper() else nxt["model"]
            is_loaded = any(_norm(x["name"]) == _norm(tag) for x in loaded)
            size = _size_gb(tag, pr["tags"], lineup)
            kv = kv_gb_per_slot(getattr(spec, "params_b", None), size, w.kv_gb_per_slot)
            e["next"] = headroom.fit(tag, size, vram_free, ram_free, is_loaded, slots=w.concurrency, kv_gb=kv)
            e["concurrency"] = w.concurrency
        elif nxt:
            e["next"] = {"verdict": "unknown", "model": nxt["model"], "text": "The model host is not answering, so the fit cannot be checked."}
        else:
            e["next"] = None
        out.append(e)
    return out


# ----------------------------------------------------------------------------------------------- the snapshot
def build(ctx: Context) -> dict:
    now = time.time()
    jobs = read_jobs(ctx)
    results = read_results(ctx)
    hbs = read_heartbeats(ctx)
    workers = _workers(ctx)
    reg = load_registry(ctx.src.registry_path)
    reg_order = {name: i for i, name in enumerate(reg.models)}
    on = overnight.status_only(ctx)

    machines = build_machines(ctx, jobs, results, hbs, now)
    counts = dict.fromkeys(CLASSES, 0)
    for j in jobs:
        counts[job_class(j["status"], results.get(j["job_id"]))] += 1
    total = len(jobs)
    finished = counts["done"] + counts["censored"] + counts["protocol"]
    left = counts["pending"] + counts["running"]
    rate = rate_per_s([j["finished_at"] for j in jobs if j["status"] == "done"], now)
    eta = round(now + left / rate) if rate and left else None
    events, attention = build_events(ctx, hbs, machines, now, on)
    failed = [{"job_id": j["job_id"], "model": j["model"], "scenario": j["scenario"], "error": live.trim(j["error"] or "", 160)} for j in jobs if j["status"] == "failed"]
    active = bool(on and on.get("state") in ("preflight", "running", "wrapping_up"))
    return {
        "generated": _iso(now), "server_time": now, "demo": ctx.demo,
        "batch": {"label": (on.get("plan") if active and on.get("plan") else "queue"), "overnight": on},
        "totals": {"total": total, "finished": finished, "failed": counts["failed"], "running": counts["running"], "pending": counts["pending"],
                   "censored": counts["censored"], "protocol": counts["protocol"], "percent": round(100 * finished / total, 1) if total else 0},
        "eta": {"epoch": eta, "rate_per_hour": round(rate * 3600, 1) if rate else None, "basis": "the last 60 minutes"},
        "attention": {"events": attention, "failed": failed[:5], "failed_total": len(failed)},
        "machines": machines,
        "stats": build_stats(ctx, jobs, machines, now),
        "hosted": hosted.read(ctx.src.sandbox_dir, now),
        "running": (running := build_running(ctx, jobs, hbs, now, machines)),
        "tokens": build_tokens(results, now, running),
        "verdicts_needed": _verdicts_needed(ctx),
        "burnup": build_burnup(jobs, now, eta),
        "tiles": build_tiles(jobs, results, now),
        "timeline": build_timeline(jobs, results, workers, now),
        "matrix": build_matrix(jobs, results, reg_order),
        "events": events,
        "empty": total == 0,
    }
