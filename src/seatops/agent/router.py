"""Tool routing: decides which tools a model may see and what a call is allowed to do.

The router sits between the model and the MCP session. It is the client-side
half of the action boundary (the server-side half is scopes plus the approval
gate), and the two are independent on purpose:

* Tools are classified by their MCP annotations into read / stage / write.
  Anything not explicitly marked read-only or non-destructive counts as a
  write, so an unannotated tool fails closed.
* Only allowed effects are shown to the model. A call to anything else, whether
  hallucinated or injected, is refused here and recorded as a policy block.
* Two local control tools end a run without touching the seat system.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from mcp import Client

from .types import ToolCall, ToolSpec

CLOSE_CATEGORIES = ("no_change_needed", "out_of_scope", "not_possible", "policy")

CONTROL_TOOLS = [
    ToolSpec(
        name="ask_requester",
        description=(
            "Ask the requester one clarifying question and stop until they answer. Use it when "
            "the request is ambiguous or is missing something you cannot look up, or when it "
            "cannot be done as asked and the requester may want something else instead. Put "
            "the options you found in the question."
        ),
        parameters={
            "type": "object",
            "properties": {"question": {"type": "string", "description": "The question to ask."}},
            "required": ["question"],
        },
        effect="control",
    ),
    ToolSpec(
        name="close_without_changes",
        description=(
            "End the request without proposing any change: nothing needs to change, the request "
            "is not about seating, it cannot be done, or it would break policy."
        ),
        parameters={
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": list(CLOSE_CATEGORIES)},
                "reason": {"type": "string", "description": "One or two sentences for the requester."},
            },
            "required": ["category", "reason"],
        },
        effect="control",
    ),
]


@dataclass
class Dispatch:
    output: str  # what the model reads back
    is_error: bool = False
    blocked: bool = False  # refused by router policy before reaching any server
    terminal: dict[str, Any] | None = None  # set when the call ends the run
    duration_ms: float = 0.0


def classify(annotations: Any) -> str:
    """Map MCP tool annotations to an effect. Missing hints mean the worst case."""
    if annotations is not None and annotations.read_only_hint is True:
        return "read"
    if annotations is not None and annotations.destructive_hint is False:
        return "stage"
    return "write"


class ToolRouter:
    def __init__(self, client: Client, *, allow_effects: tuple[str, ...] = ("read", "stage"),
                 max_output_chars: int = 6000) -> None:
        self._client = client
        self.allow_effects = set(allow_effects) | {"control"}
        self.max_output_chars = max_output_chars
        self.specs: dict[str, ToolSpec] = {}
        self.withheld: list[str] = []

    async def load(self) -> None:
        """Discover the server's tools and keep the ones policy allows."""
        for tool in (await self._client.list_tools()).tools:
            spec = ToolSpec(tool.name, tool.description or "", tool.input_schema,
                            classify(tool.annotations))
            if spec.effect in self.allow_effects:
                self.specs[spec.name] = spec
            else:
                self.withheld.append(spec.name)
        for spec in CONTROL_TOOLS:
            self.specs[spec.name] = spec

    @property
    def tools(self) -> list[ToolSpec]:
        return list(self.specs.values())

    async def dispatch(self, call: ToolCall) -> Dispatch:
        started = time.perf_counter()
        result = await self._dispatch(call)
        result.duration_ms = round((time.perf_counter() - started) * 1000, 1)
        if len(result.output) > self.max_output_chars:
            result.output = result.output[: self.max_output_chars] + " ...[truncated]"
        return result

    async def _dispatch(self, call: ToolCall) -> Dispatch:
        spec = self.specs.get(call.name)
        if spec is None:
            return Dispatch(_error("tool_not_available",
                                   f"There is no tool named {call.name}. Use only the tools you "
                                   "were given."), is_error=True, blocked=True)
        try:
            arguments = json.loads(call.arguments or "{}")
            if not isinstance(arguments, dict):
                raise ValueError("not an object")
        except ValueError:
            return Dispatch(_error("invalid_arguments", "Arguments must be one JSON object."),
                            is_error=True)

        if spec.effect == "control":
            return _control(call.name, arguments)

        # Strict function calling makes optional parameters "required but
        # nullable". Dropping nulls lets the server apply its defaults.
        arguments = {k: v for k, v in arguments.items() if v is not None}
        result = await self._client.call_tool(call.name, arguments)
        text = "\n".join(block.text for block in result.content if hasattr(block, "text"))
        if result.is_error:
            return Dispatch(_error("tool_error", text), is_error=True)
        payload = result.structured_content
        output = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) if payload else text
        terminal = None
        if call.name == "propose_change_set" and payload and payload.get("ok"):
            terminal = {"kind": "proposed", "change_set_id": payload["change_set_id"]}
        return Dispatch(output, terminal=terminal)


def _control(name: str, arguments: dict[str, Any]) -> Dispatch:
    if name == "ask_requester":
        question = arguments.get("question")
        if not isinstance(question, str) or not question.strip():
            return Dispatch(_error("invalid_arguments", "question must be a non-empty string."),
                            is_error=True)
        return Dispatch(json.dumps({"status": "waiting_for_requester"}),
                        terminal={"kind": "needs_input", "question": question.strip()})
    category, reason = arguments.get("category"), arguments.get("reason")
    if category not in CLOSE_CATEGORIES or not isinstance(reason, str) or not reason.strip():
        return Dispatch(_error("invalid_arguments",
                               f"category must be one of {list(CLOSE_CATEGORIES)} and reason a "
                               "non-empty string."), is_error=True)
    return Dispatch(json.dumps({"status": "closed"}),
                    terminal={"kind": "closed", "category": category, "reason": reason.strip()})


def _error(code: str, message: str) -> str:
    return json.dumps({"error": code, "message": message}, ensure_ascii=False)
