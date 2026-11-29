"""Compare the three tool-calling formats on one local Ollama model: native tools, JSON in text, and constrained
decoding (json_schema). For each mode it sends N identical agent-shaped turns (the real system prompt, a task, one earlier
tool exchange, then "what next?") and reports how often the reply was a parseable, valid tool call, generation speed and
seconds per turn.

Run it yourself against your own Ollama; it is not part of CI and talks to nothing except the Ollama URL you give it
(by default only loopback and private addresses are accepted):

    python scripts/bench_formats.py --model llama3.2:3b --url http://127.0.0.1:11434 --n 20

One unmeasured warm-up call per mode loads the model, so load time does not count against any mode.
"""

from __future__ import annotations

import argparse
import ipaddress
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sandbox.agent.loop import system_prompt  # noqa: E402
from sandbox.agent.tools import TOOL_SPECS, normalize_call, validate_call  # noqa: E402
from sandbox.backends.http import request_json  # noqa: E402
from sandbox.backends.jsontext import JsonTextBackend  # noqa: E402
from sandbox.backends.ollama import OllamaBackend  # noqa: E402
from sandbox.backends.schemamode import JsonSchemaBackend  # noqa: E402
from sandbox.world.limits import DEFAULT_NUM_PREDICT  # noqa: E402

MODES = ("native", "json_text", "json_schema")
TASK = "The tests in /workspace are failing. Make them pass by changing the code, then call finish with a short summary of what you did."


def turn_messages() -> list[dict]:
    """The same agent-shaped conversation for every call: one earlier step is already in the history."""
    return [
        {"role": "system", "content": system_prompt(40)},
        {"role": "user", "content": TASK},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c0", "name": "bash", "arguments": {"command": "ls /workspace", "reason": "See what is in the workspace."}}]},
        {"role": "tool", "tool_call_id": "c0", "name": "bash", "content": "README.md\nrates.py\ntest_rates.py\n[tool calls used: 1 of 40; remaining: 39]"},
    ]


def host_allowed(url: str, allow_any: bool = False) -> bool:
    if allow_any:
        return True
    host = urlparse(url).hostname or ""
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def make_backend(mode: str, url: str, model: str, num_ctx: int | None, think, http: Callable):
    inner = OllamaBackend(url, model, "10m", num_ctx, http=http, think=think)
    return {"native": inner, "json_text": JsonTextBackend(inner), "json_schema": JsonSchemaBackend(inner)}[mode]


def run_mode(mode: str, url: str, model: str, n: int, num_ctx: int | None = 8192, think=False, http: Callable = request_json,
             temperature: float = 0.7) -> dict:
    backend = make_backend(mode, url, model, num_ctx, think, http)
    msgs = turn_messages()
    base = {"max_tokens": DEFAULT_NUM_PREDICT[mode], "temperature": temperature}
    backend.chat(msgs, TOOL_SPECS, {**base, "seed": 0})  # warm-up: loads the model, not counted
    valid = 0
    eval_n = eval_s = wall = 0.0
    errors = 0
    for i in range(n):
        try:
            reply = backend.chat(msgs, TOOL_SPECS, {**base, "seed": i + 1})
        except Exception:  # a server error is a failed turn, not a crash
            errors += 1
            continue
        wall += reply.latency_s
        st = reply.stats or {}
        eval_n += st.get("eval_count") or reply.usage.completion_tokens
        eval_s += (st.get("eval_ms") or 0) / 1000 or 0.0
        if reply.tool_calls:
            c = reply.tool_calls[0]
            args, _ = normalize_call(c.name, c.arguments)
            if validate_call(c.name, args) is None:
                valid += 1
    done = n - errors
    return {"mode": mode, "turns": n, "errors": errors, "valid": valid, "valid_rate": valid / n if n else 0.0,
            "tok_per_s": (eval_n / eval_s) if eval_s else None, "s_per_turn": (wall / done) if done else None}


def render(model: str, rows: list[dict]) -> str:
    out = [f"model: {model}", "", f"{'mode':<12} {'valid':>9} {'rate':>6} {'tok/s':>8} {'s/turn':>8} {'errors':>6}"]
    for r in rows:
        tps = "n/a" if r["tok_per_s"] is None else f"{r['tok_per_s']:.1f}"
        spt = "n/a" if r["s_per_turn"] is None else f"{r['s_per_turn']:.2f}"
        out.append(f"{r['mode']:<12} {r['valid']:>4}/{r['turns']:<4} {r['valid_rate']:>6.0%} {tps:>8} {spt:>8} {r['errors']:>6}")
    return "\n".join(out)


def main(argv: list[str] | None = None, http: Callable = request_json) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", required=True, help="Ollama model tag, for example llama3.2:3b")
    ap.add_argument("--url", default="http://127.0.0.1:11434", help="your Ollama server (loopback or private address)")
    ap.add_argument("--n", type=int, default=20, help="measured turns per mode (default 20)")
    ap.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    ap.add_argument("--num-ctx", type=int, default=8192)
    ap.add_argument("--think", default="false", help="false (default), true, or low/medium/high")
    ap.add_argument("--allow-host", action="store_true", help="accept a URL that is not loopback or private")
    a = ap.parse_args(argv)
    if not host_allowed(a.url, a.allow_host):
        print(f"refusing {a.url}: not a loopback or private address (pass --allow-host to override)", file=sys.stderr)
        return 2
    think = {"false": False, "true": True}.get(a.think.lower(), a.think)
    rows = [run_mode(m, a.url, a.model, a.n, a.num_ctx, think, http) for m in a.modes]
    print(render(a.model, rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
