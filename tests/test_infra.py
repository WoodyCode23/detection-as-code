"""Offline guards for infra/: drift between rules and Bicep, and hygiene."""

import re
from pathlib import Path

from dac.rules import REPO_ROOT, load_rules

INFRA = REPO_ROOT / "infra"


def test_mcp_watchlist_matches_rule_allowlist():
    rule = next(r for r in load_rules() if r.folder.name == "unexpected_mcp_server")
    block = re.search(r"datatable\(ServerId:string\)\[(.*?)\];", rule.query, re.S).group(1)
    allowlist = re.findall(r'"([^"]+)"', block)
    assert allowlist
    bicep = (INFRA / "main.bicep").read_text(encoding="utf-8")
    seeded = re.search(r"var approvedMcpServers = \[(.*?)\]", bicep, re.S).group(1)
    assert re.findall(r"'([^']+)'", seeded) == allowlist


def test_infra_files_have_no_em_dash_or_email():
    for f in INFRA.iterdir():
        if f.is_file():
            text = f.read_text(encoding="utf-8")
            assert chr(0x2014) not in text, f.name
            emails = re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text)
            assert all(e.endswith("@example.com") for e in emails), (f.name, emails)


def test_parameters_json_is_ignored():
    assert "infra/parameters.json" in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
