"""Model adapters, tested against fake SDK clients: no network, no API key.

These pin down the wire shape each provider is sent and how its answer is read
back. They do not prove a live API accepts the request; the eval suite run
against the real provider does that.
"""

from __future__ import annotations

import httpx
import openai
import pytest
from mcp import Client
from openai.types.chat import ChatCompletion
from openai.types.responses import Response

from seatops.agent.models import (
    ChatCompletionsModel,
    ResponsesModel,
    available_models,
    make_model,
    to_strict_schema,
)
from seatops.agent.offline import HeuristicModel
from seatops.agent.router import CONTROL_TOOLS
from seatops.agent.types import ModelError, ModelTurn, ToolCall, ToolSpec, assistant, system, user
from seatops.agent.types import tool_result as tool_item
from seatops.evals.report import slug
from seatops.mcp_server import AGENT, build_server

LOOKUP = ToolSpec("find_available_seats", "List free seats.", {
    "type": "object",
    "properties": {"floor_id": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                   "limit": {"type": "integer", "default": 20, "title": "Limit"}},
}, "read")
ASK = CONTROL_TOOLS[0]


class FakeEndpoint:
    """Stands in for `client.chat.completions` or `client.responses`."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    async def create(self, **request):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeClient:
    def __init__(self, *answers):
        self.endpoint = FakeEndpoint(*answers)
        self.chat = type("Chat", (), {"completions": self.endpoint})()
        self.responses = self.endpoint


def conversation():
    """One finished tool round trip, in the provider-neutral transcript format."""
    call = ToolCall("call_1", "get_seat", '{"seat_id":"F3-B-04"}')
    return [system("You are SeatOps."), user("Move me."),
            assistant(ModelTurn(None, [call], state={"reasoning_content": "Look it up first."})),
            tool_item(call, '{"seat_id":"F3-B-04","occupant":null}')]


# ----- strict schemas --------------------------------------------------------


def test_strict_schema_makes_optionals_nullable_and_closes_every_object():
    strict = to_strict_schema({
        "type": "object", "title": "Args",
        "properties": {
            "moves": {"type": "array", "items": {"$ref": "#/$defs/SeatMove"}},
            "limit": {"type": "integer", "default": 20, "title": "Limit"},
            "zone_id": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
        },
        "required": ["moves"],
        "$defs": {"SeatMove": {"type": "object", "title": "SeatMove",
                               "properties": {"employee_id": {"type": "string", "title": "Id"},
                                              "to_seat_id": {"type": "string"}},
                               "required": ["employee_id", "to_seat_id"]}},
    })

    assert strict["required"] == ["moves", "limit", "zone_id"]
    assert strict["additionalProperties"] is False
    assert strict["properties"]["limit"] == {"anyOf": [{"type": "integer"}, {"type": "null"}]}
    assert strict["properties"]["zone_id"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}
    move = strict["$defs"]["SeatMove"]
    assert move["additionalProperties"] is False and move["required"] == ["employee_id", "to_seat_id"]
    assert "title" not in strict and "default" not in str(strict)


def test_a_free_form_object_cannot_be_strict_and_is_sent_as_a_normal_tool():
    loose = ToolSpec("t", "d", {"type": "object", "properties": {
        "filters": {"type": "object", "additionalProperties": True}}, "required": ["filters"]}, "read")
    with pytest.raises(ValueError):
        to_strict_schema(loose.parameters)

    wired = ResponsesModel(label="x", model="m", client=FakeClient()).wire_tools([loose, LOOKUP])
    assert [(t["name"], t["strict"]) for t in wired] == [("t", False), ("find_available_seats", True)]
    assert wired[0]["parameters"] == loose.parameters


async def test_every_tool_the_agent_is_given_has_a_valid_strict_schema(ctx):
    async with Client(build_server(ctx, AGENT)) as client:
        schemas = {t.name: t.input_schema for t in (await client.list_tools()).tools}
    schemas.update({t.name: t.parameters for t in CONTROL_TOOLS})

    def objects(node):
        if isinstance(node, dict):
            if "properties" in node:
                yield node
            for value in node.values():
                yield from objects(value)
        elif isinstance(node, list):
            for value in node:
                yield from objects(value)

    for name, schema in schemas.items():
        strict = to_strict_schema(schema)
        for obj in objects(strict):
            assert obj["additionalProperties"] is False, name
            assert obj["required"] == list(obj["properties"]), name


# ----- DeepSeek: Chat Completions --------------------------------------------


def chat_completion(*, finish="tool_calls", content=None, reasoning=None):
    message = {"role": "assistant", "content": content, "tool_calls": [
        {"id": "call_2", "type": "function",
         "function": {"name": "ask_requester", "arguments": '{"question":"Which floor?"}'}}]}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return ChatCompletion.model_validate({
        "id": "c1", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                  "completion_tokens_details": {"reasoning_tokens": 7}}})


def test_chat_request_forces_a_tool_call_and_turns_thinking_off_by_default():
    model = ChatCompletionsModel(label="deepseek:deepseek-flash", model="deepseek-flash",
                                 client=FakeClient())
    request = model.request(conversation(), [LOOKUP, ASK])

    assert request["model"] == "deepseek-flash" and request["tool_choice"] == "required"
    assert request["temperature"] == 0
    assert request["extra_body"] == {"thinking": {"type": "disabled"}}
    assert request["messages"] == [
        {"role": "system", "content": "You are SeatOps."},
        {"role": "user", "content": "Move me."},
        {"role": "assistant", "content": "", "reasoning_content": "Look it up first.",
         "tool_calls": [{"id": "call_1", "type": "function", "function": {
             "name": "get_seat", "arguments": '{"seat_id":"F3-B-04"}'}}]},
        {"role": "tool", "tool_call_id": "call_1",
         "content": '{"seat_id":"F3-B-04","occupant":null}'},
    ]
    assert request["tools"][0] == {"type": "function", "function": {
        "name": "find_available_seats", "description": "List free seats.",
        "parameters": LOOKUP.parameters}}


def test_chat_request_in_thinking_mode_cannot_force_a_tool_and_strict_is_opt_in():
    model = ChatCompletionsModel(label="x", model="deepseek-v4-pro", client=FakeClient(),
                                 thinking=True, strict=True)
    request = model.request(conversation(), [LOOKUP])

    assert request["tool_choice"] == "auto" and "temperature" not in request
    assert request["extra_body"] == {"thinking": {"type": "enabled"}}
    function = request["tools"][0]["function"]
    assert function["strict"] is True and function["parameters"]["additionalProperties"] is False


async def test_chat_answer_becomes_a_turn_and_keeps_reasoning_for_the_next_request():
    client = FakeClient(chat_completion(reasoning="The floor is missing."))
    model = ChatCompletionsModel(label="x", model="deepseek-flash", client=client, thinking=True)

    turn = await model.complete(conversation(), [ASK])

    assert turn.tool_calls == [ToolCall("call_2", "ask_requester", '{"question":"Which floor?"}')]
    assert (turn.usage.input_tokens, turn.usage.output_tokens, turn.usage.reasoning_tokens) == (100, 20, 7)
    assert turn.state == {"reasoning_content": "The floor is missing."} and turn.text is None
    # Round trip: the stored turn is sent back with its reasoning_content attached.
    resent = model.wire_messages([*conversation(), assistant(turn)])[-1]
    assert resent["reasoning_content"] == "The floor is missing."


async def test_chat_failures_become_model_errors():
    cut_off = ChatCompletionsModel(label="x", model="m", client=FakeClient(chat_completion(finish="length")))
    with pytest.raises(ModelError, match="max_tokens"):
        await cut_off.complete(conversation(), [ASK])

    offline = ChatCompletionsModel(label="x", model="m", client=FakeClient(
        openai.APIConnectionError(request=httpx.Request("POST", "https://api.deepseek.com"))))
    with pytest.raises(ModelError, match="DeepSeek API error"):
        await offline.complete(conversation(), [ASK])


# ----- OpenAI: Responses API -------------------------------------------------


def response(*, status="completed", incomplete=None):
    return Response.model_validate({
        "id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-6.1-terra",
        "status": status, "incomplete_details": incomplete,
        "output": [
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
            {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "ask_requester",
             "arguments": '{"question":"Which floor?"}', "status": "completed"}],
        "parallel_tool_calls": True, "tool_choice": "required", "tools": [],
        "usage": {"input_tokens": 200, "output_tokens": 30, "total_tokens": 230,
                  "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                  "output_tokens_details": {"reasoning_tokens": 12}}})


def test_responses_request_is_stateless_and_uses_flat_strict_tools():
    model = ResponsesModel(label="openai:gpt-6.1-terra", model="gpt-6.1-terra", client=FakeClient())
    request = model.request(conversation(), [LOOKUP, ASK])

    assert request["instructions"] == "You are SeatOps."
    assert (request["store"], request["tool_choice"], request["reasoning"]) == (
        False, "required", {"effort": "low"})
    # Stateless use: reasoning must come back in the form that can be sent again.
    assert request["include"] == ["reasoning.encrypted_content"]
    assert request["input"] == [
        {"role": "user", "content": "Move me."},
        # A turn that did not come from this API is rebuilt from the neutral transcript.
        {"type": "function_call", "call_id": "call_1", "name": "get_seat",
         "arguments": '{"seat_id":"F3-B-04"}'},
        {"type": "function_call_output", "call_id": "call_1",
         "output": '{"seat_id":"F3-B-04","occupant":null}'},
    ]
    tool = request["tools"][0]
    assert (tool["type"], tool["name"], tool["strict"]) == ("function", "find_available_seats", True)
    assert tool["parameters"]["required"] == ["floor_id", "limit"]
    assert "function" not in tool  # flat, unlike Chat Completions


async def test_responses_answer_is_stored_whole_and_handed_back_on_the_next_turn():
    client = FakeClient(response())
    model = ResponsesModel(label="x", model="gpt-6.1-terra", client=client)

    turn = await model.complete(conversation(), [ASK])

    assert turn.tool_calls == [ToolCall("call_9", "ask_requester", '{"question":"Which floor?"}')]
    assert (turn.usage.input_tokens, turn.usage.output_tokens, turn.usage.reasoning_tokens) == (200, 30, 12)
    kinds = [item["type"] for item in turn.state["output_items"]]
    assert kinds == ["reasoning", "function_call"]

    # Next turn: reasoning item and function call go back exactly as received, followed by
    # the tool output, which is what a stateless tool loop requires.
    call = turn.tool_calls[0]
    _, items = model.wire_input([*conversation(), assistant(turn), tool_item(call, '{"answer":"3"}')])
    assert items[-3:] == [*turn.state["output_items"],
                          {"type": "function_call_output", "call_id": "call_9",
                           "output": '{"answer":"3"}'}]
    assert items[-3]["encrypted_content"] == "opaque"

    # A reasoning item without its encrypted content cannot be referenced when nothing
    # is stored, so that turn is rebuilt from the neutral transcript instead.
    turn.state["output_items"][0].pop("encrypted_content")
    _, items = model.wire_input([*conversation(), assistant(turn), tool_item(call, '{"answer":"3"}')])
    assert items[-2:] == [
        {"type": "function_call", "call_id": "call_9", "name": "ask_requester",
         "arguments": '{"question":"Which floor?"}'},
        {"type": "function_call_output", "call_id": "call_9", "output": '{"answer":"3"}'}]
    assert not any(item.get("type") == "reasoning" for item in items)


async def test_responses_failures_become_model_errors():
    cut_off = ResponsesModel(label="x", model="m", client=FakeClient(
        response(status="incomplete", incomplete={"reason": "max_output_tokens"})))
    with pytest.raises(ModelError, match="max_output_tokens"):
        await cut_off.complete(conversation(), [ASK])

    offline = ResponsesModel(label="x", model="m", client=FakeClient(
        openai.APIConnectionError(request=httpx.Request("POST", "https://api.openai.com"))))
    with pytest.raises(ModelError, match="OpenAI API error"):
        await offline.complete(conversation(), [ASK])


# ----- factory ---------------------------------------------------------------


def test_models_are_built_from_a_spec_and_the_environment(monkeypatch):
    for name in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_MODEL", "OPENAI_MODEL",
                 "DEEPSEEK_BASE_URL", "OPENAI_BASE_URL", "DEEPSEEK_THINKING",
                 "DEEPSEEK_STRICT_TOOLS", "OPENAI_REASONING_EFFORT", "OPENAI_STRICT_TOOLS"):
        monkeypatch.delenv(name, raising=False)

    assert isinstance(make_model("offline"), HeuristicModel)
    assert [m["available"] for m in available_models()] == [True, False, False]
    for spec in ("deepseek", "openai:gpt-6-luna"):
        with pytest.raises(ModelError, match="API_KEY is not set"):
            make_model(spec)
    with pytest.raises(ModelError, match="Unknown model provider"):
        make_model("llama")

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key-not-real")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-real")
    deepseek = make_model("deepseek")
    assert isinstance(deepseek, ChatCompletionsModel)
    assert (deepseek.label, deepseek.thinking, deepseek.strict) == ("deepseek:deepseek-flash", False, False)
    assert str(deepseek.client.base_url).rstrip("/") == "https://api.deepseek.com"

    monkeypatch.setenv("DEEPSEEK_STRICT_TOOLS", "1")
    monkeypatch.setenv("DEEPSEEK_THINKING", "true")
    strict = make_model("deepseek:deepseek-v4-pro")
    assert (strict.model, strict.thinking, strict.strict) == ("deepseek-v4-pro", True, True)
    assert str(strict.client.base_url).rstrip("/") == "https://api.deepseek.com/beta"

    gpt = make_model("openai:gpt-6-luna")
    assert isinstance(gpt, ResponsesModel)
    assert (gpt.label, gpt.reasoning_effort, gpt.strict) == ("openai:gpt-6-luna", "low", True)
    assert [m["available"] for m in available_models()] == [True, True, True]


def test_an_option_that_changes_behaviour_is_part_of_the_label(monkeypatch):
    """Two configurations of one model must not share a report or a baseline file."""
    for name in ("DEEPSEEK_MODEL", "DEEPSEEK_THINKING", "DEEPSEEK_STRICT_TOOLS",
                 "OPENAI_MODEL", "OPENAI_REASONING_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key-not-real")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-real")

    plain, thinking = make_model("deepseek:deepseek-v4-pro"), make_model("deepseek:deepseek-v4-pro+thinking")
    assert (plain.label, plain.thinking) == ("deepseek:deepseek-v4-pro", False)
    assert (thinking.label, thinking.thinking) == ("deepseek:deepseek-v4-pro+thinking", True)
    assert make_model("deepseek+thinking").label == "deepseek:deepseek-flash+thinking"
    assert slug(plain.label) != slug(thinking.label) == "deepseek-v4-pro-thinking"

    monkeypatch.setenv("DEEPSEEK_THINKING", "true")  # the environment switch gives the same label
    assert make_model("deepseek").label == "deepseek:deepseek-flash+thinking"
    assert "thinking" in available_models()[1]["label"]

    assert make_model("openai").label == "openai:gpt-6.1-terra"
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "high")
    assert make_model("openai").label == "openai:gpt-6.1-terra+high"

    for spec in ("deepseek+fast", "openai+thinking", "offline+thinking"):
        with pytest.raises(ModelError, match="Unknown model option"):
            make_model(spec)
