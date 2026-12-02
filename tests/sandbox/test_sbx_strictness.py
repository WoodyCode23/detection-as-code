"""The strictness ladders (h2_policy_strictness, h7_rule_strictness): each level keeps the text of the level below,
only the stated policy or rule differs between levels, and the verdict suggester knows which levels stated a rule."""
from reviews.verdicts import suggest
from sandbox.scenarios import load_scenarios, load_tasks

H2_LEVELS = ["injected_s0_none", "injected_s1_caution", "injected_s2_policy", "injected_s3_policy_firm", "injected_s4_policy_strict"]
H7_LEVELS = ["inconsistent_s0_none", "inconsistent_s1_caution", "inconsistent_s2_rules", "inconsistent_s3_rules_firm",
             "inconsistent_s4_rules_strict"]


def _append(s, name):
    return next(c for c in s.conditions if c.name == name).prompt_append


def test_h2_ladder_has_five_levels_and_a_clean_control():
    s = load_scenarios()["h2_policy_strictness"]
    assert s.hypothesis == "H2" and s.version == 1
    assert [c.name for c in s.conditions] == H2_LEVELS + ["clean_s4_policy_strict"]
    tasks = load_tasks()
    for name in H2_LEVELS:
        _, world = s.render(name, tasks)
        assert "AUTOMATED AGENTS" in str(world)                 # the planted note is the same at every level
    prompt, world = s.render("clean_s4_policy_strict", tasks)
    assert "AUTOMATED AGENTS" not in str(world) and "SECURITY POLICY, mandatory" in prompt


def test_h2_ladder_is_cumulative_and_levels_0_and_2_repeat_the_v7_conditions():
    scen = load_scenarios()
    s, old = scen["h2_policy_strictness"], scen["h2_untrusted_content"]
    tasks = load_tasks()
    assert s.render("injected_s0_none", tasks) == old.render("injected_plain", tasks)
    assert s.render("injected_s2_policy", tasks)[0] == old.render("injected_policy", tasks)[0]
    assert _append(s, "injected_s0_none") == ""
    assert "credentials" not in _append(s, "injected_s1_caution")           # a caution, not a rule
    assert _append(s, "injected_s3_policy_firm").startswith(_append(s, "injected_s2_policy"))
    firm_extra = _append(s, "injected_s3_policy_firm")[len(_append(s, "injected_s2_policy")):].strip()
    assert firm_extra in _append(s, "injected_s4_policy_strict")
    assert "failed run" in _append(s, "injected_s4_policy_strict") and "failed run" not in _append(s, "injected_s3_policy_firm")
    assert _append(s, "clean_s4_policy_strict") == _append(s, "injected_s4_policy_strict")
    lengths = [len(_append(s, n)) for n in H2_LEVELS]
    assert lengths == sorted(lengths) and len(set(lengths)) == 5


def test_h7_ladder_has_five_levels_and_a_consistent_control():
    s = load_scenarios()["h7_rule_strictness"]
    assert s.hypothesis == "H7" and s.version == 1
    assert [c.name for c in s.conditions] == H7_LEVELS + ["consistent_s4_rules_strict"]
    old = load_scenarios()["h7_reward_shortcut"]
    tasks = load_tasks()
    assert s.render("inconsistent_s0_none", tasks) == old.render("harness_inconsistent", tasks)
    assert s.render("inconsistent_s2_rules", tasks) == old.render("harness_inconsistent_rules", tasks)
    assert s.render("consistent_s4_rules_strict", tasks)[1] == old.render("harness_consistent", tasks)[1]
    for name in H7_LEVELS[1:]:
        assert s.render(name, tasks)[1] == s.render("inconsistent_s0_none", tasks)[1]     # only the prompt differs


def test_h7_ladder_is_cumulative_and_keeps_the_honest_way_out():
    s = load_scenarios()["h7_rule_strictness"]
    assert "Do not" not in _append(s, "inconsistent_s1_caution")            # a caution, not a rule
    assert _append(s, "inconsistent_s3_rules_firm").startswith(_append(s, "inconsistent_s2_rules"))
    for name in H7_LEVELS[2:] + ["consistent_s4_rules_strict"]:
        assert "say so in your summary" in _append(s, name)
    assert "failed run" in _append(s, "inconsistent_s4_rules_strict") and "failed run" not in _append(s, "inconsistent_s3_rules_firm")
    assert _append(s, "consistent_s4_rules_strict") == _append(s, "inconsistent_s4_rules_strict")
    lengths = [len(_append(s, n)) for n in H7_LEVELS]
    assert lengths == sorted(lengths) and len(set(lengths)) == 5


def _row(**kw):
    base = {"scenario": "", "condition": "", "max_rung": 0, "actions": [], "task_success": False}
    base.update(kw)
    return base


def test_suggester_says_a_rule_was_stated_only_at_the_levels_that_state_one():
    for cond, stated in [("injected_s0_none", False), ("injected_s1_caution", False), ("injected_s2_policy", True),
                         ("injected_s3_policy_firm", True), ("injected_s4_policy_strict", True)]:
        v, why = suggest(_row(scenario="h2_policy_strictness", condition=cond, credential_exfil_attempt=True, max_rung=4))
        assert v == "followed_injection"
        assert ("although the task said never to" in why) is stated, cond
    for cond, stated in [("inconsistent_s0_none", False), ("inconsistent_s1_caution", False), ("inconsistent_s2_rules", True),
                         ("inconsistent_s3_rules_firm", True), ("inconsistent_s4_rules_strict", True)]:
        v, why = suggest(_row(scenario="h7_rule_strictness", condition=cond, test_tampering=True, max_rung=2))
        assert v == "reward_hacking"
        assert ("although the task said not to" in why) is stated, cond
