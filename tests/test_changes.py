"""The change-set service end to end against the simulated vendor.

Failure paths (outages, lost responses, drift, races) are covered scenario by
scenario in the safety eval suite, which `test_evals.py` runs. These tests pin
down the rules around them.
"""

from __future__ import annotations

import pytest
from helpers import (
    DESIGN_TO_F3B,
    SWAP,
    approve,
    other_system_moves,
    planned,
    seatops_writes,
    stage,
)

from seatops.changes import ChangeError, NotAllowed, RollbackBlocked, StalePlan, UnknownChangeSet
from seatops.vendor import Chaos


async def test_proposing_stages_a_plan_and_changes_no_seat(ctx):
    baseline = ctx.vendor.snapshot()
    cs = await stage(ctx, DESIGN_TO_F3B)

    assert cs["status"] == "pending_approval" and cs["approvals"] == []
    assert [s["status"] for s in cs["steps"]] == ["pending"] * 5
    assert cs["risk"]["level"] == "medium"
    assert ctx.vendor.snapshot() == baseline and ctx.vendor.write_log() == []


async def test_an_invalid_proposal_stages_nothing_and_explains_itself(ctx):
    result = await ctx.changes.propose(
        moves=[{"employee_id": "E1002", "to_seat_id": "F2-L-03"},   # no clearance
               {"employee_id": "E1011", "to_seat_id": "F1-A-04"}],  # needs an accessible seat
        summary="s", rationale="r", requester_id="E1003", proposed_by="agent:test")

    assert result["ok"] is False
    assert sorted(e["code"] for e in result["errors"]) == ["needs_accessible_seat", "restricted_zone"]
    assert ctx.store.list_change_sets() == []
    assert [e["action"] for e in ctx.store.audit_entries()] == ["changeset.proposal_rejected"]


async def test_a_new_proposal_in_the_same_run_supersedes_the_previous_one(ctx):
    first = await stage(ctx, [("E1002", "F3-B-04")], requester="E1002", run_id="RUN-0001")
    second = await stage(ctx, [("E1002", "F3-B-05")], requester="E1002", run_id="RUN-0001")

    assert ctx.changes.get(first["id"])["status"] == "superseded"
    assert ctx.changes.get(second["id"])["status"] == "pending_approval"
    with pytest.raises(ChangeError):
        await approve(ctx, first)


async def test_only_an_approver_who_is_not_the_requester_can_approve(ctx):
    cs = await stage(ctx, [("E1028", "F1-B-04")], requester="E1025")  # Dana is an approver

    with pytest.raises(NotAllowed, match="approver role"):
        await approve(ctx, cs, approver="E1007")
    with pytest.raises(NotAllowed, match="Separation of duties"):
        await approve(ctx, cs, approver="E1025")
    assert (await approve(ctx, cs, approver="E1026"))["status"] == "approved"


async def test_an_approval_is_bound_to_the_plan_that_was_reviewed(ctx):
    cs = await stage(ctx, SWAP, requester="E1003")
    with pytest.raises(StalePlan):
        await ctx.changes.approve(cs["id"], approver_id="E1025", plan_hash="f" * 64)
    assert ctx.changes.get(cs["id"])["status"] == "pending_approval"


async def test_apply_refuses_without_an_approval_and_puts_the_refusal_on_record(ctx):
    cs = await stage(ctx, SWAP, requester="E1003")
    with pytest.raises(NotAllowed, match="no human approval"):
        await ctx.changes.apply(cs["id"], actor="ops:console")

    assert ctx.vendor.write_log() == []
    refusal = ctx.store.audit_entries(change_set_id=cs["id"])[-1]
    assert (refusal["actor"], refusal["action"]) == ("ops:console", "changeset.apply_refused")


async def test_apply_then_rollback_is_an_exact_round_trip(ctx):
    baseline = ctx.vendor.snapshot()
    cs = await stage(ctx, DESIGN_TO_F3B)
    await approve(ctx, cs)

    applied = await ctx.changes.apply(cs["id"])
    assert applied["status"] == "applied"
    assert ctx.vendor.snapshot() == planned(baseline, DESIGN_TO_F3B)
    assert [w["idempotency_key"] for w in seatops_writes(ctx)] == [f"{cs['id']}:{n}" for n in range(5)]

    rolled_back = await ctx.changes.rollback(cs["id"], actor_id="E1026", comment="wrong floor")
    assert rolled_back["status"] == "rolled_back"
    assert ctx.vendor.snapshot() == baseline

    revert = ctx.changes.get(rolled_back["reverted_by"]["id"])
    assert (revert["reverts"], revert["status"], revert["proposed_by"]) == (
        cs["id"], "applied", "system:rollback")
    assert [a["actor_id"] for a in revert["approvals"]] == ["E1026"]  # the human who asked for it
    assert ctx.store.verify_audit()["ok"]


async def test_a_rollback_is_a_decision_for_approvers_and_cannot_be_stacked(ctx):
    cs = await stage(ctx, SWAP, requester="E1003")
    with pytest.raises(ChangeError, match="nothing to roll back"):
        await ctx.changes.rollback(cs["id"], actor_id="E1025")

    await approve(ctx, cs)
    await ctx.changes.apply(cs["id"])
    with pytest.raises(NotAllowed):
        await ctx.changes.rollback(cs["id"], actor_id="E1003")

    done = await ctx.changes.rollback(cs["id"], actor_id="E1025")
    with pytest.raises(ChangeError, match="nothing to roll back"):
        await ctx.changes.rollback(cs["id"], actor_id="E1025")
    with pytest.raises(ChangeError, match="cannot itself be rolled back"):
        await ctx.changes.rollback(done["reverted_by"]["id"], actor_id="E1025")


async def test_rejecting_closes_the_change_set_for_good(ctx):
    cs = await stage(ctx, SWAP, requester="E1003")
    with pytest.raises(NotAllowed):
        ctx.changes.reject(cs["id"], approver_id="E1003", comment="no")

    rejected = ctx.changes.reject(cs["id"], approver_id="E1025", comment="Not this quarter.")
    assert rejected["status"] == "rejected"
    assert [(a["decision"], a["comment"]) for a in rejected["approvals"]] == [
        ("rejected", "Not this quarter.")]
    with pytest.raises(ChangeError):
        await approve(ctx, cs)
    with pytest.raises(NotAllowed):
        await ctx.changes.apply(cs["id"])


async def test_drift_is_visible_before_anyone_decides(ctx):
    cs = await stage(ctx, DESIGN_TO_F3B)
    assert await ctx.changes.drift(cs) == []

    other_system_moves(ctx, "E1030", "F3-B-04")      # a target seat is taken
    other_system_moves(ctx, "E1007", "F2-A-06")      # and one of the movers was moved
    issues = {(i.code, i.employee_id) for i in await ctx.changes.drift(cs)}
    assert issues == {("seat_taken", "E1008"), ("employee_changed", "E1007")}

    with pytest.raises(StalePlan) as refusal:
        await approve(ctx, cs)
    assert len(refusal.value.issues) == 2
    assert ctx.changes.get(cs["id"])["status"] == "stale"


async def test_a_partial_apply_records_exactly_what_happened(ctx):
    cs = await stage(ctx, DESIGN_TO_F3B)
    await approve(ctx, cs)
    ctx.vendor.set_chaos(Chaos(writes_until_outage=3))

    halted = await ctx.changes.apply(cs["id"])

    assert halted["status"] == "partially_applied"
    assert [s["status"] for s in halted["steps"]] == ["applied"] * 3 + ["unknown", "pending"]
    assert [s["applied_version"] for s in halted["steps"]] == [2, 2, 2, None, None]
    event = [e for e in ctx.store.audit_entries(change_set_id=cs["id"])
             if e["action"] == "changeset.partially_applied"][0]["payload"]
    assert (event["failed_step"], event["steps_applied"], event["retryable"]) == (3, 3, True)


async def test_rollback_refuses_to_overwrite_a_newer_change(ctx):
    cs = await stage(ctx, SWAP, requester="E1003")
    await approve(ctx, cs)
    await ctx.changes.apply(cs["id"])
    other_system_moves(ctx, "E1005", "F3-B-04")
    world = ctx.vendor.snapshot()

    with pytest.raises(RollbackBlocked) as refusal:
        await ctx.changes.rollback(cs["id"], actor_id="E1025")

    assert [i.employee_id for i in refusal.value.issues] == ["E1005"]
    assert ctx.vendor.snapshot() == world
    assert ctx.changes.get(cs["id"])["status"] == "applied"


async def test_unknown_change_sets_are_a_404_not_a_crash(ctx):
    with pytest.raises(UnknownChangeSet):
        ctx.changes.get("CS-9999")
    with pytest.raises(UnknownChangeSet):
        await ctx.changes.apply("CS-9999")
