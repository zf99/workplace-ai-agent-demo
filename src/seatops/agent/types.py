"""Provider-neutral types shared by the agent loop, the router and the model adapters.

The transcript is a list of plain dicts so it can be stored as JSON and resumed
later (after a clarifying question, or after an approver asks for changes):

    {"role": "system",    "text": ...}
    {"role": "user",      "text": ...}
    {"role": "assistant", "text": ..., "tool_calls": [{"id", "name", "arguments"}], "state": {...}}
    {"role": "tool",      "call_id": ..., "name": ..., "output": ...}

`state` is opaque to everything except the adapter that produced it. It carries
whatever that provider needs to see again on the next turn (reasoning items,
reasoning_content).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON text, exactly as the model produced it


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.reasoning_tokens += other.reasoning_tokens


@dataclass
class ModelTurn:
    text: str | None
    tool_calls: list[ToolCall]
    usage: Usage = field(default_factory=Usage)
    state: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema of the arguments
    effect: str  # "read" | "stage" | "write" | "control"


class ModelClient(Protocol):
    label: str

    async def complete(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> ModelTurn: ...


class ModelError(Exception):
    """The model API failed in a way this run cannot recover from."""


def system(text: str) -> dict[str, Any]:
    return {"role": "system", "text": text}


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "text": text}


def assistant(turn: ModelTurn) -> dict[str, Any]:
    return {"role": "assistant", "text": turn.text,
            "tool_calls": [asdict(c) for c in turn.tool_calls], "state": turn.state}


def tool_result(call: ToolCall, output: str) -> dict[str, Any]:
    return {"role": "tool", "call_id": call.id, "name": call.name, "output": output}
