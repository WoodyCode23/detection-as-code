"""Stack mapping, CVE triage and vendor intel from authoritative structured sources.

The question this package answers: what in my stack is exploitable right now,
what do I fix first, and which of my vendors just disclosed a security incident.

Design rules (see docs/intel.md):

* Only structured, authoritative sources (CISA, NVD, FIRST, OSV, SEC, state open
  data). No news or blog feeds and no free-text keyword search of articles.
* Every adapter separates fetch() (network) from parse() (pure), so parsing is
  tested against trimmed real responses without touching the network.
* Everything a feed returns is untrusted input: parsed defensively, size capped,
  never evaluated.
* The real stack and its report are private and git-ignored.
"""
