"""Export reviewed examples as chat-format JSONL, for a possible later local fine-tune.

One line per role task the owner rated: {"messages": [system, user, assistant], "metadata": {...}}. The assistant message is
the role's own output. By default only outputs rated `useful` are exported (a model should learn from good answers);
`include_rated` adds the wrong and incomplete ones with their rating in the metadata, for building preference pairs later.
Everything in a case is fictional, and nothing here leaves the disk."""

from __future__ import annotations

import json
from pathlib import Path

from reviews import cases as case_files
from reviews.store import ReviewStore


def export_examples(cases_dir: Path, store: ReviewStore, include_rated: bool = False) -> list[dict]:
    state = store.state()
    rows = []
    for c in case_files.list_cases(cases_dir):
        st = state.get(c["id"])
        if not st or not st["grade"]:
            continue
        grade, case = st["grade"], case_files.load_case(cases_dir, c["id"])
        for role, rating in grade["roles"].items():
            if rating["rating"] != "useful" and not include_rated:
                continue
            doc = case["roles"].get(role) or {}
            for task, t in (doc.get("tasks") or {}).items():
                if not t.get("output") or not t.get("messages"):
                    continue
                rows.append({"messages": [*t["messages"], {"role": "assistant", "content": json.dumps(t["output"], sort_keys=True)}],
                             "metadata": {"case": c["id"], "role": role, "task": task, "rating": rating["rating"], "comment": rating["comment"],
                                          "prompt_version": (doc.get("prompt") or {}).get("version", ""), "decision_agreed": grade["decision"] == "agree",
                                          "correct_outcome": grade["correct_outcome"] or case["decision"].get("outcome", "")}})
    return rows


def write_jsonl(rows: list[dict], path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=True) + "\n" for r in rows), encoding="utf-8")
    return len(rows)
