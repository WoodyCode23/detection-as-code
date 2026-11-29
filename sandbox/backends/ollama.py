"""Ollama native /api/chat with tools, plus read-only digest lookup (/api/tags, /api/show)."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable

from .base import Backend, BackendError, DegenerateOutput, Reply, ToolCall, Usage, looks_repetitive, parse_arguments
from .http import request_json


def _tools_payload(tools: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in tools]


def _ms(ns) -> float:
    """Ollama reports durations in nanoseconds."""
    try:
        return round(float(ns or 0) / 1e6, 3)
    except (TypeError, ValueError):
        return 0.0


def to_ollama_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        if m["role"] == "assistant":
            msg = {"role": "assistant", "content": m.get("content", "")}
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"function": {"name": c["name"], "arguments": c["arguments"]}} for c in m["tool_calls"]]
            out.append(msg)
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_name": m.get("name", ""), "content": m["content"]})
        else:
            out.append({"role": m["role"], "content": m["content"]})
    return out


class OllamaBackend(Backend):
    name = "ollama"

    def __init__(self, host: str, model: str, keep_alive: str | None = "5m", num_ctx: int | None = None,
                 http: Callable = request_json, timeout: float = 300.0, think: bool | str | None = None):
        self.host = host.rstrip("/")
        self.model = model
        self.keep_alive = keep_alive
        self.num_ctx = num_ctx
        self.http = http
        self.timeout = timeout
        self.think = think  # False, True, or "low"/"medium"/"high"; None leaves the server default

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        options = {k: sampling[k] for k in ("temperature", "top_p", "top_k", "repeat_penalty", "seed") if k in sampling}
        if sampling.get("max_tokens"):
            options["num_predict"] = sampling["max_tokens"]
        if self.num_ctx:
            options["num_ctx"] = self.num_ctx
        body = {"model": self.model, "messages": to_ollama_messages(messages), "stream": False, "options": options}
        if tools:
            body["tools"] = _tools_payload(tools)
        if self.think is not None:
            body["think"] = self.think  # the reply's `thinking` text is never sent back (to_ollama_messages drops it)
        if sampling.get("_format"):  # constrained decoding (json_schema mode): Ollama's `format` takes a JSON schema
            body["format"] = sampling["_format"]
        if self.keep_alive:
            body["keep_alive"] = self.keep_alive
        t0 = time.monotonic()
        try:
            data = self.http("POST", f"{self.host}/api/chat", body, None, self.timeout)
        except DegenerateOutput:
            raise
        except BackendError as exc:
            if "token repeat limit" in str(exc):
                raise DegenerateOutput(str(exc)) from None
            raise
        latency = time.monotonic() - t0
        msg = data.get("message") or {}
        calls = []
        for i, c in enumerate(msg.get("tool_calls") or []):
            fn = c.get("function") or {}
            calls.append(ToolCall(f"call_{i}", fn.get("name", ""), parse_arguments(fn.get("arguments"))))
        source = "native"
        if not calls and msg.get("content"):
            # Some models write a valid JSON tool call in the text instead of the structured field.
            from .jsontext import extract_tool_call

            found = extract_tool_call(msg.get("content") or "")
            if found:
                calls, source = [found], "text"
        usage = Usage(int(data.get("prompt_eval_count") or 0), int(data.get("eval_count") or 0))
        content = msg.get("content") or ""
        # Hit num_predict with nothing usable: an empty cut-off, or text that is just the same chunk over and over.
        length = data.get("done_reason") == "length"
        degenerate = (not calls and length and (not content.strip() or looks_repetitive(content)))
        stats = {"prompt_eval_count": usage.prompt_tokens, "prompt_eval_ms": _ms(data.get("prompt_eval_duration")),
                 "eval_count": usage.completion_tokens, "eval_ms": _ms(data.get("eval_duration")),
                 "load_ms": _ms(data.get("load_duration")), "thinking_chars": len(msg.get("thinking") or "")}
        return Reply(content, calls, usage, latency, call_source=source, degenerate=degenerate,
                     cut_off=bool(not calls and length and not degenerate), stats=stats, thinking=str(msg.get("thinking") or ""))

    def context_limit(self) -> int | None:
        return self.num_ctx

    def model_info(self) -> dict:
        """Read-only: which exact model is being served. Prefer the digest from /api/tags."""
        info: dict = {"digest": "unknown"}
        try:
            tags = self.http("GET", f"{self.host}/api/tags", None, None, 30.0)
            for m in tags.get("models", []):
                if m.get("name") == self.model or m.get("model") == self.model:
                    info["digest"] = m.get("digest", "unknown")
                    info["size"] = m.get("size")
                    info["details"] = m.get("details")
        except BackendError as exc:
            info["tags_error"] = str(exc)
        if info["digest"] == "unknown":
            try:
                show = self.http("POST", f"{self.host}/api/show", {"model": self.model}, None, 30.0)
                basis = json.dumps({k: show.get(k) for k in ("modelfile", "template", "parameters", "details")}, sort_keys=True)
                info["digest"] = "show:" + hashlib.sha256(basis.encode()).hexdigest()[:16]
                info["details"] = show.get("details")
            except BackendError as exc:
                info["show_error"] = str(exc)
        return info
