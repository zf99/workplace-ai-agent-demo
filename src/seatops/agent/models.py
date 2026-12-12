"""Model adapters: one neutral transcript in, one `ModelTurn` out.

Two real providers, on two different wire protocols:

* DeepSeek, through the OpenAI-compatible Chat Completions API.
* OpenAI, through the Responses API, which current OpenAI models need for tool
  calling. It is used statelessly (`store=False`): the adapter sends the whole
  item list each turn, including the reasoning items the API returned.

Both are forced to answer with a tool call on every turn where the provider
allows it, because every step of this workflow is either a lookup or one of the
three terminal tools.
"""

from __future__ import annotations

import os
import time
from typing import Any

import openai
from openai import AsyncOpenAI

from .types import ModelError, ModelTurn, ToolCall, ToolSpec, Usage

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"
OPENAI_DEFAULT_MODEL = "gpt-6.1-terra"
OPENAI_DEFAULT_EFFORT = "low"


# ----- strict schemas --------------------------------------------------------


def to_strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a JSON Schema into the subset strict function calling accepts.

    Every object lists all of its properties as required and forbids extras;
    properties that were optional become nullable instead. Raises ValueError
    for a free-form object, which strict mode cannot express.
    """
    return _strict(schema)


def _strict(node: Any) -> Any:
    if isinstance(node, list):
        return [_strict(n) for n in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in ("default", "title"):
            continue
        if key in ("properties", "$defs"):  # maps of name -> schema, not keywords
            out[key] = {name: _strict(sub) for name, sub in value.items()}
        else:
            out[key] = _strict(value)
    if "properties" in out:
        required = set(node.get("required", []))
        out["properties"] = {name: sub if name in required else _nullable(sub)
                             for name, sub in out["properties"].items()}
        out["required"] = list(out["properties"])
        out["additionalProperties"] = False
    elif out.get("type") == "object":
        raise ValueError("free-form objects cannot be expressed in strict mode")
    return out


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    options = schema.get("anyOf")
    if options is not None:
        if any(o.get("type") == "null" for o in options):
            return schema
        return {**schema, "anyOf": [*options, {"type": "null"}]}
    return {"anyOf": [schema, {"type": "null"}]}


def _parameters(spec: ToolSpec, strict: bool) -> tuple[dict[str, Any], bool]:
    """The schema to send for a tool, and whether it is being sent as strict."""
    if strict:
        try:
            return to_strict_schema(spec.parameters), True
        except ValueError:
            pass
    return spec.parameters, False


def _api_error(provider: str, exc: Exception) -> ModelError:
    status = getattr(exc, "status_code", None)
    detail = getattr(exc, "message", None) or str(exc)
    return ModelError(f"{provider} API error{f' {status}' if status else ''}: {detail}"[:500])


# ----- Chat Completions (DeepSeek) -------------------------------------------


class ChatCompletionsModel:
    """An OpenAI-compatible Chat Completions endpoint. Used for DeepSeek."""

    def __init__(self, *, label: str, model: str, client: AsyncOpenAI, thinking: bool = False,
                 strict: bool = False, max_tokens: int = 4096, provider: str = "DeepSeek") -> None:
        self.label, self.model, self.client = label, model, client
        self.thinking, self.strict, self.max_tokens, self.provider = thinking, strict, max_tokens, provider

    def wire_messages(self, transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for item in transcript:
            role = item["role"]
            if role in ("system", "user"):
                messages.append({"role": role, "content": item["text"]})
            elif role == "assistant":
                message: dict[str, Any] = {"role": "assistant", "content": item["text"] or ""}
                if item["tool_calls"]:
                    message["tool_calls"] = [
                        {"id": c["id"], "type": "function",
                         "function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in item["tool_calls"]]
                # In thinking mode DeepSeek rejects a tool conversation that
                # does not hand its reasoning_content back.
                if (reasoning := item["state"].get("reasoning_content")) is not None:
                    message["reasoning_content"] = reasoning
                messages.append(message)
            else:
                messages.append({"role": "tool", "tool_call_id": item["call_id"],
                                 "content": item["output"]})
        return messages

    def wire_tools(self, tools: list[ToolSpec]) -> list[dict[str, Any]]:
        wired = []
        for spec in tools:
            parameters, strict = _parameters(spec, self.strict)
            function: dict[str, Any] = {"name": spec.name, "description": spec.description,
                                        "parameters": parameters}
            if strict:
                function["strict"] = True
            wired.append({"type": "function", "function": function})
        return wired

    def request(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model, "messages": self.wire_messages(transcript),
            "tools": self.wire_tools(tools), "max_tokens": self.max_tokens,
        }
        if self.thinking:
            # Thinking mode rejects tool_choice="required" and ignores temperature.
            request["tool_choice"] = "auto"
            request["extra_body"] = {"thinking": {"type": "enabled"}}
        else:
            request["tool_choice"] = "required"
            request["temperature"] = 0
            request["extra_body"] = {"thinking": {"type": "disabled"}}
        return request

    async def complete(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> ModelTurn:
        started = time.perf_counter()
        try:
            response = await self.client.chat.completions.create(**self.request(transcript, tools))
        except openai.OpenAIError as exc:
            raise _api_error(self.provider, exc) from exc
        if not response.choices:
            raise ModelError(f"{self.provider} returned no choices")
        choice = response.choices[0]
        if choice.finish_reason == "length":
            raise ModelError(f"{self.provider} stopped at max_tokens before finishing its answer")
        message = choice.message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments or "{}")
                 for c in (message.tool_calls or []) if c.type == "function"]
        reasoning = getattr(message, "reasoning_content", None)
        usage = Usage()
        if response.usage:
            details = response.usage.completion_tokens_details
            usage = Usage(response.usage.prompt_tokens, response.usage.completion_tokens,
                          (details.reasoning_tokens or 0) if details else 0)
        return ModelTurn(text=message.content or None, tool_calls=calls, usage=usage,
                         state={"reasoning_content": reasoning} if reasoning is not None else {},
                         latency_ms=(time.perf_counter() - started) * 1000)


# ----- Responses API (OpenAI) ------------------------------------------------


def _replayable(output_items: list[dict[str, Any]]) -> bool:
    """With `store=False` a reasoning item is only usable with its encrypted content.
    Without it the turn is rebuilt from the neutral transcript instead."""
    return all(item.get("encrypted_content") for item in output_items
               if item.get("type") == "reasoning")


class ResponsesModel:
    """OpenAI's Responses API, used statelessly."""

    def __init__(self, *, label: str, model: str, client: AsyncOpenAI,
                 reasoning_effort: str | None = "low", strict: bool = True,
                 max_output_tokens: int = 8000) -> None:
        self.label, self.model, self.client = label, model, client
        self.reasoning_effort, self.strict, self.max_output_tokens = reasoning_effort, strict, max_output_tokens

    def wire_input(self, transcript: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        instructions, items = "", []
        for item in transcript:
            role = item["role"]
            if role == "system":
                instructions = item["text"]
            elif role == "user":
                items.append({"role": "user", "content": item["text"]})
            elif role == "assistant":
                produced = item["state"].get("output_items")
                if produced and _replayable(produced):
                    # Hand back exactly what the API produced, reasoning items
                    # included, which a stateless tool loop requires.
                    items.extend(produced)
                else:  # a turn from another provider, or one that cannot be replayed as-is
                    if item["text"]:
                        items.append({"role": "assistant", "content": item["text"]})
                    items.extend({"type": "function_call", "call_id": c["id"], "name": c["name"],
                                  "arguments": c["arguments"]} for c in item["tool_calls"])
            else:
                items.append({"type": "function_call_output", "call_id": item["call_id"],
                              "output": item["output"]})
        return instructions, items

    def wire_tools(self, tools: list[ToolSpec]) -> list[dict[str, Any]]:
        wired = []
        for spec in tools:
            parameters, strict = _parameters(spec, self.strict)
            wired.append({"type": "function", "name": spec.name, "description": spec.description,
                          "parameters": parameters, "strict": strict})
        return wired

    def request(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> dict[str, Any]:
        instructions, items = self.wire_input(transcript)
        request: dict[str, Any] = {
            "model": self.model, "instructions": instructions, "input": items,
            "tools": self.wire_tools(tools), "tool_choice": "required",
            "parallel_tool_calls": True, "store": False,
            # Nothing is stored server-side, so reasoning has to travel with the
            # transcript: ask for it in the encrypted form that can be sent back.
            "include": ["reasoning.encrypted_content"],
            "max_output_tokens": self.max_output_tokens,
        }
        if self.reasoning_effort:
            request["reasoning"] = {"effort": self.reasoning_effort}
        return request

    async def complete(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> ModelTurn:
        started = time.perf_counter()
        try:
            response = await self.client.responses.create(**self.request(transcript, tools))
        except openai.OpenAIError as exc:
            raise _api_error("OpenAI", exc) from exc
        if response.status == "incomplete":
            reason = response.incomplete_details.reason if response.incomplete_details else "unknown"
            raise ModelError(f"OpenAI response incomplete: {reason}")
        if response.error:
            raise ModelError(f"OpenAI response failed: {response.error.message}")
        items = [item.model_dump(mode="json", exclude_unset=True) for item in response.output]
        calls = [ToolCall(i["call_id"], i["name"], i.get("arguments") or "{}")
                 for i in items if i.get("type") == "function_call"]
        usage = Usage()
        if response.usage:
            details = response.usage.output_tokens_details
            usage = Usage(response.usage.input_tokens, response.usage.output_tokens,
                          (details.reasoning_tokens or 0) if details else 0)
        return ModelTurn(text=response.output_text or None, tool_calls=calls, usage=usage,
                         state={"output_items": items},
                         latency_ms=(time.perf_counter() - started) * 1000)


# ----- factory ---------------------------------------------------------------


def _flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on", "enabled")


def available_models() -> list[dict[str, Any]]:
    """What the UI and CLI can offer, and why an option is unavailable."""
    deepseek = os.environ.get("DEEPSEEK_MODEL") or DEEPSEEK_DEFAULT_MODEL
    openai_model = os.environ.get("OPENAI_MODEL") or OPENAI_DEFAULT_MODEL
    return [
        {"id": "offline", "label": "Offline rules (no API key)", "available": True, "reason": None},
        {"id": "deepseek",
         "label": f"DeepSeek · {deepseek}" + (" · thinking" if _flag("DEEPSEEK_THINKING", False) else ""),
         "available": bool(os.environ.get("DEEPSEEK_API_KEY")),
         "reason": None if os.environ.get("DEEPSEEK_API_KEY") else "Set DEEPSEEK_API_KEY in .env"},
        {"id": "openai", "label": f"OpenAI · {openai_model}",
         "available": bool(os.environ.get("OPENAI_API_KEY")),
         "reason": None if os.environ.get("OPENAI_API_KEY") else "Set OPENAI_API_KEY in .env"},
    ]


def make_model(spec: str) -> Any:
    """Build a model from `provider[:model-id][+option]`.

    `deepseek`, `openai:gpt-6-luna`, `deepseek:deepseek-v4-pro+thinking`. An option that
    changes how the model behaves is part of its label, so two configurations of one
    model never share a report or a baseline.
    """
    spec, *options = spec.split("+")
    provider, _, model_id = spec.partition(":")
    if unknown := [o for o in options if (provider, o) != ("deepseek", "thinking")]:
        raise ModelError(f"Unknown model option {unknown[0]!r} for {provider}. "
                         "The only option is +thinking, for deepseek.")
    if provider == "offline":
        from .offline import HeuristicModel

        return HeuristicModel()
    if provider == "deepseek":
        key = os.environ.get("DEEPSEEK_API_KEY")
        if not key:
            raise ModelError("DEEPSEEK_API_KEY is not set. Add it to .env or use --model offline.")
        model_id = model_id or os.environ.get("DEEPSEEK_MODEL") or DEEPSEEK_DEFAULT_MODEL
        strict = _flag("DEEPSEEK_STRICT_TOOLS", False)
        base_url = os.environ.get("DEEPSEEK_BASE_URL") or DEEPSEEK_BASE_URL
        if strict and not base_url.rstrip("/").endswith("/beta"):
            base_url = base_url.rstrip("/") + "/beta"  # strict tools are a beta feature
        thinking = "thinking" in options or _flag("DEEPSEEK_THINKING", False)
        return ChatCompletionsModel(
            label=f"deepseek:{model_id}" + ("+thinking" if thinking else ""), model=model_id,
            client=AsyncOpenAI(api_key=key, base_url=base_url, max_retries=3, timeout=120),
            thinking=thinking, strict=strict)
    if provider == "openai":
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise ModelError("OPENAI_API_KEY is not set. Add it to .env or use --model offline.")
        model_id = model_id or os.environ.get("OPENAI_MODEL") or OPENAI_DEFAULT_MODEL
        effort = os.environ.get("OPENAI_REASONING_EFFORT") or OPENAI_DEFAULT_EFFORT
        return ResponsesModel(
            label=f"openai:{model_id}" + ("" if effort == OPENAI_DEFAULT_EFFORT else f"+{effort}"),
            model=model_id,
            client=AsyncOpenAI(api_key=key, base_url=os.environ.get("OPENAI_BASE_URL") or None,
                               max_retries=3, timeout=120),
            reasoning_effort=effort, strict=_flag("OPENAI_STRICT_TOOLS", True))
    raise ModelError(f"Unknown model provider {provider!r}. Use offline, deepseek or openai.")
