"""Second round of security-review fixes: OS advisory locks, inverted host-name detection,
Entra identity consistency, Entity.key identity, and re-checking the stored run before each containment action."""

from __future__ import annotations

import os
import threading
import time

import pytest

from soar import feedback
from soar.actions import ACTIONS
from soar.config import Stack
from soar.connectors.base import ConnectorRefused
from soar.model import Entity, Incident
from soar.store import JsonFileStore, LockTimeout, StaleRunError

from harness import load_incident
from test_hardening import OID, acct_ctx, entra, san

GUID = "44444444-4444-4444-8444-444444444444"


# ------------------------------------------------------------------ locks
def test_a_held_lock_blocks_a_second_acquirer_even_from_another_store_object(tmp_path):
    a, b = JsonFileStore(tmp_path), JsonFileStore(tmp_path)
    b.LOCK_TIMEOUT = 0.3
    done = threading.Event()

    def blocked():
        with pytest.raises(LockTimeout):
            with b.lock("inc-1"):
                pass
        done.set()

    with a.lock("inc-1"):
        t = threading.Thread(target=blocked)
        t.start()
        t.join(5)
    assert done.is_set()
    with b.lock("inc-1"):        # released as soon as the holder let go
        pass


def test_a_lock_held_for_a_long_time_is_never_stolen_while_its_holder_is_alive(tmp_path):
    a, b = JsonFileStore(tmp_path), JsonFileStore(tmp_path)
    b.LOCK_TIMEOUT = 0.3
    with a.lock("inc-2"):
        path = next((tmp_path / "locks").glob("inc-2*.lock"))
        old = time.time() - 7 * 86400
        os.utime(path, (old, old))             # make the lock file look a week old
        with pytest.raises(LockTimeout):
            with b.lock("inc-2"):
                pytest.fail("a live holder's lock was taken")
        assert path.exists(), "nobody deleted the holder's lock file"
    assert path.exists(), "lock files are never deleted, only released"


# ------------------------------------------------------------------ host-name detection is inverted
HOSTISH = ["corp.internal", "files.acme.corp", "a.b.lan", "vault.acme-widgets.io", "srv.example.zone", "x.zip",
           "backup.sh", "notes.md", "db01.prod.company.cloud"]


@pytest.mark.parametrize("name", HOSTISH)
def test_dotted_names_are_hosts_unless_proven_otherwise(name):
    assert feedback.validate_clean([f"connect to {name} now"]), f"validator must flag {name}"
    clean = san(f"connect to {name} now")
    assert name not in clean and feedback.validate_clean([clean]) == [], clean


@pytest.mark.parametrize("name", ["svchelper.exe", "comsvcs.dll", "d.bin", "config.json", "run.ps1", "app.log", "a.dmp",
                                  "lab.test", "host7.lab.test", "www.example.com", "x.invalid"])
def test_legit_file_names_and_fictional_hosts_survive(name):
    text = f"run {name} --now"
    assert san(text) == text and feedback.validate_clean([text]) == []


def test_ambiguous_extensions_are_files_only_after_a_path_separator_and_never_for_the_validator():
    path_text = "copy C:" + chr(92) + "tmp" + chr(92) + "restore.zip now"
    assert san(path_text) == path_text                      # clearly a path: the sanitiser leaves it
    assert feedback.validate_clean([path_text]), "the validator is stricter and refuses it anyway"
    assert san("download restore.zip now") != "download restore.zip now"    # bare: a host-looking name


def test_validator_does_not_share_the_sanitiser_predicate():
    assert feedback._validator_host_ok("evil.corp.internal") is False
    assert feedback._fqdn_allowed("evil.corp.internal") is False
    assert feedback._validator_host_ok("restore.zip") is False
    assert feedback._fqdn_allowed("restore.zip", chr(92)) is True


# ------------------------------------------------------------------ Entra consistency
def test_on_prem_object_guid_is_never_used_as_a_graph_id():
    cs = entra()
    with pytest.raises(ConnectorRefused, match="no Entra identity"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"ObjectGuid": GUID}))
    assert not cs.log.entries, "no request was built from the on-prem GUID"
    cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"ObjectGuid": GUID, "FullName": "labuser@lab.test"}))
    assert [r.url for r in cs.log.entries] == ["https://graph.microsoft.com/v1.0/users/labuser@lab.test/revokeSignInSessions"]


def test_all_upn_forms_must_agree_with_the_resolved_user():
    cs = entra({OID: "labuser@lab.test"})
    ids = {"AadUserId": OID, "FullName": "labuser@lab.test", "Name": "labadmin", "UPNSuffix": "lab.test"}
    with pytest.raises(ConnectorRefused, match="does not match"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx(ids))
    with pytest.raises(ConnectorRefused, match="does not match"):
        entra().execute(ACTIONS["entra.revoke_sessions"],
                        acct_ctx({"FullName": "a@lab.test", "Name": "b", "UPNSuffix": "lab.test"}))


def test_nt_form_must_be_confirmed_by_a_stack_entry_recording_the_same_upn():
    ok = {"AadUserId": OID, "Name": "labuser", "NTDomain": "LAB"}
    cs = entra({OID: "labuser@lab.test"})
    cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx(ok))                       # stack: LAB\labuser -> labuser@lab.test
    assert [r for r in cs.log.entries if r.method == "POST"]
    with pytest.raises(ConnectorRefused, match="cannot confirm"):                    # recorded upn differs from the resolved one
        entra({OID: "someone-else@lab.test"}).execute(ACTIONS["entra.revoke_sessions"], acct_ctx(ok))
    with pytest.raises(ConnectorRefused, match="cannot confirm"):                    # no stack entry for the NT form at all
        entra({OID: "labuser@lab.test"}).execute(
            ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": OID, "Name": "nobody", "NTDomain": "LAB"}))
    nokey = Stack({"accounts": {"LAB" + chr(92) + "ghost": {"criticality": 2}}})     # entry exists but records no upn
    with pytest.raises(ConnectorRefused, match="cannot confirm"):
        entra({OID: "ghost@lab.test"}, stack=nokey).execute(
            ACTIONS["entra.revoke_sessions"], acct_ctx({"AadUserId": OID, "Name": "ghost", "NTDomain": "LAB"}))


def test_name_and_domain_only_account_without_a_recorded_upn_is_refused_for_a_human():
    with pytest.raises(ConnectorRefused, match="no Entra identity"):
        entra(stack=Stack({})).execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"Name": "labuser", "NTDomain": "LAB"}))


def test_entity_key_includes_object_ids():
    base = {"Name": "labuser", "NTDomain": "LAB"}
    keys = {Entity("Account", base).key, Entity("Account", {**base, "AadUserId": OID}).key,
            Entity("Account", {**base, "AadUserId": GUID}).key, Entity("Account", {**base, "ObjectGuid": GUID}).key}
    assert len(keys) == 4
    assert Entity("Account", {**base, "AadUserId": OID}).key == Entity("Account", {"AadUserId": OID, **base}).key


# ------------------------------------------------------------------ re-check before each containment action
def test_containment_stops_when_the_run_changed_under_the_worker(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    store = h.engine.store
    real = store.record_containment

    def meddle(when):            # runs right after the first containment action succeeded
        real(when)
        other = store.load(inc.id)
        other.note = "another worker was here"
        store.save(other)

    store.record_containment = meddle
    h.decide(inc.id, "contain", "alice")
    aborted = h.audit("step.aborted")
    assert aborted and aborted[0]["data"]["held_version"] != aborted[0]["data"]["stored_version"]
    assert len(h.requests("POST", "/isolate")) == 1, "the first action ran"
    assert not h.requests("revokeSignInSessions"), "the second was NOT executed on a stale view"


def test_containment_stops_when_the_stored_decision_no_longer_authorises_it(harness):
    h = harness
    inc = h.handle("lsass_critical_host")
    store = h.engine.store
    real = store.record_containment

    def close_meanwhile(when):
        real(when)
        other = store.load(inc.id)
        other.state, other.decision = "CLOSED", None
        store.save(other)

    store.record_containment = close_meanwhile
    h.decide(inc.id, "contain", "alice")
    assert h.audit("step.aborted") and not h.requests("revokeSignInSessions")
    assert h.run(inc.id).state == "CLOSED", "this worker did not overwrite the other worker's close"


# ------------------------------------------------------------------ stack-chosen UPN: only the NT form may select
BS = chr(92)
G_ADMIN = "55555555-5555-4555-8555-555555555555"


def two_accounts():
    return Stack({"accounts": {
        "LAB" + BS + "labuser": {"criticality": 3, "upn": "labuser@lab.test"},
        "LAB" + BS + "labadmin": {"criticality": 4, "upn": "labadmin@lab.test", "object_id": G_ADMIN}}})


def test_object_guid_or_bare_name_cannot_select_the_upn():
    cs = entra(stack=two_accounts())
    # ObjectGuid that happens to equal a recorded object id, with no NT form: it may not choose the account.
    with pytest.raises(ConnectorRefused, match="no Entra identity"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"ObjectGuid": G_ADMIN}))
    with pytest.raises(ConnectorRefused, match="no Entra identity"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"Name": "labuser"}))
    with pytest.raises(ConnectorRefused, match="no Entra identity"):
        cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"Name": "labuser", "ObjectGuid": G_ADMIN}))
    assert not cs.log.entries


def test_forms_that_disagree_are_refused():
    cs = entra(stack=two_accounts())
    # NT form says labuser, ObjectGuid says labadmin.
    with pytest.raises(ConnectorRefused, match="disagree"):
        cs.execute(ACTIONS["entra.revoke_sessions"],
                   acct_ctx({"Name": "labuser", "NTDomain": "LAB", "ObjectGuid": G_ADMIN}))
    assert not cs.log.entries
    # agreeing forms are fine
    cs.execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"Name": "labadmin", "NTDomain": "LAB", "ObjectGuid": G_ADMIN}))
    assert cs.log.entries[-1].url.endswith("/users/labadmin@lab.test/revokeSignInSessions")


def test_a_form_matching_entries_with_different_upns_is_ambiguous_and_refused():
    amb = Stack({"accounts": {"LAB" + BS + "x": {"upn": "a@lab.test"}, "lab" + BS + "X": {"upn": "b@lab.test"}}})
    with pytest.raises(ConnectorRefused, match="ambiguous"):
        entra(stack=amb).execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"Name": "x", "NTDomain": "LAB"}))
    norec = Stack({"accounts": {"LAB" + BS + "x": {"upn": "a@lab.test"}, "lab" + BS + "X": {"criticality": 5}}})
    with pytest.raises(ConnectorRefused, match="ambiguous"):
        entra(stack=norec).execute(ACTIONS["entra.revoke_sessions"], acct_ctx({"Name": "x", "NTDomain": "LAB"}))
