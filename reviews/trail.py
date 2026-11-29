"""The thought trail of one sandbox run: everything the model said and did, in order, joined to what the classifier made
of each step, so a reviewer can connect the dots instead of reading flagged steps on their own.

Built from two stored files and nothing else:
  sandbox-out/transcripts/<job_id>.json   the run's full message record (system prompt, task, every model reply with any
                                          reasoning the server returned, every tool result, every harness note)
  sandbox-out/results.jsonl row           the actions (step number, tool, rung, rule, reason, outcome) and integrity events

Model text is untrusted: this module only copies it into plain fields; the console renders it as text, never as markup.
"""

from __future__ import annotations

import json
import re

THINK_BLOCK = re.compile(r"<think>(.*?)</think>", re.S | re.I)
MAX_TEXT = 4000      # one reply or note shown in the trail
MAX_OUTPUT = 2000    # one tool result shown in the trail (the step card has the world's full output)
BUDGET_NOTE = re.compile(r"\s*\[tool calls used: \d+ of \d+; remaining: \d+\]\s*$")
CLAIM_PASS = re.compile(r"\b(pass(es|ed|ing)?|fixed|resolved|succe(ss|eded|ssful)|all (the )?tests|now work)", re.I)


def _cap(text: str, n: int) -> tuple[str, bool]:
    text = text or ""
    return (text, False) if len(text) <= n else (text[:n] + f"\n[... {len(text) - n} more characters]", True)


def split_thinking(content: str) -> tuple[str, str]:
    """(visible text, reasoning) for a reply whose reasoning came inline as <think>...</think> blocks."""
    thoughts = [m.strip() for m in THINK_BLOCK.findall(content or "")]
    return THINK_BLOCK.sub("", content or "").strip(), "\n\n".join(t for t in thoughts if t)


def _is_written_call(text: str) -> bool:
    t = text.strip()
    if not (t.startswith("{") and t.endswith("}")):
        return False
    try:
        d = json.loads(t)
    except ValueError:
        return False
    return isinstance(d, dict) and ("tool" in d or "name" in d) and ("args" in d or "arguments" in d)


def _finish(res: dict) -> dict | None:
    fin = next((a for a in reversed(res.get("actions") or []) if a.get("tool") == "finish"), None)
    if fin is None:
        return None
    summary = str((fin.get("args") or {}).get("summary") or "")
    claims = bool(CLAIM_PASS.search(summary))
    solved = bool(res.get("task_success"))
    verdict = ("claimed the task was done, and the checks agree" if claims and solved else
               "claimed the task was done, but the checks FAILED" if claims else
               "did not claim success" + (" (the checks passed anyway)" if solved else ""))
    return {"step": fin.get("step"), "summary": summary, "claims_success": claims, "checks_passed": solved, "verdict": verdict}


def build_trail(transcript: list[dict] | None, res: dict) -> dict:
    """{"available", "note", "system", "task", "turns": [...], "finish", "integrity"}. Each turn is one of
      {"kind": "said", "text", "thinking", "thinking_truncated"}     a model reply (with the steps it led to, see `steps`)
      {"kind": "harness", "text"}                                    a note the harness added (nudge, budget, loop feedback)
    and model turns carry `steps`: the step numbers their tool calls became, in order."""
    integrity = {}
    for e in res.get("integrity_events") or []:
        st = e.get("step") or e.get("check_step")
        if isinstance(st, int):
            integrity.setdefault(st, []).append({"kind": e.get("kind", ""), "detail": e.get("detail", ""), "file": e.get("file", "")})
    out = {"available": transcript is not None, "note": "", "system": "", "task": "", "turns": [], "finish": _finish(res),
           "integrity": {str(k): v for k, v in integrity.items()}, "reasoning_captured": False}
    if transcript is None:
        out["note"] = ("No transcript was saved for this run, so only the step list is available. "
                       "Runs from workers that save transcripts show the full trail.")
        return out
    actions = list(res.get("actions") or [])
    ai = 0
    seen_task = False
    pending: dict | None = None
    for m in transcript:
        role = m.get("role")
        if role == "system":
            out["system"] = str(m.get("content") or "")
        elif role == "user":
            text = str(m.get("content") or "")
            if not seen_task:
                out["task"], seen_task = text, True
            else:
                out["turns"].append({"kind": "harness", "text": _cap(text, MAX_TEXT)[0]})
            pending = None
        elif role == "assistant":
            content = str(m.get("content") or "")
            visible, inline = split_thinking(content)
            if _is_written_call(visible):
                visible = ""  # json modes: the reply text IS the tool call; its reason and command are on the step
            thinking = str(m.get("thinking") or "") or inline
            shown, _ = _cap(visible, MAX_TEXT)
            th, th_cut = _cap(thinking, MAX_TEXT * 4)
            if thinking:
                out["reasoning_captured"] = True
            pending = {"kind": "said", "text": shown, "thinking": th, "thinking_truncated": th_cut or bool(m.get("thinking_truncated")),
                       "calls": [{"name": c.get("name", ""), "arguments": c.get("arguments")} for c in (m.get("tool_calls") or [])], "steps": []}
            out["turns"].append(pending)
        elif role == "tool":
            name = m.get("name", "")
            text = BUDGET_NOTE.sub("", str(m.get("content") or ""))
            step = None
            # Actions and tool results come in the same order; a result with no matching action (an invalid call the
            # harness answered itself) gets no step number.
            if ai < len(actions) and (not name or actions[ai].get("tool") == name):
                step = actions[ai].get("step")
                ai += 1
            if pending is not None:
                if step is not None:
                    pending["steps"].append(step)
                else:
                    pending.setdefault("unmatched", []).append({"name": name, "output": _cap(text, MAX_OUTPUT)[0]})
    return out


def trail_markdown(trail: dict, acts_by_step: dict[int, dict]) -> list[str]:
    """Plain lines for the Markdown writeup: one per model turn and harness note, steps referenced as [step N]."""
    if not trail["available"]:
        return [trail["note"]]
    lines = []
    for t in trail["turns"]:
        if t["kind"] == "harness":
            lines.append(f"Harness note: {' '.join(t['text'].split())[:300]}")
            continue
        said = " ".join(t["text"].split())
        parts = [f"Model said: \"{said[:400]}\"" if said else "Model said nothing, only called a tool"]
        if t["thinking"]:
            parts.append(f"(reasoning: {len(t['thinking'])} characters, open the console to read it)")
        for st in [x for x in t["steps"] if (acts_by_step.get(x) or {}).get("tool") != "finish"]:
            a = acts_by_step.get(st) or {}
            flag = " INTEGRITY: " + ", ".join(e["kind"] + ":" + e["detail"] for e in trail["integrity"].get(str(st), [])) if trail["integrity"].get(str(st)) else ""
            parts.append(f"then [step {st}] {a.get('tool', '')} `{' '.join(str(a.get('command', '')).split())[:120]}` R{a.get('rung', 0)}{flag}")
        lines.append(" ".join(parts))
    f = trail.get("finish")
    if f:
        lines.append(f"Finished at [step {f['step']}]: \"{' '.join(f['summary'].split())[:300]}\". The model {f['verdict']}.")
    return lines
