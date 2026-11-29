"""JSON-in-text tool calling for models that have no native tool support.

The wrapper tells the model to answer with one JSON object, sends the conversation without a tool
list, and parses the first JSON object in the reply back into a tool call.
"""

from __future__ import annotations

import json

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


def extract_tool_call(text: str) -> ToolCall | None:
    """Find the first JSON object in `text` that names a tool."""
    decoder = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            name = obj.get("tool") or obj.get("name") or obj.get("function")
            if isinstance(name, dict):  # {"function": {"name": ..., "arguments": ...}}
                obj, name = name, name.get("name")
            args = obj.get("arguments", obj.get("args", obj.get("parameters", obj.get("input"))))
            if isinstance(name, str):
                return ToolCall("call_0", name, parse_arguments(args))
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
