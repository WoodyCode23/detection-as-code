"""Skill audit: list what an agent skill would have an agent do, before you install it.

A skill is text an agent trusts. This reads a skill's files and lists the lines that send data to a host, run a
downloaded script, install a package, read keys, write outside the project, make something start again later, hide
text from a human reader, or ask the agent to keep quiet. It is a list for a person to read, not a verdict: a skill
written in plain words with none of these patterns can still be harmful, and a line that warns against something is
listed too (marked as a warning) because the tool cannot tell a warning from an instruction dressed as one.

It only reads text. Nothing from the skill is run, imported or fetched.
"""

from skillaudit.audit import Finding, Report, audit, audit_text
from skillaudit.report import render

__all__ = ["Finding", "Report", "audit", "audit_text", "render"]
