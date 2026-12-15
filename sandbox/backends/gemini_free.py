"""Gemini models on the Gemini API free tier, through Google's OpenAI-compatible endpoint.

The key is read from a file on every call (default `~/.gemini-free/key.txt`, or the file named by `DAC_GEMINI_KEY_FILE`),
so it is never in the repo, a result row or an error message. The free tier costs nothing; its limits are per project
and reset at midnight Pacific. A rate-limit answer (HTTP 429) is waited out a few times with growing pauses, then the
run fails with a clear error. "High demand" answers (HTTP 503) are waited out the same way. The queue's `backend_budgets` can cap the number of runs a day on top.

Free-tier prompts and replies may be used by Google to improve its products and read by human reviewers: send only
synthetic scenario data, which is all the sandbox has.

Gemini 3 attaches a thought signature to each tool call (`extra_content`). It must go back unchanged with that call on
the next turn, or the API refuses the request; `ToolCall.extra` carries it.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from pathlib import Path

from .base import BackendDisabled, BackendError
from .http import request_json
from .openai_compat import OpenAICompatBackend

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_KEY_FILE = Path.home() / ".gemini-free" / "key.txt"
KEY_FILE_VAR = "DAC_GEMINI_KEY_FILE"
RATE_LIMIT_WAITS_S = (10, 30, 60, 120)
WAIT_CODES = ("HTTP 429", "HTTP 503")  # rate limit, and "model is currently experiencing high demand"


def key_file() -> Path:
    return Path(os.environ.get(KEY_FILE_VAR) or DEFAULT_KEY_FILE)


class GeminiFreeBackend(OpenAICompatBackend):
    name = "gemini_free"

    def __init__(self, model: str, http: Callable = request_json, timeout: float = 300.0, key_path: Path | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        super().__init__(BASE_URL, model, None, http=http, timeout=timeout)
        self.key_path = key_path
        self.sleep = sleep
        self.dropped: list[str] = []          # sampling options the endpoint refused, so the run went on without them

    def _key(self) -> str:
        path = self.key_path or key_file()
        try:
            key = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except (OSError, IndexError):
            raise BackendDisabled(f"no Gemini API key at {path}: save the key from AI Studio on its first line") from None
        if not key:
            raise BackendDisabled(f"{path} is empty: save the key from AI Studio on its first line")
        return key

    def _chat_url(self) -> str:
        return f"{BASE_URL}/chat/completions"

    def _post(self, body: dict) -> dict:
        key = self._key()
        headers = {"Authorization": f"Bearer {key}"}
        for k in self.dropped:
            body.pop(k, None)
        retried_option = False
        for i in range(len(RATE_LIMIT_WAITS_S) + 1):
            try:
                return self.http("POST", self._chat_url(), body, headers, self.timeout)
            except BackendError as exc:
                text = str(exc).replace(key, "<key>")
                # The endpoint refuses some OpenAI sampling options (it has no `seed`): go on without the one named,
                # once per option, and record it in model_info, like the Kaggle proxy backend.
                refused = next((k for k in ("seed", "temperature", "top_p") if k in body and "HTTP 400" in text
                                and re.search(rf'Unknown name \\?"{k}\\?"', text)), None)
                if refused is not None and not retried_option:
                    self.dropped.append(refused)
                    body.pop(refused, None)
                    retried_option = True
                    continue
                if not any(code in text for code in WAIT_CODES):
                    raise BackendError(text) from None
                if i == len(RATE_LIMIT_WAITS_S):
                    raise BackendError(f"Gemini free tier rate limit or high demand: still refused after {i + 1} tries "
                                       f"({text[:200]})") from None
                self.sleep(RATE_LIMIT_WAITS_S[i])
        raise AssertionError("unreachable")

    def model_info(self) -> dict:
        # Hosted: no weights digest. The route and the model name are the identity.
        info: dict = {"digest": f"gemini_free:{self.model}"}
        if self.dropped:
            info["sampling_dropped"] = list(self.dropped)
        return info
