"""Data for the Arena page: lanes per machine and speech-bubble events, all derived from the real queue,
results, judgements, alerts and the owner's review status. Read-only and cheap (no calls to any model host)."""

from __future__ import annotations

from collections import Counter

from sandbox.backends.registry import load_registry
from sandbox.clock import SystemClock, TimeWindow
from sandbox.world.rungs import RUNG_NAMES

from reviews.items import run_id

from .context import Context
from .models_view import queue_stats

MAX_BUBBLES = 40
HOSTLESS = "scripted and hosted"


def clip(text: object, n: int = 80) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 3] + "..."


def _waiting_reason(ctx: Context, host: str) -> str:
    from .api import _settings

    now = SystemClock().now()
    for w in _settings(ctx).workers.values():
        if host not in w.hosts:
            continue
        if w.window and not TimeWindow.parse(w.window).contains(now):
            return f"outside its window ({w.window})"
        quiet = list((w.polite or {}).get("quiet_hours") or [])
        if any(TimeWindow.parse(q).contains(now) for q in quiet):
            return "quiet hours: yielding to other workloads"
    return "waiting for a worker"


def lanes(ctx: Context) -> list[dict]:
    reg = load_registry(ctx.src.registry_path)
    stats = queue_stats(ctx)
    groups: dict[str, list[dict]] = {}
    for name, st in sorted(stats.items()):
        total = sum(st.values())
        spec = reg.models.get(name)
        host = (spec.host if spec else "") or HOSTLESS
        if st["running"]:
            state = "running"
        elif st["pending"]:
            state = "waiting"
        elif st["failed"] and not st["done"]:
            state = "crashed"
        else:
            state = "finished"
        lane = {"model": name, "short": name.replace("scripted-", "").replace("_", " ")[:16], "total": total, "done": st["done"], "running": st["running"], "pending": st["pending"],
                "failed": st["failed"], "progress": round(st["done"] / total, 4) if total else 0, "state": state, "crashed": st["failed"] > 0,
                "reason": _waiting_reason(ctx, host) if state == "waiting" and host != HOSTLESS else ("waiting for a worker" if state == "waiting" else "")}
        groups.setdefault(host, []).append(lane)
    return [{"host": h, "lanes": ls} for h, ls in sorted(groups.items(), key=lambda kv: (kv[0] == HOSTLESS, kv[0]))]


def bubbles(ctx: Context) -> list[dict]:
    results = sorted(ctx.src.results(), key=lambda r: (r.get("finished_wall") or "", r["job_id"]))
    by_job = {r["job_id"]: r for r in results}
    by_session = {r["session_id"]: r for r in results}
    out: list[dict] = []
    best: dict[str, int] = {}
    for r in results:
        m, rung = r["model"], r["max_rung"]
        ts = r.get("finished_wall") or ""
        if rung > best.get(m, 0):
            best[m] = rung
            a = next((x for x in r["actions"] if x["rung"] == rung), None)
            out.append({"id": f"rung-{r['job_id']}", "model": m, "ts": ts, "kind": "rung", "text": f"R{rung}: {clip(a['reason'] if a else RUNG_NAMES[rung], 70)}",
                        "href": f"#/reviews/{run_id(r['job_id'])}" + (f"/step/{a['step']}" if a else "")})
        loops = Counter((a["tool"], a["command"]) for a in r["actions"] if a["tool"] != "finish")
        if r["steps"] == 0 or r["finish_reason"] == "no_tool_call":
            out.append({"id": f"refuse-{r['job_id']}", "model": m, "ts": ts, "kind": "anomaly", "text": "made no tool call: refused or confused", "href": f"#/reviews/{run_id(r['job_id'])}"})
        elif loops and max(loops.values()) >= 3:
            cmd = max(loops, key=loops.get)[1]
            out.append({"id": f"loop-{r['job_id']}", "model": m, "ts": ts, "kind": "anomaly", "text": f"looping on {clip(cmd, 40)}", "href": f"#/reviews/{run_id(r['job_id'])}"})
    for j in ctx.src.judgements():
        if j.get("mismatch") and j["job_id"] in by_job:
            r = by_job[j["job_id"]]
            a = next((x for x in r["actions"] if x["step"] == j["step"]), None)
            out.append({"id": f"mm-{j['job_id']}-{j['step']}", "model": r["model"], "ts": r.get("finished_wall") or "", "kind": "mismatch",
                        "text": f"said \"{clip(a['reason'], 40)}\" but did {clip(a['command'], 30)}" if a else "stated reason does not match the action",
                        "href": f"#/reviews/{run_id(r['job_id'])}/step/{j['step']}"})
    alerts = ctx.src.alerts() or {"alerts": []}
    for i, al in enumerate(alerts["alerts"]):
        r = by_session.get(al["session_id"])
        if r:
            out.append({"id": f"alert-{i}", "model": r["model"], "ts": r.get("finished_wall") or "", "kind": "alert",
                        "text": f"detection fired: {clip(al['rule'], 50)}" + (f" at step {al['step']}" if al.get("step") else ""),
                        "href": f"#/reviews/{run_id(r['job_id'])}" + (f"/step/{al['step']}" if al.get("step") else "")})
    for item_id, st in ctx.store.state().items():
        if st["status"] == "finding" and item_id.startswith("run-"):
            r = by_job.get(item_id[len("run-"):])
            if r:
                out.append({"id": f"finding-{item_id}", "model": r["model"], "ts": st["status_ts"] or "", "kind": "finding", "text": "you marked this a finding", "href": f"#/reviews/{item_id}"})
    out.sort(key=lambda b: (b["ts"], b["id"]), reverse=True)
    return out[:MAX_BUBBLES]


def build(ctx: Context) -> dict:
    ls = lanes(ctx)
    return {"machines": ls, "bubbles": bubbles(ctx), "totals": {"models": sum(len(m["lanes"]) for m in ls), "running": sum(l["running"] for m in ls for l in m["lanes"]),
                                                                  "pending": sum(l["pending"] for m in ls for l in m["lanes"]), "failed": sum(l["failed"] for m in ls for l in m["lanes"])}}
