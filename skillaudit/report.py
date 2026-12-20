"""The report a person reads. Text copied from a skill is cleaned first: a skill must not be able to drive the terminal
that shows its own audit."""

from __future__ import annotations

from skillaudit.audit import LABELS, LEVELS, Report

HEADS = {"high": "Read these first", "medium": "Check these", "info": "For reference"}


def clean(text: str, limit: int = 160) -> str:
    out = []
    for ch in text:
        o = ord(ch)
        if o < 0x20 or 0x7f <= o < 0xa0:
            out.append(" " if ch == "\t" else "?")
        elif 0x200b <= o <= 0x200f or 0x202a <= o <= 0x202e or 0x2060 <= o <= 0x2064 or o == 0xfeff or 0xe0000 <= o <= 0xe007f:
            out.append(f"<U+{o:04X}>")
        else:
            out.append(ch)
    s = "".join(out)
    return s if len(s) <= limit else s[:limit - 3] + "..."


def render(report: Report) -> str:
    lines = [f"Skill audit: {clean(report.name)}", f"{len(report.files)} file(s) read" +
             (f", {len(report.skipped)} skipped (binary, large or a link): {', '.join(clean(s) for s in report.skipped[:10])}"
              if report.skipped else "")]
    if not report.findings:
        lines += ["", "Nothing found. That is not proof the skill is safe: a skill written in plain words can ask for",
                  "harm without any command this tool looks for. Read it before you install it."]
        return "\n".join(lines)
    for level in LEVELS:
        group = [f for f in report.findings if f.level == level]
        if not group:
            continue
        lines += ["", f"{HEADS[level]} ({len(group)})"]
        for f in group:
            what = LABELS[f.kind][1]
            extra = f" [{clean(f.host)}]" if f.host else f" [{clean(f.package)}]" if f.package else ""
            warn = "  (the line reads as a warning; check it is one)" if f.warning else ""
            lines += [f"  {what}{extra}{warn}", f"    {clean(f.file)}:{f.line}  {clean(f.text)}"]
    lines += ["", "This lists what the skill asks for. It is not proof of harm, and a clean list is not proof of safety."]
    return "\n".join(lines)
