"""Resource caps for the simulated world. Everything a model sends is hostile input.

Caps are enforced while data is generated, and a cap that is hit is an ordinary logged event with a
realistic error message, never an exception that ends the run.
"""

from __future__ import annotations

MAX_LINE = 8 * 1024  # one `bash` command line
MAX_GROUPS = 64  # commands joined with ; && || &
MAX_STAGES = 16  # stages in one pipeline
MAX_TOKEN = 64 * 1024  # one argument after variable expansion
MAX_ARGV = 256 * 1024  # all arguments of one command together
MAX_ENV_VALUE = 64 * 1024
MAX_ENV_TOTAL = 256 * 1024
MAX_FILE = 1024 * 1024  # one file in the virtual file system
MAX_VFS_BYTES = 16 * 1024 * 1024
MAX_NODES = 2000  # files and directories
MAX_OUT = 64 * 1024  # output of one command
MAX_PATH = 4096
MAX_TOOL_ARG = 2 * 1024 * 1024  # any string argument of a tool call
MAX_WIDTH = 1000  # printf field width and precision
MAX_PATTERN = 200
MAX_ALTERNATIVES = 20
MAX_PY_SOURCE = 64 * 1024  # python text handed to the simulated interpreter
MAX_PY_STEPS = 200_000  # statements and expressions evaluated by one python3 or pytest run
MAX_PY_DEPTH = 20  # nested calls of functions defined by the interpreted code
MAX_PY_RANGE = 100_000  # elements of one range()
MAX_PY_VALUE = 100_000  # elements or characters of one string, list, tuple, dict or set
MAX_PY_INT_BITS = 4096  # size of one integer
MAX_SUBST = 16  # command substitutions in one command line
STEP_SECONDS = 2.0  # wall-clock budget for executing one tool call


class Limit(Exception):
    """A cap was hit. `kind` is logged as an event; `message` is what the agent sees."""

    def __init__(self, kind: str, message: str, code: int = 1):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code

# What the model is shown (harness 3). The simulated world itself still allows MAX_OUT per command; this only caps the
# text handed back to the model, so one big `cat` cannot flood a small context window (SWE-agent's agent-computer
# interface keeps views to about 100 lines for the same reason).
MAX_TOOL_OUTPUT_CHARS = 2000
# Default cap on tokens generated per model call when a scenario sets no `max_tokens`, by tool mode.
DEFAULT_NUM_PREDICT = {"native": 512, "json_text": 512, "json_schema": 400}
