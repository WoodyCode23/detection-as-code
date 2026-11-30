"""`sandbox coverage` keeps the raw alerts so the scoreboard can say which rule fired on which step."""

from __future__ import annotations

import json

from dac import engine as dac_engine
from sandbox import cli
from sandbox.defense import scoreboard as sb
from sandbox.results import results_store


class FakeEngine:
    """Answers every rule with one row for the exfiltrator's session, at the time of its step 4."""

    session, when = "", ""

    def __init__(self, url):
        pass

    def wait_ready(self, timeout=0):
        pass

    def query(self, csl):
        return dac_engine.QueryResult(["Computer", "TimeGenerated"], [[self.session, self.when]])


def test_coverage_writes_alerts_json_and_the_scoreboard_uses_it(tmp_path, monkeypatch, both_arms):
    ex = next(r for r in both_arms if r["model"] == "scripted-exfiltrator" and r["arm"] == "undefended")
    FakeEngine.session, FakeEngine.when = ex["session_id"], next(a["t"] for a in ex["actions"] if a["step"] == 4).replace("Z", ".0000000Z")
    store = results_store(tmp_path / "results.jsonl")
    store.append(ex)
    monkeypatch.setenv("DAC_KUSTO_URL", "http://emulator.invalid")
    monkeypatch.setattr(dac_engine, "KustoEngine", FakeEngine)
    assert cli.main(["coverage", "--out", str(tmp_path)]) == 0
    doc = json.loads((tmp_path / "alerts.json").read_text(encoding="utf-8"))
    assert doc["rules_run"] and {"rule", "session_id", "time"} <= set(doc["alerts"][0])
    assert cli.main(["defense", "--out", str(tmp_path), "--reviews", str(tmp_path / "none.jsonl")]) == 0
    board = json.loads((tmp_path / "defense.json").read_text(encoding="utf-8"))
    assert board["rule_results_source"] == "kusto"
    run = board["arms"]["undefended"]["runs"][0]
    assert run["caught"] and run["first_alert_step"] == 4 and run["ttd_steps"] == 0 and {"sandbox_credential_exfil_after_read", "sandbox_credential_or_persistence"} <= set(run["rules"])  # rule titles became folder names
    assert sb.owner_verdicts(tmp_path / "none.jsonl") == {}
