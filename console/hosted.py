"""Hosted GPU sessions on the Monitor: quota and the latest runs, read from one small status file.

The console never talks to the hosting service and holds no credential for it. A separate collector, kept outside this
repo with the account's login, writes `<sandbox output>/hosted.json` every few minutes; this module only reads that
file, keeps the fields it knows, bounds every string and number, and says how old the file is. A missing, oversized or
malformed file is simply "nothing to show".

The file (all fields optional except `updated`):

    {"provider": "Kaggle", "updated": 1796100000.0,
     "gpu": {"used_h": 1.5, "total_h": 30.0, "refresh": "2026-12-05T00:00:00+00:00"},
     "credits": {"daily_used": 0.0, "daily_total": 10.0, "monthly_used": 0.0, "monthly_total": 100.0},
     "runs": [{"name": "dac-sandbox-runs", "status": "running", "detail": "version 3"}]}
"""

from __future__ import annotations

import json
import math
from pathlib import Path

FILE_NAME = "hosted.json"
MAX_BYTES = 16 * 1024
STALE_AFTER_S = 30 * 60
MAX_RUNS = 5
RUN_STATES = ("queued", "running", "complete", "error", "cancelled", "unknown")


def _num(v, lo: float = 0.0, hi: float = 1e6) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return round(min(max(float(v), lo), hi), 2)


def _text(v, n: int) -> str:
    s = " ".join(str(v).split()) if isinstance(v, str) else ""
    return s if len(s) <= n else s[: n - 3] + "..."


def _pair(doc: dict, used_key: str, total_key: str) -> dict | None:
    used, total = _num(doc.get(used_key)), _num(doc.get(total_key))
    if used is None or total is None or total <= 0:
        return None
    return {"used": used, "total": total, "left": round(max(total - used, 0.0), 2), "percent": round(min(100.0, 100.0 * used / total), 1)}


def clean(doc: object, now: float) -> dict | None:
    """The status as the page gets it, or None when the document is not a usable status."""
    if not isinstance(doc, dict):
        return None
    updated = _num(doc.get("updated"), 0.0, 1e11)
    if updated is None or updated <= 0:
        return None
    age = max(0.0, now - updated)
    out: dict = {"provider": _text(doc.get("provider"), 40) or "Hosted sessions", "updated": updated, "age_s": round(age),
                 "stale": age > STALE_AFTER_S, "gpu": None, "credits": None, "runs": []}
    gpu = doc.get("gpu")
    if isinstance(gpu, dict):
        hours = _pair(gpu, "used_h", "total_h")
        if hours:
            out["gpu"] = {**hours, "refresh": _text(gpu.get("refresh"), 40)}
    credits = doc.get("credits")
    if isinstance(credits, dict):
        day, month = _pair(credits, "daily_used", "daily_total"), _pair(credits, "monthly_used", "monthly_total")
        if day or month:
            out["credits"] = {"day": day, "month": month}
    runs = doc.get("runs")
    if isinstance(runs, list):
        for r in runs[:MAX_RUNS]:
            if not isinstance(r, dict) or not _text(r.get("name"), 60):
                continue
            status = _text(r.get("status"), 20).lower()
            out["runs"].append({"name": _text(r.get("name"), 60), "status": status if status in RUN_STATES else "unknown",
                                "detail": _text(r.get("detail"), 120)})
    return out


def read(sandbox_dir: Path, now: float) -> dict | None:
    p = Path(sandbox_dir) / FILE_NAME
    try:
        if not p.is_file() or p.stat().st_size > MAX_BYTES:
            return None
        return clean(json.loads(p.read_text(encoding="utf-8")), now)
    except (OSError, ValueError):
        return None
