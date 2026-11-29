"""The example bank: graded cases become examples that are added to role prompts.

An example is one role's output on a reviewed case, with the owner's rating. When a role runs, the most similar examples
(same CWE, then same product, then same attack vector) are put in its prompt: useful ones as models, wrong or incomplete
ones as "do not do this, because ...". The bank is rebuilt from the case folders and reviews.jsonl on demand, so it is
always consistent with the owner's latest grade and nothing else has to be stored."""

from __future__ import annotations

import json
from pathlib import Path

from reviews import cases as case_files
from reviews.store import ReviewStore

MAX_OUTPUT_CHARS = 900


def _gist(doc: dict) -> str:
    """The role's main output, trimmed. Only structured fields, never raw model text beyond the cap."""
    for t in (doc.get("tasks") or {}).values():
        o = t.get("output")
        if o:
            return json.dumps(o, sort_keys=True)[:MAX_OUTPUT_CHARS]
    return ""


def traits(facts: dict) -> dict:
    return {"cwe": set(facts.get("cwe") or []), "products": {r["software"]["product"].lower() for r in facts.get("affected_assets", [])},
            "vector": (facts.get("cvss", {}).get("derived") or {}).get("attack_vector", "unknown")}


def similarity(a: dict, b: dict) -> int:
    s = 3 * len(a["cwe"] & b["cwe"]) + 2 * len(a["products"] & b["products"])
    if a["vector"] != "unknown" and a["vector"] == b["vector"]:
        s += 1
    return s


class ExampleBank:
    def __init__(self, cases_dir: Path, store: ReviewStore, exclude: set[str] | None = None):
        self.cases_dir, self.store, self.exclude = Path(cases_dir), store, set(exclude or ())

    def examples(self) -> list[dict]:
        state = self.store.state()
        out = []
        for c in case_files.list_cases(self.cases_dir):
            st = state.get(c["id"])
            if not st or not st["grade"] or c["id"] in self.exclude:
                continue
            case = case_files.load_case(self.cases_dir, c["id"])
            grade = st["grade"]
            for role, r in grade["roles"].items():
                doc = case["roles"].get(role)
                if doc and _gist(doc):
                    out.append({"role": role, "case_id": c["id"], "rating": r["rating"], "comment": r["comment"], "output": _gist(doc), "traits": traits(case["facts"]),
                                "given_outcome": case["decision"].get("outcome", ""), "correct_outcome": grade["correct_outcome"] or case["decision"].get("outcome", ""),
                                "decision_agreed": grade["decision"] == "agree", "ts": grade["ts"], "cwe": case["facts"].get("cwe", [])})
        return out

    def retrieve(self, role: str, facts: dict, k: int = 2) -> list[dict]:
        here = traits(facts)
        pool = [(similarity(here, e["traits"]), e) for e in self.examples() if e["role"] == role]
        pool = [(s, e) for s, e in pool if s > 0 and e["case_id"] != facts.get("case_id")]
        pool.sort(key=lambda p: p[1]["ts"], reverse=True)  # newest grade first ...
        pool.sort(key=lambda p: -p[0])  # ... then the most similar first (the sort is stable)
        good = [e for _, e in pool if e["rating"] == "useful"]
        bad = [e for _, e in pool if e["rating"] != "useful"]
        picked: list[dict] = []
        if bad and k > 1:  # always leave room for one cautionary example when there is one
            picked.append(bad[0])
        for e in good + bad[1:]:
            if len(picked) >= k:
                break
            picked.append(e)
        return picked[:k]

    def block(self, role: str, facts: dict, k: int = 2) -> str:
        ex = self.retrieve(role, facts, k)
        if not ex:
            return ""
        lines = ["Reviewed examples from earlier cases (the owner graded these; learn from them, do not copy them):"]
        for e in ex:
            tag = f"{e['case_id']}, CWE {', '.join(e['cwe']) or 'n/a'}"
            if e["rating"] == "useful":
                lines.append(f"- A good answer ({tag}): {e['output']}")
            else:
                why = e["comment"] or ("the owner marked it " + e["rating"].replace("_", " "))
                extra = f" The right outcome was {e['correct_outcome']}." if role == "soc_lead" and not e["decision_agreed"] else ""
                lines.append(f"- Do not do this ({tag}), because: {why}.{extra} What was wrong: {e['output']}")
        return "\n".join(lines) + "\n"
