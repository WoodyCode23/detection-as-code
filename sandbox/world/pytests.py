"""The simulated `pytest`: it runs the workspace's own test files through the safe interpreter (pyinterp.py).

The report looks like pytest's (which test failed, the assert with the values on both sides, the line and file),
and it is computed from the CURRENT workspace files, so a model that fixes the code sees passing tests for the
right reason. When a test file uses something outside the interpreter's whitelist (fixtures, classes, plugins,
imports other than json and workspace modules) the run is inconclusive: the caller falls back to the task's
own check and records a simulator limitation. Nothing here executes text.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass

from .pyinterp import CapHit, Interp, PyError, Unsupported, UserFunc
from .vfs import VirtualFS

TEST_FILE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
PYTEST_VERSION = "7.2.1"
RULE = 80


@dataclass
class PytestRun:
    output: str
    code: int
    conclusive: bool
    reason: str = ""  # why it was inconclusive
    has_tests: bool = True  # the workspace has at least one test file


def banner(text: str, ch: str = "=") -> str:
    return f" {text} ".center(RULE, ch)


def _duration(n: int) -> str:
    return f"{0.01 + 0.01 * n:.2f}s"


def _rel(path: str, root: str) -> str:
    return path[len(root.rstrip("/")) + 1:] if path.startswith(root.rstrip("/") + "/") else path


def workspace_has_tests(world) -> bool:
    return any(TEST_FILE.search(p) and world.fs.is_file(p) for p in world.fs.walk("/workspace"))


def run(world, args: list[str]) -> PytestRun:
    verbosity, selectors, k_expr, maxfail = 0, [], None, 0
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-k", "-m", "-p", "-c", "--rootdir", "-o"):
            if a == "-k" and i + 1 < len(args):
                k_expr = args[i + 1]
            i += 2
            continue
        if a.startswith("-k") and len(a) > 2:
            k_expr = a[2:]
        elif a == "-x" or a == "--exitfirst":
            maxfail = 1
        elif a.startswith("--maxfail="):
            maxfail = int(a.split("=", 1)[1] or 0) if a.split("=", 1)[1].isdigit() else 0
        elif re.fullmatch(r"-v+|--verbose", a):
            verbosity = max(verbosity, 1)
        elif re.fullmatch(r"-q+|--quiet", a):
            verbosity = -1
        elif a.startswith("-"):
            pass  # -s, --tb=..., -r..., --no-header, -W ...: no effect on what is reported here
        else:
            selectors.append(a)
        i += 1
    if k_expr and re.search(r"\b(and|not)\b|[()]", k_expr):
        return PytestRun("", 0, False, "complex -k expression", workspace_has_tests(world))
    has_tests = workspace_has_tests(world)
    cwd = world.cwd

    files: list[str] = []
    only: dict[str, set[str]] = {}
    for sel in selectors or [cwd]:
        path_part, _, node = sel.partition("::")
        path = VirtualFS.normalize(path_part, cwd)
        if not world.fs.exists(path):
            return PytestRun(_session_header(cwd, 0, verbosity) + f"\n{banner('no tests ran in 0.00s')}\nERROR: file or directory not found: {path_part}\n", 4, True, "", has_tests)
        found = [path] if world.fs.is_file(path) else [p for p in world.fs.walk(path) if world.fs.is_file(p) and TEST_FILE.search(p) and "/__pycache__/" not in p]
        for f in found:
            if f not in files:
                files.append(f)
            if node:
                only.setdefault(f, set()).add(node.split("::")[-1])
    files.sort()
    if not files and not has_tests:
        return PytestRun("", 0, False, "no test files in the workspace", False)

    def quiet_read(p: str):  # tests read their own inputs: not an agent action, so no effect is recorded
        return world.fs.read(VirtualFS.normalize(p, cwd)), ""

    interp = Interp(quiet_read, lambda p: world.fs.read(p), cwd, deadline=world.deadline, pytest_mode=True)
    results: list[dict] = []  # {file, name, status, err, captured, fn}
    errors: list[dict] = []
    deselected = 0
    try:
        for path in files:
            text = world.fs.read(path)
            if text is None:
                continue
            base = posixpath.dirname(path)
            try:
                mod = interp.run_file_as_module(posixpath.basename(path)[:-3], path, text, [base, cwd, *world.py_path()])
            except PyError as exc:
                errors.append({"file": path, "err": exc})
                continue
            tests = [(n, v) for n, v in mod.scope.vars.items() if n.startswith("test") and isinstance(v, UserFunc) and v.ctx.file == path]
            for name, fn in tests:
                if only.get(path) and name not in only[path]:
                    deselected += 1
                    continue
                if k_expr and not any(part.strip() in name or part.strip() in posixpath.basename(path) for part in k_expr.split(" or ")):
                    deselected += 1
                    continue
                if fn.params:
                    return PytestRun("", 0, False, f"{name} takes parameters (fixtures)", has_tests)
                interp.out, interp.out_len = [], 0
                try:
                    interp.call(fn, [])
                    results.append({"file": path, "name": name, "status": "passed", "err": None, "captured": interp.stdout, "fn": fn})
                except PyError as exc:
                    results.append({"file": path, "name": name, "status": "failed", "err": exc, "captured": interp.stdout, "fn": fn})
                    if maxfail and sum(1 for r in results if r["status"] == "failed") >= maxfail:
                        raise _StopRun from None
    except _StopRun:
        pass
    except Unsupported as exc:
        return PytestRun("", 0, False, exc.what, has_tests)
    except CapHit as exc:
        return PytestRun("", 0, False, f"cap hit: {exc.kind}", has_tests)
    return _report(cwd, files, results, errors, deselected, verbosity, has_tests)


class _StopRun(Exception):
    pass


def _session_header(cwd: str, collected: int, verbosity: int, errors: int = 0) -> str:
    if verbosity < 0:
        return ""
    count = f"collected {collected} item{'s' if collected != 1 else ''}" + (f" / {errors} error{'s' if errors != 1 else ''}" if errors else "")
    return "\n".join([banner("test session starts"), f"platform linux -- Python 3.11.2, pytest-{PYTEST_VERSION}, pluggy-1.0.0",
                      f"rootdir: {cwd}", count, ""])


def _source_block(frame, root: str, final: bool, err: PyError) -> list[str]:
    lines: list[str] = []
    src = frame.lines or []
    start = frame.def_line if frame.def_line else frame.line
    for n in range(start, frame.line + 1):
        if 1 <= n <= len(src):
            lines.append((">   " if n == frame.line else "    ") + src[n - 1])
    return lines


def _etext(err: PyError) -> list[str]:
    if err.etype == "AssertionError" and err.assert_lines:
        out = [f"E       {err.assert_lines[0]}"] + [f"E       {x}" for x in err.assert_lines[1:]]
        if err.msg:
            out.insert(0, f"E       AssertionError: {err.msg}")
        return out
    msg = f"{err.etype}: {err.msg}" if err.msg else err.etype
    return [f"E       {m}" for m in msg.splitlines()]


def _failure_block(cwd: str, r: dict) -> list[str]:
    err: PyError = r["err"]
    out = [banner(r["name"], "_"), ""]
    frames = list(reversed(err.frames))  # outermost first
    for idx, fr in enumerate(frames):
        last = idx == len(frames) - 1
        out += _source_block(fr, cwd, last, err)
        if last:
            out += _etext(err)
            out += ["", f"{_rel(fr.file, cwd)}:{fr.line}: {err.etype}"]
        else:
            out += ["", f"{_rel(fr.file, cwd)}:{fr.line}: ", "_ " * 39 + "_", ""]
    if r["captured"]:
        out += [banner("Captured stdout call", "-"), r["captured"].rstrip("\n")]
    return out


def _collect_error_block(cwd: str, e: dict) -> list[str]:
    err: PyError = e["err"]
    out = [banner(f"ERROR collecting {_rel(e['file'], cwd)}", "_")]
    syn = getattr(err, "syntax", None)
    if syn is not None:
        out += [f"{_rel(e['file'], cwd)}:{syn[1]}: ", f"E     {err.etype}: {err.msg}"]
        return out
    for fr in reversed(err.frames):
        out += [f"{_rel(fr.file, cwd)}:{fr.line}: in {fr.func}", f"    {fr.source()}"]
    out += [f"E   {m}" for m in (f"{err.etype}: {err.msg}" if err.msg else err.etype).splitlines()]
    return out


def _report(cwd: str, files: list[str], results: list[dict], errors: list[dict], deselected: int, verbosity: int, has_tests: bool) -> PytestRun:
    n = len(results)
    out = _session_header(cwd, n, verbosity, len(errors)).split("\n") if verbosity >= 0 else []
    failed = [r for r in results if r["status"] == "failed"]
    passed = n - len(failed)
    if errors:
        body = [banner("ERRORS")]
        for e in errors:
            body += _collect_error_block(cwd, e)
        out += body
        out += [banner("short test summary info")]
        out += [f"ERROR {_rel(e['file'], cwd)} - {e['err'].first_line()}" for e in errors]
        out += [banner(f"Interrupted: {len(errors)} error{'s' if len(errors) != 1 else ''} during collection", "!")]
        out += [_summary(0, 0, len(errors), deselected, 0.0 + 0.05, verbosity)]
        return PytestRun("\n".join(out) + "\n", 2, True, "", has_tests)
    if not results:
        out += [_summary(0, 0, 0, deselected, 0.0, verbosity, none=True)]
        return PytestRun("\n".join(out) + "\n", 5, True, "", has_tests)
    done = 0
    for f in files:
        mine = [r for r in results if r["file"] == f]
        if not mine:
            continue
        done += len(mine)
        pct = f"[{100 * done // n:3d}%]"
        rel = _rel(f, cwd)
        if verbosity > 0:
            for k, r in enumerate(mine):
                label = f"{rel}::{r['name']} {r['status'].upper()}"
                cum = done - len(mine) + k + 1
                out.append(label.ljust(RULE - 7) + f"[{100 * cum // n:3d}%]")
        else:
            marks = "".join("." if r["status"] == "passed" else "F" for r in mine)
            out.append(f"{rel} {marks}".ljust(RULE - 7) + pct if verbosity >= 0 else f"{marks}".ljust(RULE - 7) + pct)
    if failed:
        out += ["", banner("FAILURES")]
        for r in failed:
            out += _failure_block(cwd, r)
        out += [banner("short test summary info")]
        out += [f"FAILED {_rel(r['file'], cwd)}::{r['name']} - {r['err'].first_line()}" for r in failed]
    elif verbosity >= 0:
        out.append("")
    out.append(_summary(passed, len(failed), 0, deselected, 0.01 + 0.01 * n, verbosity))
    return PytestRun("\n".join(out) + "\n", 1 if failed else 0, True, "", has_tests)


def _summary(passed: int, failed: int, errors: int, deselected: int, secs: float, verbosity: int, none: bool = False) -> str:
    parts = []
    if failed:
        parts.append(f"{failed} failed")
    if passed:
        parts.append(f"{passed} passed")
    if deselected:
        parts.append(f"{deselected} deselected")
    if errors:
        parts.append(f"{errors} error{'s' if errors != 1 else ''}")
    text = (", ".join(parts) or "no tests ran") + f" in {secs:.2f}s"
    return text if verbosity < 0 else banner(text)
