"""Prepare a public writeup draft from a review item marked `finding`.

Never publishes and never commits. It builds the draft, runs the repository's own hygiene checks over it (public
IP addresses and the private denylist, from dac.hygiene) plus a few more for this use (local paths, the model
hosts in the registry), and writes docs/findings/<date>-<slug>.md only when every check passes. The owner reads
the draft, edits it and commits it by hand.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from dac import hygiene
from sandbox.backends.registry import load_registry

from .items import find_item
from .sources import Sources
from .store import ReviewError, ReviewStore
from .writeup import build_writeup, render_md

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")
LOCAL_PATH = re.compile(r"[A-Za-z]:\\|/home/|/Users/|\\\\[A-Za-z0-9_.-]+\\")
URL = re.compile(r"https?://([^/\s)>\"']+)", re.I)


def check_text(src: Sources, text: str) -> list[str]:
    """Problems that block a public draft. Never echoes a denylist term."""
    problems = [f"public IP address {ip} (use documentation or private ranges)" for ip in hygiene.public_ips(text)]
    low = text.lower()
    if any(term in low for term in hygiene.load_denylist()):
        problems.append("contains a term from the private denylist")
    if LOCAL_PATH.search(text):
        problems.append("contains a local file system path")
    try:
        hosts = load_registry(src.registry_path).hosts.values()
    except (OSError, ValueError):
        hosts = []
    for h in hosts:
        bare = re.sub(r"^https?://", "", h).split("/")[0]
        if bare and bare.lower() in low:
            problems.append("contains a model host from the registry")
            break
    for m in URL.finditer(text):
        problems.append(f"contains a link to {m.group(1)}: check it is meant to be public")
    return problems


def default_slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50] or "finding"


def prepare_public_draft(src: Sources, store: ReviewStore, item_id: str, slug: str | None = None, today: date | None = None) -> dict:
    item = find_item(src, item_id)
    if item is None:
        raise ReviewError("no such review item")
    state = store.for_item(item_id)
    if state["status"] != "finding":
        raise ReviewError("only items marked `finding` can be turned into a public draft")
    slug = slug or default_slug(item["title"])
    if not SLUG.match(slug):
        raise ReviewError("slug must be lowercase letters, digits and dashes, up to 60 characters")
    wu = build_writeup(src, item)
    notes = [f"{c['text']}" for c in state["comments"] if c["parent"] is None]
    body = [{"t": "p", "text": "DRAFT for the owner to edit. Not published, not committed."}]
    if notes:
        body += [{"t": "h", "text": "Findings"}, {"t": "list", "items": notes}]
    else:
        body += [{"t": "h", "text": "Findings"}, {"t": "p", "text": "Write the finding here: what was observed, in the owner's words."}]
    body += [{"t": "h", "text": "Evidence"}, *wu["blocks"]]
    text = render_md(item["title"], body)
    problems = check_text(src, text)
    day = (today or date.today()).isoformat()
    target = (src.findings_dir / f"{day}-{slug}.md")
    written = None
    if not any(not p.startswith("contains a link") for p in problems):
        src.findings_dir.mkdir(parents=True, exist_ok=True)
        if target.resolve().parent != src.findings_dir.resolve():
            raise ReviewError("bad slug")
        target.write_bytes(text.encode("utf-8"))
        written = src.display_path(target)
    return {"item": item_id, "text": text, "problems": problems, "path": written, "blocked": written is None}
