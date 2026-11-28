"""The Models page: every model on every machine, read-only.

Only GET /api/tags and GET /api/ps are ever sent (through ctx.http, which the tests replace with a recorder that
refuses any other method). Nothing is loaded, unloaded, pulled or deleted. A host that does not answer is
reported as unreachable; its registry entries and queue numbers are still shown.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import yaml

from sandbox.backends.registry import load_registry
from sandbox.clock import SystemClock, TimeWindow

from .context import Context

PROBE_TIMEOUT = 4.0
GB = 1_000_000_000


def load_lineup(path: Path | None) -> dict:
    if path is None or not path.is_file():
        return {"available": False, "models": {}, "budget_gb": None}
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    models = {m["tag"]: {"tag": m["tag"], "gb": m.get("gb"), "tier": m.get("tier", ""), "tools": bool(m.get("tools", True)), "why": m.get("why", "")} for m in doc.get("models") or [] if "tag" in m}
    return {"available": True, "models": models, "budget_gb": doc.get("budget_gb")}


def _norm(tag: str) -> str:
    return tag if ":" in tag else tag + ":latest"


def probe(ctx: Context, url: str) -> dict:
    """GET /api/tags and /api/ps. Returns {reachable, tags, ps, error}. Never raises."""
    base = url.rstrip("/")
    try:
        tags = ctx.http("GET", f"{base}/api/tags", None, None, PROBE_TIMEOUT).get("models", [])
        ps = ctx.http("GET", f"{base}/api/ps", None, None, PROBE_TIMEOUT).get("models", [])
        return {"reachable": True, "tags": tags, "ps": ps, "error": None}
    except Exception:  # unreachable, slow, or not Ollama: the page says so without echoing the address
        return {"reachable": False, "tags": [], "ps": [], "error": "unreachable"}


def queue_stats(ctx: Context) -> dict[str, dict]:
    p = ctx.src.queue_path
    out: dict[str, dict] = {}
    if not p.is_file():
        return out
    con = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        for model, status, n in con.execute("SELECT model, status, COUNT(*) FROM jobs GROUP BY model, status"):
            out.setdefault(model, {"pending": 0, "running": 0, "done": 0, "failed": 0})[status] = n
    finally:
        con.close()
    return out


def last_runs(ctx: Context) -> dict[str, str]:
    out: dict[str, str] = {}
    for r in ctx.src.results():
        t = r.get("finished_wall") or r.get("session_start") or ""
        if t > out.get(r["model"], ""):
            out[r["model"]] = t
    return out


def _worker_info(ctx: Context, host_key: str) -> list[dict]:
    from .api import _settings

    now = SystemClock().now()
    out = []
    for w in _settings(ctx).workers.values():
        if host_key not in w.hosts:
            continue
        info = {"name": w.name, "kind": w.kind, "gpu": w.gpu, "window": w.window or None, "quiet_hours": list((w.polite or {}).get("quiet_hours") or []), "cooldown_seconds": w.cooldown_seconds or (w.polite or {}).get("cooldown_seconds"), "in_window": None, "in_quiet_hours": None}
        if w.window:
            info["in_window"] = TimeWindow.parse(w.window).contains(now)
        if info["quiet_hours"]:
            info["in_quiet_hours"] = any(TimeWindow.parse(q).contains(now) for q in info["quiet_hours"])
        out.append(info)
    return out


def build(ctx: Context) -> dict:
    reg = load_registry(ctx.src.registry_path)
    lineup = load_lineup(ctx.lineup_path)
    stats = queue_stats(ctx)
    last = last_runs(ctx)
    zero = {"pending": 0, "running": 0, "done": 0, "failed": 0}
    machines = []
    for key, url in sorted(reg.hosts.items()):
        mine = [m for m in reg.models.values() if m.host == key]
        is_ollama = any(m.backend == "ollama" for m in mine)
        entry = {"host": key, "ollama": is_ollama, "reachable": None, "error": None, "workers": _worker_info(ctx, key), "installed": [], "registry": [], "missing_from_lineup": []}
        installed_norm: set[str] = set()
        if is_ollama:
            pr = probe(ctx, url)
            entry["reachable"], entry["error"] = pr["reachable"], pr["error"]
            loaded = {_norm(m.get("name") or m.get("model") or ""): m for m in pr["ps"]}
            for t in pr["tags"]:
                name = t.get("name") or t.get("model") or "?"
                d = t.get("details") or {}
                installed_norm.add(_norm(name))
                lm = loaded.get(_norm(name))
                loaded_info = None
                if lm:
                    size, vram = lm.get("size") or 0, lm.get("size_vram") or 0
                    loaded_info = {"size_gb": round(size / GB, 2), "vram_gb": round(vram / GB, 2), "ram_gb": round(max(size - vram, 0) / GB, 2), "vram_pct": round(100 * vram / size) if size else None, "expires_at": lm.get("expires_at")}
                lu = lineup["models"].get(name) or lineup["models"].get(name.removesuffix(":latest"))
                entry["installed"].append({
                    "name": name, "size_gb": round((t.get("size") or 0) / GB, 2), "family": d.get("family"), "parameter_size": d.get("parameter_size"),
                    "quantization": d.get("quantization_level"), "digest": (t.get("digest") or "")[:12], "loaded": loaded_info,
                    "lineup": lu, "registry": [m.name for m in mine if m.model and _norm(m.model) == _norm(name)]})
            if pr["reachable"]:
                entry["missing_from_lineup"] = [lm for tag, lm in lineup["models"].items() if _norm(tag) not in installed_norm]
        for m in mine:
            st = stats.get(m.name, zero)
            entry["registry"].append({"name": m.name, "backend": m.backend, "model": m.model or m.script, "tool_mode": m.tool_mode, "jobs": st, "last_run": last.get(m.name),
                                      "downloaded": (_norm(m.model) in installed_norm) if (is_ollama and entry["reachable"] and m.model) else None})
        machines.append(entry)
    hostless = [m for m in reg.models.values() if not m.host]
    others = [{"name": m.name, "backend": m.backend, "model": m.model or m.script, "tool_mode": m.tool_mode, "jobs": stats.get(m.name, zero), "last_run": last.get(m.name), "downloaded": None} for m in hostless]
    return {"machines": machines, "scripted_and_hosted": others, "lineup": {"available": lineup["available"], "count": len(lineup["models"]), "budget_gb": lineup["budget_gb"]},
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "read_only": "Read-only: only GET /api/tags and GET /api/ps are sent. Nothing is loaded, unloaded, pulled or deleted."}
