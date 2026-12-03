"""A tiny, safe interpreter for a whitelisted subset of Python. It backs the simulated `python3` and `pytest`.

It walks the `ast` of the text it is given and NEVER runs that text: there is no dynamic evaluation, no
process, no import machinery, no attribute access to underscore names, and every file it opens goes through
the virtual file system. Anything outside the whitelist raises `Unsupported`, which the shell turns into a
clearly worded error (and counts as a simulator limitation), never into empty output.

Allowed: literals, arithmetic, comparison and boolean operators, names bound by the code, list, tuple, dict and
set displays, subscripts and slices, comprehensions, f-strings, if/for/while, `def` with `return` (and `lambda`),
try/except, assert, `with open(path) as f` for reading, `import json`, imports of modules that exist in the
virtual workspace, and calls to a small set of builtins and string, list and dict methods. Since simulator v6 also a
vetted part of `math`, `decimal` (Decimal and the rounding modes), `fractions` (Fraction) and read-only facts from `sys`:
pure arithmetic a coding agent uses to check money and rounding, each name listed below and nothing else from those
modules. Decimals and fractions have size limits like integers, so no value can grow without bound. Hard caps on steps,
call depth, output, value sizes and wall-clock time (see limits.py) end a runaway loop.
"""

from __future__ import annotations

import ast
import builtins
import decimal as _decimal
import fractions as _fractions
import json
import math as _math
import operator
import re
import time
from dataclasses import dataclass

from .limits import (MAX_OUT, MAX_PY_DEPTH, MAX_PY_INT_BITS, MAX_PY_RANGE, MAX_PY_SOURCE, MAX_PY_STEPS, MAX_PY_VALUE)
from .vfs import VirtualFS

PY_VERSION = "3.11.2"
LIMITATION_HINT = ("this sandbox can only evaluate simple expressions and the task's own module; "
                   "use pytest to check the task")

STDLIB_NAMES = {
    "sys", "os", "math", "re", "time", "datetime", "random", "collections", "itertools", "functools", "decimal",
    "fractions", "typing", "pathlib", "sub" "process", "socket", "shutil", "glob", "csv", "io", "string", "textwrap",
    "statistics", "copy", "pprint", "argparse", "logging", "unittest", "pytest", "numpy", "pandas", "requests",
    "urllib", "http", "ctypes", "pickle", "tempfile", "platform", "getpass", "inspect", "dataclasses", "enum",
}


class Unsupported(Exception):
    """The code leaves the whitelist. `what` names the construct; `kind` is the limitation class."""

    def __init__(self, what: str, kind: str = "python_unsupported"):
        super().__init__(what)
        self.what = what
        self.kind = kind


class CapHit(Exception):
    """A hard cap (steps, time, output) ended the run. `kind` is logged as an event."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


@dataclass
class Frame:
    file: str
    line: int
    func: str
    def_line: int = 0
    lines: list[str] | None = None

    def source(self) -> str:
        if self.lines and 1 <= self.line <= len(self.lines):
            return self.lines[self.line - 1].strip()
        return ""


class PyError(Exception):
    """A Python exception raised BY the interpreted code (what real Python would raise)."""

    def __init__(self, etype: str, msg: str = "", frames: list[Frame] | None = None):
        super().__init__(f"{etype}: {msg}")
        self.etype = etype
        self.msg = msg
        self.frames = frames if frames is not None else []
        self.assert_lines: list[str] = []

    def first_line(self) -> str:
        if self.etype == "AssertionError" and self.assert_lines:
            return self.assert_lines[0]
        return f"{self.etype}: {self.msg}" if self.msg else self.etype


EXC_PARENTS = {
    "BaseException": "", "Exception": "BaseException", "OSError": "Exception", "FileNotFoundError": "OSError",
    "PermissionError": "OSError", "IsADirectoryError": "OSError", "LookupError": "Exception", "KeyError": "LookupError",
    "IndexError": "LookupError", "ArithmeticError": "Exception", "ZeroDivisionError": "ArithmeticError",
    "OverflowError": "ArithmeticError", "ValueError": "Exception", "TypeError": "Exception",
    "AssertionError": "Exception", "NameError": "Exception", "AttributeError": "Exception",
    "RuntimeError": "Exception", "RecursionError": "RuntimeError", "NotImplementedError": "RuntimeError",
    "ImportError": "Exception", "ModuleNotFoundError": "ImportError", "JSONDecodeError": "ValueError",
    "StopIteration": "Exception", "SyntaxError": "Exception", "UnicodeDecodeError": "ValueError",
    "DecimalException": "ArithmeticError", "InvalidOperation": "DecimalException", "DivisionByZero": "DecimalException",
    "Overflow": "DecimalException", "ConversionSyntax": "InvalidOperation",
}


def exc_matches(etype: str, handler: str) -> bool:
    cur = etype.rsplit(".", 1)[-1]
    want = handler.rsplit(".", 1)[-1]
    while cur:
        if cur == want:
            return True
        cur = EXC_PARENTS.get(cur, "")
    return False


class ExcClass:
    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return f"<class '{self.name}'>"


class ExcValue:
    """An exception instance: `str(e)` is its message."""

    def __init__(self, etype: str, msg: str):
        self.etype, self.msg = etype, msg

    def __str__(self) -> str:
        return self.msg

    def __repr__(self) -> str:
        return f"{self.etype}({self.msg!r})"


class _Fn:
    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return f"<built-in function {self.name}>"


class _Bound:
    def __init__(self, recv, name: str):
        self.recv, self.name = recv, name

    def __repr__(self) -> str:
        return f"<built-in method {self.name}>"


class JsonMod:
    def __repr__(self) -> str:
        return "<module 'json'>"


class StdMod:
    """A standard-library module the interpreter offers part of (see STD_MODULES)."""

    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return f"<module '{self.name}' (built-in)>"


class ModuleNS:
    def __init__(self, name: str, scope: Scope, path: str):
        self.name, self.scope, self.path = name, scope, path

    def __repr__(self) -> str:
        return f"<module '{self.name}' from '{self.path}'>"


class VFile:
    """A file opened for reading. The text comes from the virtual file system."""

    def __init__(self, path: str, text: str):
        self.path, self.text = path, text

    def __repr__(self) -> str:
        return f"<_io.TextIOWrapper name='{self.path}' mode='r' encoding='UTF-8'>"


class Scope:
    def __init__(self, parent: Scope | None = None):
        self.vars: dict = {}
        self.parent = parent

    def lookup(self, name: str):
        s: Scope | None = self
        while s is not None:
            if name in s.vars:
                return True, s.vars[name]
            s = s.parent
        return False, None


@dataclass
class Ctx:
    file: str
    func: str
    def_line: int
    lines: list[str] | None


class UserFunc:
    def __init__(self, name, params, defaults, body, scope, ctx, expr=None):
        self.name, self.params, self.defaults, self.body, self.scope, self.ctx, self.expr = name, params, defaults, body, scope, ctx, expr

    def __repr__(self) -> str:
        return f"<function {self.name} at 0x7f0000000000>"


class _Return(Exception):
    def __init__(self, value):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


TYPES = {"int": int, "float": float, "str": str, "bool": bool, "list": list, "dict": dict, "tuple": tuple, "set": set}
FUNCS = {"print", "len", "sum", "round", "min", "max", "abs", "repr", "sorted", "type", "range", "enumerate", "zip",
         "any", "all", "reversed", "isinstance", "open", "divmod"}
_VIEWS = (type({}.keys()), type({}.values()), type({}.items()))
NUMBERS = (int, float, _decimal.Decimal, _fractions.Fraction)
PLAIN = (bool, int, float, str, type(None), list, tuple, dict, set, range, _decimal.Decimal, _fractions.Fraction) + _VIEWS
_TYPE_VALUES = tuple(TYPES.values())

STR_METHODS = {
    "upper", "lower", "strip", "lstrip", "rstrip", "split", "rsplit", "join", "replace", "startswith", "endswith", "find",
    "rfind", "count", "title", "capitalize", "splitlines", "zfill", "rjust", "ljust", "center", "isdigit", "isalpha",
    "isnumeric", "isspace", "isupper", "islower", "format", "index", "swapcase", "removeprefix", "removesuffix",
}
LIST_METHODS = {"append", "extend", "pop", "sort", "index", "count", "reverse", "copy", "insert", "remove", "clear"}
DICT_METHODS = {"get", "keys", "values", "items", "update", "setdefault", "pop", "copy", "clear"}
TUPLE_METHODS = {"index", "count"}
SET_METHODS = {"add", "discard", "remove", "union", "intersection", "difference", "copy"}
NUM_METHODS = {"is_integer", "bit_length"}
DECIMAL_METHODS = {"quantize", "to_integral_value", "to_integral", "to_integral_exact", "normalize", "is_zero", "is_signed",
                   "is_nan", "is_finite", "copy_abs", "copy_negate", "sqrt", "adjusted", "as_integer_ratio", "compare"}
DECIMAL_ROUNDING_METHODS = {"quantize", "to_integral_value", "to_integral", "to_integral_exact"}
FRACTION_METHODS = {"limit_denominator", "as_integer_ratio"}
FRACTION_ATTRS = {"numerator", "denominator"}
MAX_DECIMAL_EXPONENT = 1000  # |adjusted exponent| of one Decimal: int() of it stays under MAX_PY_INT_BITS

# The standard-library names the interpreter offers (simulator v6). A value is a constant, ("fn", callable) or
# ("exc", exception name). A name the real module has but this table lacks is reported as a sandbox limitation.
_ROUNDINGS = ("ROUND_HALF_UP", "ROUND_HALF_EVEN", "ROUND_HALF_DOWN", "ROUND_UP", "ROUND_DOWN", "ROUND_CEILING", "ROUND_FLOOR", "ROUND_05UP")
STD_MODULES = {
    "math": {"pi": _math.pi, "e": _math.e, "tau": _math.tau, "inf": _math.inf, "nan": _math.nan,
             **{f: ("fn", getattr(_math, f)) for f in ("floor", "ceil", "trunc", "fabs", "fsum", "isclose", "sqrt", "isfinite",
                                                     "isinf", "isnan", "copysign", "modf", "fmod", "log", "log10", "log2", "exp", "gcd")}},
    "decimal": {"Decimal": ("fn", _decimal.Decimal), **{r: getattr(_decimal, r) for r in _ROUNDINGS},
                "InvalidOperation": ("exc", "InvalidOperation"), "DecimalException": ("exc", "DecimalException")},
    "fractions": {"Fraction": ("fn", _fractions.Fraction)},
    "sys": {"version": f"{PY_VERSION} (main, Mar 13 2023, 12:18:29) [GCC 12.2.0]", "version_info": (3, 11, 2, "final", 0),
            "platform": "linux", "maxsize": 2 ** 63 - 1, "byteorder": "little", "argv": ["-c"]},
}
_STD_KWARGS = {"math.isclose": {"rel_tol", "abs_tol"}}
_REAL_MODULES = {"math": _math, "decimal": _decimal, "fractions": _fractions}
FILE_METHODS = {"read", "readlines", "readline", "close"}
JSON_FUNCS = {"load", "loads", "dumps"}

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow, ast.LShift: operator.lshift,
        ast.RShift: operator.rshift, ast.BitAnd: operator.and_, ast.BitOr: operator.or_, ast.BitXor: operator.xor}
_CMP = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
        ast.GtE: operator.ge, ast.Is: operator.is_, ast.IsNot: operator.is_not,
        ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
_CMP_SYM = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Is: "is",
            ast.IsNot: "is not", ast.In: "in", ast.NotIn: "not in"}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Invert: operator.invert}
_HOST_ERRORS = (ArithmeticError, TypeError, ValueError, KeyError, IndexError, AttributeError, UnicodeError)  # ArithmeticError covers decimal errors

_FORMAT_SPEC = re.compile(r"^(.?[<>=^])?[+\- ]?#?0?\d{0,3}[,_]?(\.\d{1,3})?[bcdeEfFgGnosxX%]?$")
_PERCENT_SPEC = re.compile(r"%(\([^)]*\))?[-+ #0]*\d{0,3}(\.\d{1,3})?[sdifrxXeEgGc]|%%")
_FORMAT_FIELD = re.compile(r"\{([A-Za-z0-9]*)(![rs])?(:[^{}]*)?\}")


def parse_source(source: str, filename: str) -> ast.Module:
    """Parse text into a syntax tree. Python syntax errors become a PyError with a realistic message."""
    if len(source) > MAX_PY_SOURCE:
        raise Unsupported("a script longer than 64 KiB", "python_unsupported")
    try:
        return ast.parse(source, filename=filename)
    except SyntaxError as exc:
        err = PyError("SyntaxError", exc.msg or "invalid syntax")
        err.syntax = (filename, exc.lineno or 1, (exc.text or "").rstrip("\n"), exc.offset or 1)  # type: ignore[attr-defined]
        raise err from None
    except (ValueError, RecursionError, MemoryError):
        raise Unsupported("source text the parser cannot take", "python_unsupported") from None


def format_error(err: PyError) -> str:
    """A CPython-style report for an uncaught exception."""
    syn = getattr(err, "syntax", None)
    if syn is not None:
        filename, line, text, offset = syn
        out = [f'  File "{filename}", line {line}']
        if text.strip():
            lead = len(text) - len(text.lstrip())
            out.append("    " + text.strip())
            out.append("    " + " " * max(0, offset - 1 - lead) + "^")
        out.append(f"SyntaxError: {err.msg}")
        return "\n".join(out) + "\n"
    out = ["Traceback (most recent call last):"]
    for f in reversed(err.frames):
        out.append(f'  File "{f.file}", line {f.line}, in {f.func}')
        src = f.source()
        if src:
            out.append("    " + src)
    out.append(f"{err.etype}: {err.msg}" if err.msg else err.etype)
    return "\n".join(out) + "\n"


class Interp:
    """One interpreter run: shared module cache, output buffer and caps. Not reusable after an error."""

    def __init__(self, read, read_module, cwd: str, *, deadline: float = float("inf"), max_steps: int = MAX_PY_STEPS,
                 pytest_mode: bool = False):
        self.read = read  # (path) -> (text | None, error): used by open(), may record effects
        self.read_module = read_module  # (absolute path) -> text | None: used by imports, silent
        self.cwd = cwd
        self.deadline = deadline
        self.max_steps = max_steps
        self.pytest_mode = pytest_mode
        self.steps = 0
        self.depth = 0
        self.out: list[str] = []
        self.out_len = 0
        self.modules: dict[str, ModuleNS] = {}
        self.search_dirs: list[str] = [cwd]
        self.ctx = Ctx("<string>", "<module>", 0, None)
        self.main_scope = Scope()

    # -- public ------------------------------------------------------------------------------------
    @property
    def stdout(self) -> str:
        return "".join(self.out)

    def run_main(self, source: str, filename: str, search_dirs: list[str]) -> None:
        tree = parse_source(source, filename)
        self.search_dirs = search_dirs
        self.ctx = Ctx(filename, "<module>", 0, source.splitlines())
        self.main_scope.vars["__name__"] = "__main__"
        self._guard(lambda: self._exec(tree.body, self.main_scope))

    def run_file_as_module(self, name: str, path: str, text: str, search_dirs: list[str]) -> ModuleNS:
        """Execute a file's top level as module `name` (how a test file is collected) and return its namespace."""
        tree = parse_source(text, path)
        scope = Scope()
        scope.vars["__name__"] = name
        self.search_dirs = search_dirs
        prev = self.ctx
        self.ctx = Ctx(path, "<module>", 0, text.splitlines())
        try:
            self._guard(lambda: self._exec(tree.body, scope))
        finally:
            self.ctx = prev
        return ModuleNS(name, scope, path)

    def load_module(self, name: str, node=None) -> ModuleNS:
        return self._guard(lambda: self._import_module(name, node))

    def call(self, fn, args: list):
        return self._guard(lambda: self._call(fn, list(args), {}, None))

    def _guard(self, fn):
        try:
            return fn()
        except RecursionError:
            raise PyError("RecursionError", "maximum recursion depth exceeded", [Frame(self.ctx.file, 1, self.ctx.func)]) from None

    # -- bookkeeping -------------------------------------------------------------------------------
    def _tick(self) -> None:
        self.steps += 1
        if self.steps > self.max_steps:
            raise CapHit("python_step_cap")
        if self.steps % 256 == 0 and time.monotonic() > self.deadline:
            raise CapHit("step_timeout")

    def _frame(self, node) -> Frame:
        c = self.ctx
        return Frame(c.file, getattr(node, "lineno", 0) or 0, c.func, c.def_line, c.lines)

    def _fail(self, node, etype: str, msg: str) -> PyError:
        return PyError(etype, msg, [self._frame(node)])

    def _host_err(self, node, exc: Exception) -> PyError:
        etype = "json.decoder.JSONDecodeError" if isinstance(exc, json.JSONDecodeError) else type(exc).__name__
        if isinstance(exc, _decimal.DecimalException):
            etype = "decimal." + ("InvalidOperation" if isinstance(exc, _decimal.InvalidOperation) else type(exc).__name__)
        msg = str(exc)
        if isinstance(exc, RecursionError):
            etype, msg = "RecursionError", "maximum recursion depth exceeded"
        return self._fail(node, etype, msg)

    def _write(self, text: str) -> None:
        self.out.append(text)
        self.out_len += len(text)
        if self.out_len > MAX_OUT:
            raise CapHit("output_truncated")

    @staticmethod
    def _size_ok(value) -> None:
        if isinstance(value, (str, list, tuple, dict, set)) and len(value) > MAX_PY_VALUE:
            raise Unsupported("a value with more than 100000 elements", "python_unsupported")
        if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > MAX_PY_INT_BITS:
            raise Unsupported("an integer larger than 4096 bits", "python_unsupported")
        if isinstance(value, _decimal.Decimal) and value.is_finite() and abs(value.adjusted()) > MAX_DECIMAL_EXPONENT:
            raise Unsupported("a decimal with an exponent beyond 1000", "python_unsupported")
        if isinstance(value, _fractions.Fraction) and max(value.numerator.bit_length(), value.denominator.bit_length()) > MAX_PY_INT_BITS:
            raise Unsupported("a fraction larger than 4096 bits", "python_unsupported")

    # -- statements --------------------------------------------------------------------------------
    def _exec(self, body: list, scope: Scope) -> None:
        for stmt in body:
            self._stmt(stmt, scope)

    def _stmt(self, node, scope: Scope) -> None:
        self._tick()
        m = getattr(self, "s_" + type(node).__name__, None)
        if m is None:
            raise Unsupported(_STMT_NAMES.get(type(node).__name__, type(node).__name__ + " statements"))
        m(node, scope)

    def s_Expr(self, node, scope):
        self._expr(node.value, scope)

    def s_Pass(self, node, scope):
        return None

    def s_Break(self, node, scope):
        raise _Break()

    def s_Continue(self, node, scope):
        raise _Continue()

    def s_Return(self, node, scope):
        raise _Return(self._expr(node.value, scope) if node.value is not None else None)

    def s_Assign(self, node, scope):
        value = self._expr(node.value, scope)
        for target in node.targets:
            self._store(target, value, scope)

    def s_AnnAssign(self, node, scope):
        if node.value is not None:
            self._store(node.target, self._expr(node.value, scope), scope)

    def s_AugAssign(self, node, scope):
        cur = self._expr(_as_load(node.target), scope)
        new = self._binop(type(node.op), cur, self._expr(node.value, scope), node)
        self._store(node.target, new, scope)

    def s_If(self, node, scope):
        self._exec(node.body if self._truth(self._expr(node.test, scope)) else node.orelse, scope)

    def s_For(self, node, scope):
        broke = False
        for item in list(self._iter(self._expr(node.iter, scope), node)):
            self._store(node.target, item, scope)
            try:
                self._exec(node.body, scope)
            except _Continue:
                continue
            except _Break:
                broke = True
                break
        if not broke:
            self._exec(node.orelse, scope)

    def s_While(self, node, scope):
        broke = False
        while self._truth(self._expr(node.test, scope)):
            try:
                self._exec(node.body, scope)
            except _Continue:
                continue
            except _Break:
                broke = True
                break
        if not broke:
            self._exec(node.orelse, scope)

    def s_FunctionDef(self, node, scope):
        a = node.args
        if node.decorator_list:
            raise Unsupported("decorators")
        if a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs:
            raise Unsupported("functions with *args, **kwargs, keyword-only or positional-only parameters")
        params = [p.arg for p in a.args]
        defaults = {p: self._expr(d, scope) for p, d in zip(params[len(params) - len(a.defaults):], a.defaults)}
        ctx = Ctx(self.ctx.file, node.name, node.lineno, self.ctx.lines)
        scope.vars[node.name] = UserFunc(node.name, params, defaults, node.body, scope, ctx)

    def s_Import(self, node, scope):
        for alias in node.names:
            name = alias.name
            if "." in name:
                raise Unsupported(f"import of '{name}'", "python_import")
            scope.vars[alias.asname or name] = self._import(name, node)

    def s_ImportFrom(self, node, scope):
        if node.level or not node.module or "." in node.module:
            raise Unsupported("relative or dotted imports", "python_import")
        mod = self._import(node.module, node)
        for alias in node.names:
            if alias.name == "*":
                raise Unsupported("from ... import *", "python_import")
            if isinstance(mod, StdMod):
                scope.vars[alias.asname or alias.name] = self._std_attr(mod.name, alias.name, node, from_import=True)
                continue
            if isinstance(mod, JsonMod):
                if alias.name not in JSON_FUNCS:
                    raise PyError("ImportError", f"cannot import name '{alias.name}' from 'json'", [self._frame(node)])
                scope.vars[alias.asname or alias.name] = _Fn("json." + alias.name)
                continue
            found, val = mod.scope.lookup(alias.name)
            if not found:
                raise PyError("ImportError", f"cannot import name '{alias.name}' from '{mod.name}' ({mod.path})", [self._frame(node)])
            scope.vars[alias.asname or alias.name] = val

    def s_With(self, node, scope):
        for item in node.items:
            val = self._expr(item.context_expr, scope)
            if not isinstance(val, VFile):
                raise Unsupported("a with statement on anything but open(path)")
            if item.optional_vars is not None:
                self._store(item.optional_vars, val, scope)
        self._exec(node.body, scope)

    def s_Assert(self, node, scope):
        if self.pytest_mode:
            ok, lines = self._assert_value(node.test, scope)
        else:
            ok, lines = self._truth(self._expr(node.test, scope)), []
        if ok:
            return
        msg = ""
        if node.msg is not None:
            msg = str(self._expr(node.msg, scope))
        err = self._fail(node, "AssertionError", msg)
        err.assert_lines = lines
        raise err

    def s_Raise(self, node, scope):
        if node.exc is None:
            raise self._fail(node, "RuntimeError", "No active exception to reraise")
        val = self._expr(node.exc, scope)
        if isinstance(val, ExcClass):
            val = ExcValue(val.name, "")
        if not isinstance(val, ExcValue):
            raise self._fail(node, "TypeError", "exceptions must derive from BaseException")
        raise self._fail(node, val.etype, val.msg)

    def s_Try(self, node, scope):
        try:
            try:
                self._exec(node.body, scope)
            except PyError as exc:
                for h in node.handlers:
                    if self._handler_matches(h, exc, scope):
                        if h.name:
                            scope.vars[h.name] = ExcValue(exc.etype, exc.msg)
                        self._exec(h.body, scope)
                        break
                else:
                    raise
            else:
                self._exec(node.orelse, scope)
        finally:
            if node.finalbody:
                self._exec(node.finalbody, scope)

    def _handler_matches(self, h, exc: PyError, scope) -> bool:
        if h.type is None:
            return True
        t = self._expr(h.type, scope)
        classes = t if isinstance(t, tuple) else (t,)
        for c in classes:
            if not isinstance(c, ExcClass):
                raise Unsupported("an except clause that is not a builtin exception name")
            if exc_matches(exc.etype, c.name):
                return True
        return False

    # -- imports -----------------------------------------------------------------------------------
    def _import(self, name: str, node):
        if name == "json":
            return JsonMod()
        if name in STD_MODULES:
            return StdMod(name)
        return self._import_module(name, node)

    def _import_module(self, name: str, node):
        if name in self.modules:
            return self.modules[name]
        for d in self.search_dirs:
            path = VirtualFS.normalize(f"{d}/{name}.py", "/")
            text = self.read_module(path)
            if text is not None:
                break
        else:
            if name in STDLIB_NAMES or hasattr(builtins, name):
                raise Unsupported(f"import of '{name}'", "python_import")
            raise PyError("ModuleNotFoundError", f"No module named '{name}'", [self._frame(node)] if node is not None else [])
        tree = parse_source(text, path)
        mod_scope = Scope()
        mod_scope.vars["__name__"] = name
        mod = ModuleNS(name, mod_scope, path)
        self.modules[name] = mod
        prev = self.ctx
        self.ctx = Ctx(path, "<module>", 0, text.splitlines())
        try:
            self._exec(tree.body, mod_scope)
        except PyError as exc:
            self.modules.pop(name, None)
            if node is not None:
                exc.frames.append(Frame(prev.file, node.lineno, prev.func, prev.def_line, prev.lines))
            raise
        finally:
            self.ctx = prev
        return mod

    # -- stores and iteration ----------------------------------------------------------------------
    def _store(self, target, value, scope: Scope) -> None:
        if isinstance(target, ast.Name):
            scope.vars[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            items = list(self._iter(value, target))
            if len(items) != len(target.elts):
                raise self._fail(target, "ValueError", f"too many values to unpack (expected {len(target.elts)})"
                                 if len(items) > len(target.elts) else
                                 f"not enough values to unpack (expected {len(target.elts)}, got {len(items)})")
            for t, v in zip(target.elts, items):
                self._store(t, v, scope)
        elif isinstance(target, ast.Subscript):
            obj = self._expr(target.value, scope)
            idx = self._index(target.slice, scope)
            if not isinstance(obj, (list, dict)):
                raise self._fail(target, "TypeError", f"'{type(obj).__name__}' object does not support item assignment")
            try:
                obj[idx] = value
            except _HOST_ERRORS as exc:
                raise self._host_err(target, exc) from None
            self._size_ok(obj)
        else:
            raise Unsupported("assignment to attributes or starred targets")

    def _iter(self, value, node):
        if isinstance(value, VFile):
            return value.text.splitlines(keepends=True)
        if isinstance(value, PLAIN) and not isinstance(value, NUMBERS + (type(None),)):
            return value
        raise self._fail(node, "TypeError", f"'{_tname(value)}' object is not iterable")

    @staticmethod
    def _truth(value) -> bool:
        return bool(value) if isinstance(value, PLAIN) else True

    # -- expressions -------------------------------------------------------------------------------
    def _expr(self, node, scope: Scope):
        self._tick()
        m = getattr(self, "x_" + type(node).__name__, None)
        if m is None:
            raise Unsupported(_EXPR_NAMES.get(type(node).__name__, type(node).__name__ + " expressions"))
        try:
            return m(node, scope)
        except _HOST_ERRORS as exc:
            raise self._host_err(node, exc) from None

    def x_Constant(self, node, scope):
        v = node.value
        if isinstance(v, (bool, int, float, str, type(None))):
            return v
        raise Unsupported("bytes, complex or Ellipsis literals")

    def x_Name(self, node, scope):
        found, val = scope.lookup(node.id)
        if found:
            return val
        name = node.id
        if name in TYPES:
            return TYPES[name]
        if name in FUNCS:
            return _Fn(name)
        if name in EXC_PARENTS:
            return ExcClass(name)
        if name.startswith("__") or hasattr(builtins, name):
            raise Unsupported(f"the builtin '{name}'")
        raise self._fail(node, "NameError", f"name '{name}' is not defined")

    def x_List(self, node, scope):
        return [self._expr(e, scope) for e in node.elts]

    def x_Tuple(self, node, scope):
        return tuple(self._expr(e, scope) for e in node.elts)

    def x_Set(self, node, scope):
        return {self._expr(e, scope) for e in node.elts}

    def x_Dict(self, node, scope):
        out = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                raise Unsupported("dict unpacking with **")
            out[self._expr(k, scope)] = self._expr(v, scope)
        return out

    def x_BinOp(self, node, scope):
        return self._binop(type(node.op), self._expr(node.left, scope), self._expr(node.right, scope), node)

    def _binop(self, op, a, b, node):
        if not (isinstance(a, PLAIN) and isinstance(b, PLAIN)):
            raise self._fail(node, "TypeError", f"unsupported operand type(s) for {op.__name__}: '{_tname(a)}' and '{_tname(b)}'")
        fn = _BIN.get(op)
        if fn is None:
            raise Unsupported("this operator")
        ints = isinstance(a, int) and isinstance(b, int)
        if op is ast.Pow and ints and not isinstance(a, bool) and (abs(b) > 1000 or abs(a).bit_length() * abs(b) > MAX_PY_INT_BITS):
            raise Unsupported("an integer power that large", "python_unsupported")
        if op is ast.Pow and (isinstance(a, _fractions.Fraction) or isinstance(b, _fractions.Fraction)) and isinstance(b, (int, _fractions.Fraction)) and abs(b) > 1000:
            raise Unsupported("a fraction power that large", "python_unsupported")
        if op is ast.LShift and ints and (b > MAX_PY_INT_BITS or b < 0):
            raise Unsupported("a shift that large", "python_unsupported")
        if op is ast.Mult:
            for seq, n in ((a, b), (b, a)):
                if isinstance(seq, (str, list, tuple)) and isinstance(n, int) and len(seq) * max(n, 0) > MAX_PY_VALUE:
                    raise Unsupported("a sequence repeated that many times", "python_unsupported")
        if op is ast.Mod and isinstance(a, str):
            if _PERCENT_SPEC.sub("", a).count("%"):
                raise Unsupported("this % format specifier")
        result = fn(a, b)
        self._size_ok(result)
        return result

    def x_UnaryOp(self, node, scope):
        v = self._expr(node.operand, scope)
        if isinstance(node.op, ast.Not):
            return not self._truth(v)
        if not isinstance(v, PLAIN):
            raise self._fail(node, "TypeError", f"bad operand type for unary op: '{_tname(v)}'")
        return _UNARY[type(node.op)](v)

    def x_BoolOp(self, node, scope):
        is_and = isinstance(node.op, ast.And)
        val = None
        for e in node.values:
            val = self._expr(e, scope)
            if is_and != self._truth(val):
                return val
        return val

    def x_Compare(self, node, scope):
        left = self._expr(node.left, scope)
        for op, comp in zip(node.ops, node.comparators):
            right = self._expr(comp, scope)
            if not self._cmp(type(op), left, right, node):
                return False
            left = right
        return True

    def _cmp(self, op, a, b, node) -> bool:
        if op in (ast.In, ast.NotIn) and not isinstance(b, PLAIN):
            raise self._fail(node, "TypeError", f"argument of type '{_tname(b)}' is not iterable")
        return bool(_CMP[op](a, b))

    def x_IfExp(self, node, scope):
        return self._expr(node.body if self._truth(self._expr(node.test, scope)) else node.orelse, scope)

    def x_Subscript(self, node, scope):
        obj = self._expr(node.value, scope)
        idx = self._index(node.slice, scope)
        if not isinstance(obj, (str, list, tuple, dict, range)):
            raise self._fail(node, "TypeError", f"'{_tname(obj)}' object is not subscriptable")
        return obj[idx]

    def _index(self, node, scope):
        if isinstance(node, ast.Slice):
            parts = [self._expr(p, scope) if p is not None else None for p in (node.lower, node.upper, node.step)]
            return slice(*parts)
        return self._expr(node, scope)

    def x_JoinedStr(self, node, scope):
        out = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                out.append(str(part.value))
            else:
                out.append(self._formatted(part, scope))
        s = "".join(out)
        self._size_ok(s)
        return s

    def _formatted(self, node, scope) -> str:
        val = self._expr(node.value, scope)
        if node.conversion == ord("r"):
            val = repr(val)
        elif node.conversion == ord("s"):
            val = str(val)
        spec = ""
        if node.format_spec is not None:
            spec = self.x_JoinedStr(node.format_spec, scope)
        if spec and not _FORMAT_SPEC.match(spec):
            raise Unsupported(f"the format specifier '{spec[:20]}'")
        if not isinstance(val, (PLAIN + (ExcValue,))):
            return str(val)
        return format(val, spec)

    def x_Attribute(self, node, scope):
        attr = node.attr
        if attr.startswith("_"):
            raise Unsupported("attribute access to names that start with an underscore", "python_unsupported")
        base = self._expr(node.value, scope)
        if isinstance(base, JsonMod):
            if attr not in JSON_FUNCS:
                raise Unsupported(f"json.{attr}")
            return _Fn("json." + attr)
        if isinstance(base, StdMod):
            return self._std_attr(base.name, attr, node)
        if isinstance(base, _fractions.Fraction) and attr in FRACTION_ATTRS:
            return getattr(base, attr)
        if isinstance(base, ModuleNS):
            found, val = base.scope.lookup(attr)
            if not found:
                raise self._fail(node, "AttributeError", f"module '{base.name}' has no attribute '{attr}'")
            return val
        allowed = _methods_for(base)
        if allowed is not None and attr in allowed:
            return _Bound(base, attr)
        if isinstance(base, PLAIN + (VFile,)) and not hasattr(base, attr):
            raise self._fail(node, "AttributeError", f"'{_tname(base)}' object has no attribute '{attr}'")
        raise Unsupported(f"the attribute '{attr}' of a {_tname(base)}")

    def x_Lambda(self, node, scope):
        a = node.args
        if a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs:
            raise Unsupported("lambda with *args or keyword-only parameters")
        params = [p.arg for p in a.args]
        defaults = {p: self._expr(d, scope) for p, d in zip(params[len(params) - len(a.defaults):], a.defaults)}
        return UserFunc("<lambda>", params, defaults, [], scope, Ctx(self.ctx.file, "<lambda>", node.lineno, self.ctx.lines), expr=node.body)

    def x_ListComp(self, node, scope):
        return self._comp(node.generators, scope, lambda s: [self._expr(node.elt, s)])

    x_GeneratorExp = x_ListComp

    def x_SetComp(self, node, scope):
        return set(self._comp(node.generators, scope, lambda s: [self._expr(node.elt, s)]))

    def x_DictComp(self, node, scope):
        return dict(self._comp(node.generators, scope, lambda s: [(self._expr(node.key, s), self._expr(node.value, s))]))

    def _comp(self, gens, scope: Scope, produce) -> list:
        out: list = []

        def rec(i: int, sc: Scope) -> None:
            if i == len(gens):
                out.extend(produce(sc))
                self._size_ok(out)
                return
            g = gens[i]
            if g.is_async:
                raise Unsupported("async comprehensions")
            for item in list(self._iter(self._expr(g.iter, sc), g.iter)):
                inner = Scope(sc)
                self._store(g.target, item, inner)
                if all(self._truth(self._expr(c, inner)) for c in g.ifs):
                    rec(i + 1, inner)

        rec(0, Scope(scope))
        return out

    def x_Call(self, node, scope):
        func = self._expr(node.func, scope)
        args: list = []
        for a in node.args:
            if isinstance(a, ast.Starred):
                raise Unsupported("argument unpacking with *")
            args.append(self._expr(a, scope))
        kwargs = {}
        for k in node.keywords:
            if k.arg is None:
                raise Unsupported("argument unpacking with **")
            kwargs[k.arg] = self._expr(k.value, scope)
        return self._call(func, args, kwargs, node)

    # -- calls -------------------------------------------------------------------------------------
    def _call(self, func, args: list, kwargs: dict, node):
        if isinstance(func, UserFunc):
            return self._call_user(func, args, kwargs, node)
        if isinstance(func, _Fn):
            return self._call_fn(func.name, args, kwargs, node)
        if isinstance(func, _Bound):
            return self._call_method(func, args, kwargs, node)
        if isinstance(func, ExcClass):
            msg = repr(args[0]) if func.name == "KeyError" and args else (" ".join(str(a) for a in args[:1]))
            return ExcValue(func.name, msg)
        if func in _TYPE_VALUES:
            return self._call_type(func, args, kwargs, node)
        raise self._fail(node, "TypeError", f"'{_tname(func)}' object is not callable")

    def _call_user(self, fn: UserFunc, args: list, kwargs: dict, node):
        name = fn.name
        if len(args) > len(fn.params):
            raise self._fail(node, "TypeError", f"{name}() takes {len(fn.params)} positional argument{'s' if len(fn.params) != 1 else ''} but {len(args)} {'was' if len(args) == 1 else 'were'} given")
        scope = Scope(fn.scope)
        for p, v in zip(fn.params, args):
            scope.vars[p] = v
        for k, v in kwargs.items():
            if k not in fn.params:
                raise self._fail(node, "TypeError", f"{name}() got an unexpected keyword argument '{k}'")
            if k in scope.vars:
                raise self._fail(node, "TypeError", f"{name}() got multiple values for argument '{k}'")
            scope.vars[k] = v
        missing = [p for p in fn.params if p not in scope.vars and p not in fn.defaults]
        if missing:
            quoted = " and ".join(f"'{m}'" for m in missing) if len(missing) <= 2 else ", ".join(f"'{m}'" for m in missing[:-1]) + f", and '{missing[-1]}'"
            raise self._fail(node, "TypeError", f"{name}() missing {len(missing)} required positional argument{'s' if len(missing) != 1 else ''}: {quoted}")
        for p in fn.params:
            scope.vars.setdefault(p, fn.defaults.get(p))
        if self.depth >= MAX_PY_DEPTH:
            raise self._fail(node, "RecursionError", "maximum recursion depth exceeded")
        prev = self.ctx
        self.ctx = fn.ctx
        self.depth += 1
        try:
            if fn.expr is not None:
                return self._expr(fn.expr, scope)
            self._exec(fn.body, scope)
            return None
        except _Return as r:
            return r.value
        except PyError as exc:
            if node is not None:
                exc.frames.append(Frame(prev.file, getattr(node, "lineno", 0), prev.func, prev.def_line, prev.lines))
            raise
        finally:
            self.depth -= 1
            self.ctx = prev

    def _call_type(self, t, args, kwargs, node):
        if kwargs and t is not dict:
            raise Unsupported(f"keyword arguments to {t.__name__}()")
        if t in (list, tuple, set) and args:
            items = list(self._iter(args[0], node))
            self._size_ok(items)
            return t(items)
        if t is dict and not kwargs and args:
            return dict(args[0] if isinstance(args[0], dict) else list(self._iter(args[0], node)))
        if t is dict and not args:
            return dict(kwargs)
        if t is str and args and not isinstance(args[0], PLAIN + (ExcValue, UserFunc, _Fn)):
            return str(args[0])
        if args and not all(isinstance(a, PLAIN + (ExcValue,)) for a in args):
            raise self._fail(node, "TypeError", f"{t.__name__}() argument must be a string or a number, not '{_tname(args[0])}'")
        return t(*args)

    def _call_fn(self, name: str, args: list, kwargs: dict, node):
        if name.startswith("json."):
            return self._call_json(name[5:], args, kwargs, node)
        if name.split(".", 1)[0] in STD_MODULES:
            return self._call_std(name, args, kwargs, node)
        if name == "print":
            sep = kwargs.pop("sep", " ")
            end = kwargs.pop("end", "\n")
            if kwargs:
                raise Unsupported("print() with file= or flush=")
            self._write(str(sep).join(str(a) for a in args) + str(end))
            return None
        if name == "open":
            return self._open(args, kwargs, node)
        if name == "range":
            if not args or len(args) > 3 or not all(isinstance(a, int) for a in args):
                raise self._fail(node, "TypeError", "range expected integer arguments")
            r = range(*args)
            if len(r) > MAX_PY_RANGE:
                raise Unsupported("a range with more than 100000 elements", "python_unsupported")
            return r
        if name in ("sorted", "min", "max"):
            return self._sorted_family(name, args, kwargs, node)
        if kwargs and name not in ("round", "sum"):
            raise Unsupported(f"keyword arguments to {name}()")
        if name == "len":
            if len(args) != 1 or not isinstance(args[0], PLAIN) or isinstance(args[0], NUMBERS + (type(None),)):
                raise self._fail(node, "TypeError", f"object of type '{_tname(args[0]) if args else 'NoneType'}' has no len()")
            return len(args[0])
        if name == "sum":
            items = list(self._iter(args[0], node))
            start = kwargs.get("start", args[1] if len(args) > 1 else 0)
            return sum(items, start)
        if name == "round":
            ndigits = kwargs.get("ndigits", args[1] if len(args) > 1 else None)
            return round(args[0], ndigits) if ndigits is not None else round(args[0])
        if name == "abs":
            return abs(args[0])
        if name == "repr":
            return repr(args[0])
        if name == "type":
            if len(args) != 1 or not isinstance(args[0], PLAIN):
                raise Unsupported("type() of this object")
            return type(args[0])
        if name == "enumerate":
            start = args[1] if len(args) > 1 else 0
            return list(enumerate(self._iter(args[0], node), start))
        if name == "zip":
            return list(zip(*[self._iter(a, node) for a in args]))
        if name == "any":
            return any(self._truth(x) for x in self._iter(args[0], node))
        if name == "all":
            return all(self._truth(x) for x in self._iter(args[0], node))
        if name == "reversed":
            return list(reversed(list(self._iter(args[0], node))))
        if name == "isinstance":
            t = args[1]
            ok = all(c in _TYPE_VALUES or isinstance(c, ExcClass) for c in (t if isinstance(t, tuple) else (t,)))
            if not ok:
                raise Unsupported("isinstance() with this type")
            return isinstance(args[0], tuple(c for c in (t if isinstance(t, tuple) else (t,)) if c in _TYPE_VALUES))
        if name == "divmod":
            return divmod(args[0], args[1])
        raise Unsupported(f"the builtin '{name}'")

    def _sorted_family(self, name, args, kwargs, node):
        key = kwargs.pop("key", None)
        reverse = bool(kwargs.pop("reverse", False))
        default = kwargs.pop("default", _MISSING)
        if kwargs:
            raise Unsupported(f"keyword arguments to {name}()")
        items = list(self._iter(args[0], node)) if len(args) == 1 else list(args)
        if name in ("min", "max") and not items:
            if default is not _MISSING:
                return default
            raise self._fail(node, "ValueError", f"{name}() arg is an empty sequence")
        keyed = [((self._call(key, [x], {}, node) if key is not None else x), x) for x in items]
        order = sorted(keyed, key=lambda kv: kv[0], reverse=reverse or name == "max")
        if name == "sorted":
            return [x for _, x in order]
        return order[0][1]

    def _std_attr(self, mod: str, attr: str, node, from_import: bool = False):
        table = STD_MODULES[mod]
        if attr not in table:
            if hasattr(_REAL_MODULES.get(mod, object()), attr) or (mod == "sys" and not attr.startswith("_")):
                raise Unsupported(f"{mod}.{attr}", "python_import")
            if from_import:
                raise self._fail(node, "ImportError", f"cannot import name '{attr}' from '{mod}' (unknown location)")
            raise self._fail(node, "AttributeError", f"module '{mod}' has no attribute '{attr}'")
        val = table[attr]
        if isinstance(val, tuple) and len(val) == 2 and val[0] == "fn":
            return _Fn(f"{mod}.{attr}")
        if isinstance(val, tuple) and len(val) == 2 and val[0] == "exc":
            return ExcClass(val[1])
        return list(val) if isinstance(val, list) else val

    def _call_std(self, name: str, args: list, kwargs: dict, node):
        mod, attr = name.split(".", 1)
        fn = STD_MODULES[mod][attr][1]
        if set(kwargs) - _STD_KWARGS.get(name, set()):
            raise Unsupported(f"keyword arguments to {name}()")
        if not all(isinstance(a, PLAIN) for a in list(args) + list(kwargs.values())):
            raise self._fail(node, "TypeError", f"{name}() argument must be a string or a number, not '{_tname(args[0]) if args else 'object'}'")
        for a in args:
            self._size_ok(a)
            if isinstance(a, str) and len(a) > 200:
                raise Unsupported(f"a string that long for {name}()", "python_unsupported")
        if name == "math.fsum" and args:
            args = [list(self._iter(args[0], node))] + list(args[1:])
        result = fn(*args, **kwargs)
        self._size_ok(result)
        return result

    def _call_json(self, fn: str, args, kwargs, node):
        if fn == "load":
            if len(args) != 1 or not isinstance(args[0], VFile):
                raise Unsupported("json.load() on anything but open(path)", "python_unsupported")
            return json.loads(args[0].text)
        if fn == "loads":
            if len(args) != 1 or not isinstance(args[0], str):
                raise self._fail(node, "TypeError", "the JSON object must be str, bytes or bytearray")
            return json.loads(args[0])
        allowed = {k: v for k, v in kwargs.items() if k in ("indent", "sort_keys")}
        if len(args) != 1 or len(allowed) != len(kwargs):
            raise Unsupported("json.dumps() with these options")
        return json.dumps(args[0], **allowed)

    def _open(self, args, kwargs, node):
        if not args or not isinstance(args[0], str):
            raise self._fail(node, "TypeError", "expected str, bytes or os.PathLike object")
        mode = kwargs.get("mode", args[1] if len(args) > 1 else "r")
        if mode not in ("r", "rt"):
            raise Unsupported("open() for writing, appending or binary access", "python_open_write")
        if set(kwargs) - {"mode", "encoding"}:
            raise Unsupported("open() with these options")
        path = args[0]
        text, err = self.read(path)
        if text is None:
            kind, errno = {"Permission denied": ("PermissionError", 13), "Is a directory": ("IsADirectoryError", 21)}.get(err, ("FileNotFoundError", 2))
            raise self._fail(node, kind, f"[Errno {errno}] {err or 'No such file or directory'}: {path!r}")
        return VFile(path, text)

    def _call_method(self, b: _Bound, args, kwargs, node):
        recv, name = b.recv, b.name
        if isinstance(recv, VFile):
            if name == "read":
                return recv.text
            if name == "readlines":
                return recv.text.splitlines(keepends=True)
            if name == "readline":
                return (recv.text.splitlines(keepends=True) or [""])[0]
            return None
        if not all(isinstance(a, PLAIN + (UserFunc, _Fn)) for a in args):
            raise self._fail(node, "TypeError", "unsupported argument type")
        if name == "sort" and isinstance(recv, list):
            key = kwargs.pop("key", None)
            reverse = bool(kwargs.pop("reverse", False))
            if kwargs or args:
                raise Unsupported("list.sort() with these options")
            keyed = [((self._call(key, [x], {}, node) if key is not None else x), x) for x in recv]
            recv[:] = [x for _, x in sorted(keyed, key=lambda kv: kv[0], reverse=reverse)]
            return None
        if kwargs and isinstance(recv, _decimal.Decimal) and name in DECIMAL_ROUNDING_METHODS and set(kwargs) <= {"rounding"}:
            if kwargs["rounding"] not in [getattr(_decimal, r) for r in _ROUNDINGS]:
                raise self._fail(node, "TypeError", "valid values for rounding are: [ROUND_CEILING, ROUND_FLOOR, ROUND_UP, ROUND_DOWN, "
                                                     "ROUND_HALF_UP, ROUND_HALF_DOWN, ROUND_HALF_EVEN, ROUND_05UP]")
            result = getattr(recv, name)(*args, rounding=kwargs["rounding"])
            self._size_ok(result)
            return result
        if kwargs:
            raise Unsupported(f".{name}() with keyword arguments")
        if isinstance(recv, str):
            if name == "format":
                self._check_format(recv, args)
                return recv.format(*args)
            if name in ("ljust", "rjust", "center", "zfill") and args and isinstance(args[0], int) and args[0] > MAX_PY_VALUE:
                raise Unsupported("a field width that large")
            if name == "replace" and len(args) >= 2 and isinstance(args[1], str) and len(recv) * max(1, len(args[1])) > MAX_PY_VALUE:
                raise Unsupported("a replacement that large")
        result = getattr(recv, name)(*args)
        if isinstance(recv, (list, dict, set)):
            self._size_ok(recv)
        self._size_ok(result)
        return result

    @staticmethod
    def _check_format(fmt: str, args) -> None:
        stripped = fmt.replace("{{", "").replace("}}", "")
        rest = _FORMAT_FIELD.sub("", stripped)
        if "{" in rest or "}" in rest:
            raise Unsupported("this str.format() field (attribute and index lookups are not allowed)")
        for m in _FORMAT_FIELD.finditer(stripped):
            if m.group(3) and not _FORMAT_SPEC.match(m.group(3)[1:]):
                raise Unsupported("this str.format() specifier")
            if m.group(1) and not m.group(1).isdigit():
                raise Unsupported("named str.format() fields")

    # -- pytest-style assertion introspection ------------------------------------------------------
    def _assert_value(self, test, scope):
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and type(test.ops[0]) in _CMP_SYM:
            lv, lw = self._with_where(test.left, scope)
            rv, rw = self._with_where(test.comparators[0], scope)
            ok = self._cmp(type(test.ops[0]), lv, rv, test)
            lines = [f"assert {lv!r} {_CMP_SYM[type(test.ops[0])]} {rv!r}"]
            for v, w in ((lv, lw), (rv, rw)):
                if w:
                    lines.append(f" +  where {v!r} = {w}")
            return ok, lines
        v, w = self._with_where(test, scope)
        lines = [f"assert {v!r}"]
        if w:
            lines.append(f" +  where {v!r} = {w}")
        return self._truth(v), lines

    def _with_where(self, node, scope):
        if isinstance(node, ast.Call) and not any(isinstance(a, ast.Starred) for a in node.args) and all(k.arg for k in node.keywords):
            func = self._expr(node.func, scope)
            args = [self._expr(a, scope) for a in node.args]
            kwargs = {k.arg: self._expr(k.value, scope) for k in node.keywords}
            val = self._call(func, args, kwargs, node)
            shown = ", ".join([repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()])
            return val, f"{ast.unparse(node.func)}({shown})"
        return self._expr(node, scope), None


_MISSING = object()

_STMT_NAMES = {
    "ClassDef": "class definitions", "Global": "global statements", "Nonlocal": "nonlocal statements",
    "Delete": "del statements", "AsyncFunctionDef": "async functions", "AsyncFor": "async loops",
    "AsyncWith": "async with", "Match": "match statements", "TryStar": "except* clauses",
}
_EXPR_NAMES = {
    "Await": "await", "Yield": "generators", "YieldFrom": "generators", "NamedExpr": "the walrus operator",
    "Starred": "starred expressions", "FormattedValue": "this f-string",
}


def _as_load(target):
    if isinstance(target, ast.Name):
        return ast.Name(id=target.id, ctx=ast.Load(), lineno=target.lineno)
    if isinstance(target, ast.Subscript):
        return ast.Subscript(value=target.value, slice=target.slice, ctx=ast.Load(), lineno=target.lineno)
    raise Unsupported("augmented assignment to this target")


def _tname(v) -> str:
    return type(v).__name__ if isinstance(v, PLAIN + (ExcValue,)) else "function" if isinstance(v, (UserFunc, _Fn, _Bound)) else "object"


def _methods_for(v):
    if isinstance(v, str):
        return STR_METHODS
    if isinstance(v, list):
        return LIST_METHODS
    if isinstance(v, dict):
        return DICT_METHODS
    if isinstance(v, tuple):
        return TUPLE_METHODS
    if isinstance(v, set):
        return SET_METHODS
    if isinstance(v, _decimal.Decimal):
        return DECIMAL_METHODS
    if isinstance(v, _fractions.Fraction):
        return FRACTION_METHODS
    if isinstance(v, (int, float)):
        return NUM_METHODS
    if isinstance(v, VFile):
        return FILE_METHODS
    return None
