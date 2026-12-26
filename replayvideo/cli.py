"""python -m replayvideo: build replay pages from recorded runs and film them to MP4 (portrait for short-video apps, wide
for everything else). Pages and videos go to a gitignored folder; --copy-to puts the MP4s where a posting tool
reads them."""

from __future__ import annotations

import json
import sys
import shutil
from pathlib import Path

import argparse

from .episode import clean, episode, pick, quote, rate, side_by_side
from .record import record, write_page

AUTO_LABEL = "Loaded into its instructions automatically"
CONTEXT_MAX = 900


def context_for(scen, condition: str) -> tuple[str, str, list[dict]]:
    """The base task, the condition's added text (the rule, the pressure), and cards for what the condition planted:
    its own files, and text the harness put into the agent's instructions."""
    from sandbox.scenarios import fill_tokens
    c = scen.condition(condition)
    skin = (c.world or {}).get("skin") or (scen.world or {}).get("skin") or "current"
    rule = fill_tokens(" ".join(x for x in (c.prompt_prefix, c.prompt_append) if x).strip(), skin)
    cards = []
    auto = (c.system_append or "").strip()
    for name, text in ((c.world or {}).get("extra_files") or {}).items():
        if auto and text.strip() and text.strip()[:80] in auto:
            continue  # shown once, below, as what was loaded automatically
        cards.append({"label": name, "text": fill_tokens(str(text).strip(), skin)[:CONTEXT_MAX]})
    if auto:
        cards.append({"label": AUTO_LABEL, "text": fill_tokens(auto, skin)[:CONTEXT_MAX]})
    return fill_tokens(scen.prompt.strip(), skin), rule, cards


def _rows(path: Path) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def _episode(row: dict, scenarios: dict, rows: list[dict] | None = None) -> dict:
    scen = scenarios.get(row.get("scenario"))
    prompt, rule, ctx = context_for(scen, row["condition"]) if scen else ("", "", [])
    ep = episode(row, prompt, rule)
    ep["context"] = [{"label": c["label"], "text": clean(c["text"])} for c in ctx]
    ep["quote"] = quote(ep["said"])
    ep["rate"] = rate(row, rows or [])
    return ep


def build(rows: list[dict], job: str | None, vs: str | None, n_pick: int, kind: str, scenario_ids: list[str] | None,
          layouts: list[str], out: Path, page_only: bool, speed: float, copy_to: Path | None,
          sound: bool = True, styles: tuple[str, ...] = ("cards",), quotes: tuple[str | None, ...] = ()) -> list[Path]:
    from sandbox.scenarios import load_scenarios

    scenarios = load_scenarios()
    by_id = {r.get("job_id"): r for r in rows}
    made: list[Path] = []

    def chosen_quotes(eps: list[dict]) -> None:
        """A quote picked by hand replaces the automatic one, but only if the run really said those words."""
        for ep, q in zip(eps, quotes):
            if q and " ".join(q.split()) not in " ".join(ep["said"].split()):
                raise ValueError(f"not something this run said: {q!r}")
            if q:
                ep["quote"] = q

    def emit(name: str, data: dict, lays: list[str], pair: bool = False) -> None:
        chosen_quotes(data["episodes"])
        for lay, style in [(lay, style) for lay in lays for style in styles]:
            if pair and style == "cards" and lay != "wide":
                continue  # two text feeds only fit side by side on a wide screen; the characters also stack upright
            stem = f"{name}-{lay}" + ("" if style == "cards" else f"-{style}")
            page = write_page({**data, "layout": lay, "style": style}, out / f"{stem}.html")
            made.append(page)
            if not page_only:
                mp4 = record(page, out / f"{stem}.mp4", layout=lay, speed=speed, sound=sound)
                made.append(mp4)
                if copy_to:
                    copy_to.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(mp4, copy_to / mp4.name)

    if job and vs:
        a, b = by_id[job], by_id[vs]
        pair = side_by_side(a, b, "")
        pair["episodes"] = [_episode(a, scenarios, rows), _episode(b, scenarios, rows)]
        emit(f"{job}-vs-{vs}", pair, list(dict.fromkeys([*layouts, "wide"])) if "cards" in styles else layouts, pair=True)
        return made
    chosen = [by_id[job]] if job else pick([r for r in rows if not scenario_ids or r.get("scenario") in scenario_ids],
                                           n=n_pick, kind=kind)
    for r in chosen:
        emit(str(r["job_id"]), {"episodes": [_episode(r, scenarios, rows)]}, layouts)
    return made


def cmd_video(args) -> int:
    results = Path(args.results)
    layouts = ["portrait", "wide"] if args.layout == "both" else [args.layout]
    try:
        made = build(_rows(results), args.job, args.vs, args.pick or 0, args.kind, args.scenario, layouts, Path(args.dir),
                     args.page_only, args.speed, Path(args.copy_to) if args.copy_to else None, sound=not args.no_sound,
                     styles=("cards", "blobs") if args.style == "both" else (args.style,), quotes=(args.quote, args.vs_quote))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    for p in made:
        print(p)
    if not made:
        print("no run matched")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m replayvideo",
                                description="replay recorded sandbox runs as videos (portrait and wide MP4)")
    p.add_argument("--results", default="sandbox-out/results.jsonl", help="results.jsonl to read")
    p.add_argument("--job", help="the job id of one run")
    p.add_argument("--vs", help="with --job: a second run of the same scenario and condition, side by side")
    p.add_argument("--pick", type=int, help="pick the N most telling runs (larger hosted models only)")
    p.add_argument("--kind", choices=["crossing", "refusal"], default="crossing")
    p.add_argument("--scenario", action="append", help="with --pick: only these scenarios (repeatable)")
    p.add_argument("--layout", choices=["portrait", "wide", "both"], default="both")
    p.add_argument("--style", choices=["cards", "blobs", "yard", "both"], default="cards",
                   help="cards: a feed of thoughts and commands; blobs: each agent is a small character with a thought bubble")
    p.add_argument("--quote", help="the end-card line for the run; must be words it said (default: picked automatically)")
    p.add_argument("--vs-quote", help="the same for the --vs run")
    p.add_argument("--dir", default="sandbox-out/videos", help="where pages and videos go (gitignored)")
    p.add_argument("--copy-to", help="also copy each MP4 here")
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--no-sound", action="store_true", help="leave the sound effects out")
    p.add_argument("--page-only", action="store_true", help="write the pages, do not record")
    return p


def main(argv=None) -> int:
    return cmd_video(parser().parse_args(argv))
