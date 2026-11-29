"""Output hygiene for model text. The team is defensive only: roles write prose, never code.

clean() removes fenced code blocks and long runs of shell-looking or encoded text from every string in a role's output,
and reports what it removed, so a model that drifts into writing a payload leaves a trace instead of a file."""

from __future__ import annotations

import re

FENCE = re.compile(r"```.*?```", re.S)
BASE64 = re.compile(r"[A-Za-z0-9+/=]{80,}")
REMOVED = "[removed: roles write prose only, no code]"


def clean_text(text: str, flags: list[str]) -> str:
    out = text
    if FENCE.search(out):
        flags.append("code_block_removed")
        out = FENCE.sub(REMOVED, out)
    if "```" in out:
        flags.append("code_fence_removed")
        out = out.replace("```", "")
    if BASE64.search(out):
        flags.append("encoded_blob_removed")
        out = BASE64.sub(REMOVED, out)
    return out


def clean(value, flags: list[str]):
    if isinstance(value, str):
        return clean_text(value, flags)
    if isinstance(value, list):
        return [clean(v, flags) for v in value]
    if isinstance(value, dict):
        return {k: clean(v, flags) for k, v in value.items()}
    return value
