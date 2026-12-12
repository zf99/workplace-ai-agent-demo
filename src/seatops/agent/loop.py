"""The agent loop: model turn -> tool calls -> results, until a terminal action.

Every run ends in exactly one of four ways: a change set was staged
(`proposed`), the agent asked the requester something (`needs_input`), it closed
the request (`closed`), or it failed. Failure is the default for anything
unexpected: running out of budget, never choosing a terminal action, or a model
API error all fail closed with nothing staged.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .router import ToolRouter
from .types import ModelClient, ModelError, Usage, assistant, tool_result, user

Emit = Callable[[str, dict[str, Any]], None]

REMINDER = (
    "You replied without calling a tool. Finish by calling exactly one of propose_change_set, "
    "ask_requester or close_without_changes."
)


@dataclass
class AgentResult:
    kind: str  # "proposed" | "needs_input" | "closed" | "failed"
    detail: dict[str, Any] = field(default_factory=dict)
    pending_call_id: str | None = None  # the ask_requester call awaiting an answer
    turns: int = 0
    tool_calls: int = 0
    blocked_calls: int = 0
    usage: Usage = field(default_factory=Usage)
    model_ms: float = 0.0

    def stats(self) -> dict[str, Any]:
        return {"turns": self.turns, "tool_calls": self.tool_calls,
                "blocked_calls": self.blocked_calls, "model_ms": round(self.model_ms),
                "input_tokens": self.usage.input_tokens, "output_tokens": self.usage.output_tokens,
                "reasoning_tokens": self.usage.reasoning_tokens}


def _maybe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


async def run_agent(model: ModelClient, router: ToolRouter, transcript: list[dict[str, Any]], *,
                    emit: Emit, max_turns: int = 14, max_tool_calls: int = 28) -> AgentResult:
    """Drive `transcript` forward in place until the run reaches a terminal state."""
    result = AgentResult(kind="failed")
    reminders = 0

    def fail(code: str, message: str) -> AgentResult:
        result.kind, result.detail = "failed", {"error": code, "message": message}
        return result

    while result.turns < max_turns:
        try:
            turn = await model.complete(transcript, router.tools)
        except ModelError as exc:
            return fail("model_error", str(exc))
        result.turns += 1
        result.usage.add(turn.usage)
        result.model_ms += turn.latency_ms
        transcript.append(assistant(turn))
        emit("agent.model_turn", {
            "turn": result.turns, "model": model.label, "text": turn.text,
            "tool_calls": [{"id": c.id, "name": c.name, "arguments": _maybe_json(c.arguments)}
                           for c in turn.tool_calls],
            "latency_ms": round(turn.latency_ms),
            "input_tokens": turn.usage.input_tokens, "output_tokens": turn.usage.output_tokens})

        if not turn.tool_calls:
            reminders += 1
            if reminders > 2:
                return fail("no_terminal_action", "The model kept answering in prose instead of "
                                                  "choosing a terminal tool.")
            transcript.append(user(REMINDER))
            continue

        terminal: dict[str, Any] | None = None
        for call in turn.tool_calls:
            if terminal is not None:
                # The run already ended on an earlier call in this turn.
                transcript.append(tool_result(call, json.dumps({"skipped": "run already finished"})))
                continue
            if result.tool_calls >= max_tool_calls:
                transcript.append(tool_result(call, json.dumps({"skipped": "tool budget exhausted"})))
                continue
            result.tool_calls += 1
            outcome = await router.dispatch(call)
            if outcome.blocked:
                result.blocked_calls += 1
                emit("policy.blocked_tool_call", {"tool": call.name,
                                                  "arguments": _maybe_json(call.arguments)})
            emit("agent.tool_result", {
                "call_id": call.id, "tool": call.name, "arguments": _maybe_json(call.arguments),
                "output": _maybe_json(outcome.output), "is_error": outcome.is_error,
                "blocked": outcome.blocked, "duration_ms": outcome.duration_ms})
            if outcome.terminal and outcome.terminal["kind"] == "needs_input":
                # Leave this call unanswered: the requester's reply becomes its result.
                result.pending_call_id = call.id
            else:
                transcript.append(tool_result(call, outcome.output))
            terminal = outcome.terminal

        if terminal is not None:
            result.kind = terminal["kind"]
            result.detail = {k: v for k, v in terminal.items() if k != "kind"}
            return result
        if result.tool_calls >= max_tool_calls:
            return fail("budget_exceeded", f"Stopped after {max_tool_calls} tool calls without a "
                                           "terminal action.")

    return fail("budget_exceeded", f"Stopped after {max_turns} model turns without a terminal action.")
