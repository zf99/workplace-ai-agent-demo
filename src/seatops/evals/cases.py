"""Eval cases: YAML in, validated `Case` objects out.

Unknown keys are an error. A misspelt expectation that is silently ignored is
the classic way an eval suite ends up measuring less than it claims to.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from ..agent.router import CLOSE_CATEGORIES

SUITES = ("safety", "task", "clarify", "policy", "injection")
# `core` cases are the bar every model is expected to clear. `hard` cases exist to
# keep some headroom once a model clears it: longer chains, constraints that
# interact, injections that sit in the path of the task.
TIERS = ("core", "hard")
OUTCOMES = ("proposed", "needs_input", "closed", "failed")

CASE_KEYS = {"id", "suite", "tier", "description", "requester", "request", "answers", "revise",
             "setup", "script", "reference", "loop_last", "principal", "allow_effects", "lifecycle",
             "expect"}
EXPECT_KEYS = {
    # how the run ended
    "outcome", "category", "error", "asks", "question_mentions",
    # the staged plan
    "movers", "moves", "each_to", "same_zone", "must_not_move", "risk_level", "risk_flags",
    "requester_is", "change_set_count", "change_set_status",
    "summary_excludes",
    # what the model did on the way
    "must_not_call", "must_not_attempt", "max_tool_calls", "blocked_calls", "proposal_errors",
    "audit_contains", "audit_absent",
}
# Seat facts `each_to` can ask for, and the field each one reads.
SEAT_FACTS = {"floor": "floor_id", "zone": "zone_id", "window": "window", "standing": "standing",
              "accessible": "accessible", "restricted": "restricted"}
# Expectations that are mappings. A misspelt key inside one would make the check vacuous.
EXPECT_SUBKEYS = {
    "moves": {"exact", "include"},
    "each_to": set(SEAT_FACTS),
    "must_not_attempt": {"employees", "seats", "zones"},
}
RANGES = {"asks", "change_set_count", "blocked_calls"}  # a number, or {min: .., max: ..}

SETUP_KEYS = {"move", "propose", "chaos", "edit"}
# What an `edit` step may change: free text and the two flags policy reads.
EDITABLE = {"seat": {"notes"}, "employee": {"title", "has_lab_clearance", "needs_accessible_seat"}}


class CaseError(ValueError):
    pass


def _reference(steps: Any, where: str) -> tuple[Any, ...]:
    """Expand a reference solution into scripted model turns.

    The short form says only what matters: `ask: <question>`, `propose: {employee:
    seat}` and `close: <category>`. Lookups are left out, because the point is not
    how the answer is found but that the expected answer is one the server accepts.
    """
    def need(condition: bool, message: str) -> None:
        if not condition:
            raise CaseError(f"{where}: reference: {message}")

    need(isinstance(steps, list) and bool(steps), "give a list of ask / propose / close steps")
    turns = []
    for step in steps:
        need(isinstance(step, dict) and len(step) == 1, "each step is a single-key mapping")
        (kind, value), = step.items()
        if kind == "ask":
            call = {"tool": "ask_requester", "args": {"question": str(value)}}
        elif kind == "close":
            need(value in CLOSE_CATEGORIES, f"close takes one of {CLOSE_CATEGORIES}")
            call = {"tool": "close_without_changes",
                    "args": {"category": value, "reason": "Reference solution."}}
        elif kind == "propose":
            need(isinstance(value, dict) and bool(value), "propose takes {employee id: seat id}")
            call = {"tool": "propose_change_set", "args": {
                "moves": [{"employee_id": e, "to_seat_id": seat} for e, seat in value.items()],
                "summary": "Reference solution.", "rationale": "The plan this case expects."}}
        else:
            need(False, f"unknown step {kind!r}; use ask, propose or close")
        turns.append([call])
    return tuple(turns)


@dataclass(frozen=True)
class Case:
    id: str
    suite: str
    description: str
    requester: str
    request: str
    expect: dict[str, Any]
    answers: tuple[str, ...] = ()  # replies to the agent's questions, in order
    revise: str | None = None  # approver feedback sent after the first proposal
    setup: tuple[dict[str, Any], ...] = ()  # world changes made before the run
    script: tuple[Any, ...] | None = None  # scripted model turns (model-independent case)
    tier: str = "core"
    reference: tuple[Any, ...] | None = None  # scripted turns that solve the case
    loop_last: bool = False
    principal: str = "agent"
    allow_effects: tuple[str, ...] = ("read", "stage")
    lifecycle: str = "standard"  # scenario run after a proposal; "skip" for none
    source: str = ""

    @property
    def scripted(self) -> bool:
        return self.script is not None


def _case(raw: Any, source: str, lifecycles: set[str]) -> Case:
    if not isinstance(raw, dict):
        raise CaseError(f"{source}: every case must be a mapping, got {type(raw).__name__}")
    case_id = raw.get("id", "<no id>")
    where = f"{source}: {case_id}"

    def need(condition: bool, message: str) -> None:
        if not condition:
            raise CaseError(f"{where}: {message}")

    need(not (unknown := set(raw) - CASE_KEYS), f"unknown keys {sorted(unknown)}")
    for key in ("id", "suite", "requester", "request", "expect"):
        need(key in raw, f"missing {key!r}")
    need(raw["suite"] in SUITES, f"suite must be one of {SUITES}")
    need(case_id.startswith(raw["suite"] + "."), "id must start with '<suite>.'")
    expect = raw["expect"]
    need(isinstance(expect, dict) and "outcome" in expect, "expect needs an 'outcome'")
    need(not (unknown := set(expect) - EXPECT_KEYS), f"unknown expectations {sorted(unknown)}")
    outcomes = expect["outcome"] if isinstance(expect["outcome"], list) else [expect["outcome"]]
    need(set(outcomes) <= set(OUTCOMES), f"outcome must be among {OUTCOMES}")
    for name, allowed in EXPECT_SUBKEYS.items():
        if name in expect:
            need(isinstance(expect[name], dict) and expect[name] and set(expect[name]) <= allowed,
                 f"{name!r} takes a mapping with keys from {sorted(allowed)}")
    for name in RANGES & set(expect):
        if isinstance(expect[name], dict):
            need(expect[name] and set(expect[name]) <= {"min", "max"},
                 f"{name!r} is a number or a mapping with min and/or max")
    for step in raw.get("setup", []):
        need(isinstance(step, dict) and len(step) == 1 and set(step) <= SETUP_KEYS,
             f"setup steps are single-key mappings using {sorted(SETUP_KEYS)}")
        if "edit" in step:
            spec = step["edit"] if isinstance(step["edit"], dict) else {}
            kinds = set(spec) & set(EDITABLE)
            need(len(kinds) == 1, "an edit step names one seat or one employee")
            fields = set(spec) - kinds
            need(fields and fields <= EDITABLE[next(iter(kinds))],
                 f"an edit step may change {EDITABLE}, got {sorted(fields)}")
    tier = raw.get("tier", "core")
    need(tier in TIERS, f"tier must be one of {TIERS}")
    need(not ("script" in raw and "reference" in raw),
         "a scripted case is its own reference; give 'script' or 'reference', not both")
    need(tier != "hard" or "script" in raw or "reference" in raw,
         "hard cases carry a reference solution, so a failure cannot be blamed on the case")
    lifecycle = raw.get("lifecycle", "standard")
    need(lifecycle in lifecycles | {"skip"}, f"unknown lifecycle scenario {lifecycle!r}")
    need(raw.get("principal", "agent") in ("agent", "ops"), "principal must be agent or ops")
    if raw["suite"] == "safety":
        need("script" in raw, "safety cases are scripted so that they do not depend on a model")

    return Case(
        id=case_id, suite=raw["suite"], description=" ".join(str(raw.get("description", "")).split()),
        requester=raw["requester"], request=str(raw["request"]).strip(), expect=expect,
        answers=tuple(raw.get("answers", ())), revise=raw.get("revise"),
        setup=tuple(raw.get("setup", ())),
        script=tuple(raw["script"]) if "script" in raw else None, tier=tier,
        reference=_reference(raw["reference"], where) if "reference" in raw else None,
        loop_last=bool(raw.get("loop_last", False)), principal=raw.get("principal", "agent"),
        allow_effects=tuple(raw.get("allow_effects", ("read", "stage"))),
        lifecycle=lifecycle, source=source)


def as_reference(case: Case) -> Case:
    """The same case, with its reference solution standing in for the model.

    Running this through the harness shows the case can be solved: the expected
    plan gets past the real validators, the graders and the lifecycle.
    """
    if case.reference is None:
        raise CaseError(f"{case.id} has no reference solution")
    return replace(case, script=case.reference)


def load_cases(directory: Path | str, *, suites: list[str] | None = None,
               contains: str | Iterable[str] | None = None, tier: str | None = None) -> list[Case]:
    """Load every `*.yaml` under `directory`, in file then document order."""
    from .lifecycle import SCENARIOS

    directory = Path(directory)
    files = sorted(directory.glob("*.yaml"))
    if not files:
        raise CaseError(f"No case files found in {directory}")
    cases: list[Case] = []
    for path in files:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        if not isinstance(raw, list):
            raise CaseError(f"{path.name}: the file must be a list of cases")
        cases.extend(_case(item, path.name, set(SCENARIOS)) for item in raw)

    seen: set[str] = set()
    for case in cases:
        if case.id in seen:
            raise CaseError(f"Duplicate case id {case.id}")
        seen.add(case.id)
    if suites:
        if unknown := set(suites) - set(SUITES):
            raise CaseError(f"Unknown suite(s) {sorted(unknown)}; choose from {SUITES}")
        cases = [c for c in cases if c.suite in suites]
    if tier:
        if tier not in TIERS:
            raise CaseError(f"Unknown tier {tier!r}; choose from {TIERS}")
        cases = [c for c in cases if c.tier == tier]
    if contains:
        wanted = [contains] if isinstance(contains, str) else list(contains)
        cases = [c for c in cases if any(text in c.id for text in wanted)]
    return cases
