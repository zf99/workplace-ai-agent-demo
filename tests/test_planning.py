"""`build_plan` is a pure function over a snapshot, so it is tested without any I/O."""

from __future__ import annotations

import random

import pytest

from seatops.changes import build_plan, plan_hash


def person(emp_id, seat, **extra):
    return {"id": emp_id, "name": f"Person {emp_id}", "team": "T", "manager_id": None,
            "seat_id": seat, "floor_id": seat[:2] if seat else None, "seat_version": 1,
            "has_lab_clearance": False, "needs_accessible_seat": False, **extra}


def desk(seat_id, occupant=None, **extra):
    return {"id": seat_id, "floor_id": seat_id[:2], "zone_id": seat_id[:4], "restricted": False,
            "accessible": False,
            "occupant": {"employee_id": occupant, "name": f"Person {occupant}"} if occupant else None,
            **extra}


def world(people: dict[str, str | None], free: list[str] = ()):
    """people: employee -> seat. Returns the (employees, seats) snapshot build_plan takes."""
    employees = {e: person(e, s) for e, s in people.items()}
    seats = {s: desk(s, e) for e, s in people.items() if s}
    seats.update({s: desk(s) for s in free})
    return employees, seats


def execute(steps, people):
    """Apply steps one by one the way the vendor would: a write onto a taken seat fails."""
    state = dict(people)
    for step in steps:
        assert state[step["employee_id"]] == step["from_seat"], f"step {step} starts elsewhere"
        if step["to_seat"] is not None:
            assert step["to_seat"] not in state.values(), f"step {step} lands on an occupied seat"
        state[step["employee_id"]] = step["to_seat"]
    return state


def codes(plan):
    return sorted(issue.code for issue in plan.errors)


# ----- ordering --------------------------------------------------------------


def test_a_single_move_is_one_step_pinned_to_the_version_it_was_planned_from():
    employees, seats = world({"A": "F1-A-01"}, free=["F1-A-02"])
    plan = build_plan([("A", "F1-A-02")], employees, seats)
    assert plan.steps == [{"idx": 0, "employee_id": "A", "from_seat": "F1-A-01",
                           "to_seat": "F1-A-02", "expected_version": 1}]


def test_a_chain_runs_back_to_front_so_each_seat_is_free_when_it_is_needed():
    people = {"A": "F1-A-01", "B": "F1-A-02"}
    employees, seats = world(people, free=["F1-A-03"])
    plan = build_plan([("A", "F1-A-02"), ("B", "F1-A-03")], employees, seats)
    assert [s["employee_id"] for s in plan.steps] == ["B", "A"]
    assert execute(plan.steps, people) == {"A": "F1-A-02", "B": "F1-A-03"}


def test_a_swap_parks_one_person_to_break_the_cycle():
    people = {"A": "F1-A-01", "B": "F1-A-02"}
    employees, seats = world(people)
    plan = build_plan([("A", "F1-A-02"), ("B", "F1-A-01")], employees, seats)
    assert [(s["employee_id"], s["to_seat"]) for s in plan.steps] == [
        ("A", None), ("B", "F1-A-01"), ("A", "F1-A-02")]
    # Only a person's first step can be pinned to a version known in advance.
    assert [s["expected_version"] for s in plan.steps] == [1, 1, None]
    assert execute(plan.steps, people) == {"A": "F1-A-02", "B": "F1-A-01"}


def test_a_three_way_rotation_needs_only_one_parked_person():
    people = {"A": "F1-A-01", "B": "F1-A-02", "C": "F1-A-03"}
    employees, seats = world(people)
    wanted = [("A", "F1-A-02"), ("B", "F1-A-03"), ("C", "F1-A-01")]
    plan = build_plan(wanted, employees, seats)
    assert len(plan.steps) == 4
    assert execute(plan.steps, people) == dict(wanted)


def test_any_valid_rearrangement_is_ordered_into_steps_that_never_collide():
    """Property test: random permutations with chains, cycles, free seats and a new hire."""
    rng = random.Random(20261211)
    all_seats = [f"F1-A-{n:02d}" for n in range(1, 13)]
    for _ in range(300):
        staff = [f"E{n}" for n in range(rng.randint(1, 9))]
        taken = rng.sample(all_seats, len(staff))
        people: dict[str, str | None] = dict(zip(staff, taken, strict=True))
        if rng.random() < 0.3:
            people[staff[0]] = None  # someone without a seat yet
        movers = rng.sample(staff, rng.randint(1, len(staff)))
        open_seats = [s for s in all_seats if s not in people.values() or
                      any(people[m] == s for m in movers)]
        targets = rng.sample(open_seats, len(movers))
        wanted = [(m, t) for m, t in zip(movers, targets, strict=True) if people[m] != t]
        moving = {m for m, _ in wanted}
        occupants = {seat: emp for emp, seat in people.items()}
        if not wanted or any(occupants.get(t, m) not in moving for m, t in wanted):
            continue  # someone drew their own seat while another mover wanted it: not a valid plan
        employees, seats = world(people, free=[s for s in all_seats if s not in people.values()])
        plan = build_plan(wanted, employees, seats)
        assert not plan.errors, plan.errors
        assert execute(plan.steps, people) == {**people, **dict(wanted)}
        assert len(plan.steps) <= 2 * len(wanted)


# ----- validation ------------------------------------------------------------


@pytest.mark.parametrize(("moves", "expected"), [
    ([], ["empty_plan"]),
    ([("A", "F1-A-09"), ("A", "F1-A-10")], ["duplicate_employee"]),
    ([("A", "F1-A-09"), ("B", "F1-A-09")], ["duplicate_seat"]),
    ([("Z", "F1-A-09")], ["unknown_employee"]),
    ([("A", "F9-Z-99")], ["unknown_seat"]),
    ([("A", "F1-A-01")], ["already_seated"]),
    ([("A", "F1-A-02")], ["seat_occupied"]),  # B sits there and is not part of the plan
    ([("A", "F2-L-01")], ["restricted_zone"]),
    ([("C", "F1-A-09")], ["needs_accessible_seat"]),
])
def test_invalid_plans_are_rejected_with_a_specific_reason(moves, expected):
    employees, seats = world({"A": "F1-A-01", "B": "F1-A-02", "C": "F1-A-08"},
                             free=["F1-A-09", "F1-A-10", "F2-L-01"])
    employees["C"]["needs_accessible_seat"] = True
    seats["F1-A-08"]["accessible"] = True
    seats["F2-L-01"]["restricted"] = True
    plan = build_plan(moves, employees, seats)
    assert codes(plan) == expected
    assert plan.steps == [] and plan.moves == []  # nothing half-built


def test_the_blast_radius_limit_is_checked_before_anything_else():
    employees, seats = world({}, free=[])
    plan = build_plan([(f"E{n}", f"F1-A-{n:02d}") for n in range(26)], employees, seats)
    assert codes(plan) == ["too_many_moves"]


def test_taking_an_accessible_seat_without_needing_it_is_a_warning_for_the_approver():
    employees, seats = world({"A": "F1-A-01"}, free=["F1-A-08"])
    seats["F1-A-08"]["accessible"] = True
    plan = build_plan([("A", "F1-A-08")], employees, seats)
    assert not plan.errors and [w.code for w in plan.warnings] == ["accessible_seat_taken"]


def test_an_accessible_seat_is_refused_while_another_seat_is_free_in_the_zone():
    """`spare` is what else is free in the zone. A seat the same plan hands to someone
    else no longer counts, so a group that fills the zone may still use the last desk."""
    employees, seats = world({"A": "F1-B-01", "B": "F1-B-02"}, free=["F1-A-07", "F1-A-08"])
    seats["F1-A-08"].update(accessible=True, zone_id="F1-A")
    spare = {"F1-A": ["F1-A-07"]}

    alone = build_plan([("A", "F1-A-08")], employees, seats, spare=spare)
    assert codes(alone) == ["accessible_seat_reserved"] and "F1-A-07 is free" in alone.errors[0].message

    filling_the_zone = build_plan([("A", "F1-A-08"), ("B", "F1-A-07")], employees, seats, spare=spare)
    assert not filling_the_zone.errors
    assert [w.code for w in filling_the_zone.warnings] == ["accessible_seat_taken"]

    employees["A"]["needs_accessible_seat"] = True  # the person the seat is for
    assert not build_plan([("A", "F1-A-08")], employees, seats, spare=spare).errors


def test_a_rollback_plan_skips_policy_because_it_restores_a_state_that_already_existed():
    employees, seats = world({"A": "F1-A-01"}, free=["F2-L-01"])
    seats["F2-L-01"]["restricted"] = True
    assert not build_plan([("A", "F2-L-01")], employees, seats, enforce_policy=False).errors


# ----- risk and hashing ------------------------------------------------------


def test_risk_is_computed_from_facts_about_the_plan():
    employees, seats = world({"A": "F1-A-01", "B": "F1-A-02"},
                             free=["F1-A-03", "F2-A-01", "F2-L-01"])
    employees["A"]["has_lab_clearance"] = True
    seats["F2-L-01"]["restricted"] = True
    requester = employees["A"]

    def risk(moves):
        r = build_plan(moves, employees, seats, requester=requester).risk
        return r["level"], sorted(f["code"] for f in r["flags"])

    assert risk([("A", "F1-A-03")]) == ("low", [])
    assert risk([("A", "F2-A-01")]) == ("medium", ["cross_floor"])
    assert risk([("B", "F1-A-03")]) == ("medium", ["third_party_move"])
    assert risk([("A", "F2-L-01")]) == ("high", ["cross_floor", "restricted_zone"])

    employees["B"]["manager_id"] = "A"  # moving your own report is not a third-party move
    assert risk([("B", "F1-A-03")]) == ("low", [])


def test_more_than_five_moves_is_a_bulk_move():
    people = {f"E{n}": f"F1-A-{n:02d}" for n in range(1, 7)}
    employees, seats = world(people, free=[f"F1-B-{n:02d}" for n in range(1, 7)])
    plan = build_plan([(e, s.replace("F1-A", "F1-B")) for e, s in people.items()], employees, seats)
    assert plan.risk["level"] == "high"
    assert "bulk_move" in {f["code"] for f in plan.risk["flags"]}


def test_the_plan_hash_covers_the_requester_and_every_step_detail():
    steps = [{"idx": 0, "employee_id": "A", "from_seat": "F1-A-01", "to_seat": "F1-A-02",
              "expected_version": 1}]
    base = plan_hash("E1", steps)
    assert base == plan_hash("E1", [dict(reversed(list(steps[0].items())))])  # key order is irrelevant
    assert base != plan_hash("E2", steps)
    assert base != plan_hash("E1", [{**steps[0], "to_seat": "F1-A-03"}])
    assert base != plan_hash("E1", [{**steps[0], "expected_version": 2}])
