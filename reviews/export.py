"""reviews-out/open-items.md: everything the owner marked finding, investigate or retry, with their comments.

This is how the owner's notes get back to the engineering sessions, so it is plain and complete: one section per
item, newest activity first, the comments in thread order with timestamps, the evidence paths and any retries.
"""

from __future__ import annotations

from .items import build_items
from .sources import Sources
from .store import OPEN_STATUSES, ReviewStore, now_iso

ORDER = {"finding": 0, "investigate": 1, "retry": 2}


def _thread(comments: list[dict]) -> list[str]:
    by_parent: dict[str | None, list[dict]] = {}
    for c in comments:
        by_parent.setdefault(c["parent"], []).append(c)
    out: list[str] = []

    def walk(parent, depth):
        for c in by_parent.get(parent, []):
            mark = f" (edited {c['edited_ts']})" if c["edited_ts"] else ""
            text = c["text"].replace("\r", "").replace("\n", "\n" + "  " * (depth + 1))
            out.append(f"{'  ' * depth}- {c['ts']} ({c.get('author', 'local')}){mark}: {text}")
            walk(c["cid"], depth + 1)

    walk(None, 0)
    return out


def render_open_items(src: Sources, store: ReviewStore) -> str:
    state = store.state()
    items = {i["id"]: i for i in build_items(src)}
    open_ids = [k for k, v in state.items() if v["status"] in OPEN_STATUSES and k in items]
    open_ids.sort(key=lambda k: state[k]["last_ts"], reverse=True)
    lines = ["# Open review items", "", f"Generated {now_iso()}. {len(open_ids)} item(s) with status finding, investigate or retry, newest activity first.", ""]
    if not open_ids:
        lines.append("Nothing is open.")
    for k in open_ids:
        it, st = items[k], state[k]
        lines += [f"## {it['title']}", "", f"- Item: `{k}` ({it['type']})", f"- Status: **{st['status']}** (set {st['status_ts']})", f"- Last activity: {st['last_ts']}",
                  f"- Result: {it['headline']}"]
        if it["type"] != "rule":
            lines.append(f"- Scenario: {it['scenario']}" + (f", condition {it['condition']}, model {it['model']}, seed {it['seed']}" if it["type"] == "run" else ""))
        lines.append("- Evidence: " + "; ".join(f"{e['label']} `{e['path']}`" for e in it["evidence"]))
        lines.append(f"- Writeup: `reviews-out/writeups/{k}.md`")
        for rt in st["retries"]:
            lines.append(f"- Retry queued {rt['ts']} ({rt['mode']}{', ' + rt['detail'] if rt['detail'] else ''}): jobs " + ", ".join(f"`run-{j}`" for j in rt["jobs"]))
        lines += ["", "Owner's comments:", ""]
        lines += _thread(st["comments"]) or ["- (no comments yet)"]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_open_items(src: Sources, store: ReviewStore) -> str:
    src.reviews_dir.mkdir(parents=True, exist_ok=True)
    text = render_open_items(src, store)
    src.open_items_path.write_bytes(text.encode("utf-8"))
    return src.display_path(src.open_items_path)
