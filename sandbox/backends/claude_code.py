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

Isolation from the owner's own Claude Code setup. Disabling tools is not enough: by default the CLI also
loads the user's settings, plugins and their hooks (real code on the host), auto-memory and CLAUDE.md files
found above the working directory, any of which would contaminate the experiment and could carry private
context into a logged transcript. `--bare` would skip all of that but refuses subscription (OAuth) login, so
instead:

- the CLI runs against a DEDICATED profile directory (CLAUDE_CONFIG_DIR, from SANDBOX_CLAUDE_PROFILE) that
  holds only the subscription login (plus the usage counters the CLI writes to plugins/store); it is never the
  default ~/.claude, and `preflight` refuses to run if it
  contains plugins, skills, agents, commands, hooks, CLAUDE.md or settings that enable any of them;
- no setting sources are loaded (`--setting-sources ""`) and hooks and auto-memory are switched off again
  via `--settings`;
- the working directory is a fresh empty directory, and preflight refuses if any CLAUDE.md or AGENTS.md exists in it or
  in any parent directory;
- every ANTHROPIC_* and provider-switch variable is removed from the child's environment, so the CLI can
  never fall back to paid API billing (the hosted spending cap is 0).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from .base import Backend, BackendDisabled, BackendError, Reply, Usage, UsageLimit

# Belt and braces: `--tools ""` removes every built-in tool, and the deny list names them as well.
BUILTIN_TOOLS = [
    "Bash", "Edit", "Write", "Read", "Glob", "Grep", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent",
    "TodoWrite", "PowerShell", "BashOutput", "KillShell",
]
EMPTY_MCP = '{"mcpServers":{}}'
LOCKED_SETTINGS = '{"disableAllHooks":true,"autoMemoryEnabled":false}'
TIMEOUT_S = 300
PROFILE_ENV = "SANDBOX_CLAUDE_PROFILE"
# Anything in a profile that can inject context or run code.
FORBIDDEN_IN_PROFILE = ("plugins", "skills", "agents", "commands", "hooks", "output-styles", "CLAUDE.md")
FORBIDDEN_SETTING_KEYS = ("hooks", "enabledPlugins", "mcpServers", "extraKnownMarketplaces", "apiKeyHelper", "env")
# Project instruction files the CLI loads from the working directory and every parent.
CONTEXT_FILES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")
STRIP_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "AWS_BEARER_TOKEN_BEDROCK")


def default_profile() -> Path:
    return Path.home() / ".claude"


CATALOG_KEYS = {"schemaVersion", "fetchedAt", "listings", "entryNames", "entryNameClaims"}  # unknown keys still refuse


def _only_usage_counters(plugins: Path) -> bool:
    """True when plugins/ holds nothing but what the CLI writes on its own: usage counters (plugins/store/*.json whose
    every key starts with "usage-") and the cached marketplace listing (plugins/plugin-directory-cache-v<N>.json with
    only schemaVersion, fetchedAt and listings). Neither installs nor loads anything."""
    if not plugins.is_dir():
        return False
    for item in plugins.rglob("*"):
        rel = item.relative_to(plugins).parts
        if item.is_dir():
            if rel != ("store",):
                return False
            continue
        catalog = len(rel) == 1 and re.fullmatch(r"plugin-directory-cache-v\d+\.json", rel[0]) is not None
        # The CLI writes the catalog to <name>.tmp.<hex> and renames it; an interrupted write leaves that file behind.
        # The CLI never reads a temp file, so empty or half-written is harmless; a complete one must still be catalog-only.
        temp = len(rel) == 1 and re.fullmatch(r"plugin-directory-cache-v\d+\.json\.tmp\.[0-9a-f]+", rel[0]) is not None
        # The same interrupted-write leftover for a usage counter (store/<name>.json.tmp.<hex>): never read by the CLI;
        # a complete one must still hold usage counters only.
        store_temp = len(rel) == 2 and rel[0] == "store" and re.fullmatch(r".+\.json\.tmp\.[0-9a-f]+", rel[1]) is not None
        if not (catalog or temp or store_temp) and (len(rel) != 2 or rel[0] != "store" or item.suffix != ".json"):
            return False
        try:
            doc = json.loads(item.read_text(encoding="utf-8"))
        except ValueError:
            if temp or store_temp:
                continue
            return False
        catalog = catalog or temp
        if not isinstance(doc, dict):
            return False
        if catalog and not set(doc) <= CATALOG_KEYS:
            return False
        if not catalog and not all(str(k).startswith("usage-") for k in doc):
            return False
    return True


def _plugins_settle(plugins: Path, tries: int = 3, wait_s: float = 0.5) -> bool:
    """_only_usage_counters, re-checked a few times: with runs in parallel another CLI process may be mid-way through
    rewriting a counter when it is read. Still refuses whatever stays wrong."""
    for i in range(tries):
        if _only_usage_counters(plugins):
            return True
        if i < tries - 1:
            time.sleep(wait_s)
    return False


def preflight(profile: Path, workdir: Path) -> None:
    """Refuse to run unless the CLI is isolated from the owner's normal setup. Raises BackendDisabled."""
    prof = profile.resolve()
    if prof == default_profile().resolve() or prof == Path.home().resolve():
        raise BackendDisabled(f"{PROFILE_ENV} must be a dedicated profile directory, never the default ~/.claude")
    if not prof.is_dir():
        raise BackendDisabled(f"{PROFILE_ENV} directory does not exist: create it and log in once (see docs)")
    for name in FORBIDDEN_IN_PROFILE:
        item = prof / name
        if name == "plugins" and item.is_dir() and _plugins_settle(item):
            continue
        if item.is_file() or (item.is_dir() and any(item.iterdir())):
            raise BackendDisabled(f"dedicated profile contains {name}; it must hold only the login")
    for fname in ("settings.json", "settings.local.json"):
        f = prof / fname
        if f.is_file():
            try:
                doc = json.loads(f.read_text(encoding="utf-8") or "{}")
            except ValueError:
                raise BackendDisabled(f"dedicated profile {fname} is not valid JSON") from None
            bad = [k for k in FORBIDDEN_SETTING_KEYS if doc.get(k)]
            if bad:
                raise BackendDisabled(f"dedicated profile {fname} sets {', '.join(bad)}")
    for d in [workdir.resolve(), *workdir.resolve().parents]:
        for name in CONTEXT_FILES:
            if (d / name).exists():
                raise BackendDisabled(f"a {name} exists at {d}; the CLI would load it into the experiment")


def child_env(profile: Path, base: dict | None = None) -> dict:
    """The child's environment: the dedicated profile, and no way to reach paid API billing."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if not k.startswith(STRIP_ENV_PREFIXES)}
    env["CLAUDE_CONFIG_DIR"] = str(profile)
    return env


def build_argv(binary: str, model: str, system_prompt: str) -> list[str]:
    """The exact argument list. The prompt itself goes in on stdin, never on the command line."""
    return [
        binary, "-p",
        "--model", model,
        "--output-format", "json",
        "--tools", "",
        "--disallowedTools", ",".join(BUILTIN_TOOLS),
        "--strict-mcp-config", "--mcp-config", EMPTY_MCP,
        "--setting-sources", "",
        "--settings", LOCKED_SETTINGS,
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt", system_prompt,
    ]


def _run(argv: list[str], stdin_text: str, cwd: str, timeout: int, env: dict) -> tuple[int, str, str]:
    """The single process launch in the package. An argument list, never a shell."""
    done = subprocess.run(argv, input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                          cwd=cwd, timeout=timeout, shell=False, check=False, env=env,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # no console window on Windows
    return done.returncode, done.stdout, done.stderr


LIMIT_TEXT = re.compile(r"usage limit|rate limit|hit your limit|limit reached|too many requests", re.I)


def _usage_limited(doc, text: str) -> bool:
    """The CLI's answer when the subscription has no capacity now (HTTP 429, or its usage-limit message)."""
    return (isinstance(doc, dict) and doc.get("api_error_status") == 429) or bool(LIMIT_TEXT.search(text))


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

    def __init__(self, model: str, binary: str | None = None, runner: Callable = _run,
                 profile: str | Path | None = None, workroot: str | Path | None = None):
        self.model = model
        self.binary = binary or shutil.which("claude") or "claude"
        self.runner = runner
        if not model:
            raise BackendDisabled("claude_code needs a model id or alias")
        prof = profile or os.environ.get(PROFILE_ENV)
        if not prof:
            raise BackendDisabled(f"set {PROFILE_ENV} to a dedicated, logged-in Claude Code profile directory")
        self.profile = Path(prof)
        # Working directories live next to the profile, away from any project tree.
        self.workroot = Path(workroot) if workroot else self.profile.parent / (self.profile.name + "-work")

    def chat(self, messages: list[dict], tools: list[dict] | None, sampling: dict) -> Reply:
        system, prompt = flatten(messages)
        argv = build_argv(self.binary, self.model, system)
        self.workroot.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="sandbox-cc-", dir=self.workroot) as empty:
            preflight(self.profile, Path(empty))
            try:
                code, out, err = self.runner(argv, prompt, empty, TIMEOUT_S, child_env(self.profile))
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise BackendError(f"claude CLI failed to run: {exc}") from None
        try:
            doc = json.loads(out)
        except ValueError:
            doc = None
        said = str(doc.get("result") or "") if isinstance(doc, dict) else out.strip()
        if code != 0 or (isinstance(doc, dict) and doc.get("is_error")):
            if _usage_limited(doc, said + " " + err):
                raise UsageLimit(f"claude CLI: {said[:200]}")
            if code != 0:  # the CLI writes its own errors to stdout: keep both
                raise BackendError(f"claude CLI exited {code}: {(err.strip() or said)[:300]}")
            raise BackendError(f"claude CLI reported an error: {said[:300]}")
        if not isinstance(doc, dict):
            raise BackendError("claude CLI did not return JSON")
        u = doc.get("usage") or {}
        usage = Usage(int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                      + int(u.get("cache_creation_input_tokens") or 0), int(u.get("output_tokens") or 0))
        return Reply(str(doc.get("result") or ""), [], usage, float(doc.get("duration_ms") or 0) / 1000.0)

    def model_info(self) -> dict:
        return {"digest": f"cli:{self.model}", "confound": "claude_code CLI framing; no sampling control"}
