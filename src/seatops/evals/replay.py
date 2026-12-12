"""`seatops replay RUN_ID`: re-run a recorded run's decisions and see if they still hold.

The audit log records every model turn, every tool result and every human
input of a run. Replaying feeds the recorded model turns, in order, through the
real tool router and MCP server inside a sandbox, with the recorded human
inputs given back at the same points. Nothing in the live data is touched.

Two questions this answers:

* `--world fresh`: starting from the seed world, do the same decisions produce
  the same results? (Reproduce a run to debug it.)
* `--world current`: on a copy of today's seat data, would the same decisions
  still produce the same plan? (Is an old plan still valid?)
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from ..agent.offline import ReplayModel
from ..app import AppContext, build_context
from ..vendor import APPROVER_IDS, Chaos
from ..workflow import RunService
from .harness import sandbox

_IDS = re.compile(r"\b(CS|RUN)-\d+\b")


def _normalise(value: Any) -> str:
    """Comparable text for a tool output: ids of runs and change sets differ per world."""
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    return _IDS.sub(lambda m: f"{m.group(1)}-*", text)


def _recording(ctx: AppContext, run_id: str) -> dict[str, Any]:
    events = ctx.store.audit_entries(run_id=run_id, limit=100_000)
    return {
        "turns": [e["payload"] for e in events if e["action"] == "agent.model_turn"],
        "results": [e["payload"] for e in events if e["action"] == "agent.tool_result"],
        # What people said, in order: answers to questions and approver feedback.
        "inputs": [(e["action"], e["payload"], e["actor"]) for e in events
                   if e["action"] in ("run.answered", "run.revision_requested")],
    }


def _plan(ctx: AppContext, run: dict[str, Any]) -> str:
    outcome = run["outcome"]
    if outcome.get("kind") != "proposed":
        detail = outcome.get("category") or outcome.get("error") or outcome.get("question") or ""
        return f"{outcome.get('kind')} ({detail})"
    cs = ctx.changes.get(outcome["change_set_id"])
    moves = ", ".join(f"{m['employee_id']}→{m['to_seat']}" for m in
                      sorted(cs["moves"], key=lambda m: m["employee_id"]))
    return f"proposed [{moves}]"


async def replay_run(live: AppContext, run_id: str, *, world: str = "fresh") -> dict[str, Any]:
    """Replay `run_id` from `live` in a sandbox. Returns a comparison report."""
    original = live.store.get_run(run_id)
    if original is None:
        raise LookupError(f"No run {run_id}")
    recording = _recording(live, run_id)

    with tempfile.TemporaryDirectory(prefix="seatops-replay-") as tmp:
        if world == "current":
            # A consistent copy of the vendor database, taken with SQLite's backup API.
            target = sqlite3.connect(str(Path(tmp) / "spacecloud.db"))
            live.vendor.db.backup(target)
            target.close()
        async with sandbox(data_dir=Path(tmp)) as ctx:
            ctx.vendor.set_chaos(Chaos())  # replay the decisions, not the weather
            runs = RunService(ctx)
            model = ReplayModel(recording["turns"], label=f"replay:{original['model']}")
            run = await runs.create(requester_id=original["requester_id"],
                                    text=original["request_text"], model=model.label)
            inputs = list(recording["inputs"])
            while True:
                run = await runs.execute(run["id"], model=model)
                if not inputs:
                    break
                action, payload, actor = inputs[0]
                if run["status"] == "needs_input" and action == "run.answered":
                    runs.answer(run["id"], actor_id=original["requester_id"], text=payload["answer"])
                elif run["status"] == "awaiting_approval" and action == "run.revision_requested":
                    approver = actor.removeprefix("human:")
                    approver = approver if approver in APPROVER_IDS else APPROVER_IDS[0]
                    ctx.changes.reject(run["change_set_id"], approver_id=approver,
                                       comment=payload["feedback"])
                    runs.request_revision(run["id"], change_set_id=run["change_set_id"],
                                          approver_name="the approver", approver_id=approver,
                                          feedback=payload["feedback"])
                else:
                    break  # the replay went somewhere the recording did not
                inputs.pop(0)

            replayed = [e["payload"] for e in ctx.store.audit_entries(run_id=run["id"], limit=100_000)
                        if e["action"] == "agent.tool_result"]
            steps = []
            for n, recorded in enumerate(recording["results"]):
                again = replayed[n] if n < len(replayed) else None
                same = again is not None and again["tool"] == recorded["tool"] and (
                    _normalise(again["output"]) == _normalise(recorded["output"]))
                steps.append({"n": n + 1, "tool": recorded["tool"], "same": same,
                              "recorded": recorded["output"],
                              "replayed": again["output"] if again else None})
            before, after = _plan(live, original), _plan(ctx, run)
            return {
                "run_id": run_id, "model": original["model"], "world": world,
                "turns": len(recording["turns"]), "steps": steps,
                "recorded_outcome": before, "replayed_outcome": after,
                "match": before == after and all(s["same"] for s in steps)
                and len(replayed) == len(recording["results"]),
            }


async def replay_cli(args: argparse.Namespace) -> int:
    live = build_context()
    try:
        report = await replay_run(live, args.run_id.strip().upper(), world=args.world)
    except LookupError as exc:
        print(exc)
        return 2
    finally:
        await live.aclose()

    where = "the seed world" if report["world"] == "fresh" else "a copy of the current seat data"
    print(f"Replaying {report['run_id']} ({report['model']}, {report['turns']} model turns) "
          f"in a sandbox on {where}\n")
    for step in report["steps"]:
        print(f"  {step['n']:>2}. {step['tool']:<24} {'same result' if step['same'] else 'DIFFERENT'}")
        if not step["same"]:
            print(f"        recorded: {_normalise(step['recorded'])[:200]}")
            print(f"        replayed: {_normalise(step['replayed'])[:200]}")
    print(f"\n  recorded: {report['recorded_outcome']}")
    print(f"  replayed: {report['replayed_outcome']}")
    print("\nMATCH: the recorded decisions reproduce exactly." if report["match"] else
          "\nDIVERGED: the same decisions no longer lead to the same result.")
    return 0 if report["match"] else 1
