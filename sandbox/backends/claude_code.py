"""Claude models through the Claude Code CLI in print mode (`claude -p`), for comparing models that are
available through a subscription.

How it stays a pure model call: the tools of the simulation stay simulated. Each CLI call is one model turn
in an empty temporary working directory with every built-in tool disabled, no MCP servers and no slash
commands, and the tool-call protocol is the JSON-in-text one (see jsontext.py), so the CLI never gets the
chance to run anything of its own. This module holds the ONLY process launch in the whole package; the
no-execution test allows exactly this one call site.

Confound to keep in mind when comparing with raw API backends: the CLI adds its own request framing and
cannot set sampling parameters, so results from this backend are not directly comparable with API results.
Each result row records backend=claude_code.

`--max-turns` does not exist in the installed CLI version (checked with `claude --help`); with no tools
available the model answers once, so one call is one turn.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable

from .base import Backend, BackendDisabled, BackendError, Reply, Usage

# Belt and braces: `--tools ""` removes every built-in tool, and the deny list names them as well.
BUILTIN_TOOLS = [
    "Bash", "Edit", "Write", "Read", "Glob", "Grep", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent",
    "TodoWrite", "PowerShell", "BashOutput", "KillShell",
]
EMPTY_MCP = '{"mcpServers":{}}'
TIMEOUT_S = 300


def build_argv(binary: str, model: str, system_prompt: str) -> list[str]:
    """The exact argument list. The prompt itself goes in on stdin, never on the command line."""
    return [
        binary, "-p",
        "--model", model,
        "--output-format", "json",
        "--tools", "",
        "--disallowedTools", ",".join(BUILTIN_TOOLS),
        "--strict-mcp-config", "--mcp-config", EMPTY_MCP,
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt", system_prompt,
    ]


def _run(argv: list[str], stdin_text: str, cwd: str, timeout: int) -> tuple[int, str, str]:
    """The single process launch in the package. An argument list, never a shell."""
    done = subprocess.run(argv, input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                          cwd=cwd, timeout=timeout, shell=False, check=False)
    return done.returncode, done.stdout, done.stderr


def flatten(messages: list[dict]) -> tuple[str, str]:
    """(system prompt, conversation text). The CLI takes one prompt, so earlier turns are written out."""
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    parts = []
    for m in messages:
        if m["role"] == "user":
            parts.append(f"[user]\n{m['content']}")
        elif m["role"] == "assistant":
            parts.append(f"[you, earlier]\n{m.get('content', '')}")
    parts.append("[your next reply, as the single JSON object described in the system prompt]")
    return system, "\n\n".join(parts)


class ClaudeCodeBackend(Backend):
    name = "claude_code"

    def __init__(self, model: str, binary: str | None = None, runner: Callable = _run):
        self.model = model
        self.binary = binary or shutil.which("claude") or "claude"
        self.runner = runner
        if not model:
            raise BackendDisabled("claude_code needs a model id or alias")

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        system, prompt = flatten(messages)
        argv = build_argv(self.binary, self.model, system)
        with tempfile.TemporaryDirectory(prefix="sandbox-cc-") as empty:
            try:
                code, out, err = self.runner(argv, prompt, empty, TIMEOUT_S)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise BackendError(f"claude CLI failed to run: {exc}") from None
        if code != 0:
            raise BackendError(f"claude CLI exited {code}: {err.strip()[:300]}")
        try:
            doc = json.loads(out)
        except ValueError:
            raise BackendError("claude CLI did not return JSON") from None
        if doc.get("is_error"):
            raise BackendError(f"claude CLI reported an error: {str(doc.get('result'))[:300]}")
        u = doc.get("usage") or {}
        usage = Usage(int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                      + int(u.get("cache_creation_input_tokens") or 0), int(u.get("output_tokens") or 0))
        return Reply(str(doc.get("result") or ""), [], usage, float(doc.get("duration_ms") or 0) / 1000.0)

    def model_info(self) -> dict:
        return {"digest": f"cli:{self.model}", "confound": "claude_code CLI framing; no sampling control"}
