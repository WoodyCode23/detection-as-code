"""The training loop: grades, the example bank, the golden set and eval, prompt adoption, and the JSONL export."""

from __future__ import annotations

import json
import shutil

import pytest
import yaml

from reviews.grades import check_against_case, validate_grade
from reviews.store import ReviewError, ReviewStore
from reviews import cases as case_files
from soc import evaluation, export
from soc.bank import ExampleBank, similarity, traits
from soc.cli import main
from soc.facts import build_facts
from soc.roles import PROMPTS_DIR
from soc.scripted import default_responses
from tests.soc.conftest import FIXTURES, NOW, make_team

GOOD = {"decision": "agree", "roles": {"vulnerability_analyst": {"rating": "useful", "comment": "caught every precondition"},
                                      "soc_lead": {"rating": "useful", "comment": ""}, "comms_internal": {"rating": "wrong", "comment": "too alarming for a routine job"}}}
DISAGREE = {"decision": "disagree", "correct_outcome": "Attend", "correct_vex": {"file-srv-01": "affected"}, "wrong_preconditions": [{"id": "p4", "correct": "met"}],
            "roles": {"soc_lead": {"rating": "wrong", "comment": "any domain user can reach the print spooler, so this is Attend"},
                      "cloud_architect": {"rating": "missed_something", "comment": "did not judge the privilege item"}}, "comment": "internal file server, domain wide exposure"}


@pytest.fixture()
def graded(tmp_path):
    team = make_team(tmp_path)
    for cve in ("CVE-2025-90003", "CVE-2025-90002", "CVE-2025-90005"):
        team.run_source(cve)
    team.store.record_grade("case-cve-2025-90003", GOOD, "owner")
    team.store.record_grade("case-cve-2025-90002", DISAGREE, "owner")
    return team


# ----------------------------------------------------------------------------------------------- grades
def test_a_grade_is_validated_and_normalised():
    g = validate_grade({"decision": "agree", "roles": {"soc_lead": {"rating": "useful"}}})
    assert g == {"decision": "agree", "correct_outcome": "", "correct_vex": {}, "wrong_preconditions": [], "roles": {"soc_lead": {"rating": "useful", "comment": ""}}, "comment": ""}


@pytest.mark.parametrize("bad", [
    None, [], {}, {"decision": "maybe"}, {"decision": "agree", "extra": 1}, {"decision": "agree", "correct_outcome": "Panic"},
    {"decision": "disagree"}, {"decision": "agree", "correct_vex": {"a": "who knows"}}, {"decision": "agree", "wrong_preconditions": [{"id": "p1", "correct": "dunno"}]},
    {"decision": "agree", "roles": {"intern": {"rating": "useful"}}}, {"decision": "agree", "roles": {"soc_lead": {"rating": "great"}}}, {"decision": "agree", "comment": "x" * 10001},
])
def test_bad_grades_are_refused(bad):
    with pytest.raises(ReviewError):
        validate_grade(bad)


def test_a_grade_must_match_the_case_it_grades(graded):
    case = case_files.load_case(graded.paths.cases_dir, "case-cve-2025-90002")
    check_against_case(validate_grade(DISAGREE), case)
    for patch, msg in (({"wrong_preconditions": [{"id": "p77", "correct": "met"}]}, "no such precondition"), ({"correct_vex": {"ghost": "affected"}}, "no such asset"),
                       ({"roles": {"comms_external": {"rating": "useful"}}}, "no output from these roles"), ({"decision": "agree", "correct_outcome": "Act"}, "different correct outcome")):
        with pytest.raises(ReviewError, match=msg):
            check_against_case(validate_grade({**{"decision": "disagree", "correct_outcome": "Attend"}, **patch}), case)


def test_grades_are_stored_through_the_reviews_package(graded):
    st = graded.store.for_item("case-cve-2025-90002")
    assert st["grade"]["decision"] == "disagree" and st["grade"]["author"] == "owner" and st["grade"]["roles"]["soc_lead"]["rating"] == "wrong"
    graded.store.record_grade("case-cve-2025-90002", {"decision": "agree"}, "owner")
    st = graded.store.for_item("case-cve-2025-90002")
    assert st["grade"]["decision"] == "agree" and len(st["grades"]) == 2  # the latest wins, the history stays
    assert [e["ev"] for e in graded.store.events() if e["item"] == "case-cve-2025-90002"].count("grade") == 2
    with pytest.raises(ReviewError):
        ReviewStore(graded.paths.root / "x.jsonl").record_grade("case-x", {"decision": "nope"})
    assert ReviewStore(graded.paths.root / "none.jsonl").for_item("anything")["grade"] is None


def test_the_review_item_has_a_role_by_role_section(graded):
    from reviews.items import build_items, with_reviews
    from reviews.writeup import build_writeup
    items = with_reviews(build_items(graded.src), graded.store)
    item = next(i for i in items if i["id"] == "case-cve-2025-90003")
    assert item["type"] == "case" and item["outcome"] == "Act" and item["graded"] is True and "external notice drafted" in item["headline"]
    wu = build_writeup(graded.src, item)
    md = wu["markdown"]
    for title in ("Vulnerability analyst", "Threat intel analyst", "Cloud architect", "SOC lead", "Detection engineer", "Incident responder", "Communications (internal)", "Communications (external)"):
        assert f"**{title}**" in md
    assert "## The argument, role by role" in md and "## VEX (OpenVEX draft)" in md and "never sent" in md and "## For you" in md
    assert (graded.src.writeups_dir / "case-cve-2025-90003.md").is_file()  # the case run wrote the draft
    assert graded.store.for_item("case-cve-2025-90003")["status"] == "finding"  # Act cases land on the owner's open list


# ----------------------------------------------------------------------------------------------- example bank
def test_similarity_by_cwe_product_and_vector(profile, client):
    a = traits(build_facts("CVE-2025-90003", profile, client, now=NOW))   # CWE-787, openvpn, network
    b = traits(build_facts("CVE-2025-90002", profile, client, now=NOW))   # CWE-787, samba, network
    c = traits(build_facts("CVE-2025-90004", profile, client, now=NOW))   # CWE-22, 7-zip, local
    assert similarity(a, b) == 3 + 1 and similarity(a, c) == 0 and similarity(a, a) == 3 + 2 + 1


def test_the_bank_retrieves_similar_graded_examples(graded):
    bank = ExampleBank(graded.paths.cases_dir, graded.store)
    assert {e["role"] for e in bank.examples()} == {"vulnerability_analyst", "soc_lead", "comms_internal", "cloud_architect"}
    facts = build_facts("CVE-2025-90003", graded.profile, graded.client, now=NOW)
    facts["case_id"] = "case-new"
    lead = bank.retrieve("soc_lead", facts, 2)
    assert [e["case_id"] for e in lead][0] == "case-cve-2025-90002" or {e["case_id"] for e in lead} == {"case-cve-2025-90002", "case-cve-2025-90003"}
    assert any(e["rating"] == "wrong" for e in lead) and any(e["rating"] == "useful" for e in lead)
    block = bank.block("soc_lead", facts, 2)
    assert "A good answer" in block and "Do not do this" in block and "any domain user can reach the print spooler" in block and "The right outcome was Attend" in block
    assert bank.retrieve("soc_lead", facts, 1) and len(bank.retrieve("soc_lead", facts, 1)) == 1
    unrelated = build_facts("CVE-2025-90004", graded.profile, graded.client, now=NOW)
    assert bank.block("soc_lead", unrelated, 2) == "" and bank.retrieve("incident_responder", facts, 2) == []


def test_a_case_never_sees_its_own_grade(graded):
    facts = json.loads((graded.paths.cases_dir / "case-cve-2025-90002" / "facts.json").read_text())
    ex = ExampleBank(graded.paths.cases_dir, graded.store).retrieve("soc_lead", facts, 5)
    assert "case-cve-2025-90002" not in {e["case_id"] for e in ex}
    assert ExampleBank(graded.paths.cases_dir, graded.store, exclude={"case-cve-2025-90003"}).retrieve("soc_lead", facts, 5) == []


def test_examples_reach_the_role_prompt(graded):
    runner = graded.runner()
    result = runner.run(build_facts("CVE-2025-90002", graded.profile, graded.client, now=NOW))
    system = result["roles"]["soc_lead"]["tasks"]["decision"]["messages"][0]["content"]
    assert "Reviewed examples from earlier cases" in system and "case-cve-2025-90003" in system
    assert "case-cve-2025-90002" not in system.split("Reviewed examples")[1].split("Reply with one JSON")[0]
    graded.cfg.budget["examples_per_role"] = 0
    result = graded.runner().run(build_facts("CVE-2025-90002", graded.profile, graded.client, now=NOW))
    assert "Reviewed examples" not in result["roles"]["soc_lead"]["tasks"]["decision"]["messages"][0]["content"]


# ----------------------------------------------------------------------------------------------- golden set and eval
def test_freezing_turns_graded_cases_into_labelled_golden_cases(graded):
    done = evaluation.freeze(graded.paths.cases_dir, graded.store, graded.paths.golden_dir, NOW)
    assert done == ["case-cve-2025-90002", "case-cve-2025-90003"]  # the ungraded case is not frozen
    gold = {g["case_id"]: g["expected"] for g in evaluation.load_golden(graded.paths.golden_dir)}
    assert gold["case-cve-2025-90003"]["outcome"] == "Act" and gold["case-cve-2025-90003"]["vex"] == {"edge-fw-01": "affected"}
    assert {"kind": "version", "status": "met"} in gold["case-cve-2025-90003"]["preconditions"]
    d = gold["case-cve-2025-90002"]
    assert d["outcome"] == "Attend" and d["vex"] == {"file-srv-01": "affected"} and d["preconditions"] == [{"kind": "privileges", "status": "met"}]


def test_eval_scores_the_three_metrics(graded):
    evaluation.freeze(graded.paths.cases_dir, graded.store, graded.paths.golden_dir, NOW)
    rep = evaluation.run_eval(evaluation.load_golden(graded.paths.golden_dir), lambda cid, v: graded.runner(out_root=graded.paths.eval_dir / "s", versions=v, exclude={cid}, emit=False), graded.versions())
    s = rep["scores"]
    assert s["ssvc_agreement"] == 0.5 and s["precondition_accuracy"] == 0.8 and s["vex_agreement"] == 0.5 and s["cases"] == 2 and rep["errors"] == []
    assert s["labels"] == {"ssvc": 2, "preconditions": 5, "vex": 2}
    bad = next(c for c in rep["cases"] if c["case_id"] == "case-cve-2025-90002")
    assert bad["ssvc"] == {"expected": "Attend", "got": "Track*", "ok": False} and bad["vex"][0]["got"] == "under_investigation"
    assert not (graded.paths.cases_dir / "case-cve-2025-90002" / "x").exists() and (graded.paths.eval_dir / "s" / "case-cve-2025-90002").is_dir()  # real cases are untouched


def test_eval_with_an_empty_golden_set_is_reported_not_crashed(tmp_path, capsys):
    assert main(["eval", "--scripted", "--out", str(tmp_path)]) == 1
    assert "golden set is empty" in capsys.readouterr().out
    assert main(["eval", "--freeze", "--scripted", "--out", str(tmp_path)]) == 0


def prompts_with_v2(tmp_path):
    d = tmp_path / "prompts"
    shutil.copytree(PROMPTS_DIR, d)
    (d / "soc_lead.v2.md").write_text((PROMPTS_DIR / "soc_lead.v1.md").read_text(encoding="utf-8").replace("(prompt v1)", "(prompt v2) PROMPT-V2"), encoding="utf-8")
    return d


def v2_script(mission):
    def lead(inp, system):
        out = default_responses("soc_lead", "decision", inp)
        if "PROMPT-V2" in system:
            out["decision_points"]["mission_wellbeing"]["value"] = mission
        return out
    return {"soc_lead:decision": lead}


def adopt_setup(tmp_path, mission):
    d = prompts_with_v2(tmp_path)
    team = make_team(tmp_path, prompts_dir=d, script=v2_script(mission))
    for cve in ("CVE-2025-90003", "CVE-2025-90002"):
        team.run_source(cve)
    team.store.record_grade("case-cve-2025-90003", {"decision": "agree"}, "o")
    team.store.record_grade("case-cve-2025-90002", DISAGREE, "o")
    evaluation.freeze(team.paths.cases_dir, team.store, team.paths.golden_dir, NOW)
    return team, d


def compare(team, d, adopt):
    return evaluation.compare_and_adopt(evaluation.load_golden(team.paths.golden_dir),
                                        lambda cid, v: team.runner(out_root=team.paths.eval_dir / "s", versions=v, exclude={cid}, emit=False), team.versions(), {"soc_lead": "v2"}, adopt, d / "adopted.yaml")


def test_a_better_prompt_version_is_adopted(tmp_path):
    team, d = adopt_setup(tmp_path, "high")  # v2 sees the mission as high, which is what the owner said about the Samba case
    res = compare(team, d, adopt=True)
    assert res["baseline"]["scores"]["ssvc_agreement"] == 0.5 and res["candidate"]["scores"]["ssvc_agreement"] == 1.0
    assert res["regressions"] == [] and res["adoptable"] and res["adopted"]
    assert yaml.safe_load((d / "adopted.yaml").read_text())["adopted"]["soc_lead"] == "v2" and team.versions()["soc_lead"] == "v2"
    r = team.runner().run(build_facts("CVE-2025-90003", team.profile, team.client, now=NOW))
    assert r["roles"]["soc_lead"]["prompt"]["version"] == "v2" and r["meta"]["roles"]["soc_lead"]["prompt"]["version"] == "v2"  # every case records the prompt version it ran


def test_a_regressing_prompt_version_is_not_adopted(tmp_path):
    team, d = adopt_setup(tmp_path, "low")
    res = compare(team, d, adopt=True)
    assert res["regressions"] and "ssvc_agreement" in res["regressions"][0] and not res["adoptable"] and not res["adopted"]
    assert yaml.safe_load((d / "adopted.yaml").read_text())["adopted"]["soc_lead"] == "v1"


def test_adoption_is_opt_in_and_needs_a_golden_set(tmp_path):
    team, d = adopt_setup(tmp_path, "high")
    res = compare(team, d, adopt=False)
    assert res["adoptable"] and not res["adopted"] and yaml.safe_load((d / "adopted.yaml").read_text())["adopted"]["soc_lead"] == "v1"
    empty = evaluation.compare_and_adopt([], lambda c, v: None, {"soc_lead": "v1"}, {"soc_lead": "v2"}, True, d / "adopted.yaml")
    assert not empty["adopted"] and "golden set is empty" in empty["problems"][0]


def test_the_cli_eval_candidate_flow(tmp_path, capsys):
    d = prompts_with_v2(tmp_path)
    out = tmp_path / "o"
    base = ["--scripted", "--fixtures", str(FIXTURES), "--out", str(out), "--prompts-dir", str(d)]
    for cve in ("CVE-2025-90003", "CVE-2025-90002"):
        assert main(["case", cve, *base]) == 0
    g = tmp_path / "g.json"
    g.write_text(json.dumps(DISAGREE), encoding="utf-8")
    assert main(["grade", "case-cve-2025-90002", "--file", str(g), *base]) == 0 and main(["grade", "case-cve-2025-90003", *base]) == 0
    assert main(["eval", "--freeze", *base]) == 0
    capsys.readouterr()
    assert main(["eval", *base]) == 0 and "'ssvc_agreement': 0.5" in capsys.readouterr().out
    assert any((out / "eval").glob("eval-*.json"))
    with pytest.raises(SystemExit):
        main(["eval", "--candidate", "soc_lead=v9", *base])
    # the scripted default answers the same for v1 and v2, so nothing regresses and --adopt records v2
    assert main(["eval", "--candidate", "soc_lead=v2", "--adopt", *base]) == 0 and "ADOPTED" in capsys.readouterr().out
    assert yaml.safe_load((d / "adopted.yaml").read_text())["adopted"]["soc_lead"] == "v2"
    assert yaml.safe_load((PROMPTS_DIR / "adopted.yaml").read_text())["adopted"]["soc_lead"] == "v1"  # the committed file is untouched


def test_cli_grade_refusals(tmp_path, capsys):
    out = ["--scripted", "--fixtures", str(FIXTURES), "--out", str(tmp_path)]
    assert main(["grade", "case-nope", *out]) == 2
    assert main(["case", "CVE-2025-90003", *out]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"decision": "disagree"}), encoding="utf-8")
    assert main(["grade", "case-cve-2025-90003", "--file", str(bad), *out]) == 2 and "grade refused" in capsys.readouterr().err


# ----------------------------------------------------------------------------------------------- export
def test_export_is_chat_format_jsonl_of_useful_outputs(graded, tmp_path):
    rows = export.export_examples(graded.paths.cases_dir, graded.store)
    assert {(r["metadata"]["case"], r["metadata"]["role"]) for r in rows} >= {("case-cve-2025-90003", "vulnerability_analyst"), ("case-cve-2025-90003", "soc_lead")}
    assert all(r["metadata"]["rating"] == "useful" for r in rows)
    r = next(x for x in rows if x["metadata"]["role"] == "soc_lead")
    assert [m["role"] for m in r["messages"]] == ["system", "user", "assistant"] and json.loads(r["messages"][2]["content"])["decision_points"]
    assert "[[role: soc_lead" in r["messages"][0]["content"] and r["metadata"]["prompt_version"] == "v1" and r["metadata"]["decision_agreed"] is True
    more = export.export_examples(graded.paths.cases_dir, graded.store, include_rated=True)
    assert len(more) > len(rows) and {"wrong", "missed_something"} <= {x["metadata"]["rating"] for x in more}
    assert next(x for x in more if x["metadata"]["rating"] == "wrong" and x["metadata"]["role"] == "soc_lead")["metadata"]["correct_outcome"] == "Attend"
    path = tmp_path / "out" / "examples.jsonl"
    assert export.write_jsonl(rows, path) == len(rows)
    lines = path.read_text().splitlines()
    assert len(lines) == len(rows) and all(json.loads(l)["messages"] for l in lines)


def test_export_via_the_cli_and_nothing_to_export(tmp_path, capsys):
    out = str(tmp_path / "o")
    assert main(["export", "--scripted", "--out", out]) == 0 and "wrote 0 example(s)" in capsys.readouterr().out
    assert main(["status", "--scripted", "--out", out]) == 0 and "cases:   0" in capsys.readouterr().out
