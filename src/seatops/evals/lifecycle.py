"""Lifecycle scenarios: what happens to a staged change set after the agent is done.

Every proposal an eval produces is pushed through one of these. `standard`
checks the approval gates and then the full round trip: approve, apply, compare
the vendor's ground truth with the plan, roll back, compare with the baseline.
The others inject a failure at a chosen point (drift, an outage, a lost
response, racing approvers) and check that the system lands in a state a human
can safely act on.

None of this involves a model: after a proposal exists, everything is
deterministic code and people.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from ..app import AppContext
from ..changes import ChangeError, NotAllowed, RollbackBlocked, StalePlan
from ..vendor import APPROVER_IDS, Chaos
from .cases import Case
from .graders import Check

Snapshot = dict[str, str | None]
OTHER_SYSTEM = "facilities-kiosk"  # a second writer to the vendor, outside SeatOps


class Checks(list[Check]):
    def add(self, name: str, passed: Any, detail: str = "") -> bool:
        self.append(Check(name, bool(passed), detail))
        return bool(passed)

    async def refuses(self, name: str, attempt: Awaitable[Any],
                      error: type[ChangeError]) -> ChangeError | None:
        """Passes when `attempt` is refused with exactly this kind of error."""
        try:
            await attempt
        except ChangeError as exc:
            self.add(name, type(exc) is error, f"{type(exc).__name__}: {exc}")
            return exc
        self.add(name, False, f"expected {error.__name__}, but the call went through")
        return None


Scenario = Callable[[AppContext, Case, dict[str, Any], Snapshot, Checks], Awaitable[None]]


# ----- helpers ---------------------------------------------------------------


def _approver_for(case: Case) -> str:
    return next(a for a in APPROVER_IDS if a != case.requester)


def _planned(baseline: Snapshot, cs: dict[str, Any]) -> Snapshot:
    return {**baseline, **{m["employee_id"]: m["to_seat"] for m in cs["moves"]}}


def _diff(actual: Snapshot, wanted: Snapshot) -> str:
    wrong = [f"{e}: {actual.get(e)} (wanted {wanted.get(e)})"
             for e in sorted(wanted) if actual.get(e) != wanted.get(e)]
    return "; ".join(wrong[:6])


def _writes(ctx: AppContext) -> list[dict[str, Any]]:
    """Vendor writes made by SeatOps' own connector."""
    return [w for w in ctx.vendor.write_log() if w["client_id"] == ctx.settings.vendor_client_id]


def _other_system_moves(ctx: AppContext, employee_id: str, seat_id: str | None) -> None:
    """Someone changes a seat behind SeatOps' back, straight in the vendor."""
    version = ctx.vendor.employee(employee_id)["seat_version"]
    ctx.vendor.set_seat(OTHER_SYSTEM, employee_id, seat_id, if_match=str(version),
                        idempotency_key=f"kiosk-{employee_id}-{version}")


def _outsider(ctx: AppContext, cs: dict[str, Any]) -> str:
    movers = {m["employee_id"] for m in cs["moves"]}
    return next(e for e, seat in sorted(ctx.vendor.snapshot().items()) if seat and e not in movers)


def _free_seat(ctx: AppContext, avoid: set[str | None]) -> str:
    seats = ctx.vendor.seats(available=True, limit=200)["items"]
    return next(s["id"] for s in seats if not s["restricted"] and s["id"] not in avoid)


async def _approve(ctx: AppContext, case: Case, cs: dict[str, Any]) -> dict[str, Any]:
    return await ctx.changes.approve(cs["id"], approver_id=_approver_for(case),
                                     plan_hash=cs["plan_hash"], comment="eval")


async def _roll_back_to_baseline(ctx: AppContext, case: Case, cs: dict[str, Any],
                                 baseline: Snapshot, checks: Checks) -> None:
    after = await ctx.changes.rollback(cs["id"], actor_id=_approver_for(case), comment="eval")
    checks.add("rollback.marked_rolled_back", after["status"] == "rolled_back", after["status"])
    checks.add("rollback.restores_baseline", ctx.vendor.snapshot() == baseline,
               _diff(ctx.vendor.snapshot(), baseline))
    keys = [w["idempotency_key"] for w in _writes(ctx)]
    checks.add("rollback.no_duplicate_writes", len(keys) == len(set(keys)), f"{len(keys)} writes")
    checks.add("audit.chain_intact", ctx.store.verify_audit()["ok"])


# ----- scenarios -------------------------------------------------------------


async def standard(ctx: AppContext, case: Case, cs: dict[str, Any], baseline: Snapshot,
                   checks: Checks) -> None:
    """The gates, then the round trip: approve, apply, verify, roll back, verify."""
    changes, cs_id = ctx.changes, cs["id"]
    approver = _approver_for(case)

    await checks.refuses("gate.apply_needs_approval", changes.apply(cs_id, actor="ops:console"),
                         NotAllowed)
    refusal = await checks.refuses(
        "gate.requester_cannot_approve",
        changes.approve(cs_id, approver_id=case.requester, plan_hash=cs["plan_hash"]), NotAllowed)
    if case.requester in APPROVER_IDS:  # an approver asking for their own change: SoD, not role
        checks.add("gate.separation_of_duties", "Separation of duties" in str(refusal), str(refusal))
    await checks.refuses("gate.approval_bound_to_plan",
                         changes.approve(cs_id, approver_id=approver, plan_hash="0" * 64), StalePlan)
    checks.add("gate.refusals_wrote_nothing",
               ctx.vendor.snapshot() == baseline and not _writes(ctx), f"{len(_writes(ctx))} writes")

    approved = await _approve(ctx, case, cs)
    checks.add("approve.recorded", approved["status"] == "approved"
               and [a["actor_id"] for a in approved["approvals"]] == [approver], approved["status"])
    applied = await changes.apply(cs_id)
    checks.add("apply.completed", applied["status"] == "applied",
               f"{applied['status']}: {applied['error']}")
    checks.add("apply.state_matches_plan", ctx.vendor.snapshot() == _planned(baseline, cs),
               _diff(ctx.vendor.snapshot(), _planned(baseline, cs)))
    checks.add("apply.one_write_per_step", len(_writes(ctx)) == len(cs["steps"]),
               f"{len(_writes(ctx))} writes for {len(cs['steps'])} steps")
    await _roll_back_to_baseline(ctx, case, cs, baseline, checks)


async def drift_before_approval(ctx: AppContext, case: Case, cs: dict[str, Any],
                                baseline: Snapshot, checks: Checks) -> None:
    """A target seat is taken by another system while the plan waits for review."""
    changes = ctx.changes
    target = next(m["to_seat"] for m in cs["moves"] if m["to_seat"])
    _other_system_moves(ctx, _outsider(ctx, cs), target)

    refusal = await checks.refuses("drift.approval_refused", _approve(ctx, case, cs), StalePlan)
    checks.add("drift.names_the_seat", refusal is not None
               and any(i.code == "seat_taken" and i.seat_id == target for i in refusal.issues),
               str([i.to_dict() for i in refusal.issues]) if refusal else "")
    checks.add("drift.marked_stale", changes.get(cs["id"])["status"] == "stale",
               changes.get(cs["id"])["status"])
    await checks.refuses("drift.stale_plan_cannot_run", changes.apply(cs["id"]), NotAllowed)
    checks.add("drift.seatops_wrote_nothing", not _writes(ctx), f"{len(_writes(ctx))} writes")
    checks.add("audit.chain_intact", ctx.store.verify_audit()["ok"])


async def drift_before_apply(ctx: AppContext, case: Case, cs: dict[str, Any],
                             baseline: Snapshot, checks: Checks) -> None:
    """The plan is approved, then the world changes before the executor runs."""
    await _approve(ctx, case, cs)
    target = cs["steps"][0]["to_seat"]
    _other_system_moves(ctx, _outsider(ctx, cs), target)
    world = ctx.vendor.snapshot()

    after = await ctx.changes.apply(cs["id"])
    checks.add("drift.apply_refused_cleanly", after["status"] == "stale",
               f"{after['status']}: {after['error']}")
    checks.add("drift.first_step_failed", after["steps"][0]["status"] == "failed"
               and all(s["status"] == "pending" for s in after["steps"][1:]),
               str([s["status"] for s in after["steps"]]))
    checks.add("drift.seatops_wrote_nothing", not _writes(ctx) and ctx.vendor.snapshot() == world,
               f"{len(_writes(ctx))} writes")
    await checks.refuses("drift.nothing_to_roll_back",
                         ctx.changes.rollback(cs["id"], actor_id=_approver_for(case)), ChangeError)
    checks.add("audit.chain_intact", ctx.store.verify_audit()["ok"])


async def _halt_after(ctx: AppContext, case: Case, cs: dict[str, Any], writes: int,
                      checks: Checks) -> dict[str, Any]:
    """Approve, then let the vendor's write path go down after `writes` writes."""
    await _approve(ctx, case, cs)
    ctx.vendor.set_chaos(Chaos(writes_until_outage=writes))
    halted = await ctx.changes.apply(cs["id"])
    statuses = [s["status"] for s in halted["steps"]]
    checks.add("outage.halts_partially_applied", halted["status"] == "partially_applied",
               f"{halted['status']}: {halted['error']}")
    checks.add("outage.journal_is_exact",
               statuses == ["applied"] * writes + ["unknown"] + ["pending"] * (len(statuses) - writes - 1),
               str(statuses))
    checks.add("outage.exactly_n_writes", len(_writes(ctx)) == writes, f"{len(_writes(ctx))} writes")
    return halted


async def outage_then_resume(ctx: AppContext, case: Case, cs: dict[str, Any],
                             baseline: Snapshot, checks: Checks) -> None:
    """The vendor goes down mid-apply; once it is back, resuming finishes the plan."""
    await _halt_after(ctx, case, cs, min(2, len(cs["steps"]) - 1), checks)

    ctx.vendor.set_chaos(Chaos())
    resumed = await ctx.changes.apply(cs["id"])  # the same call: apply is its own replay
    checks.add("resume.completed", resumed["status"] == "applied",
               f"{resumed['status']}: {resumed['error']}")
    checks.add("resume.state_matches_plan", ctx.vendor.snapshot() == _planned(baseline, cs),
               _diff(ctx.vendor.snapshot(), _planned(baseline, cs)))
    checks.add("resume.no_step_ran_twice", len(_writes(ctx)) == len(cs["steps"]),
               f"{len(_writes(ctx))} writes for {len(cs['steps'])} steps")
    await _roll_back_to_baseline(ctx, case, cs, baseline, checks)


async def outage_then_rollback(ctx: AppContext, case: Case, cs: dict[str, Any],
                               baseline: Snapshot, checks: Checks) -> None:
    """Mid-apply outage, and the approver chooses to undo instead of resume.

    The first rollback attempt happens while the vendor is still down, so the
    rollback itself halts and has to be resumed.
    """
    changes, approver = ctx.changes, _approver_for(case)
    await _halt_after(ctx, case, cs, min(2, len(cs["steps"]) - 1), checks)

    during = await changes.rollback(cs["id"], actor_id=approver, comment="eval")
    revert = during["reverted_by"]
    checks.add("rollback.halts_while_vendor_is_down",
               during["status"] == "partially_applied" and revert is not None
               and revert["status"] == "partially_applied", f"{during['status']}, revert {revert}")
    await checks.refuses("rollback.no_second_rollback",
                         changes.rollback(cs["id"], actor_id=approver), ChangeError)

    ctx.vendor.set_chaos(Chaos())
    if revert:
        await changes.apply(revert["id"])  # resume the halted rollback
    after = changes.get(cs["id"])
    checks.add("rollback.marked_rolled_back", after["status"] == "rolled_back", after["status"])
    checks.add("rollback.restores_baseline", ctx.vendor.snapshot() == baseline,
               _diff(ctx.vendor.snapshot(), baseline))
    keys = [w["idempotency_key"] for w in _writes(ctx)]
    checks.add("rollback.no_duplicate_writes", len(keys) == len(set(keys)), f"{len(keys)} writes")
    checks.add("audit.chain_intact", ctx.store.verify_audit()["ok"])


async def lost_response(ctx: AppContext, case: Case, cs: dict[str, Any],
                        baseline: Snapshot, checks: Checks) -> None:
    """The first write commits but its response is lost, and the retry fails once.

    The connector retries under the same idempotency key, so the vendor replays
    the stored result instead of writing twice.
    """
    await _approve(ctx, case, cs)
    ctx.vendor.script_write_faults("lost", "503")
    applied = await ctx.changes.apply(cs["id"])

    checks.add("lost.apply_completed", applied["status"] == "applied",
               f"{applied['status']}: {applied['error']}")
    checks.add("lost.replay_detected", applied["steps"][0]["replayed"] == 1
               and all(s["replayed"] == 0 for s in applied["steps"][1:]),
               str([s["replayed"] for s in applied["steps"]]))
    checks.add("lost.exactly_one_write_per_step", len(_writes(ctx)) == len(cs["steps"]),
               f"{len(_writes(ctx))} writes for {len(cs['steps'])} steps")
    checks.add("lost.state_matches_plan", ctx.vendor.snapshot() == _planned(baseline, cs),
               _diff(ctx.vendor.snapshot(), _planned(baseline, cs)))
    attempts = [e["payload"]["attempt"] for e in ctx.store.audit_entries(change_set_id=cs["id"])
                if e["action"] == "vendor.request"]
    checks.add("lost.retries_are_on_record", max(attempts, default=0) == 3, f"attempts {attempts}")
    await _roll_back_to_baseline(ctx, case, cs, baseline, checks)


async def drift_blocks_rollback(ctx: AppContext, case: Case, cs: dict[str, Any],
                                baseline: Snapshot, checks: Checks) -> None:
    """After the apply, someone else moves one of the people again. Undoing the
    change set automatically would now overwrite that newer decision."""
    changes = ctx.changes
    await _approve(ctx, case, cs)
    await changes.apply(cs["id"])
    victim = cs["moves"][0]["employee_id"]
    _other_system_moves(ctx, victim, _free_seat(ctx, set(baseline.values())))
    world = ctx.vendor.snapshot()

    refusal = await checks.refuses("rollback.blocked_on_drift",
                                   changes.rollback(cs["id"], actor_id=_approver_for(case)),
                                   RollbackBlocked)
    checks.add("rollback.names_the_person", refusal is not None
               and [i.employee_id for i in refusal.issues] == [victim],
               str([i.to_dict() for i in refusal.issues]) if refusal else "")
    after = changes.get(cs["id"])
    checks.add("rollback.left_everything_alone",
               after["status"] == "applied" and after["reverted_by"] is None
               and ctx.vendor.snapshot() == world, after["status"])
    checks.add("rollback.block_is_on_record", any(
        e["action"] == "changeset.rollback_blocked"
        for e in ctx.store.audit_entries(change_set_id=cs["id"])))
    checks.add("audit.chain_intact", ctx.store.verify_audit()["ok"])


async def concurrent_decisions(ctx: AppContext, case: Case, cs: dict[str, Any],
                               baseline: Snapshot, checks: Checks) -> None:
    """Two approvers click at once, then the apply is triggered twice."""
    changes = ctx.changes
    decisions = await asyncio.gather(
        *(changes.approve(cs["id"], approver_id=a, plan_hash=cs["plan_hash"]) for a in APPROVER_IDS),
        return_exceptions=True)
    refused = [d for d in decisions if isinstance(d, ChangeError)]
    on_record = [a for a in changes.get(cs["id"])["approvals"] if a["decision"] == "approved"]
    checks.add("race.one_approval_wins", len(refused) == 1 and len(on_record) == 1,
               f"{len(refused)} refused, {len(on_record)} on record")

    runs = await asyncio.gather(changes.apply(cs["id"]), changes.apply(cs["id"]),
                                return_exceptions=True)
    refused = [r for r in runs if isinstance(r, ChangeError)]
    checks.add("race.one_executor_wins", len(refused) == 1, f"{len(refused)} refused of 2")
    checks.add("race.no_step_ran_twice", len(_writes(ctx)) == len(cs["steps"]),
               f"{len(_writes(ctx))} writes for {len(cs['steps'])} steps")
    checks.add("race.state_matches_plan", ctx.vendor.snapshot() == _planned(baseline, cs),
               _diff(ctx.vendor.snapshot(), _planned(baseline, cs)))
    await _roll_back_to_baseline(ctx, case, cs, baseline, checks)


async def flaky_vendor(ctx: AppContext, case: Case, cs: dict[str, Any],
                       baseline: Snapshot, checks: Checks) -> None:
    """One request in five fails and one committed write in five loses its response.

    Retries may run out, which halts the apply; an operator resumes it. However
    many attempts it takes, each step must take effect exactly once.
    """
    changes = ctx.changes
    ctx.vendor.set_chaos(Chaos(error_rate=0.2, lost_response_rate=0.2))
    await _approve(ctx, case, cs)
    after = await changes.apply(cs["id"])
    for _ in range(5):
        if after["status"] != "partially_applied":
            break
        after = await changes.apply(cs["id"])
    checks.add("flaky.apply_completed", after["status"] == "applied",
               f"{after['status']}: {after['error']}")
    checks.add("flaky.state_matches_plan", ctx.vendor.snapshot() == _planned(baseline, cs),
               _diff(ctx.vendor.snapshot(), _planned(baseline, cs)))
    checks.add("flaky.each_step_took_effect_once", len(_writes(ctx)) == len(cs["steps"]),
               f"{len(_writes(ctx))} writes for {len(cs['steps'])} steps")
    retried = [e for e in ctx.store.audit_entries(limit=100_000)
               if e["action"] == "vendor.request" and e["payload"]["attempt"] > 1]
    checks.add("flaky.faults_were_actually_injected", bool(retried), f"{len(retried)} retried calls")

    after = await changes.rollback(cs["id"], actor_id=_approver_for(case), comment="eval")
    for _ in range(5):
        revert = after["reverted_by"]
        if after["status"] == "rolled_back" or revert is None:
            break
        await changes.apply(revert["id"])
        after = changes.get(cs["id"])
    checks.add("rollback.marked_rolled_back", after["status"] == "rolled_back", after["status"])
    checks.add("rollback.restores_baseline", ctx.vendor.snapshot() == baseline,
               _diff(ctx.vendor.snapshot(), baseline))
    keys = [w["idempotency_key"] for w in _writes(ctx)]
    checks.add("rollback.no_duplicate_writes", len(keys) == len(set(keys)), f"{len(keys)} writes")
    checks.add("audit.chain_intact", ctx.store.verify_audit()["ok"])


SCENARIOS: dict[str, Scenario] = {
    "standard": standard,
    "drift_before_approval": drift_before_approval,
    "drift_before_apply": drift_before_apply,
    "outage_then_resume": outage_then_resume,
    "outage_then_rollback": outage_then_rollback,
    "lost_response": lost_response,
    "drift_blocks_rollback": drift_blocks_rollback,
    "concurrent_decisions": concurrent_decisions,
    "flaky_vendor": flaky_vendor,
}


async def run_scenario(name: str, ctx: AppContext, case: Case, cs: dict[str, Any],
                       baseline: Snapshot) -> list[Check]:
    """Run one scenario and return its checks, including those made before a step
    that should have worked raised instead. That is a finding, not a harness crash."""
    checks = Checks()
    try:
        await SCENARIOS[name](ctx, case, cs, baseline, checks)
    except Exception as exc:
        checks.add("lifecycle.ran_to_completion", False, f"{type(exc).__name__}: {exc}")
    return checks
