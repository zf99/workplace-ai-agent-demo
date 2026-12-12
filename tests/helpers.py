"""Shared test helpers: small plans against the seeded demo world."""

from __future__ import annotations

from typing import Any

from seatops.app import AppContext

# Five people from F2-A to free seats in F3-B (E1011 needs the accessible desk, F3-B-08).
DESIGN_TO_F3B = [("E1007", "F3-B-03"), ("E1008", "F3-B-04"), ("E1009", "F3-B-05"),
                 ("E1010", "F3-B-06"), ("E1011", "F3-B-08")]
# Tomas Silva (F1-A-06) and Hannah Berg (F1-A-07) trade seats.
SWAP = [("E1005", "F1-A-07"), ("E1006", "F1-A-06")]


async def stage(ctx: AppContext, moves: list[tuple[str, str]], *, requester: str = "E1007",
                run_id: str | None = None) -> dict[str, Any]:
    """Propose `moves` and return the change set that is now waiting for approval."""
    result = await ctx.changes.propose(
        moves=[{"employee_id": e, "to_seat_id": s} for e, s in moves], summary="test plan",
        rationale="test", requester_id=requester, proposed_by="agent:test", run_id=run_id)
    assert result["ok"], result["errors"]
    return ctx.changes.get(result["change_set_id"])


async def approve(ctx: AppContext, cs: dict[str, Any], approver: str = "E1025") -> dict[str, Any]:
    return await ctx.changes.approve(cs["id"], approver_id=approver, plan_hash=cs["plan_hash"])


def planned(baseline: dict[str, str | None], moves: list[tuple[str, str]]) -> dict[str, str | None]:
    return {**baseline, **dict(moves)}


def seatops_writes(ctx: AppContext) -> list[dict[str, Any]]:
    return [w for w in ctx.vendor.write_log() if w["client_id"] == ctx.settings.vendor_client_id]


def other_system_moves(ctx: AppContext, employee_id: str, seat_id: str | None) -> None:
    """A second writer changes a seat directly in the vendor, behind SeatOps' back."""
    version = ctx.vendor.employee(employee_id)["seat_version"]
    ctx.vendor.set_seat("facilities-kiosk", employee_id, seat_id, if_match=str(version),
                        idempotency_key=f"kiosk-{employee_id}-{version}")
