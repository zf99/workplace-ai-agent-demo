"""The governance database: the audit hash chain and compare-and-set transitions."""

from __future__ import annotations

from seatops.store import Store, correlate


def make(tmp_path) -> Store:
    return Store(tmp_path / "seatops.db")


def test_the_audit_chain_verifies_and_reports_its_head(tmp_path):
    store = make(tmp_path)
    assert store.verify_audit() == {"ok": True, "entries": 0, "broken_at": None, "head": "0" * 64}
    for n in range(5):
        store.audit("human:E1025", "test.event", {"n": n})
    result = store.verify_audit()
    assert result["ok"] and result["entries"] == 5
    assert result["head"] == store.audit_entries()[-1]["hash"]


def test_editing_an_entry_breaks_the_chain_at_that_entry(tmp_path):
    store = make(tmp_path)
    for n in range(5):
        store.audit("human:E1025", "changeset.approved", {"n": n})
    store.db.execute("UPDATE audit_log SET actor = 'human:E1002' WHERE id = 3")
    assert store.verify_audit() == {"ok": False, "entries": 2, "broken_at": 3}


def test_editing_a_payload_breaks_the_chain(tmp_path):
    store = make(tmp_path)
    store.audit("agent:x", "changeset.proposed", {"moves": 1})
    store.audit("agent:x", "changeset.proposed", {"moves": 2})
    store.db.execute("UPDATE audit_log SET payload = '{\"moves\":99}' WHERE id = 1")
    assert store.verify_audit()["broken_at"] == 1


def test_deleting_an_entry_breaks_the_chain_at_the_next_one(tmp_path):
    store = make(tmp_path)
    for n in range(4):
        store.audit("system:executor", "changeset.step_applied", {"n": n})
    store.db.execute("DELETE FROM audit_log WHERE id = 2")
    assert store.verify_audit() == {"ok": False, "entries": 1, "broken_at": 3}


def test_secret_looking_values_never_reach_the_log(tmp_path):
    store = make(tmp_path)
    store.audit("system:connector", "vendor.request", {
        "headers": {"Authorization": "Bearer abc", "Idempotency-Key": "CS-0001:0"},
        "body": [{"client_secret": "hunter2", "seat_id": "F1-A-01"}]})
    payload = store.audit_entries()[0]["payload"]
    assert payload["headers"] == {"Authorization": "[redacted]", "Idempotency-Key": "CS-0001:0"}
    assert payload["body"] == [{"client_secret": "[redacted]", "seat_id": "F1-A-01"}]


def test_correlation_ids_follow_the_call_stack_and_can_be_overridden(tmp_path):
    store = make(tmp_path)
    with correlate(run_id="RUN-0001"):
        store.audit("a", "outer")
        with correlate(change_set_id="CS-0001"):
            store.audit("a", "inner")
            store.audit("a", "explicit", change_set_id="CS-0002")
        store.audit("a", "outer_again")
    store.audit("a", "outside")
    assert [(e["action"], e["run_id"], e["change_set_id"]) for e in store.audit_entries()] == [
        ("outer", "RUN-0001", None), ("inner", "RUN-0001", "CS-0001"),
        ("explicit", "RUN-0001", "CS-0002"), ("outer_again", "RUN-0001", None),
        ("outside", None, None)]
    assert [e["action"] for e in store.audit_entries(change_set_id="CS-0001")] == ["inner"]


def _change_set(store: Store) -> str:
    return store.create_change_set(
        steps=[{"idx": 0, "employee_id": "E1002", "from_seat": "F1-A-02", "to_seat": "F3-B-04",
                "expected_version": 1}],
        run_id=None, requester_id="E1002", proposed_by="agent:test", status="pending_approval",
        summary="s", rationale="r", moves=[], plan_hash="h", risk={})


def test_a_status_transition_is_compare_and_set(tmp_path):
    store = make(tmp_path)
    cs_id = _change_set(store)
    assert cs_id == "CS-0001"
    assert store.transition(cs_id, ("pending_approval",), "approved") is True
    # A second actor that still believes the change set is pending loses.
    assert store.transition(cs_id, ("pending_approval",), "rejected") is False
    assert store.get_change_set(cs_id)["status"] == "approved"


def test_a_failed_transaction_leaves_nothing_behind(tmp_path):
    store = make(tmp_path)
    cs_id = _change_set(store)
    try:
        with store.tx():
            store.transition(cs_id, ("pending_approval",), "approved")
            store.add_approval(change_set_id=cs_id, decision="approved", actor_id="E1025",
                               comment="", plan_hash="h")
            raise RuntimeError("crash between the two writes")
    except RuntimeError:
        pass
    cs = store.get_change_set(cs_id)
    assert cs["status"] == "pending_approval" and cs["approvals"] == []
