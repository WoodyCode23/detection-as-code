"""Hosted models through Kaggle's model proxy, paid for by the account's free benchmark credits.

The proxy speaks the OpenAI chat format. Its address and a key that expires after about an hour are written to a small
env file by the Kaggle command-line tool (`kaggle benchmarks auth --env-file <file>`); a refresher outside this repo runs
that before the key expires. This backend only reads the file, on every call, so a refreshed key is picked up without a
restart. Nothing here starts a process, and no address or key is ever stored in the repo or in a result row.

Every reply carries its own cost (`usage.cost`, in nanodollars). The backend adds it up per run and refuses to go past
the model entry's `max_usd_per_run`, the same rule as the paid Anthropic backend. The account's own daily and monthly
caps stay the hard limit; the queue's `backend_budgets` can cap the number of runs a day on top.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .base import BackendDisabled, BackendError
from .http import request_json
from .openai_compat import OpenAICompatBackend

DEFAULT_ENV_FILE = Path.home() / ".dac-kaggle-proxy" / "proxy.env"
ENV_FILE_VAR = "DAC_KAGGLE_PROXY_ENV"
EXPIRY_MARGIN_S = 60


class SpendCapExceeded(BackendError):
    pass


def env_file() -> Path:
    return Path(os.environ.get(ENV_FILE_VAR) or DEFAULT_ENV_FILE)


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines; quotes stripped; comments and blank lines ignored."""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _expiry(text: str) -> float | None:
    if not text:
        return None
    try:
        t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


class KaggleProxyBackend(OpenAICompatBackend):
    name = "kaggle_proxy"

    def __init__(self, model: str, max_usd_per_run: float | None, http: Callable = request_json, timeout: float = 300.0,
                 env_path: Path | None = None, clock: Callable[[], float] = time.time):
        if not max_usd_per_run or max_usd_per_run <= 0:
            raise BackendDisabled("the kaggle_proxy backend needs max_usd_per_run (a per-run spending cap) on the model entry")
        super().__init__("", model, None, http=http, timeout=timeout)
        self.cap = float(max_usd_per_run)
        self.spent = 0.0
        self.env_path = env_path
        self.clock = clock
        self.dropped: list[str] = []          # sampling options the provider refused, so the run went on without them

    def _creds(self) -> tuple[str, str]:
        path = self.env_path or env_file()
        try:
            env = read_env_file(path)
        except OSError:
            raise BackendDisabled(f"no Kaggle model proxy credentials at {path}: run `kaggle benchmarks auth --env-file {path}`") from None
        base, key = env.get("MODEL_PROXY_URL", ""), env.get("MODEL_PROXY_API_KEY", "")
        if not base.startswith("https://") or not key:
            raise BackendDisabled(f"{path} does not hold a model proxy address and key")
        exp = _expiry(env.get("MODEL_PROXY_EXPIRY_TIME", ""))
        if exp is not None and exp - EXPIRY_MARGIN_S <= self.clock():
            raise BackendError("the Kaggle model proxy key has expired: the refresher is not running")
        return base.rstrip("/"), key

    def _post(self, body: dict) -> dict:
        if self.spent >= self.cap:
            raise SpendCapExceeded(f"per-run spending cap reached (${self.spent:.4f} of ${self.cap:.2f})")
        base, key = self._creds()
        for k in self.dropped:
            body.pop(k, None)
        headers = {"Authorization": f"Bearer {key}"}
        url = f"{base}/openapi/chat/completions"
        try:
            return self.http("POST", url, body, headers, self.timeout)
        except BackendError as exc:
            # Some providers behind the proxy refuse sampling options; go on without the one named, once, and record it.
            refused = next((k for k in ("temperature", "top_p", "seed") if k in body and k in str(exc) and "HTTP 400" in str(exc)), None)
            if refused is None:
                raise BackendError(str(exc).replace(key, "<key>")) from None
            self.dropped.append(refused)
            body.pop(refused, None)
            try:
                return self.http("POST", url, body, headers, self.timeout)
            except BackendError as exc2:  # the retry's error is redacted too
                raise BackendError(str(exc2).replace(key, "<key>")) from None

    def _cost_usd(self, data: dict) -> float:
        cost = ((data.get("usage") or {}).get("cost") or {})
        nano = 0
        for v in cost.values() if isinstance(cost, dict) else []:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                nano += v
        usd = nano / 1e9
        self.spent += usd
        return usd

    def model_info(self) -> dict:
        # Hosted: no weights digest. The proxy name is the identity; dropped sampling options are recorded with it.
        info: dict = {"digest": f"kaggle_proxy:{self.model}"}
        if self.dropped:
            info["sampling_dropped"] = list(self.dropped)
        return info
