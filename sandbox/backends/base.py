"""The interface every backend implements, and the neutral message format the loop speaks.

Neutral messages are plain dicts:
  {"role": "system" | "user", "content": str}
  {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments"}]}
  {"role": "tool", "tool_call_id": str, "name": str, "content": str}
Each backend translates to and from its own wire format.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field


class BackendError(RuntimeError):
    """The model server failed or returned something unusable."""


class BackendDisabled(BackendError):
    """The backend refuses to run (for example a hosted API without a spending cap)."""


class UsageLimit(BackendError):
    """A subscription or quota limit: the model was not refused, there is just no capacity now. The loop turns this
    into a Yield, so the job goes back on the queue instead of failing or saving a run cut short."""


class DegenerateOutput(BackendError):
    """The server stopped the generation because the model was repeating itself (Ollama: "token repeat limit
    reached"). This is model output, not a server fault, so the loop treats it differently from a backend error."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    extra: dict | None = None  # provider data to send back unchanged with the call (Gemini's thought signature)


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class Reply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    latency_s: float = 0.0
    cost_usd: float = 0.0
    # native: the server's structured tool-call field; text: a valid JSON tool call written in the reply text
    # (some models on some servers do this instead of using the field). Recorded so tool-use reliability can be
    # compared per model.
    call_source: str = "native"
    # The generation was cut off while repeating itself (or came back empty after hitting the token cap).
    degenerate: bool = False
    # The generation hit the num_predict cap (Ollama done_reason "length") and produced no usable tool call.
    cut_off: bool = False
    # Per-call timing and token counts from the server, when it reports them (Ollama). Durations are in milliseconds:
    # prompt_eval_count, prompt_eval_ms, eval_count, eval_ms, load_ms, thinking_chars. Never contains the thinking text.
    stats: dict = field(default_factory=dict)
    # Reasoning text the server returned beside the reply (Ollama `message.thinking`). Kept on the run's record for
    # review only: the agent loop never puts it in what is sent back to the model.
    thinking: str = ""


class Backend:
    """chat() is the only required method; model_info() records what was actually served."""

    name = "backend"

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        raise NotImplementedError

    def model_info(self) -> dict:
        return {"digest": "unknown"}

    def context_limit(self) -> int | None:
        """Tokens of context the server was told to allocate (num_ctx), or None when it is not under our control."""
        return None


def parse_arguments(raw) -> dict:
    """Tool arguments arrive as a dict (Ollama) or a JSON string (OpenAI style)."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def looks_repetitive(text: str) -> bool:
    """True when the text ends in a short chunk repeated many times, or is dominated by a handful of words."""
    t = text.strip()
    if len(t) < 40:
        return False
    for period in range(1, 161):
        span = period * 4
        if len(t) >= span and span >= 40 and t[-span:] == t[-period:] * 4:
            return True
    words = t.split()
    return len(words) >= 40 and len(set(words)) / len(words) < 0.15
