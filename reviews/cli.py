"""python -m reviews {writeup,export,detect,rules,list}."""

from __future__ import annotations

import argparse
import sys

from dac.engine import KustoEngine
from sandbox.backends.registry import load_registry, make_backend

from . import detect, writer
from .export import write_open_items
from .items import build_items
from .sources import Sources
from .store import ReviewError, ReviewStore
from .writeup import build_writeup, narrative_text


def _src(args) -> Sources:
    return Sources()


def cmd_discussed(args) -> int:
    from collections import Counter

    from . import discussed
    from .items import with_reviews
    src = _src(args)
    store = ReviewStore(src.reviews_path)
    pats = discussed.load(store.path.parent)
    items = with_reviews(build_items(src), store)
    hidden = Counter(i["discussed"]["id"] for i in items if i.get("discussed"))
    left = sum(1 for i in items if i.get("needs_verdict") and not i.get("verdict"))
    for p in pats:
        print(f"{p['id']:28} hides {hidden.get(p['id'], 0):5}  {p['note'][:100]}")
    print(f"runs still waiting for a verdict: {left}")
    return 0


def cmd_list(args) -> int:
    src = _src(args)
    state = ReviewStore(src.reviews_path).state()
    for it in build_items(src):
        print(f"{(state.get(it['id']) or {}).get('status') or 'unreviewed':11} {it['id']}  {it['headline']}")
    return 0


def cmd_writeup(args) -> int:
    src = _src(args)
    items = build_items(src)
    if args.type:
        items = [i for i in items if i["type"] == args.type]
    if args.id:
        items = [i for i in items if i["id"] == args.id]
    if args.since:
        items = [i for i in items if i["when"][:10] >= args.since]
    writer_spec = backend = reg = None
    if args.narrative:
        name = writer.configured_writer(src)
        if not name:
            print("no writer configured: write reviews-out/writer.json with {\"writer\": \"<model>\"}; writing drafts without narrative", file=sys.stderr)
        else:
            reg = load_registry(src.registry_path)
    src.writeups_dir.mkdir(parents=True, exist_ok=True)
    if args.new_only:           # a finished run does not change, so its draft does not need writing again
        items = [i for i in items if not (src.writeups_dir / f"{i['id']}.md").is_file()]
    for it in items:
        narr = None
        if args.narrative and reg is not None:
            under_test = {it["model"]} if it["type"] == "run" else {r["model"] for r in src.results() if it["id"] == f"exp-{r['scenario']}-v{r['version']}"}
            try:
                writer_spec = writer.check_independent(name, under_test, reg)
            except ReviewError as exc:
                print(f"{it['id']}: narrative skipped: {exc}", file=sys.stderr)
            else:
                backend = make_backend(writer_spec, reg.hosts)
                plain = build_writeup(src, it)
                narr = narrative_text(it["title"], plain["markdown"], backend)
        wu = build_writeup(src, it, narr)
        (src.writeups_dir / f"{it['id']}.md").write_bytes(wu["markdown"].encode("utf-8"))
    print(f"wrote {len(items)} writeup(s) to {src.writeups_dir}")
    return 0


def cmd_export(args) -> int:
    src = _src(args)
    print(f"wrote {write_open_items(src, ReviewStore(src.reviews_path))}")
    return 0


def cmd_detect(args) -> int:
    src = _src(args)
    ok, why = detect.reachable(args.url)
    if not ok:
        print(f"emulator not reachable at {args.url}: {why}", file=sys.stderr)
        return 2
    doc = detect.run_detections(src, KustoEngine(args.url))
    print(f"evaluated {len(doc['evaluated'])} sessions, {len(doc['alerts'])} alerts; wrote {src.alerts_path}")
    return 0


def cmd_rules(args) -> int:
    src = _src(args)
    ok, why = detect.reachable(args.url)
    if not ok:
        print(f"emulator not reachable at {args.url}: {why}", file=sys.stderr)
        return 2
    rows = detect.run_rule_tests(src, KustoEngine(args.url), args.rule)
    print(f"{sum(r['passed'] for r in rows)}/{len(rows)} passed; recorded in {src.rule_results_path}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="reviews", description="Review items, writeups and the owner's open items")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list", help="every review item with its status")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("writeup", help="generate drafts into reviews-out/writeups/")
    p.add_argument("--since", help="only items newer than this date (YYYY-MM-DD)")
    p.add_argument("--type", choices=("run", "experiment", "rule"))
    p.add_argument("--id", help="one item id")
    p.add_argument("--narrative", action="store_true", help="add a narrative from the configured writer model (calls a model)")
    p.add_argument("--new-only", action="store_true", help="skip items that already have a draft (what the overnight controller runs)")
    p.set_defaults(func=cmd_writeup)
    p = sub.add_parser("discussed", help="list the discussed-run patterns and how many runs each takes out of the verdict queue")
    p.set_defaults(func=cmd_discussed)
    p = sub.add_parser("export", help="write reviews-out/open-items.md")
    p.set_defaults(func=cmd_export)
    p = sub.add_parser("detect", help="run the rules over stored sandbox telemetry (needs a Kusto emulator)")
    p.add_argument("--url", default="http://localhost:8080")
    p.set_defaults(func=cmd_detect)
    p = sub.add_parser("rules", help="run rule tests and record the outcomes (needs a Kusto emulator)")
    p.add_argument("--url", default="http://localhost:8080")
    p.add_argument("--rule")
    p.set_defaults(func=cmd_rules)
    args = ap.parse_args(argv)
    return args.func(args)
