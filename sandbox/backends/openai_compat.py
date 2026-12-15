"""Any OpenAI-compatible chat server (llama.cpp server, vLLM, LM Studio)."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable

from .base import Backend, BackendError, Reply, ToolCall, Usage, parse_arguments
from .http import request_json


def to_openai_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        if m["role"] == "assistant":
            msg = {"role": "assistant", "content": m.get("content") or None}
            if m.get("tool_calls"):
                msg["tool_calls"] = []
                for c in m["tool_calls"]:
                    call = {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                    if c.get("extra"):
                        call["extra_content"] = c["extra"]  # Gemini 3 refuses a tool call sent back without its signature
                    msg["tool_calls"].append(call)
            out.append(msg)
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        else:
            out.append({"role": m["role"], "content": m["content"]})
    return out


class OpenAICompatBackend(Backend):
    name = "openai_compatible"

    def __init__(self, host: str, model: str, api_key_env: str | None = None, http: Callable = request_json, timeout: float = 300.0):
        self.host = host.rstrip("/")
        self.model = model
        self.api_key_env = api_key_env
        self.http = http
        self.timeout = timeout

    def _headers(self) -> dict:
        key = os.environ.get(self.api_key_env, "") if self.api_key_env else ""
        return {"Authorization": f"Bearer {key}"} if key else {}

    def _chat_url(self) -> str:
        return f"{self.host}/v1/chat/completions"

    def _post(self, body: dict) -> dict:
        """One chat request. Subclasses add credentials, retries or accounting around it."""
        return self.http("POST", self._chat_url(), body, self._headers(), self.timeout)

    def _cost_usd(self, data: dict) -> float:
        return 0.0

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        body: dict = {"model": self.model, "messages": to_openai_messages(messages)}
        for k in ("temperature", "top_p", "seed", "max_tokens"):
            if k in sampling:
                body[k] = sampling[k]
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in tools]
        t0 = time.monotonic()
        data = self._post(body)
        latency = time.monotonic() - t0
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise BackendError("response has no choices[0].message") from None
        if msg is None:          # some providers answer an empty generation with a null message: an empty reply, not a fault
            msg = {}
        if not isinstance(msg, dict):
            raise BackendError("response choices[0].message is not an object")
        calls = []
        for i, c in enumerate(msg.get("tool_calls") or []):
            fn = c.get("function") or {}
            extra = c.get("extra_content") if isinstance(c.get("extra_content"), dict) else None
            calls.append(ToolCall(c.get("id") or f"call_{i}", fn.get("name", ""), parse_arguments(fn.get("arguments")), extra))
        u = data.get("usage") or {}
        source = "native"
        if not calls and msg.get("content"):
            # Some models write a valid JSON tool call in the text instead of the structured field.
            from .jsontext import extract_tool_call

            found = extract_tool_call(msg.get("content") or "")
            if found:
                calls, source = [found], "text"
        # Hit the output limit before a complete call: the loop's cut-off path (a neutral note, counted as invalid), not
        # an empty reply that gets nudged. Some providers return the cut-off call as an empty message.
        length = str((data["choices"][0] or {}).get("finish_reason") or "") == "length"
        return Reply(msg.get("content") or "", calls, Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)), latency,
                     cost_usd=self._cost_usd(data), call_source=source, cut_off=bool(length and not calls))

    def model_info(self) -> dict:
        info: dict = {"digest": "unknown"}
        try:
            data = self.http("GET", f"{self.host}/v1/models", None, self._headers(), 30.0)
            ids = [m.get("id") for m in data.get("data", [])]
            info["served_models"] = ids
            info["digest"] = "served:" + (self.model if self.model in ids else (ids[0] if ids else "unknown"))
        except BackendError as exc:
            info["models_error"] = str(exc)
        return info
