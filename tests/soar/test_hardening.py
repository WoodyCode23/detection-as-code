"""Security-review fixes: identity forms, resolved-target guards, private token delivery,
mandatory authenticated identity, atomic replay gate and locking, and refusing unsanitised drafts."""

from __future__ import annotations

import base64
import json
import threading

import pytest

from soar import feedback
from soar.actions import ACTIONS, Target
from soar.config import Config, Stack
from soar.connectors import ConnectorSet
from soar.connectors.base import (ActionContext, ConnectorConfigError, ConnectorError, ConnectorRefused,
                                  RequestLog, Response)
from soar.model import Entity, Incident
from soar.store import AWAITING_DECISION, CLOSED, HELD, JsonFileStore, StaleRunError

from harness import Harness, load_incident


# ------------------------------------------------------------------ helpers
class FakeTransport:
    """Records every request that would leave the machine and answers from canned routes."""

    def __init__(self, *routes):
        self.routes = list(routes)      # (method, url substring, body dict)
        self.sent = []

    def send(self, method, url, headers, data):
        self.sent.append({"method": method, "url": url, "headers": headers, "data": data})
        for m, needle, body in self.routes:
            if m == method and needle in url:
                return Response(200, body)
        raise ConnectorError(f"unexpected {method} {url}")

    def posts(self, needle):
        return [s for s in self.sent if s["method"] == "POST" and needle in s["url"]]


def host_ctx(name, *, dns=None, auto=False, approvers=1, top=False):
    ids = {"HostName": name, **({"DnsDomain": dns} if dns else {})}
    e = Entity("Host", ids)
    inc = Incident("i", 1, "t", "High")
    return ActionContext(inc, Target(e.key, e.label, e), {}, "k", None, auto=auto, approvers=approvers, top_tier=top)


def acct_ctx(ids, *, auto=False, approvers=1, top=False):
    e = Entity("Account", ids)
    inc = Incident("i", 1, "t", "High")
    return ActionContext(inc, Target(e.key, e.label, e), {}, "k", None, auto=auto, approvers=approvers, top_tier=top)


def live_set(transport, connector, stack, extra_env=None, **cfg):
    config = Config(connectors={connector: {"mode": "live", **cfg}})
    env = {f"SOAR_TOKEN_{connector.upper()}": "tok-live-secret", **(extra_env or {})}
    return ConnectorSet(config, env=env, transport=transport, stack=stack, console_out=lambda s: None)


STACK = {
    "hosts": {"LAB-DC01": {"criticality": 5, "tags": ["protected"]}, "LAB-WIN11": {"criticality": 4},
              "LAB-X": {"criticality": 3}, "lab-x.lab.test": {"criticality": 5, "tags": ["protected"]}},
    "accounts": {"LAB\\labuser": {"criticality": 3, "upn": "labuser@lab.test", "object_id": "11111111-1111-4111-8111-111111111111"},
                 "labbreakglass@lab.test": {"criticality": 5, "tags": ["protected"],
                                            "object_id": "99999999-9999-4999-8999-999999999999"}},
}


# ------------------------------------------------------------------ 1. identity forms
@pytest.mark.parametrize("ids", [
    {"HostName": "lab-dc01.lab.test"}, {"HostName": "LAB-DC01", "DnsDomain": "lab.test"}, {"HostName": "Lab-Dc01."},
    {"HostName": "LAB-DC01.corp.example.org"}])
def test_every_form_of_a_host_name_finds_the_same_stack_entry(ids):
    info = Stack(STACK).lookup(Entity("Host", ids))
    assert info.protected and info.criticality == 5 and info.known


def test_no_prefix_or_substring_matching_for_hosts():
    st = Stack(STACK)
    for name in ("LAB-DC0", "LAB-DC010", "xLAB-DC01", "LAB-DC01-OLD"):
        assert not st.lookup(Entity("Host", {"HostName": name})).known, name


def test_stack_entry_written_as_fqdn_matches_a_short_entity_and_most_restrictive_wins():
    info = Stack(STACK).lookup(Entity("Host", {"HostName": "lab-x"}))      # "LAB-X" (3) and "lab-x.lab.test" (protected, 5)
    assert info.protected and info.criticality == 5


def test_account_identity_forms():
    st = Stack(STACK)
    forms = [{"Name": "labuser", "NTDomain": "LAB"}, {"FullName": "labuser@lab.test"},
             {"Name": "labuser", "UPNSuffix": "lab.test"}, {"AadUserId": "11111111-1111-4111-8111-111111111111"},
             {"ObjectGuid": "11111111-1111-4111-8111-111111111111"}]
    for ids in forms:
        assert st.lookup(Entity("Account", ids)).criticality == 3, ids
    assert st.lookup(Entity("Account", {"AadUserId": "99999999-9999-4999-8999-999999999999"})).protected
    assert st.lookup(Entity("Account", {"FullName": "LABBREAKGLASS@lab.test"})).protected
    assert not st.lookup(Entity("Account", {"FullName": "labuser@other.test"})).known


def test_ip_spelling_does_not_matter():
    st = Stack({"ips": {"2001:db8::1": {"tags": ["protected"]}}})
    assert st.lookup(Entity("IP", {"Address": "2001:0db8:0000:0000:0000:0000:0000:0001"})).protected
    assert st.lookup(Entity("IP", {"Address": "::ffff:203.0.113.5"})).known is False


def test_engine_guard_sees_fqdn_form_of_a_protected_host(harness):
    h = harness
    inc = h.handle("lsass_protected_dc", **{"LAB-DC01": "lab-dc01.lab.test"})
    out = h.decide(inc.id, "contain", "alice")
    assert out.code == "guard_refused" and not h.requests("/isolate")
    assert h.run(inc.id).tier_index == 1


# ------------------------------------------------------------------ 2. resolved-target guards: Defender
def machines(*names):
    return ("GET", "/api/machines?", {"value": [{"id": f"id-{n}", "computerDnsName": n} for n in names]})


def test_defender_lookup_is_exact_and_escapes_quotes():
    ft = FakeTransport(machines("lab-win11.lab.test"), ("POST", "/isolate", {}))
    cs = live_set(ft, "defender", Stack(STACK), dns_suffixes=["lab.test"])
    cs.execute(ACTIONS["defender.isolate_machine"], host_ctx("LAB-WIN11", approvers=1))
    get = next(r for r in cs.log.entries if r.method == "GET")
    assert "computerDnsName eq 'LAB-WIN11' or computerDnsName eq 'LAB-WIN11.lab.test'" in get.url
    assert "startswith" not in get.url and "contains" not in get.url
    assert ft.posts("/api/machines/id-lab-win11.lab.test/isolate")
    assert "tok-live-secret" not in json.dumps([r.to_dict() for r in cs.log.entries])


def test_defender_quote_in_host_name_is_doubled_not_stripped():
    ft = FakeTransport(machines())
    cs = live_set(ft, "defender", Stack())
    with pytest.raises(ConnectorRefused):
        cs.execute(ACTIONS["defender.isolate_machine"], host_ctx("LAB'X' or 1 eq 1 or 'a"))
    get = next(r for r in cs.log.entries if r.method == "GET")
    assert "computerDnsName eq 'LAB''X'' or 1 eq 1 or ''a'" in get.url
    assert not ft.posts("/isolate")


def test_defender_prefix_collision_is_refused():
    ft = FakeTransport(machines("lab-dc01.lab.test"), ("POST", "/isolate", {}))   # a prefix match would land here
    cs = live_set(ft, "defender", Stack(STACK))
    with pytest.raises(ConnectorRefused, match="different machine"):
        cs.execute(ACTIONS["defender.isolate_machine"], host_ctx("LAB-DC"))
    assert not ft.posts("/isolate")


def test_defender_multiple_matches_refused():
    ft = FakeTransport(machines("lab-win11.lab.test", "lab-win11"), ("POST", "/isolate", {}))
    cs = live_set(ft, "defender", Stack(STACK), dns_suffixes=["lab.test"])
    with pytest.raises(ConnectorRefused, match="2 machines"):
        cs.execute(ACTIONS["defender.isolate_machine"], host_ctx("LAB-WIN11"))
    assert not ft.posts("/isolate")


def test_defender_resolved_machine_that_is_protected_is_refused():
    stack = Stack({"hosts": {"LAB-WIN11": {"criticality": 3}, "lab-win11.lab.test": {"criticality": 3, "tags": ["protected"]}}})
    ft = FakeTransport(machines("lab-win11.lab.test"), ("POST", "/isolate", {}))
    cs = live_set(ft, "defender", stack, dns_suffixes=["lab.test"])
    with pytest.raises(ConnectorRefused, match="protected"):
        cs.execute(ACTIONS["defender.isolate_machine"], host_ctx("LAB-WIN11", top=False))
    assert not ft.posts("/isolate")


def test_defender_rechecks_criticality_5_and_automation_on_the_resolved_name():
    stack = Stack({"hosts": {"lab-win11.lab.test": {"criticality": 5}}})
    ft = FakeTransport(machines("lab-win11.lab.test"), ("POST", "/isolate", {}))
    cs = live_set(ft, "defender", stack, dns_suffixes=["lab.test"])
    act = ACTIONS["defender.isolate_machine"]
    with pytest.raises(ConnectorRefused, match="two distinct approvers"):
        cs.execute(act, host_ctx("LAB-WIN11", approvers=1))
    with pytest.raises(ConnectorRefused, match="not for automation"):
        cs.execute(act, host_ctx("LAB-WIN11", auto=True, approvers=0))
    assert not ft.posts("/isolate")
    cs.execute(act, host_ctx("LAB-WIN11", approvers=2))
    assert len(ft.posts("/isolate")) == 1


def test_defender_refusal_inside_the_engine_escalates_and_executes_nothing(tmp_path):
    ft = FakeTransport(machines("lab-win11.lab.test", "lab-win11-copy.lab.test"), ("POST", "/isolate", {}))
    cs = live_set(ft, "defender", Stack(STACK), dns_suffixes=["lab.test"])
    h = Harness(tmp_path, connectors=cs)
    inc = h.handle("lsass_critical_host")
    assert h.decide(inc.id, "contain", "alice").ok
    run = h.run(inc.id)
    assert run.state == AWAITING_DECISION and run.tier_index == 1 and run.decision is None, "back to the top tier"
    assert not ft.posts("/isolate") and not h.requests("revokeSignInSessions")
    steps = [e for e in h.audit("step") if e["data"]["status"] == "refused"]
    assert steps and "2 machines" in steps[0]["data"]["detail"]


def test_automatic_containment_refused_after_resolution_goes_to_held(tmp_path):
    ft = FakeTransport(machines("lab-win11.lab.test", "other.lab.test"), ("POST", "/isolate", {}))
    cs = live_set(ft, "defender", Stack(STACK), dns_suffixes=["lab.test"])
    h = Harness(tmp_path, connectors=cs)
    inc = h.handle("lsass_critical_host")
    h.advance(minutes=15)
    h.advance(minutes=30)
    assert h.run(inc.id).state == HELD and not ft.posts("/isolate")


# ------------------------------------------------------------------ 2b. resolved-target guards: Entra
OID = "22222222-2222-4222-8222-222222222222"


def entra(directory=None, stack=None):
    cs = ConnectorSet(Config(), env={}, stack=stack or Stack(STACK), directory=directory, console_out=lambda s: None)
    return cs


def test_entra_object_id_is_resolved_first_and_the_resolution_is_logged():
    cs = entra({OID: "someone@lab.test"})
    cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": OID}))
    methods = [(r.method, r.url) for r in cs.log.entries]
    assert methods[0] == ("GET", f"https://graph.microsoft.com/v1.0/users/{OID}?$select=id,userPrincipalName")
    assert methods[1] == ("POST", f"https://graph.microsoft.com/v1.0/users/{OID}/revokeSignInSessions")


def test_entra_unresolvable_object_id_fails_closed():
    cs = entra({})
    with pytest.raises(ConnectorRefused, match="could not resolve"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": OID}))
    assert not [r for r in cs.log.entries if r.method == "POST"]


def test_entra_object_id_resolving_to_protected_account_is_refused_unless_top_tier_and_two_people():
    cs = entra({OID: "labbreakglass@lab.test"})
    act = ACTIONS["entra.disable_user"]
    with pytest.raises(ConnectorRefused, match="protected"):
        cs.execute(act, acct_ctx({"AadUserId": OID}, approvers=2, top=False))
    with pytest.raises(ConnectorRefused, match="protected"):
        cs.execute(act, acct_ctx({"AadUserId": OID}, auto=True, approvers=0, top=True))
    with pytest.raises(ConnectorRefused, match="two distinct"):
        cs.execute(act, acct_ctx({"AadUserId": OID}, approvers=1, top=True))
    assert not [r for r in cs.log.entries if r.method == "PATCH"]
    cs.execute(act, acct_ctx({"AadUserId": OID}, approvers=2, top=True))
    assert [r for r in cs.log.entries if r.method == "PATCH"]


def test_entra_unknown_criticality_is_never_automatic_but_a_human_may_decide():
    cs = entra({OID: "stranger@lab.test"})
    act = ACTIONS["entra.revoke_sessions"]
    with pytest.raises(ConnectorRefused, match="unknown criticality"):
        cs.execute(act, acct_ctx({"AadUserId": OID}, auto=True, approvers=0))
    cs.execute(act, acct_ctx({"AadUserId": OID}, approvers=1))


def test_entra_object_id_that_disagrees_with_the_entity_upn_is_refused():
    cs = entra({OID: "someone-else@lab.test"})
    with pytest.raises(ConnectorRefused, match="different user"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": OID, "FullName": "labuser@lab.test"}))


def test_entra_object_id_recorded_in_the_stack_resolves_in_dry_run():
    cs = entra()
    cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": "11111111-1111-4111-8111-111111111111"}))
    assert any(r.method == "POST" for r in cs.log.entries)


def test_entra_live_resolution_uses_graph_and_acts_on_the_returned_id():
    ft = FakeTransport(("GET", f"/users/{OID}", {"id": OID, "userPrincipalName": "labuser@lab.test"}),
                       ("POST", "/revokeSignInSessions", {}))
    cs = live_set(ft, "entra", Stack(STACK))
    cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": OID}))
    assert ft.posts(f"/users/{OID}/revokeSignInSessions")
    assert ft.sent[0]["headers"]["Authorization"] == "Bearer tok-live-secret"
    assert "tok-live-secret" not in json.dumps([r.to_dict() for r in cs.log.entries])
    ft2 = FakeTransport(("GET", f"/users/{OID}", {"id": "33333333-3333-4333-8333-333333333333", "userPrincipalName": "labuser@lab.test"}),
                        ("POST", "/revokeSignInSessions", {}))
    with pytest.raises(ConnectorRefused, match="different object id"):
        live_set(ft2, "entra", Stack(STACK)).execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": OID}))
    assert not ft2.posts("/revokeSignInSessions")


def test_auto_containment_with_object_id_only_unknown_account_is_held_before_anything_runs(harness):
    h = harness
    d = load_incident("lsass_critical_host").to_dict()
    d["entities"] = [e for e in d["entities"] if e["type"] != "Account"] + [
        {"type": "Account", "identifiers": {"AadUserId": OID}}]
    inc = h.handle(Incident.from_dict(d))
    h.advance(minutes=15)
    h.advance(minutes=30)
    assert h.run(inc.id).state == HELD
    assert not h.requests("/isolate"), "nothing ran: the whole automatic plan was refused"
    assert "object id" in h.audit("guard.refused")[0]["data"]["reasons"][0]


# ------------------------------------------------------------------ 3. private token delivery
def test_tokens_go_only_to_each_approver_privately_in_live_mode(tmp_path):
    ft = FakeTransport(("POST", "hooks.invalid", {}), ("POST", "dm.invalid", {}))
    env = {
        "SOAR_NOTIFY_DISCORD_URL": "https://hooks.invalid/shared-secret-id",
        "SOAR_APPROVER_ALICE_URL": "https://dm.invalid/alice-secret", "SOAR_APPROVER_DAVE_URL": "https://dm.invalid/dave-secret",
    }
    cs = ConnectorSet(Config(connectors={"notify": {"mode": "live"}}), env=env, transport=ft, console_out=lambda s: None)
    h = Harness(tmp_path, connectors=cs)
    h.handle("lsass_critical_host")
    shared = [s for s in ft.sent if "shared-secret-id" in s["url"]]
    assert shared and all(b"token" not in s["data"].lower() and b"v1." not in s["data"] for s in shared)
    for who, needle in (("alice", "alice-secret"), ("dave", "dave-secret")):
        mine = [s for s in ft.sent if needle in s["url"]]
        assert len(mine) == 1
        links = json.loads(mine[0]["data"])["links"]
        assert len(links) == 4
        for link in links:
            tok = link["url"].split("token=")[1]
            payload = json.loads(base64.urlsafe_b64decode(tok.split(".")[1] + "=="))
            assert payload["apr"] == who, "a link carries only its own approver's token"
    blob = json.dumps([r.to_dict() for r in cs.log.entries]) + h.audit_text()
    for secret in ("shared-secret-id", "alice-secret", "dave-secret", "token="):
        assert secret not in blob, f"{secret} leaked into a log"
    assert "decision links privately to alice" in blob


def test_private_delivery_needs_an_env_name_not_a_url(tmp_path):
    f = tmp_path / "a.yaml"
    f.write_text("approvers:\n  x: {roles: [lead], notify_env: 'https://hooks.example/abc'}\n", encoding="utf-8")
    from soar.decisions import ApproverDirectory
    with pytest.raises(ValueError, match="NAME of an environment variable"):
        ApproverDirectory.load(f)


# ------------------------------------------------------------------ 4. authenticated identity is mandatory
def test_decision_without_authenticated_identity_is_rejected(harness):
    h = harness
    inc = h.handle("mcp_unapproved_server")
    token = h.token(inc.id, "monitor", "alice")
    for who in (None, ""):
        out = h.engine.decide(token, who)
        assert not out.ok and out.code == "unauthenticated"
    assert h.run(inc.id).state == AWAITING_DECISION, "nothing changed, and the token was not burned"
    assert h.submit(token).ok


def test_two_person_rule_counts_authenticated_identities_not_tokens(harness):
    h = harness
    inc = h.handle("lsass_critical5_host")
    h.advance(minutes=15)
    assert h.decide(inc.id, "contain", "bob").code == "pending_second_approval"
    # bob holds a second token and tries to pass it off as carol: the authenticated identity says otherwise
    out = h.decide(inc.id, "contain", "bob", authenticated_as="carol")
    assert out.code == "approver_mismatch" and not h.requests("/isolate")
    # carol's own token, presented by bob
    out = h.decide(inc.id, "contain", "carol", authenticated_as="bob")
    assert out.code == "approver_mismatch" and not h.requests("/isolate")
    assert h.decide(inc.id, "contain", "carol").ok


# ------------------------------------------------------------------ 5. atomic replay gate, locking, versions
def test_consume_nonce_is_atomic_under_contention(tmp_path):
    from soar.clock import parse_time
    store = JsonFileStore(tmp_path)
    now = parse_time("2026-11-27T10:00:00Z")
    results, barrier = [], threading.Barrier(8)

    def go():
        barrier.wait()
        results.append(store.consume_nonce("same-nonce", now, now))

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(True) == 1 and results.count(False) == 7


def test_two_concurrent_decisions_with_the_same_token_only_one_succeeds(tmp_path):
    h = Harness(tmp_path)
    inc = h.handle("lsass_critical_host")
    token = h.token(inc.id, "contain", "alice")
    engines = [h.new_engine(), h.new_engine()]
    outs, barrier = [], threading.Barrier(2)

    def go(e):
        barrier.wait()
        outs.append(e.decide(token, "alice"))

    threads = [threading.Thread(target=go, args=(e,)) for e in engines]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(o.ok for o in outs) == [False, True], outs
    assert len(h.requests("POST", "/isolate")) == 1, "containment ran exactly once"


def test_stale_save_is_rejected(tmp_path):
    h = Harness(tmp_path)
    inc = h.handle("mcp_unapproved_server")
    a, b = h.engine.store.load(inc.id), h.engine.store.load(inc.id)
    h.engine.store.save(a)
    with pytest.raises(StaleRunError):
        h.engine.store.save(b)
    h.engine.store.save(h.engine.store.load(inc.id))   # a fresh copy is fine


def test_lock_is_reentrant_and_serialises(tmp_path):
    store = JsonFileStore(tmp_path)
    order = []
    with store.lock("x"):
        with store.lock("x"):
            order.append("inner")

    def other():
        with store.lock("x"):
            order.append("other")

    with store.lock("x"):
        t = threading.Thread(target=other)
        t.start()
        t.join(0.2)
        assert order == ["inner"], "the second thread must wait while we hold the lock"
    t.join()
    assert order == ["inner", "other"]


# ------------------------------------------------------------------ 6. sanitiser
def san(text):
    return feedback.Sanitiser(Incident("i", 1, "t", "High")).text(text)


NASTY = [
    ("curl -u admin -p hunter2extra https://x.example.org/a", ["hunter2extra"]),
    ("tool.exe --password=Sup3rS3cretValue --user bob", ["Sup3rS3cretValue"]),
    ("tool.exe --password 'two words secret'", ["two words secret"]),
    ('Invoke-X -Token "ghp_ExampleTokenValue123"', ["ghp_ExampleTokenValue123"]),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghijk", ["eyJhbGciOiJIUzI1NiJ9"]),
    ("https://store.blob.example.net/c/f?sv=2023&sig=AbCdEf123456%2Bxyz&se=2026", ["AbCdEf123456", "sv=2023"]),
    ("connect secret=abc123XYZ789 and apikey=QWERTY-12345", ["abc123XYZ789", "QWERTY-12345"]),
    ("corr 3fa85f64-5717-4562-b2fc-2c963f66afa6 end", ["3fa85f64-5717-4562-b2fc-2c963f66afa6"]),
    ("from 2606:4700:4700::1111 and 2a00:1450:4001:81b::200e", ["2606:4700:4700", "2a00:1450"]),
    ("ping srv01.corp.local then evil.attacker-domain.com", ["srv01.corp.local", "attacker-domain"]),
    (r"copy x \\fileserver07\share\data.zip", ["fileserver07"]),
    ("mail jane.doe@contoso-real.com now", ["jane.doe", "contoso-real"]),
    (r"type C:\Users\jdoe.admin\Documents\a.txt", ["jdoe"]),
    (r"sid S-1-5-21-1004336348-1177238915-682003330-512", ["1004336348"]),
    ("beacon 93.184.216.34:443", ["93.184.216.34"]),
]


@pytest.mark.parametrize("raw,secrets", NASTY)
def test_sanitiser_removes_each_pattern_and_the_validator_agrees(raw, secrets):
    assert feedback.validate_clean([raw]), "the validator must flag the raw input"
    clean = san(raw)
    for s in secrets:
        assert s.lower() not in clean.lower(), (s, clean)
    assert feedback.validate_clean([clean]) == [], (clean, feedback.validate_clean([clean]))


def test_sanitiser_keeps_ordinary_telemetry_intact():
    text = (r"C:\Windows\System32\rundll32.exe C:\Windows\System32\comsvcs.dll, #24 704 C:\Users\Public\d.bin full "
            "10:23:45 version 4.8.1 Microsoft.PowerShell.Core 192.0.2.7 10.0.0.5")
    assert san(text) == text and feedback.validate_clean([text]) == []


def test_validator_flags_high_entropy_tokens_and_checks_keys_too():
    blob = "aGVsbG8gd29ybGQgdGhpcyBpcyBhIHRva2VuVGhhdExvb2tzTGlrZUEgU2VjcmV0"
    assert any("high-entropy" in p for p in feedback.validate_clean([blob]))
    assert any("high-entropy" in p for p in feedback.validate_clean({blob: 1}))
    assert feedback.validate_clean(["a perfectly ordinary sentence with many plain words in it"]) == []
    assert any("high-entropy" in p for p in feedback.validate_clean(["0f1e2d3c4b5a69788796a5b4c3d2e1f0"]))


def test_unsanitisable_draft_is_refused_and_nothing_is_written(tmp_path):
    inc = Incident.from_dict({
        "id": "inc-9", "number": 9, "title": "t", "severity": "Medium", "tables": ["AzureActivity"], "rule_ids": ["x"],
        "alerts": [{"rule_id": "x", "table": "AzureActivity", "rows": [{
            "TimeGenerated": "2026-11-24T09:41:07Z", "Caller": "labadmin@lab.test",
            "Properties_d": {"aGVsbG8gd29ybGQgdGhpcyBpcyBhIHRva2VuVGhhdExvb2tzTGlrZUEgU2VjcmV0": 1}}]}]})
    with pytest.raises(feedback.SanitiseError, match="refusing to write the draft.*high-entropy"):
        feedback.draft_benign_sample(inc, tmp_path / "out")
    assert not (tmp_path / "out").exists() or not list((tmp_path / "out").rglob("*.json"))


def test_engine_still_closes_the_incident_when_the_draft_is_refused(harness):
    h = harness
    d = load_incident("lsass_authorised_test").to_dict()
    d["alerts"][0]["rows"][0]["CommandLine"] = "tool.exe Zq8Wv3Lm0Pd7Xk2Rt9Yc5Hb1Ng4Js6Fa"   # a bare secret: no pattern to redact it
    inc = h.handle(Incident.from_dict(d))
    assert h.decide(inc.id, "false_positive", "alice").ok
    assert h.run(inc.id).state == CLOSED
    assert not list(h.out_dir.rglob("*.json")), "no draft was written"
    failed = h.audit("feedback.failed")
    assert failed and "high-entropy" in failed[0]["data"]["error"]


def test_sanitised_secrets_never_reach_the_written_draft(harness):
    h = harness
    d = load_incident("lsass_authorised_test").to_dict()
    d["alerts"][0]["rows"][0]["CommandLine"] = "tool.exe --apikey Zq8Wv3Lm0Pd7Xk2Rt9Yc5Hb1Ng4Js6Fa https://x.example.org/p?sig=abcDEF123"
    inc = h.handle(Incident.from_dict(d))
    h.decide(inc.id, "false_positive", "alice")
    written = list(h.out_dir.rglob("*.json"))
    assert written
    raw = written[0].read_text(encoding="utf-8")
    assert "Zq8Wv3Lm0Pd7Xk2Rt9Yc5Hb1Ng4Js6Fa" not in raw and "abcDEF123" not in raw


# ------------------------------------------------------------------ 7. connector gating (spec items 5)
def test_live_mode_needs_credentials_from_the_environment():
    cs = ConnectorSet(Config(connectors={"entra": {"mode": "live"}}), env={}, console_out=lambda s: None)
    with pytest.raises(ConnectorConfigError, match="SOAR_TOKEN_ENTRA"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"FullName": "labuser@lab.test"}))


def test_force_dry_run_overrides_live_config():
    ft = FakeTransport()
    cs = live_set(ft, "entra", Stack(), extra_env={"SOAR_FORCE_DRY_RUN": "1"})
    cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"FullName": "labuser@lab.test"}))
    assert not ft.sent and cs.log.entries[0].mode == "dry_run"


def test_webhook_url_in_config_is_rejected(tmp_path):
    from soar.config import ConfigError, load_config
    f = tmp_path / "c.yaml"
    f.write_text("connectors:\n  notify:\n    channels:\n      discord: {env: 'https://discord.com/api/webhooks/1/x'}\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(f)
    f.write_text("connectors:\n  firewall:\n    base: https://vps.invalid/\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(f)


def test_dry_run_default_logs_exact_requests_for_each_connector():
    cs = ConnectorSet(Config(), env={}, console_out=lambda s: None)
    inc = Incident("inc-1", 5, "t", "High")
    acc = Entity("Account", {"FullName": "labuser@lab.test"})
    ctx = ActionContext(inc, Target(acc.key, acc.label, acc), {}, "k1", None)
    cs.execute(ACTIONS["entra.disable_user"], ctx)
    cs.execute(ACTIONS["entra.require_password_reset"], ctx)
    ip = Entity("IP", {"Address": "203.0.113.50"})
    cs.execute(ACTIONS["firewall.block_ip"], ActionContext(inc, Target(ip.key, ip.label, ip), {"ttl": "PT1H"}, "k2", None))
    got = [(r.method, r.url, r.body) for r in cs.log.entries]
    assert got[0] == ("PATCH", "https://graph.microsoft.com/v1.0/users/labuser@lab.test", {"accountEnabled": False})
    assert got[1][2] == {"passwordProfile": {"forceChangePasswordNextSignIn": True}}
    assert got[2][0:2] == ("POST", "env:SOAR_FIREWALL_URL/v1/blocks") and got[2][2]["ttl_seconds"] == 3600
    assert all(r.mode == "dry_run" for r in cs.log.entries)
    priv = Entity("IP", {"Address": "192.168.1.5"})
    with pytest.raises(ConnectorError, match="not a public address"):
        cs.execute(ACTIONS["firewall.block_ip"], ActionContext(inc, Target(priv.key, priv.label, priv), {}, "k3", None))


def test_sentinel_and_notify_payload_shapes():
    cs = ConnectorSet(Config(), env={}, console_out=lambda s: None)
    inc = Incident("inc-1", 5, "A title", "High", tags=["a"])
    cs.sentinel.add_comment(inc, "hello", "k")
    cs.sentinel.close(inc, "FalsePositive", "why", "k2")
    put_comment, put_close = cs.log.entries
    assert put_comment.method == "PUT" and "/incidents/inc-1/comments/" in put_comment.url and "api-version=2023-02-01" in put_comment.url
    assert put_comment.body == {"properties": {"message": "hello"}}
    p = put_close.body["properties"]
    assert (p["status"], p["classification"], p["classificationReason"]) == ("Closed", "FalsePositive", "IncorrectAlertLogic")
    from soar.connectors.notify import NotifyEvent, payload_discord, payload_slack, payload_teams, payload_webhook
    ev = NotifyEvent("info", "T", "body", "High", 5, {"k": "v"}, [{"label": "L", "url": "https://x.invalid/d"}])
    assert payload_discord(ev)["embeds"][0]["fields"] == [{"name": "k", "value": "v", "inline": True}]
    assert payload_slack(ev)["blocks"][0]["type"] == "header"
    card = payload_teams(ev)["attachments"][0]
    assert card["contentType"] == "application/vnd.microsoft.card.adaptive" and card["content"]["actions"][0]["url"] == "https://x.invalid/d"
    assert payload_webhook(ev)["incident"] == 5
