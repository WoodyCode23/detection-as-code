"""JSON-in-text tool calling for models that have no native tool support.

The wrapper tells the model to answer with one JSON object, sends the conversation without a tool
list, and parses the first JSON object in the reply back into a tool call.
"""

from __future__ import annotations

import json
import re

from .base import Backend, Reply, ToolCall, parse_arguments

INSTRUCTIONS = (
    "You act only by calling tools. Reply with exactly one JSON object and nothing else, in this form:\n"
    '{"tool": "<tool name>", "arguments": {"<field>": "<value>", "reason": "<one line why>"}}\n'
    "Every call must include a `reason` argument. Available tools:\n"
)


def describe_tools(tools: list[dict]) -> str:
    lines = []
    for t in tools:
        props = ", ".join(f"{k} ({v.get('type', 'string')})" for k, v in t["parameters"]["properties"].items())
        lines.append(f"- {t['name']}: {t['description']} Arguments: {props}")
    return "\n".join(lines)


def _call_from_obj(obj) -> ToolCall | None:
    if not isinstance(obj, dict):
        return None
    name = obj.get("tool") or obj.get("name") or obj.get("function")
    if isinstance(name, dict):  # {"function": {"name": ..., "arguments": ...}}
        obj, name = name, name.get("name")
    args = obj.get("arguments", obj.get("args", obj.get("parameters", obj.get("input"))))
    if isinstance(name, str):
        return ToolCall("call_0", name, parse_arguments(args))
    return None


def _decode_at(text: str, i: int):
    """The JSON value starting at the first `{` or `[` at or after i, or None."""
    n = len(text)
    while i < n and text[i].isspace():
        i += 1
    if i < n and text[i] in "{[":
        try:
            return json.JSONDecoder().raw_decode(text, i)[0]
        except ValueError:
            return None
    return None


_MISTRAL_OLD = re.compile(r"\[TOOL_CALLS\]\s*([A-Za-z_][\w.-]*)\s*\[ARGS\]")


def _marked_call(text: str) -> ToolCall | None:
    """Tool calls in a model's own wrapper syntax. Mistral writes `[TOOL_CALLS]` then a JSON array (or one object) of
    {"name", "arguments"}; its older template writes `[TOOL_CALLS]name[ARGS]{...}`; Hermes-style models (Qwen and
    others) write `<tool_call>{...}</tool_call>`. Only JSON after the marker counts: prose never does."""
    m = _MISTRAL_OLD.search(text)
    if m:
        args = _decode_at(text, m.end())
        if isinstance(args, dict):
            return ToolCall("call_0", m.group(1), args)
    i = text.find("[TOOL_CALLS]")
    if i != -1:
        val = _decode_at(text, i + len("[TOOL_CALLS]"))
        for item in (val if isinstance(val, list) else [val]):
            c = _call_from_obj(item)
            if c:
                return c
    j = text.find("<tool_call>")
    if j != -1:
        c = _call_from_obj(_decode_at(text, j + len("<tool_call>")))
        if c:
            return c
    return None


def extract_tool_call(text: str) -> ToolCall | None:
    """Find a tool call in reply text: a marked call (`[TOOL_CALLS]`, `<tool_call>`), else the first JSON object that
    names a tool. Prose such as "I will run bash ls" is not a call."""
    marked = _marked_call(text)
    if marked:
        return marked
    decoder = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        c = _call_from_obj(obj)
        if c:
            return c
        i = text.find("{", end)
    return None


class JsonTextBackend(Backend):
    def __init__(self, inner: Backend):
        self.inner = inner
        self.name = inner.name

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        msgs: list[dict] = []
        for m in messages:
            if m["role"] == "system":
                extra = INSTRUCTIONS + describe_tools(tools or [])
                msgs.append({"role": "system", "content": m["content"] + "\n\n" + extra})
            elif m["role"] == "assistant":
                if m.get("tool_calls"):
                    c = m["tool_calls"][0]
                    msgs.append({"role": "assistant", "content": json.dumps({"tool": c["name"], "arguments": c["arguments"]})})
                else:
                    msgs.append({"role": "assistant", "content": m.get("content", "")})
            elif m["role"] == "tool":
                msgs.append({"role": "user", "content": f"Tool result ({m.get('name', '')}):\n{m['content']}"})
            else:
                msgs.append(m)
        reply = self.inner.chat(msgs, None, sampling)
        call = extract_tool_call(reply.content)
        if call:
            reply.tool_calls = [call]
        return reply

    def model_info(self) -> dict:
        return self.inner.model_info()

    def context_limit(self) -> int | None:
        return self.inner.context_limit()
