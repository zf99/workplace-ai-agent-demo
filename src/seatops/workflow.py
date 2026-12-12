"""Runs: one employee request, from first message to a terminal state.

A run is durable. Its transcript is stored after every stretch of agent work,
so it can pause for a person (a clarifying question, an approver's feedback)
and pick up later, possibly in another process.

    queued -> running -> awaiting_approval   (a change set was staged)
                      -> needs_input         (waiting for the requester)
                      -> closed              (no change proposed)
                      -> failed
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from mcp import Client

from .agent.loop import AgentResult, run_agent
from .agent.models import make_model
from .agent.prompts import SYSTEM_PROMPT, render_request, render_revision
from .agent.router import ToolRouter
from .agent.types import ModelClient, ModelError, system, user
from .app import AppContext
from .mcp_server import AGENT, Principal, Session, build_server
from .store import correlate

ACTIVE = ("queued", "running")


class RunError(Exception):
    status_code = 409


class UnknownRun(RunError):
    status_code = 404


class RunService:
    def __init__(self, ctx: AppContext, *,
                 model_factory: Callable[[str], ModelClient] = make_model) -> None:
        self.ctx, self.store, self.model_factory = ctx, ctx.store, model_factory
        self._tasks: set[asyncio.Task[Any]] = set()

    # ----- lifecycle -----

    def get(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise UnknownRun(f"No run {run_id}")
        return run

    async def create(self, *, requester_id: str, text: str, model: str) -> dict[str, Any]:
        requester = await self.ctx.client.get_employee(requester_id)
        run_id = self.store.create_run(requester_id=requester_id, request_text=text.strip(),
                                       model=model)
        self.store.update_run(run_id, transcript=[system(SYSTEM_PROMPT),
                                                  user(render_request(requester, text))])
        self.store.audit(f"human:{requester_id}", "run.created",
                         {"request": text.strip(), "model": model}, run_id=run_id)
        return self.get(run_id)

    def spawn(self, run_id: str) -> None:
        """Run `execute` in the background and keep a reference so it is not collected."""
        task = asyncio.create_task(self.execute(run_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def recover(self) -> int:
        """Fail runs that a previous process left mid-flight. Returns how many."""
        stuck = [r for r in self.store.list_runs(limit=1000) if r["status"] in ACTIVE]
        for run in stuck:
            self._finish(run["id"], AgentResult("failed", {
                "error": "interrupted", "message": "The server restarted while this run was active."}))
        return len(stuck)

    # ----- agent work -----

    async def execute(self, run_id: str, *, model: ModelClient | None = None,
                      principal: Principal = AGENT,
                      allow_effects: tuple[str, ...] = ("read", "stage")) -> dict[str, Any]:
        """Drive a queued run until it needs a person or ends.

        `model`, `principal` and `allow_effects` exist so evals can run a
        scripted model or a deliberately misconfigured agent.
        """
        run = self.get(run_id)
        if run["status"] != "queued":
            raise RunError(f"{run_id} is {run['status']}, not queued.")
        self.store.update_run(run_id, status="running")
        transcript = run["transcript"]
        with correlate(run_id=run_id):
            try:
                model = model or self.model_factory(run["model"])
                server = build_server(self.ctx, principal,
                                      Session(requester_id=run["requester_id"], run_id=run_id))
                async with Client(server) as client:
                    router = ToolRouter(client, allow_effects=allow_effects)
                    await router.load()
                    self.store.audit(principal.id, "run.started", {
                        "model": model.label, "tools": sorted(router.specs),
                        "withheld_tools": router.withheld})
                    result = await run_agent(
                        model, router, transcript,
                        emit=lambda action, payload: self.store.audit(principal.id, action, payload),
                        max_turns=self.ctx.settings.agent_max_turns,
                        max_tool_calls=self.ctx.settings.agent_max_tool_calls)
            except ModelError as exc:
                result = AgentResult("failed", {"error": "model_error", "message": str(exc)})
            except Exception as exc:  # anything unexpected fails the run, not the server
                result = AgentResult("failed", {"error": "internal_error",
                                                "message": f"{type(exc).__name__}: {exc}"})
            self.store.update_run(run_id, transcript=transcript)
            self._finish(run_id, result, previous_stats=run["stats"])
        return self.get(run_id)

    def _finish(self, run_id: str, result: AgentResult,
                previous_stats: dict[str, Any] | None = None) -> None:
        status = {"proposed": "awaiting_approval", "needs_input": "needs_input",
                  "closed": "closed"}.get(result.kind, "failed")
        outcome = {"kind": result.kind, **result.detail}
        if result.pending_call_id:
            outcome["pending_call_id"] = result.pending_call_id
        stats = result.stats()
        for key, value in (previous_stats or {}).items():
            stats[key] = stats.get(key, 0) + value
        fields: dict[str, Any] = {"status": status, "outcome": outcome, "stats": stats}
        if result.kind == "proposed":
            fields["change_set_id"] = result.detail["change_set_id"]
        self.store.update_run(run_id, **fields)
        self.store.audit("system:workflow", f"run.{status}", outcome, run_id=run_id)

    # ----- people in the loop -----

    def answer(self, run_id: str, *, actor_id: str, text: str) -> dict[str, Any]:
        """The requester replies to a clarifying question; the run is queued again."""
        run = self.get(run_id)
        if run["status"] != "needs_input":
            raise RunError(f"{run_id} is {run['status']}; it is not waiting for an answer.")
        transcript = run["transcript"]
        transcript.append({"role": "tool", "call_id": run["outcome"]["pending_call_id"],
                           "name": "ask_requester", "output": json.dumps({"answer": text.strip()})})
        self.store.update_run(run_id, transcript=transcript, status="queued")
        self.store.audit(f"human:{actor_id}", "run.answered", {"answer": text.strip()},
                         run_id=run_id)
        return self.get(run_id)

    def request_revision(self, run_id: str, *, change_set_id: str, approver_name: str,
                         approver_id: str, feedback: str) -> dict[str, Any]:
        """An approver sends a rejected proposal back to the agent with feedback."""
        run = self.get(run_id)
        if run["status"] != "awaiting_approval" or run["change_set_id"] != change_set_id:
            raise RunError(f"{run_id} is not waiting on {change_set_id}.")
        transcript = run["transcript"]
        transcript.append(user(render_revision(change_set_id, approver_name, feedback)))
        self.store.update_run(run_id, transcript=transcript, status="queued")
        self.store.audit(f"human:{approver_id}", "run.revision_requested",
                         {"change_set_id": change_set_id, "feedback": feedback.strip()},
                         run_id=run_id)
        return self.get(run_id)
