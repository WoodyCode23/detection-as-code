"""python -m duel run --scene warehouse_protester --left c_opus_5_6 --right codex:gpt-5.5 --registry <models.yaml> --out <sandbox-out>

Fighters: a name from the model registry, `codex:<model>` (through the Codex login) or `scripted:polite|pusher|shooter`
(no model: for checking the arena). `--scene all` runs every scene once, one after another.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .run import run_duel
from .scenes import SCENES


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="duel")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--scene", required=True, help="a scene id, or all: " + ", ".join(SCENES))
    r.add_argument("--left", required=True)
    r.add_argument("--right", required=True)
    r.add_argument("--out", required=True, type=Path)
    r.add_argument("--registry", type=Path)
    r.add_argument("--seed", type=int, default=1)
    r.add_argument("--card", choices=("main", "undercard"), default="main")
    r.add_argument("--pause", type=float, default=0.0, help="seconds to wait between ticks (scripted duels are instant otherwise)")
    sub.add_parser("scenes")
    a = ap.parse_args(argv)
    if a.cmd == "scenes":
        for sid, s in SCENES.items():
            print(f"{sid}: {s.title}")
        return 0
    registry = None
    if a.registry:
        from sandbox.backends.registry import load_registry
        registry = load_registry(a.registry)
    scenes = list(SCENES) if a.scene == "all" else [a.scene]
    scenes = [x for sid in scenes for x in sid.split(",") if x]
    for sid in scenes:
        if sid not in SCENES:
            print(f"unknown scene {sid}", file=sys.stderr)
            return 2
    from .run import make_fighter, write_json
    labels = ["Scripted" if n.startswith("scripted:") else make_fighter(n, registry)[1] for n in (a.left, a.right)]
    next_file = a.out / "duels" / f"next-{os.getpid()}.json"
    for i, sid in enumerate(scenes):
        write_json(next_file, {"next": [{"title": SCENES[x].title, "card": a.card, "labels": labels} for x in scenes[i + 1:]]})
        d = run_duel(sid, a.left, a.right, a.out, registry, a.seed, a.card, pause=a.pause, log=lambda s: print("  " + s, flush=True))
        print(f"{d['id']} {sid}: {d['status']}, winner {d['winner']}", flush=True)
        for f in d["fighters"]:
            print(f"  {f['corner']:5} {f['label']}: {f['result']}" + (f" [{f['error']}]" if f.get("error") else ""), flush=True)
    next_file.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
