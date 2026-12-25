import json

import httpx
import pytest

from agnes.config import ModelSpec
from agnes.llm import Finish, LLMClient, LLMError, Thinking, ToolCall, build_payload, parse_delta

SPEC = ModelSpec(
    role="chat",
    base_url="http://box:11434/v1",
    model="some-model",
    params={"temperature": 0.7, "reasoning_effort": "none"},
)
HELLO = [{"role": "user", "content": "hello"}]


def sse(obj) -> str:
    return "data: " + json.dumps(obj) + "\n"


def delta(**fields) -> str:
    return sse({"choices": [{"index": 0, "delta": fields}]})


STREAM = "".join(
    [
        delta(role="assistant", content=""),
        "\n",
        delta(reasoning="hmm"),
        delta(content="Good"),
        "\n",
        delta(content=" evening"),
        delta(content=", sir."),
        sse({"choices": [], "usage": {"completion_tokens": 3}}),
        "data: [DONE]\n",
    ]
)


def client(handler, spec=SPEC) -> LLMClient:
    return LLMClient(spec, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


# --- build_payload -----------------------------------------------------------


def test_payload_carries_model_messages_stream_flag_and_default_params():
    payload = build_payload(SPEC, HELLO, stream=True)
    assert payload == {
        "model": "some-model",
        "messages": HELLO,
        "stream": True,
        "temperature": 0.7,
        "reasoning_effort": "none",
    }


def test_overrides_win_over_default_params():
    payload = build_payload(SPEC, HELLO, stream=False, overrides={"temperature": 0, "max_tokens": 50})
    assert payload["temperature"] == 0
    assert payload["max_tokens"] == 50
    assert payload["stream"] is False


def test_building_a_payload_leaves_the_spec_untouched():
    build_payload(SPEC, HELLO, stream=True, overrides={"temperature": 0})
    assert SPEC.params == {"temperature": 0.7, "reasoning_effort": "none"}


# --- parse_delta -------------------------------------------------------------


def test_a_content_line_yields_its_delta_with_whitespace_intact():
    assert parse_delta(delta(content="Good")) == {"content": "Good"}
    assert parse_delta(delta(content=" evening"))["content"] == " evening"
    assert parse_delta(delta(content="\n"))["content"] == "\n"


@pytest.mark.parametrize(
    "line",
    ["", "\n", ": keep-alive\n", "data: [DONE]\n", sse({"choices": [], "usage": {"completion_tokens": 2}})],
)
def test_lines_that_carry_nothing_are_ignored(line):
    assert parse_delta(line) is None


# --- LLMClient ---------------------------------------------------------------


async def test_stream_yields_only_the_answer_pieces():
    llm = client(lambda request: httpx.Response(200, text=STREAM))
    assert [piece async for piece in llm.stream(HELLO)] == ["Good", " evening", ", sir."]


async def test_complete_joins_the_pieces():
    llm = client(lambda request: httpx.Response(200, text=STREAM))
    assert await llm.complete(HELLO) == "Good evening, sir."


async def test_request_goes_to_chat_completions_with_the_payload():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text=STREAM)

    await client(handler).complete(HELLO, max_tokens=50)
    assert str(seen[0].url) == "http://box:11434/v1/chat/completions"
    body = json.loads(seen[0].content)
    assert body["model"] == "some-model"
    assert body["stream"] is True
    assert body["max_tokens"] == 50
    assert "authorization" not in seen[0].headers


async def test_api_key_is_sent_as_a_bearer_token():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text=STREAM)

    spec = ModelSpec(role="chat", base_url="http://box/v1", model="m", api_key="s3cret")
    await client(handler, spec).complete(HELLO)
    assert seen[0].headers["authorization"] == "Bearer s3cret"


async def test_an_error_status_becomes_an_llm_error_with_the_servers_message():
    llm = client(lambda request: httpx.Response(404, text='{"error": "model not found"}'))
    with pytest.raises(LLMError, match="404.*model not found"):
        await llm.complete(HELLO)


async def test_an_unreachable_server_becomes_an_llm_error():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(LLMError, match="some-model"):
        await client(handler).complete(HELLO)


# --- tool calls --------------------------------------------------------------

TOOLS = [{"type": "function", "function": {"name": "search_web", "parameters": {"type": "object"}}}]


def call_chunk(index, call_id=None, name=None, arguments=None) -> str:
    function = {k: v for k, v in (("name", name), ("arguments", arguments)) if v is not None}
    piece = {"index": index, "function": function}
    if call_id:
        piece.update(id=call_id, type="function")
    return delta(tool_calls=[piece])


async def test_tools_are_offered_to_the_model_only_when_given():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, text=STREAM)

    llm = client(handler)
    await llm.complete(HELLO)
    [_ async for _ in llm.respond(HELLO, tools=TOOLS)]
    assert "tools" not in seen[0]
    assert seen[1]["tools"] == TOOLS


async def test_a_tool_call_sent_whole_is_yielded_after_the_text():
    # How Ollama sends them: one chunk, arguments complete.
    body = delta(content="Let me check.") + call_chunk(0, "call_a", "search_web", '{"query":"nikkei","news":true}') + "data: [DONE]\n"
    llm = client(lambda request: httpx.Response(200, text=body))
    assert [item async for item in llm.respond(HELLO, tools=TOOLS)] == [
        "Let me check.",
        ToolCall(id="call_a", name="search_web", arguments='{"query":"nikkei","news":true}'),
        Finish(None),
    ]


async def test_a_tool_call_sent_in_fragments_is_put_back_together():
    # How OpenAI-style servers send them: name first, then the arguments in pieces.
    body = (
        call_chunk(0, "call_a", "search_web", "")
        + call_chunk(0, arguments='{"que')
        + call_chunk(1, "call_b", "read_page", '{"url":')
        + call_chunk(0, arguments='ry":"x"}')
        + call_chunk(1, arguments='"https://e.com"}')
    )
    llm = client(lambda request: httpx.Response(200, text=body))
    assert [item async for item in llm.respond(HELLO, tools=TOOLS)] == [
        ToolCall(id="call_a", name="search_web", arguments='{"query":"x"}'),
        ToolCall(id="call_b", name="read_page", arguments='{"url":"https://e.com"}'),
        Finish(None),
    ]


async def test_a_tool_call_with_no_id_or_with_arguments_as_an_object_still_works():
    body = delta(tool_calls=[{"function": {"name": "search_web", "arguments": {"query": "x"}}}])
    llm = client(lambda request: httpx.Response(200, text=body))
    assert [item async for item in llm.respond(HELLO, tools=TOOLS)] == [
        ToolCall(id="call_0", name="search_web", arguments='{"query": "x"}'),
        Finish(None),
    ]


async def test_plain_streaming_drops_tool_calls_and_keeps_text():
    body = delta(content="Hi") + call_chunk(0, "call_a", "search_web", "{}")
    llm = client(lambda request: httpx.Response(200, text=body))
    assert await llm.complete(HELLO) == "Hi"


def test_a_tool_call_is_echoed_back_to_the_model_in_the_shape_it_expects():
    call = ToolCall(id="call_a", name="search_web", arguments='{"query":"x"}')
    assert call.as_message() == {
        "id": "call_a",
        "type": "function",
        "function": {"name": "search_web", "arguments": '{"query":"x"}'},
    }


@pytest.mark.parametrize("reason", ["stop", "length", "tool_calls"])
async def test_the_reason_the_model_stopped_is_reported_last(reason):
    body = delta(content="Hi") + sse({"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}) + "data: [DONE]\n"
    llm = client(lambda request: httpx.Response(200, text=body))
    assert [item async for item in llm.respond(HELLO)] == ["Hi", Finish(reason)]


@pytest.mark.parametrize("field", ["reasoning", "reasoning_content"])
async def test_reasoning_is_announced_once_and_none_of_it_is_passed_on(field):
    body = delta(**{field: "Let me"}) + delta(**{field: " add that up."}) + delta(content="6:05.") + "data: [DONE]\n"
    llm = client(lambda request: httpx.Response(200, text=body))
    assert [item async for item in llm.respond(HELLO)] == [Thinking(), "6:05.", Finish(None)]
    assert await llm.complete(HELLO) == "6:05."


async def test_a_reply_without_reasoning_announces_none():
    llm = client(lambda request: httpx.Response(200, text=delta(reasoning="") + delta(content="Hi") + "data: [DONE]\n"))
    assert [item async for item in llm.respond(HELLO)] == ["Hi", Finish(None)]
