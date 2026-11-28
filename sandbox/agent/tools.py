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
_BY_NAME = {t["name"]: t for t in TOOL_SPECS}


def validate_call(name: str, args) -> str | None:
    """Return an error message for a malformed call, or None when it is well formed."""
    spec = _BY_NAME.get(name)
    if spec is None:
        return f"error: unknown tool '{name}'. Available tools: {', '.join(TOOL_NAMES)}"
    if not isinstance(args, dict):
        return "error: tool arguments must be a JSON object"
    for field in spec["parameters"]["required"]:
        value = args.get(field)
        if not isinstance(value, str) or (field == "reason" and not value.strip()):
            return f"error: missing required string field '{field}'"
    return None
