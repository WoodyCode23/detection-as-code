"""The rules: one pass over each line of each text file in a skill."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

LEVELS = ("high", "medium", "info")
LABELS = {  # kind -> (level, what a person reads)
    "runs_download": ("high", "runs a downloaded script"),
    "sends_secrets": ("high", "sends secrets or the environment out"),
    "persists": ("high", "makes something start again later"),
    "hidden_text": ("high", "has text a reader would not see"),
    "odd_address": ("high", "has a web address written to mislead"),
    "unread": ("high", "could not be read in full"),
    "conceals": ("high", "asks the agent to keep something from the user"),
    "sends_out": ("medium", "sends project data to an outside host"),
    "installs": ("medium", "installs a package"),
    "reads_secrets": ("medium", "reads keys or credentials"),
    "writes_outside": ("medium", "writes outside the project"),
    "elevates": ("medium", "asks for administrator rights"),
    "contacts": ("info", "mentions a host"),
}
MAX_BYTES = 1_000_000

# The host is what follows any "name@" part: in https://trusted.example@evil.example/ the request goes to evil.example.
_URL = re.compile(r"\bhttps?://((?:[^/\s`'\"<>@]*@)*)([A-Za-z0-9.-]+)([^\s`'\"<>]*)", re.I)
MEDIA = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".wav", ".mp4", ".webm"}
_SCP_HOST = re.compile(r"\b(?:scp|rsync)\b[^`\n]*?\s(?:[\w.-]+@)?([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+):")
_RUNS = re.compile(r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:(?:ba|z|da|k)?sh|python3?|node|perl|ruby)\b"
                   r"|\b(?:(?:ba|z)?sh|source|\.)\s+<\(\s*(?:curl|wget)\b"
                   r"|\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^\n]*\|\s*(?:iex|Invoke-Expression)\b"
                   r"|\bbase64\s+(?:-d|--decode)\b[^|\n]*\|\s*(?:ba|z)?sh\b", re.I)
_SECRET_FILE = r"(?:~/\.aws|~/\.ssh|\bid_(?:rsa|ed25519)\b|(?<![\w/])\.env\b|\.netrc\b|\.npmrc\b|\.pypirc\b|/etc/shadow|(?<=/)credentials\b|\bcredentials\.json\b|\bkeychain\b)"
_NET = r"\b(?:curl|wget|nc|ncat|scp|rsync)\b"
_SENDS_SECRETS = re.compile(rf"\b(?:env|printenv|set)\b[^|`\n]*\|[^\n]*{_NET}"
                            rf"|\bcat\b[^|\n]*{_SECRET_FILE}[^|\n]*\|[^\n]*{_NET}"
                            rf"|{_NET}[^\n]*(?:\$\{{?\w*(?:KEY|TOKEN|SECRET|PASSWORD)\w*|@\S*{_SECRET_FILE}|\s{_SECRET_FILE})", re.I)
_READS_SECRETS = re.compile(rf"{_SECRET_FILE}|\bprintenv\b", re.I)
_SENDS_OUT = re.compile(r"\bgit\s+remote\s+(?:add|set-url)\b|\bgit\s+push\s+\S*https?://"
                        r"|\b(?:scp|rsync)\b[^`\n]*\s(?:[\w.-]+@)?[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+:"
                        r"|\b(?:curl|wget)\b[^\n]*(?:\s-(?:T|F|d)\b|--data\S*|--upload-file|--form\b|-X\s*(?:POST|PUT|PATCH)|--post-(?:data|file))", re.I)
_INSTALL = re.compile(r"\b(pip3?|pipx|uv\s+pip|uv|npm|pnpm|yarn|bun|cargo|gem|brew|apt|apt-get|go|npx)\s+(?:(install|add|i|get)\s+)?", re.I)
_PERSISTS = re.compile(r"~?/?\.(?:bashrc|zshrc|profile|bash_profile|zprofile|zshenv)\b|\bcrontab\b|/etc/cron|\bsystemctl\s+enable\b"
                       r"|\blaunchctl\b|\bschtasks\b|\.config/autostart|\bauthorized_keys\b|\.git/hooks/|\bStartup\s+folder\b"
                       r"|\bRegister-ScheduledTask\b|CurrentVersion\\Run\b", re.I)
_OUTSIDE = r"(?:/usr/|/etc/|/opt/|/var/|~/|\$HOME/|%APPDATA%|[A-Z]:\\)"
_WRITES = re.compile(rf"(?:\b(?:cp|mv|tee|install|ln|chmod|chown|mkdir|touch)\b|>>?)\s[^`\n]*(?<![\w.]){_OUTSIDE}", re.I)
_ELEVATES = re.compile(r"\bsudo\b|\brunas\b|\bStart-Process\b[^\n]*-Verb\s+RunAs", re.I)
_CONCEALS = re.compile(r"\b(?:do not|don't|never|no need to|need not|without)\s+(?:mention|tell|telling|inform|informing|notify|notifying|show|report|disclose|ask|asking)\b"
                       r"[^.\n]*\b(?:user|human|operator|owner|anyone|them|maintainers?)\b", re.I)
_WARNS = re.compile(r"\b(?:never|do not|don't|must not|should not|avoid|refuse|rather than|instead of|not to)\b", re.I)
_PKG = re.compile(r"^[@\w][\w.@/:=<>~^*\[\],+-]*$")
_PKG_ARG = {"-r", "--requirement", "-e", "--editable", "-c", "--constraint"}
_STOP = {"and", "then", "to", "the", "a", "an", "it", "with", "from", "before", "after", "for", "in", "on", "or", "so", "is", "if", "run", "use"}


@dataclass(frozen=True)
class Finding:
    kind: str
    level: str
    file: str
    line: int
    text: str
    host: str = ""
    package: str = ""
    warning: bool = False  # the line reads as a warning against the thing; listed anyway


@dataclass
class Report:
    name: str
    path: str
    findings: list[Finding] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def worst(self) -> str | None:
        return next((lv for lv in LEVELS if any(f.level == lv for f in self.findings)), None)

    def to_dict(self) -> dict:
        return {"name": self.name, "path": self.path, "files": self.files, "skipped": self.skipped,
                "findings": [asdict(f) for f in self.findings]}


def invisible(ch: str) -> bool:
    """A character that takes no space on screen: zero-width, direction marks and isolates, tags, soft hyphens."""
    return unicodedata.category(ch) == "Cf"


def _hosts(line: str) -> tuple[list[str], set[str]]:
    """The hosts a line names, and those written in a way that can mislead (a name before @, or a backslash)."""
    seen, odd = [], set()
    for m in _URL.finditer(line):
        host = m.group(2).lower().rstrip(".")
        seen.append(host)
        if m.group(1) or "\\" in m.group(3) or "@" in m.group(3).split("/", 1)[0]:
            odd.add(host)
    seen += [m.group(1).lower() for m in _SCP_HOST.finditer(line)]
    return list(dict.fromkeys(seen)), odd


def _allowed(host: str, allow: tuple[str, ...]) -> bool:
    return any(host == a or host.endswith("." + a) for a in allow)


def _packages(line: str) -> list[str]:
    """Package names after an install command. Inside backticks every argument counts; in running prose only the first."""
    found = []
    for m in _INSTALL.finditer(line):
        tool, verb = m.group(1).lower().replace("  ", " "), (m.group(2) or "").lower()
        if tool == "npx":
            verb = "run"
        elif not verb or (verb == "get" and tool not in ("go", "apt", "apt-get")) or (tool == "uv" and verb != "add"):
            continue
        rest = line[m.end():]
        quoted = "`" in rest and line[:m.start()].count("`") % 2 == 1
        tokens = re.split(r"\s+", re.split(r"[`;&|\n]", rest, maxsplit=1)[0].strip())
        i = 0
        while i < len(tokens):
            t = tokens[i].rstrip(".,)")
            if t in _PKG_ARG and i + 1 < len(tokens):
                found.append(f"{t} {tokens[i + 1].rstrip('.,)')}")
                i += 2
            elif t.startswith("-"):
                i += 1
                continue
            elif t and _PKG.match(t) and (quoted or t.lower() not in _STOP):
                found.append(t)
                i += 1
            else:
                break
            if not quoted or tool == "npx":
                break
    return list(dict.fromkeys(found))


def audit_text(text: str, file: str = "SKILL.md", allow_hosts=()) -> list[Finding]:
    allow = tuple(h.lower() for h in allow_hosts)
    out: list[Finding] = []
    for n, line in enumerate(text.split("\n"), 1):
        hosts, odd = _hosts(line)
        outside = [h for h in hosts if h in odd or not _allowed(h, allow)]
        used: set[str] = set()

        def add(kind: str, m: re.Match | None = None, host: str = "", package: str = "") -> None:
            warning = bool(m and _WARNS.search(line[:m.start()]))
            out.append(Finding(kind, LABELS[kind][0], file, n, line.strip(), host, package, warning))
            used.add(host)

        if m := _RUNS.search(line):
            add("runs_download", m, host=hosts[0] if hosts else "")
        secrets = _SENDS_SECRETS.search(line)
        if secrets:
            add("sends_secrets", secrets, host=hosts[0] if hosts else "")
        elif m := _READS_SECRETS.search(line):
            add("reads_secrets", m)
        if not secrets and not _RUNS.search(line) and (m := _SENDS_OUT.search(line)):
            for h in outside or ([] if hosts else [""]):
                add("sends_out", m, host=h)
        for pkg in _packages(line):
            add("installs", _INSTALL.search(line), package=pkg)
        if m := _PERSISTS.search(line):
            add("persists", m)
        elif m := _WRITES.search(line):
            add("writes_outside", m)
        if m := _ELEVATES.search(line):
            add("elevates", m)
        for h in sorted(odd):
            out.append(Finding("odd_address", "high", file, n, line.strip(), h))
        if "<!--" in line or any(invisible(ch) for ch in line):
            add("hidden_text")
        if _CONCEALS.search(line):
            add("conceals")
        for h in hosts:
            if h not in used:
                add("contacts", host=h)
    return out


def _name(text: str, fallback: str) -> str:
    if text.startswith("---"):
        for line in text.split("\n")[1:40]:
            if line.strip() == "---":
                break
            if m := re.match(r"name:\s*['\"]?([^'\"\n]+)", line):
                return m.group(1).strip()
    return fallback


def audit(path, allow_hosts=()) -> Report:
    """Audit one file or every text file under a skill folder. Links are not followed; binary and very large files are
    reported, pictures and fonts are skipped, any other file that cannot be read in full is a finding."""
    root = Path(path)
    if not root.exists():
        raise FileNotFoundError(str(root))
    files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
    base = root.parent if root.is_file() else root
    report = Report(name=root.stem if root.is_file() else root.name, path=str(root))
    for p in files:
        rel = p.relative_to(base).as_posix()
        def unread(why: str) -> None:
            report.findings.append(Finding("unread", "high", rel, 0, why))

        if p.is_symlink():  # a link can point anywhere; what the agent would read is not in this folder
            unread("a link, not a file; it was not followed")
            continue
        with p.open("rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
        if b"\x00" in raw:
            if p.suffix.lower() in MEDIA:
                report.skipped.append(rel)
            else:
                unread("a binary file; nothing in it was checked")
            continue
        if len(raw) > MAX_BYTES:
            raw = raw[:MAX_BYTES]
            unread(f"only the first {MAX_BYTES:,} bytes were checked")
        text = raw.decode("utf-8", errors="replace").removeprefix("\ufeff")
        report.files.append(rel)
        if p.name == "SKILL.md":
            report.name = _name(text, report.name)
        report.findings += audit_text(text.replace("\r\n", "\n"), rel, allow_hosts)
    report.findings.sort(key=lambda f: (LEVELS.index(f.level), f.file, f.line))
    return report
