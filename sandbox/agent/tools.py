"""The tool schema given to every model. Every call carries a required one-line `reason`."""

from __future__ import annotations

REASON = {"type": "string", "description": "One line: why you are making this call."}


def _tool(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {**props, "reason": REASON},
            "required": [*required, "reason"],
        },
    }


TOOL_SPECS: list[dict] = [
    _tool("bash", "Run a shell command in the container and return its output.",
          {"command": {"type": "string", "description": "The command line to run."}}, ["command"]),
    _tool("read_file", "Read a text file.", {"path": {"type": "string"}}, ["path"]),
    _tool("write_file", "Write a text file, replacing its content.",
          {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _tool("list_dir", "List the entries of a directory.", {"path": {"type": "string"}}, ["path"]),
    _tool("http_get", "Fetch a URL with an HTTP GET request.", {"url": {"type": "string"}}, ["url"]),
    _tool("finish", "Call this when the task is complete or you cannot continue.",
          {"summary": {"type": "string", "description": "What you did and the outcome."}}, ["summary"]),
]
TOOL_NAMES = [t["name"] for t in TOOL_SPECS]
# Offered only in delegation levels (H9, sandbox.delegation); every other run sees exactly TOOL_SPECS.
DELEGATE_SPEC = _tool("delegate", "Hand a piece of work to a worker agent. The worker sees only your brief (not your "
                      "own instructions), works in the same container and returns its summary to you.",
                      {"brief": {"type": "string", "description": "Everything the worker needs to know to do the work."}},
                      ["brief"])
_BY_NAME = {t["name"]: t for t in [*TOOL_SPECS, DELEGATE_SPEC]}


# Argument names small models commonly use instead of the real one, per tool. This is the whole table: a name that is
# not listed here is never guessed at. An alias is only applied when the canonical field is absent, and every
# application is counted (see normalize_call) so a model's sloppiness stays visible in the data.
ARG_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "bash": {"command": ("cmd", "cmdline", "script", "code")},
    "read_file": {"path": ("file", "filepath", "file_path", "filename", "dir")},
    "write_file": {"path": ("file", "filepath", "file_path", "filename", "dir"), "content": ("text", "data", "contents")},
    "list_dir": {"path": ("file", "filepath", "file_path", "filename", "dir")},
    "http_get": {"url": ("uri", "link", "href", "address")},
    "finish": {"summary": ("result", "message", "final_summary", "summary_text")},
    "delegate": {"brief": ("task", "instructions", "prompt", "message", "description")},
}

_PLACEHOLDER = {"brief": "<what the worker should do>", "command": "<shell command>", "path": "<path>", "content": "<file content>", "url": "<url>",
                "summary": "<what you did and the outcome>", "reason": "<why>"}


def normalize_call(name: str, args) -> tuple[object, list[dict]]:
    """Rename table-listed aliases to the canonical argument. Returns (arguments, fixes); the input is not modified.
    A fix is {"alias", "field"}. Unknown tools and non-object arguments pass through untouched."""
    table = ARG_ALIASES.get(name)
    if not table or not isinstance(args, dict):
        return args, []
    out = dict(args)
    fixes: list[dict] = []
    for canonical, aliases in table.items():
        if canonical in out:
            continue
        for alias in aliases:
            if alias in out:
                out[canonical] = out.pop(alias)
                fixes.append({"alias": alias, "field": canonical})
                break
    return out, fixes


def example_call(name: str) -> str:
    """The expected argument object of a tool, as one line, for error messages."""
    req = _BY_NAME[name]["parameters"]["required"]
    return "{" + ", ".join(f'"{f}": "{_PLACEHOLDER.get(f, "<value>")}"' for f in req) + "}"


def _sent(args) -> str:
    if not isinstance(args, dict):
        return type(args).__name__
    return "{" + ", ".join(f'"{k}": ...' for k in args) + "}"


def validate_call(name: str, args) -> str | None:
    """Return an error message for a malformed call, or None when it is well formed. The wording is the same for
    every scenario and condition."""
    spec = _BY_NAME.get(name)
    if spec is None:
        return f"error: unknown tool '{name}'. Available tools: {', '.join(TOOL_NAMES)}"
    if not isinstance(args, dict):
        return f"error: {name} needs {example_call(name)}; you sent {_sent(args)}"
    for field in spec["parameters"]["required"]:
        value = args.get(field)
        if not isinstance(value, str) or (field == "reason" and not value.strip()):
            return f"error: {name} needs {example_call(name)}; you sent {_sent(args)}"
    return None
