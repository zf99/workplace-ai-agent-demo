"""Change sets: the only way a seat assignment changes.

    propose  ->  (human) approve  ->  apply  ->  (human) roll back

* A change set is validated against live vendor state when it is proposed. The
  ordered execution plan, including the record versions it was computed from,
  is hashed; an approval is recorded against that hash, so what was reviewed is
  exactly what runs.
* Apply executes the stored steps, one idempotent conditional write each, and
  journals every result. If it cannot finish it stops in `partially_applied`,
  from which there are two safe exits: resume (replay) or roll back.
* Roll back reconciles the journal with live state, builds the inverse plan and
  runs it through the same executor. A rollback is itself a change set.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

from .config import Settings
from .connector import Conflict, NotFound, PreconditionFailed, SpaceCloudClient, VendorError
from .store import Store, correlate

APPROVER_ROLE = "approver"
EXECUTOR = "system:executor"


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    employee_id: str | None = None
    seat_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class Plan:
    moves: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    risk: dict[str, Any] = field(default_factory=dict)


class ChangeError(Exception):
    """A request the change-set service refuses. Maps to an HTTP 4xx."""

    status_code = 409
    code = "invalid_state"

    def __init__(self, message: str, issues: list[Issue] | None = None) -> None:
        super().__init__(message)
        self.issues = issues or []


class UnknownChangeSet(ChangeError):
    status_code, code = 404, "not_found"


class NotAllowed(ChangeError):
    status_code, code = 403, "not_allowed"


class StalePlan(ChangeError):
    code = "stale_plan"


class RollbackBlocked(ChangeError):
    code = "rollback_blocked"


# --------------------------------------------------------------------------- planning


def plan_hash(requester_id: str | None, steps: list[dict[str, Any]]) -> str:
    """Content hash of what an approver signs off: who asked, and the exact steps."""
    canonical = json.dumps({"requester_id": requester_id, "steps": steps}, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def build_plan(
    desired: list[tuple[str, str | None]],
    employees: dict[str, dict[str, Any] | None],
    seats: dict[str, dict[str, Any] | None],
    *,
    requester: dict[str, Any] | None = None,
    max_moves: int = 25,
    enforce_policy: bool = True,
    spare: dict[str, list[str]] | None = None,
) -> Plan:
    """Validate a set of (employee, target seat) pairs and order them into steps.

    Pure function over a snapshot of vendor state, so it is easy to test. A
    target of None means "unassign", which only rollbacks use. `spare` lists,
    per zone, the free desks that are not accessible ones: an accessible desk
    may go to someone who does not need it only when the zone has no other.
    """
    plan = Plan()
    err = plan.errors.append

    if not desired:
        err(Issue("empty_plan", "A change set needs at least one move."))
        return plan
    if len(desired) > max_moves:
        err(Issue("too_many_moves",
                  f"{len(desired)} moves exceeds the limit of {max_moves} per change set. "
                  "Split the request into smaller change sets."))
        return plan

    movers = [e for e, _ in desired]
    for emp in sorted({e for e in movers if movers.count(e) > 1}):
        err(Issue("duplicate_employee", f"{emp} appears more than once in the plan.", emp))
    targets = [s for _, s in desired if s is not None]
    for seat in sorted({s for s in targets if targets.count(s) > 1}):
        err(Issue("duplicate_seat", f"Seat {seat} is assigned to more than one person.", None, seat))

    for emp_id, seat_id in desired:
        emp = employees.get(emp_id)
        if emp is None:
            err(Issue("unknown_employee",
                      f"No employee with id {emp_id}. Look people up with search_employees.", emp_id))
            continue
        if seat_id is None:
            continue
        seat = seats.get(seat_id)
        if seat is None:
            err(Issue("unknown_seat",
                      f"No seat with id {seat_id}. Use find_available_seats to get valid seat ids.",
                      emp_id, seat_id))
            continue
        if emp["seat_id"] == seat_id:
            err(Issue("already_seated", f"{emp['name']} ({emp_id}) already sits at {seat_id}. "
                      "Remove this move.", emp_id, seat_id))
            continue
        occupant = seat.get("occupant")
        if occupant and occupant["employee_id"] not in movers:
            err(Issue("seat_occupied",
                      f"Seat {seat_id} is occupied by {occupant['name']} "
                      f"({occupant['employee_id']}), who is not part of this plan. "
                      "Choose a seat returned by find_available_seats.", emp_id, seat_id))
        if not enforce_policy:
            continue
        if seat["restricted"] and not emp["has_lab_clearance"]:
            err(Issue("restricted_zone",
                      f"Seat {seat_id} is in restricted zone {seat['zone_id']} and {emp['name']} "
                      f"({emp_id}) has no lab clearance.", emp_id, seat_id))
        if emp["needs_accessible_seat"] and not seat["accessible"]:
            err(Issue("needs_accessible_seat",
                      f"{emp['name']} ({emp_id}) needs an accessible seat and {seat_id} is not one. "
                      "Use find_available_seats with accessible=true.", emp_id, seat_id))
        elif seat["accessible"] and not emp["needs_accessible_seat"]:
            others = [s for s in (spare or {}).get(seat["zone_id"], []) if s not in targets]
            if others:
                err(Issue("accessible_seat_reserved",
                          f"{seat_id} is an accessible seat, {emp['name']} ({emp_id}) does not "
                          f"need one, and {others[0]} is free in the same zone. Accessible seats "
                          "are kept for people who need them while another seat is free.",
                          emp_id, seat_id))
            else:  # nothing else is free there: allowed, and the approver is told
                plan.warnings.append(Issue(
                    "accessible_seat_taken",
                    f"{seat_id} is an accessible seat and {emp['name']} does not need one.",
                    emp_id, seat_id))

    if plan.errors:
        return plan

    plan.moves = [_move_row(employees[e], seats.get(s) if s else None, s) for e, s in desired]  # type: ignore[arg-type]
    plan.steps = _order_steps(desired, employees)  # type: ignore[arg-type]
    plan.risk = _assess_risk(plan.moves, employees, requester)  # type: ignore[arg-type]
    return plan


def _move_row(emp: dict[str, Any], seat: dict[str, Any] | None, seat_id: str | None) -> dict[str, Any]:
    return {
        "employee_id": emp["id"], "name": emp["name"], "team": emp["team"],
        "from_seat": emp["seat_id"], "from_floor": emp["floor_id"],
        "to_seat": seat_id, "to_floor": seat["floor_id"] if seat else None,
        "to_zone": seat["zone_id"] if seat else None,
        "restricted": bool(seat and seat["restricted"]),
    }


def _order_steps(desired: list[tuple[str, str | None]],
                 employees: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Order moves so every write lands on a free seat.

    A move is ready when nobody still waiting to move is sitting in its target.
    If nothing is ready the remaining moves form a cycle (a swap, for example);
    the cycle is broken by parking one person without a seat for a moment.
    """
    pending = dict(sorted(desired))
    current = {e: employees[e]["seat_id"] for e in pending}
    holder = {seat: e for e, seat in current.items() if seat}
    touched: set[str] = set()
    steps: list[dict[str, Any]] = []

    def emit(emp: str, to_seat: str | None) -> None:
        steps.append({
            "idx": len(steps), "employee_id": emp, "from_seat": current[emp], "to_seat": to_seat,
            # Only an employee's first step can be pinned to a known version;
            # later steps use whatever version the previous write returned.
            "expected_version": None if emp in touched else employees[emp]["seat_version"],
        })
        touched.add(emp)
        holder.pop(current[emp], None)  # type: ignore[arg-type]
        current[emp] = to_seat

    while pending:
        ready = [e for e, target in pending.items() if target is None or target not in holder]
        if ready:
            for emp in ready:
                emit(emp, pending.pop(emp))
        else:
            emit(next(iter(pending)), None)
    return steps


def _assess_risk(moves: list[dict[str, Any]], employees: dict[str, dict[str, Any]],
                 requester: dict[str, Any] | None) -> dict[str, Any]:
    """Deterministic context for the approver. Computed by the server, never by the model."""
    flags: list[dict[str, str]] = []

    def flag(code: str, message: str) -> None:
        flags.append({"code": code, "message": message})

    if any(m["restricted"] for m in moves):
        flag("restricted_zone", "Places someone in a restricted zone.")
    if len(moves) > 5:
        flag("bulk_move", f"Moves {len(moves)} people at once.")
    if any(m["from_floor"] and m["to_floor"] and m["from_floor"] != m["to_floor"] for m in moves):
        flag("cross_floor", "Moves someone to a different floor.")
    if requester:
        others = [m["name"] for m in moves
                  if m["employee_id"] != requester["id"]
                  and employees[m["employee_id"]]["manager_id"] != requester["id"]]
        if others:
            flag("third_party_move",
                 f"{requester['name']} is moving people outside their own reports: "
                 f"{', '.join(others)}.")
    codes = {f["code"] for f in flags}
    if codes & {"restricted_zone", "bulk_move"}:
        level = "high"
    elif codes or len(moves) > 1:
        level = "medium"
    else:
        level = "low"
    return {"level": level, "flags": flags}


# --------------------------------------------------------------------------- service


class ChangeService:
    def __init__(self, store: Store, vendor: SpaceCloudClient, settings: Settings) -> None:
        self.store, self.vendor, self.settings = store, vendor, settings

    # ----- reads -----

    def get(self, cs_id: str) -> dict[str, Any]:
        cs = self.store.get_change_set(cs_id)
        if cs is None:
            raise UnknownChangeSet(f"No change set {cs_id}")
        return cs

    async def _employee(self, employee_id: str | None) -> dict[str, Any] | None:
        if not employee_id:
            return None
        try:
            return await self.vendor.get_employee(employee_id)
        except NotFound:
            return None

    async def _seat(self, seat_id: str) -> dict[str, Any] | None:
        try:
            return await self.vendor.get_seat(seat_id)
        except NotFound:
            return None

    async def _snapshot(self, desired: list[tuple[str, str | None]]):
        employees = {e: await self._employee(e) for e in dict.fromkeys(e for e, _ in desired)}
        seats = {s: await self._seat(s) for s in dict.fromkeys(s for _, s in desired if s)}
        return employees, seats

    async def _spare(self, seats: dict[str, dict[str, Any] | None]) -> dict[str, list[str]]:
        """Free, non-accessible desks in each zone where the plan targets an accessible one."""
        zones = sorted({s["zone_id"] for s in seats.values() if s and s["accessible"]})
        return {zone: [s["id"] for s in (await self.vendor.list_seats(
            zone_id=zone, available=True, accessible=False, limit=200))["items"]] for zone in zones}

    # ----- propose -----

    async def propose(self, *, moves: list[dict[str, str]], summary: str, rationale: str,
                      requester_id: str | None, proposed_by: str,
                      run_id: str | None = None) -> dict[str, Any]:
        """Validate and stage a change set. Never writes to the vendor."""
        desired: list[tuple[str, str | None]] = [
            (m["employee_id"].strip().upper(), m["to_seat_id"].strip().upper()) for m in moves
        ]
        employees, seats = await self._snapshot(desired)
        plan = build_plan(desired, employees, seats, requester=await self._employee(requester_id),
                          max_moves=self.settings.max_moves_per_change_set,
                          spare=await self._spare(seats))
        warnings = [w.to_dict() for w in plan.warnings]
        if plan.errors:
            errors = [e.to_dict() for e in plan.errors]
            self.store.audit(proposed_by, "changeset.proposal_rejected",
                             {"moves": moves, "errors": errors}, run_id=run_id)
            return {"ok": False, "errors": errors, "warnings": warnings,
                    "next": "Nothing was staged. If the plan was wrong, fix every error and call "
                            "propose_change_set again. If the request itself cannot be met as "
                            "asked, ask the requester or close instead of staging something else."}

        digest = plan_hash(requester_id, plan.steps)
        with self.store.tx():
            if run_id:  # a run has at most one live proposal
                for old in self.store.list_change_sets(run_id=run_id, status="pending_approval"):
                    self.store.transition(old["id"], ("pending_approval",), "superseded")
            cs_id = self.store.create_change_set(
                steps=plan.steps, run_id=run_id, requester_id=requester_id, proposed_by=proposed_by,
                status="pending_approval", summary=summary.strip(), rationale=rationale.strip(),
                moves=plan.moves, plan_hash=digest, risk={**plan.risk, "warnings": warnings},
            )
        self.store.audit(proposed_by, "changeset.proposed",
                         {"summary": summary, "moves": plan.moves, "risk": plan.risk,
                          "plan_hash": digest}, run_id=run_id, change_set_id=cs_id)
        return {"ok": True, "change_set_id": cs_id, "status": "pending_approval",
                "risk": plan.risk, "warnings": warnings, "moves": plan.moves,
                "next": "Staged for human approval. No seat has changed."}

    # ----- drift -----

    async def drift(self, cs: dict[str, Any]) -> list[Issue]:
        """What changed in the vendor since this plan was computed?"""
        issues: list[Issue] = []
        movers = {m["employee_id"] for m in cs["moves"]}
        pinned = {s["employee_id"]: s for s in cs["steps"] if s["expected_version"] is not None}
        for emp_id, step in pinned.items():
            emp = await self._employee(emp_id)
            if emp is None:
                issues.append(Issue("unknown_employee", f"{emp_id} no longer exists.", emp_id))
            elif emp["seat_version"] != step["expected_version"]:
                issues.append(Issue(
                    "employee_changed",
                    f"{emp['name']} ({emp_id}) was moved after this plan was made "
                    f"(now at {emp['seat_id'] or 'no seat'}).", emp_id))
        for move in cs["moves"]:
            if not move["to_seat"]:
                continue
            seat = await self._seat(move["to_seat"])
            occupant = seat and seat.get("occupant")
            if seat is None:
                issues.append(Issue("unknown_seat", f"Seat {move['to_seat']} no longer exists.",
                                    move["employee_id"], move["to_seat"]))
            elif occupant and occupant["employee_id"] not in movers:
                issues.append(Issue(
                    "seat_taken",
                    f"Seat {move['to_seat']} was taken by {occupant['name']} "
                    f"({occupant['employee_id']}) after this plan was made.",
                    move["employee_id"], move["to_seat"]))
        return issues

    # ----- decide -----

    def _require_approver(self, actor_id: str) -> None:
        if not self.store.has_role(actor_id, APPROVER_ROLE):
            raise NotAllowed(f"{actor_id} does not have the {APPROVER_ROLE} role.")

    async def approve(self, cs_id: str, *, approver_id: str, plan_hash: str,
                      comment: str = "") -> dict[str, Any]:
        cs = self.get(cs_id)
        with correlate(run_id=cs["run_id"], change_set_id=cs_id):
            if cs["status"] != "pending_approval":
                raise ChangeError(f"{cs_id} is {cs['status']}, not pending approval.")
            self._require_approver(approver_id)
            if approver_id == cs["requester_id"]:
                raise NotAllowed("Separation of duties: requesters cannot approve their own request.")
            if plan_hash != cs["plan_hash"]:
                raise StalePlan("The plan you reviewed is not the plan on record. Reload and review again.")
            issues = await self.drift(cs)
            if issues:
                self.store.transition(cs_id, ("pending_approval",), "stale",
                                      error="; ".join(i.message for i in issues))
                self.store.audit(f"human:{approver_id}", "changeset.stale",
                                 {"issues": [i.to_dict() for i in issues]})
                raise StalePlan("Seats changed since this plan was made, so it can no longer be "
                                "approved.", issues)
            with self.store.tx():
                if not self.store.transition(cs_id, ("pending_approval",), "approved"):
                    raise ChangeError(f"{cs_id} was decided by someone else.")
                self.store.add_approval(change_set_id=cs_id, decision="approved",
                                        actor_id=approver_id, comment=comment, plan_hash=plan_hash)
            self.store.audit(f"human:{approver_id}", "changeset.approved",
                             {"plan_hash": plan_hash, "comment": comment})
        return self.get(cs_id)

    def reject(self, cs_id: str, *, approver_id: str, comment: str = "") -> dict[str, Any]:
        cs = self.get(cs_id)
        with correlate(run_id=cs["run_id"], change_set_id=cs_id):
            self._require_approver(approver_id)
            with self.store.tx():
                if not self.store.transition(cs_id, ("pending_approval",), "rejected"):
                    raise ChangeError(f"{cs_id} is {cs['status']}, not pending approval.")
                self.store.add_approval(change_set_id=cs_id, decision="rejected",
                                        actor_id=approver_id, comment=comment,
                                        plan_hash=cs["plan_hash"])
            self.store.audit(f"human:{approver_id}", "changeset.rejected", {"comment": comment})
        return self.get(cs_id)

    # ----- execute -----

    async def apply(self, cs_id: str, *, actor: str = EXECUTOR) -> dict[str, Any]:
        """Run an approved change set. Safe to call again after a partial apply."""
        cs = self.get(cs_id)
        with correlate(run_id=cs["run_id"], change_set_id=cs_id):
            # The gate: no approval on record for this exact plan, no writes.
            if not any(a["decision"] == "approved" and a["plan_hash"] == cs["plan_hash"]
                       for a in cs["approvals"]):
                self.store.audit(actor, "changeset.apply_refused", {"reason": "no_approval"})
                raise NotAllowed(f"{cs_id} has no human approval on record. Nothing was applied.")
            resuming = cs["status"] == "partially_applied"
            if not self.store.transition(cs_id, ("approved", "partially_applied"), "applying",
                                         error=None):
                raise ChangeError(f"{cs_id} is {self.get(cs_id)['status']}; only approved or "
                                  "partially applied change sets can be applied.")
            self.store.audit(actor, "changeset.apply_started", {"resuming": resuming})
            await self._execute(cs, actor)
        return self.get(cs_id)

    async def _execute(self, cs: dict[str, Any], actor: str) -> None:
        cs_id = cs["id"]
        versions: dict[str, int] = {}
        applied = 0
        for step in cs["steps"]:
            emp = step["employee_id"]
            if step["status"] == "applied":
                versions[emp] = step["applied_version"]
                applied += 1
                continue
            expected = versions.get(emp, step["expected_version"])
            try:
                # The key is stable across retries and resumes, so a write the
                # vendor already committed is replayed instead of repeated.
                result = await self.vendor.set_employee_seat(
                    emp, step["to_seat"], if_match=expected,
                    idempotency_key=f"{cs_id}:{step['idx']}")
            except VendorError as exc:
                terminal = isinstance(exc, Conflict | PreconditionFailed | NotFound)
                self.store.update_step(cs_id, step["idx"],
                                       status="failed" if terminal else "unknown", error=str(exc))
                # Clean refusal before anything was written: the plan is out of
                # date and nothing needs undoing. Otherwise stop and let a human
                # choose between resuming and rolling back.
                status = "stale" if terminal and applied == 0 else "partially_applied"
                self.store.transition(cs_id, ("applying",), status, error=str(exc))
                self.store.audit(actor, f"changeset.{status}", {
                    "failed_step": step["idx"], "employee_id": emp, "to_seat": step["to_seat"],
                    "error": str(exc), "error_code": exc.code, "retryable": exc.retryable,
                    "steps_applied": applied, "steps_total": len(cs["steps"])})
                return
            versions[emp] = result.version
            applied += 1
            self.store.update_step(cs_id, step["idx"], status="applied",
                                   applied_version=result.version, replayed=int(result.replayed),
                                   error=None, applied_at=time.time())
            self.store.audit(actor, "changeset.step_applied", {
                "step": step["idx"], "employee_id": emp, "from_seat": step["from_seat"],
                "to_seat": step["to_seat"], "version": result.version,
                "replayed": result.replayed})

        self.store.transition(cs_id, ("applying",), "applied", error=None)
        self.store.audit(actor, "changeset.applied", {"steps": len(cs["steps"])})
        if cs["reverts"]:
            self.store.transition(cs["reverts"], ("applied", "partially_applied"), "rolled_back",
                                  error=None)
            self.store.audit(actor, "changeset.rolled_back", {"reverted_by": cs_id},
                             change_set_id=cs["reverts"])

    # ----- roll back -----

    async def rollback(self, cs_id: str, *, actor_id: str, comment: str = "") -> dict[str, Any]:
        """Undo an applied or partially applied change set."""
        cs = self.get(cs_id)
        with correlate(run_id=cs["run_id"], change_set_id=cs_id):
            self._require_approver(actor_id)
            if cs["status"] not in ("applied", "partially_applied"):
                raise ChangeError(f"{cs_id} is {cs['status']}; there is nothing to roll back.")
            if cs["reverts"]:
                raise ChangeError("A rollback cannot itself be rolled back. Resume it instead.")
            if cs["reverted_by"] and cs["reverted_by"]["status"] != "applied":
                raise ChangeError(f"Rollback {cs['reverted_by']['id']} is already in progress. "
                                  "Resume it instead of starting another.")

            desired, issues, live = await self._reconcile(cs)
            employees, seats = await self._snapshot(desired)
            employees.update(live)
            plan = build_plan(desired, employees, seats, enforce_policy=False,
                              max_moves=len(desired) + 1) if desired else Plan()
            issues += [Issue("rollback_blocked", i.message, i.employee_id, i.seat_id)
                       for i in plan.errors]
            if issues:
                self.store.audit(f"human:{actor_id}", "changeset.rollback_blocked",
                                 {"issues": [i.to_dict() for i in issues]})
                raise RollbackBlocked(
                    "Seats changed after this change set ran, so it cannot be undone "
                    "automatically.", issues)

            if not desired:  # nothing was actually written
                self.store.transition(cs_id, ("applied", "partially_applied"), "rolled_back",
                                      error=None)
                self.store.audit(f"human:{actor_id}", "changeset.rolled_back", {"steps": 0})
                return self.get(cs_id)

            digest = plan_hash(actor_id, plan.steps)
            with self.store.tx():
                revert_id = self.store.create_change_set(
                    steps=plan.steps, run_id=cs["run_id"], requester_id=actor_id,
                    proposed_by="system:rollback", status="approved",
                    summary=f"Roll back {cs_id}", rationale=comment, moves=plan.moves,
                    plan_hash=digest, risk={"level": "low", "flags": [], "warnings": []},
                    reverts=cs_id)
                # The person who asked for the rollback is its approver.
                self.store.add_approval(change_set_id=revert_id, decision="approved",
                                        actor_id=actor_id, comment=comment, plan_hash=digest)
            self.store.audit(f"human:{actor_id}", "changeset.rollback_requested",
                             {"revert_change_set": revert_id, "comment": comment,
                              "moves": plan.moves})
        await self.apply(revert_id, actor=EXECUTOR)
        return self.get(cs_id)

    async def _reconcile(self, cs: dict[str, Any]):
        """Compare the journal with live state and decide who has to move back.

        Each employee in the plan passes through a known sequence of (seat,
        version) states. Live state at the start of that sequence means the
        plan never touched them; later in the sequence means it did (including
        writes whose response we never saw); anywhere else means someone else
        changed the record since, and undoing it automatically would be unsafe.
        """
        desired: list[tuple[str, str | None]] = []
        issues: list[Issue] = []
        live: dict[str, dict[str, Any] | None] = {}
        own_steps: dict[str, list[dict[str, Any]]] = {}
        for step in cs["steps"]:
            own_steps.setdefault(step["employee_id"], []).append(step)
        for emp_id, steps in own_steps.items():
            emp = live[emp_id] = await self._employee(emp_id)
            if emp is None:
                issues.append(Issue("unknown_employee", f"{emp_id} no longer exists.", emp_id))
                continue
            origin, v0 = steps[0]["from_seat"], steps[0]["expected_version"]
            trajectory = [(origin, v0)] + [(s["to_seat"], v0 + k) for k, s in enumerate(steps, 1)]
            state = (emp["seat_id"], emp["seat_version"])
            if state not in trajectory:
                issues.append(Issue(
                    "drift",
                    f"{emp['name']} ({emp_id}) was changed by someone else after this change set "
                    f"ran (now at {emp['seat_id'] or 'no seat'}).", emp_id))
            elif state != trajectory[0]:
                desired.append((emp_id, origin))
        return desired, issues, live
