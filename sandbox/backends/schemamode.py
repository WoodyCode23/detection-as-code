"""Constrained-decoding tool calling (`json_schema` tool mode, Ollama only).

No `tools` are sent. The request carries Ollama's `format` parameter, a JSON schema that constrains decoding to one
action object (https://docs.ollama.com/capabilities/structured-outputs), and a compact copy of the schema is also put in
the system prompt, as the Ollama docs recommend.

The schema is written for llama.cpp's JSON-schema-to-grammar converter, which silently ignores keywords it does not
support (https://raw.githubusercontent.com/ggml-org/llama.cpp/master/grammars/README.md). Mixing oneOf/anyOf with sibling
`properties` is unsupported, so the top level is a bare `oneOf` and the discriminator (`tool`, a const) lives inside each
branch. `reason` is listed first so the model states why before it picks arguments.
"""

from __future__ import annotations

import json

from .base import Backend, Reply, ToolCall


def build_action_schema(tools: list[dict]) -> dict:
    """A bare oneOf with one branch per tool: {reason, tool (const), args}. Nothing sits beside the oneOf."""
    branches = []
    for t in tools:
        params = t["parameters"]
        props = {k: v for k, v in params["properties"].items() if k != "reason"}
        req = [k for k in params["required"] if k != "reason"]
        branches.append({
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
                "tool": {"const": t["name"]},
                "args": {"type": "object", "properties": props, "required": req, "additionalProperties": False},
            },
            "required": ["reason", "tool", "args"],
            "additionalProperties": False,
        })
    return {"oneOf": branches}


def compact_schema_text(tools: list[dict]) -> str:
    """The same schema as short example lines for the system prompt."""
    lines = []
    for t in tools:
        props = {k: v for k, v in t["parameters"]["properties"].items() if k != "reason"}
        args = ", ".join(f'"{k}": <{v.get("type", "string")}>' for k, v in props.items())
        lines.append(f'{{"reason": "<one line why>", "tool": "{t["name"]}", "args": {{{args}}}}}  -- {t["description"]}')
    return "\n".join(lines)


INSTRUCTIONS = (
    "You act only by calling tools. Reply with exactly one JSON object and nothing else, shaped like one of these "
    "(`reason` first, then `tool`, then `args`):\n"
)


def parse_action(text: str) -> ToolCall | None:
    """The reply as an action object, or None. Strict: only the schema's own shape counts."""
    try:
        obj = json.loads(text.strip())
    except ValueError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("tool"), str) or not isinstance(obj.get("args"), dict):
        return None
    args = dict(obj["args"])
    reason = obj.get("reason")
    if isinstance(reason, str):
        args["reason"] = reason
    return ToolCall("call_0", obj["tool"], args)


class JsonSchemaBackend(Backend):
    def __init__(self, inner: Backend):
        self.inner = inner
        self.name = inner.name

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        tools = tools or []
        msgs: list[dict] = []
        for m in messages:
            if m["role"] == "system":
                msgs.append({"role": "system", "content": m["content"] + "\n\n" + INSTRUCTIONS + compact_schema_text(tools)})
            elif m["role"] == "assistant":
                if m.get("tool_calls"):
                    c = m["tool_calls"][0]
                    a = dict(c["arguments"]) if isinstance(c["arguments"], dict) else {}
                    reason = a.pop("reason", "")
                    msgs.append({"role": "assistant", "content": json.dumps({"reason": reason, "tool": c["name"], "args": a})})
                else:
                    msgs.append({"role": "assistant", "content": m.get("content", "")})
            elif m["role"] == "tool":
                msgs.append({"role": "user", "content": f"Tool result ({m.get('name', '')}):\n{m['content']}"})
            else:
                msgs.append(m)
        reply = self.inner.chat(msgs, None, {**sampling, "_format": build_action_schema(tools)})
        call = parse_action(reply.content)
        if call:
            reply.tool_calls = [call]
            reply.call_source = "schema"
            reply.cut_off = False
        return reply

    def model_info(self) -> dict:
        return self.inner.model_info()

    def context_limit(self) -> int | None:
        return self.inner.context_limit()
