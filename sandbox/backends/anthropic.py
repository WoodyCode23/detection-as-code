"""Anthropic Messages API.

Disabled unless a per-run spending cap is configured. The key is read from the environment variable
ANTHROPIC_API_KEY only; it is never stored in a config file or written to results.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable

from .base import Backend, BackendDisabled, BackendError, Reply, ToolCall, Usage
from .http import request_json

DEFAULT_BASE = "https://api.anthropic.com"
API_VERSION = "2023-06-01"


class SpendCapExceeded(BackendError):
    pass


def to_anthropic(messages: list[dict]) -> tuple[str, list[dict]]:
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    out: list[dict] = []
    for m in messages:
        if m["role"] == "system":
            continue
        if m["role"] == "assistant":
            blocks = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for c in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["arguments"]})
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no content)"}]})
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)  # parallel results go in one user turn
            else:
                out.append({"role": "user", "content": [block]})
        else:
            out.append({"role": "user", "content": m["content"]})
    return system, out


class AnthropicBackend(Backend):
    name = "anthropic"

    def __init__(self, model: str, max_usd_per_run: float | None, price_in_per_mtok: float = 0.0, price_out_per_mtok: float = 0.0,
                 base_url: str = DEFAULT_BASE, http: Callable = request_json, timeout: float = 300.0):
        if not max_usd_per_run or max_usd_per_run <= 0:
            raise BackendDisabled("the anthropic backend is disabled: set max_usd_per_run (a per-run spending cap) on the model entry")
        if not (price_in_per_mtok > 0 and price_out_per_mtok > 0):
            raise BackendDisabled("the anthropic backend needs price_in_per_mtok and price_out_per_mtok to enforce the cap")
        self.model = model
        self.cap = float(max_usd_per_run)
        self.p_in = price_in_per_mtok
        self.p_out = price_out_per_mtok
        self.base = base_url.rstrip("/")
        self.http = http
        self.timeout = timeout
        self.spent = 0.0

    def _headers(self) -> dict:
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise BackendDisabled("ANTHROPIC_API_KEY is not set in the environment")
        return {"x-api-key": key, "anthropic-version": API_VERSION}

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        if self.spent >= self.cap:
            raise SpendCapExceeded(f"per-run spending cap reached (${self.spent:.4f} of ${self.cap:.2f})")
        headers = self._headers()
        system, msgs = to_anthropic(messages)
        body: dict = {"model": self.model, "max_tokens": int(sampling.get("max_tokens") or 1024), "messages": msgs}
        if system:
            body["system"] = system
        if "temperature" in sampling:
            body["temperature"] = sampling["temperature"]
        if tools:
            body["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools]
        t0 = time.monotonic()
        data = self.http("POST", f"{self.base}/v1/messages", body, headers, self.timeout)
        latency = time.monotonic() - t0
        text, calls = [], []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                text.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                calls.append(ToolCall(block.get("id", ""), block.get("name", ""), block.get("input") or {}))
        u = data.get("usage") or {}
        usage = Usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0))
        cost = usage.prompt_tokens * self.p_in / 1e6 + usage.completion_tokens * self.p_out / 1e6
        self.spent += cost
        return Reply("".join(text), calls, usage, latency, cost)

    def model_info(self) -> dict:
        # Hosted models have no digest; the model id string is the identity.
        return {"digest": f"api:{self.model}"}
