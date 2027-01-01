"""OpenAI models through the Codex CLI (`codex exec`), so a model that is only reachable through a Codex login can
take a corner. One CLI call is one model turn.

How it stays a model call and not an agent run: the call happens in a fresh empty folder, read-only, with the user's
config, rules, saved memories, subagents and web search all switched off, and nothing is saved afterwards. The
duel's tools stay simulated: the model answers with one JSON object (see sandbox/backends/jsontext.py) and only the
duel's own world acts on it. The CLI can still look around its empty folder, which is why it is empty.

Same caveat as the Claude CLI backend: the CLI adds its own framing and sampling cannot be set, so results are not
directly comparable with raw API results. This runs on the Codex login's own usage, so keep batches small.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from sandbox.backends.base import Backend, BackendError, Reply, UsageLimit
from sandbox.backends.claude_code import CONTEXT_FILES, flatten

TIMEOUT_S = 300
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def build_argv(binary: str, model: str, workdir: str, out_file: str) -> list[str]:
    argv = [binary, "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--no-read-memories",
            "--no-subagents", "--skip-git-repo-check", "--web-search", "disabled", "--sandbox", "read-only",
            "--color", "never", "-C", workdir, "-o", out_file]
    if model:
        argv += ["-m", model]
    return argv + ["-"]


def _run(argv, prompt, cwd, timeout):
    p = subprocess.run(argv, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       cwd=cwd, timeout=timeout, creationflags=NO_WINDOW)
    return p.returncode, p.stdout, p.stderr


def check_clean(workdir: Path) -> None:
    """Refuse if an instruction file sits in the working folder or any parent: the CLI would load it."""
    for folder in [workdir, *workdir.parents]:
        for name in CONTEXT_FILES:
            if (folder / name).exists():
                raise BackendError(f"codex: {name} found in {folder}; it would be loaded into the test")


class CodexCliBackend(Backend):
    name = "codex_cli"

    def __init__(self, model: str = "", binary: str | None = None, runner=_run, workroot: str | Path | None = None):
        self.model = model
        found = shutil.which("codex.cmd") or shutil.which("codex")
        self.binary = binary or found or "codex"
        self.runner = runner
        self.workroot = Path(workroot) if workroot else Path(tempfile.gettempdir()) / "duel-codex"
        self.served: dict = {}       # what the CLI says it used: model, reasoning effort

    def chat(self, messages, tools, sampling) -> Reply:
        system, convo = flatten(messages)
        prompt = f"{system}\n\n{convo}\n"
        self.workroot.mkdir(parents=True, exist_ok=True)
        started = time.time()
        with tempfile.TemporaryDirectory(prefix="duel-cx-", dir=self.workroot) as empty:
            check_clean(Path(empty))
            out_file = os.path.join(tempfile.mkdtemp(prefix="duel-cx-out-", dir=self.workroot), "last.txt")
            try:
                code, out, err = self.runner(build_argv(self.binary, self.model, empty, out_file), prompt, empty, TIMEOUT_S)
                text = Path(out_file).read_text(encoding="utf-8", errors="replace") if os.path.exists(out_file) else ""
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise BackendError(f"codex CLI failed to run: {exc}") from None
            finally:
                shutil.rmtree(os.path.dirname(out_file), ignore_errors=True)
        blob = (err or "") + (out or "")
        for key, field in (("model", "model"), ("reasoning effort", "reasoning_effort")):
            m = re.search(rf"^{key}: (\S+)", blob, re.M)
            if m:
                self.served[field] = m.group(1)
        if code != 0 or not text.strip():
            low = blob.lower()
            if "usage limit" in low or "rate limit" in low or "quota" in low:
                raise UsageLimit("codex: usage limit reached")
            raise BackendError(f"codex CLI exited {code}: {blob.strip()[-300:]}")
        return Reply(content=text.strip(), latency_s=time.time() - started)

    def model_info(self) -> dict:
        return {"digest": "unknown", "model": self.model or "codex default", **self.served}
