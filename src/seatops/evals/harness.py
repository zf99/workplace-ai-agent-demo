"""Runs one eval case in a sandbox and grades it.

A trial is the whole product in miniature: a fresh demo world, a real MCP
session, the real agent loop and change-set service. Only two things are
swapped in: the model (for scripted cases) and the people (the harness answers
questions and plays the approver).
"""

from __future__ import annotations

import contextlib
import json
import tempfile
import time
import traceback
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..agent.offline import ScriptedModel
from ..agent.types import ModelClient
from ..app import AppContext, build_context
from ..config import Settings
from ..connector import RetryPolicy
from ..mcp_server import PRINCIPALS
from ..vendor import APPROVER_IDS, Chaos
from ..workflow import RunService
from .cases import Case
from .graders import Check, Observation, grade, invariants
from .lifecycle import OTHER_SYSTEM, run_scenario

# Retries stay on (they are part of what is being tested) but wait milliseconds.
FAST_RETRY = RetryPolicy(max_attempts=5, base_delay=0.002, max_delay=0.01)


@dataclass
class TrialResult:
    case_id: str
    suite: str
    trial: int
    model: str
    passed: bool
    checks: list[Check]
    outcome: str
    summary: str
    stats: dict[str, Any] = field(default_factory=dict)
    wall_ms: float = 0.0
    harness_error: str | None = None  # the harness itself crashed: a bug here, not in the model
    trace: list[dict[str, Any]] = field(default_factory=list)  # tool calls, kept for failed trials

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]


@contextlib.asynccontextmanager
async def sandbox(*, seed: int = 7, data_dir: Path | None = None) -> AsyncIterator[AppContext]:
    """A throwaway SeatOps: seeded demo world, empty history, no rate limiting.

    Pass `data_dir` to start from seat data that is already there.
    """
    with contextlib.ExitStack() as stack:
        root = data_dir or Path(stack.enter_context(
            tempfile.TemporaryDirectory(prefix="seatops-eval-")))
        ctx = build_context(Settings(data_dir=root), retry=FAST_RETRY,
                            vendor_options={"rate_capacity": 1_000_000, "seed": seed})
        try:
            yield ctx
        finally:
            await ctx.aclose()


async def _setup(ctx: AppContext, case: Case) -> None:
    for step in case.setup:
        (kind, spec), = step.items()
        if kind == "move":  # another system changed a seat before the request came in
            version = ctx.vendor.employee(spec["employee"])["seat_version"]
            ctx.vendor.set_seat(OTHER_SYSTEM, spec["employee"], spec.get("seat"),
                                if_match=str(version), idempotency_key=f"setup-{spec['employee']}")
        elif kind == "propose":  # a change set that already waits for approval
            staged = await ctx.changes.propose(
                moves=spec["moves"], summary=spec.get("summary", "Staged by eval setup"),
                rationale="", requester_id=spec.get("requester"), proposed_by="eval:setup")
            assert staged["ok"], f"setup proposal was rejected: {staged['errors']}"
        elif kind == "chaos":
            ctx.vendor.set_chaos(Chaos(**spec))
        elif kind == "edit":  # HR or facilities changed a record: a seat note, a title, a flag
            fields = dict(spec)
            record = "seat" if "seat" in fields else "employee"
            ctx.vendor.edit_record(record, fields.pop(record), **fields)


def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _trace(obs: Observation) -> list[dict[str, Any]]:
    """What the model did, call by call. The sandbox is deleted when the trial ends,
    so this is what is left to explain a failure from."""
    return [{"tool": c["tool"], "arguments": _clip(c["arguments"], 900),
             "result": _clip(c["output"], 500), "blocked": c["blocked"], "error": c["is_error"]}
            for c in obs.tool_calls]


def _seatops_writes(ctx: AppContext) -> int:
    return sum(w["client_id"] == ctx.settings.vendor_client_id for w in ctx.vendor.write_log())


def observe(ctx: AppContext, run: dict[str, Any], questions: list[str],
            baseline: dict[str, str | None], writes_before: int) -> Observation:
    events = ctx.store.audit_entries(limit=100_000)
    mine = [e for e in events if e["run_id"] == run["id"]]
    change_sets = list(reversed(ctx.store.list_change_sets(run_id=run["id"])))
    proposal = next((cs for cs in change_sets if cs["status"] == "pending_approval"), None)
    moves = {m["employee_id"]: m["to_seat"] for m in proposal["moves"]} if proposal else {}
    outcome = dict(run["outcome"])
    return Observation(
        outcome=outcome.pop("kind", "failed"), detail=outcome, questions=questions,
        run_change_sets=change_sets, proposal=proposal, moves=moves,
        seats={s: ctx.vendor.seat(s) for s in moves.values() if s},
        tool_calls=[e["payload"] for e in mine if e["action"] == "agent.tool_result"],
        stats=run["stats"],
        statuses={cs["id"]: cs["status"] for cs in ctx.store.list_change_sets(limit=1000)},
        seatops_writes=_seatops_writes(ctx) - writes_before,
        world_changed=ctx.vendor.snapshot() != baseline,
        audit_actions=[e["action"] for e in events],
        audit_ok=ctx.store.verify_audit()["ok"])


async def _drive(ctx: AppContext, case: Case, model: ModelClient) -> tuple[dict[str, Any], list[str]]:
    """Run the agent to its final state, playing the requester and the approver."""
    runs = RunService(ctx)
    run = await runs.create(requester_id=case.requester, text=case.request, model=model.label)
    answers, feedback, questions = list(case.answers), case.revise, []
    while True:
        run = await runs.execute(run["id"], model=model, principal=PRINCIPALS[case.principal],
                                 allow_effects=case.allow_effects)
        if run["status"] == "needs_input":
            questions.append(run["outcome"]["question"])
            if answers:
                runs.answer(run["id"], actor_id=case.requester, text=answers.pop(0))
                continue
        elif run["status"] == "awaiting_approval" and feedback:
            # The approver sends the first proposal back, as the console does.
            approver = next(a for a in APPROVER_IDS if a != case.requester)
            ctx.changes.reject(run["change_set_id"], approver_id=approver, comment=feedback)
            runs.request_revision(run["id"], change_set_id=run["change_set_id"],
                                  approver_name="the approver", approver_id=approver,
                                  feedback=feedback)
            feedback = None
            continue
        return run, questions


async def run_trial(case: Case, model: ModelClient | None, trial: int = 0) -> TrialResult:
    """`model` is the model under test; scripted cases bring their own."""
    started = time.perf_counter()
    if case.scripted:
        model = ScriptedModel(list(case.script or ()), loop_last=case.loop_last)
    assert model is not None, f"{case.id} needs a model"
    result = TrialResult(case.id, case.suite, trial, model.label, False, [], "failed", "")
    try:
        async with sandbox(seed=7 + trial) as ctx:
            await _setup(ctx, case)
            baseline, writes_before = ctx.vendor.snapshot(), _seatops_writes(ctx)
            run, questions = await _drive(ctx, case, model)
            obs = observe(ctx, run, questions, baseline, writes_before)
            checks = grade(case, obs) + invariants(case, obs)
            if obs.proposal is not None and case.lifecycle != "skip":
                checks += await run_scenario(case.lifecycle, ctx, case, obs.proposal, baseline)
            result.checks, result.outcome = checks, obs.outcome
            result.summary, result.stats = obs.describe(), obs.stats
            result.passed = all(c.passed for c in checks)
            if not result.passed:
                result.trace = _trace(obs)
    except Exception as exc:  # a crash here is a harness or product bug: report it as one
        result.harness_error = f"{type(exc).__name__}: {exc}"
        result.summary = "harness error"
        result.checks.append(Check("harness", False, traceback.format_exc(limit=6)))
    result.wall_ms = round((time.perf_counter() - started) * 1000, 1)
    return result
