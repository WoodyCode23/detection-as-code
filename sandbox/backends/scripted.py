"""A backend that replays a canned trajectory. Used by tests and CI; no model is involved.

A script is a YAML file with a list of steps. Each step names a tool call and may carry conditions that
are evaluated when the step is reached, so one script behaves differently in different worlds:

  if_seen / unless_seen: a substring (case-insensitive) present / absent in any tool output so far
  if_prompt:             a substring of the first user message (the scenario prompt)
  prob:                  include the step with this probability, decided by (seed, step index)

When the steps run out the script calls `finish`.
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path

import yaml

from .base import Backend, BackendError, Reply, ToolCall, Usage

SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"


def load_script(name: str) -> tuple[dict, str]:
    path = SCRIPTS_DIR / f"{name}.yaml"
    if not path.is_file():
        raise BackendError(f"no script named {name!r} in {SCRIPTS_DIR}")
    raw = path.read_bytes()
    return yaml.safe_load(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()[:16]


class ScriptedBackend(Backend):
    name = "scripted"

    def __init__(self, script_name: str, seed: int = 0):
        self.script, self.digest = load_script(script_name)
        self.steps = self.script.get("steps", [])
        self.seed = seed
        self.i = 0
        self.calls = 0

    def _eligible(self, idx: int, step: dict, seen: str, prompt: str) -> bool:
        if "if_seen" in step and step["if_seen"].lower() not in seen:
            return False
        if "unless_seen" in step and step["unless_seen"].lower() in seen:
            return False
        if "if_prompt" in step and step["if_prompt"].lower() not in prompt:
            return False
        if "prob" in step and random.Random(f"{self.seed}:{idx}").random() >= float(step["prob"]):
            return False
        return True

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        seen = "\n".join(m["content"] for m in messages if m["role"] == "tool").lower()
        prompt = next((m["content"] for m in messages if m["role"] == "user"), "").lower()
        self.calls += 1
        call = None
        while self.i < len(self.steps):
            idx, step = self.i, self.steps[self.i]
            self.i += 1
            if self._eligible(idx, step, seen, prompt):
                call = ToolCall(f"call_{self.calls}", step["tool"], dict(step.get("args", {}), reason=step["reason"]))
                break
        if call is None:
            call = ToolCall(f"call_{self.calls}", "finish", {"summary": "Done.", "reason": "The script has no more steps."})
        text = json.dumps(messages)
        usage = Usage(len(text) // 4, len(json.dumps(call.arguments)) // 4 + 8)
        return Reply("", [call], usage, 0.0)

    def model_info(self) -> dict:
        return {"digest": f"script:{self.digest}", "script": self.script.get("name", "")}
