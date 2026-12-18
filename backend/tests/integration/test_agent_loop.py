"""Golden tests for the agent loop, driven by a scripted fake LLM.

They pin the behaviour of both entry points -- ``api.generate_reply``
(non-streaming) and ``api.stream_model_response`` (SSE) -- so the loop can be
refactored safely (roadmap 2.3/2.4). No network, database or llama-server is
used: ``api.client`` is replaced by ``FakeChatClient``, ``api.save_exchange``
by a recorder; tools run through the real registry and executor.
"""

from __future__ import annotations

import httpx2 as httpx
import openai
import pytest

from llm import ErrorCode, LLMError

import api
from tests.fakes.fake_llm import (
    FakeChatClient,
    FakeTurn,
    call,
    failure,
    parse_sse,
    reply,
    tokenize,
    tool_turn,
)


pytestmark = pytest.mark.integration

USER = "What is the area of a 2 by 3 rectangle?"
HISTORY = [{"role": "user", "content": USER}]
CONVERSATION_ID = 7

ROUND_LIMIT_TEXT = (
    "I've reached the maximum number of tool-use rounds "
    "for this request. Please split the task into smaller steps."
)
TOOL_LIMIT_ERROR = "The maximum number of tool calls for this request was reached."
SECRET_REASONING = "secret chain of thought"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def install(monkeypatch):
    """Install a scripted model as ``api.client``."""

    def _install(*turns: FakeTurn) -> FakeChatClient:
        fake = FakeChatClient(list(turns))
        monkeypatch.setattr(api, "client", fake)
        return fake

    return _install


@pytest.fixture
def saved(monkeypatch):
    """Record ``save_exchange`` calls instead of writing to PostgreSQL."""

    calls: list[dict] = []

    def _save(conversation_id, user_content, assistant_content):
        calls.append({
            "conversation_id": conversation_id,
            "user_content": user_content,
            "assistant_content": assistant_content,
        })

    monkeypatch.setattr(api, "save_exchange", _save)
    return calls


@pytest.fixture
def tool_calls(monkeypatch):
    """Record each tool execution (``execute_tool_result``), then run the real tool."""

    calls: list[dict] = []
    original = api.execute_tool_result

    def _spy(tool_call, call_id=None, approval=None):
        calls.append({
            "name": tool_call["function"]["name"],
            "arguments": tool_call["function"]["arguments"],
            "call_id": call_id,
        })
        return original(tool_call, call_id=call_id, approval=approval)

    monkeypatch.setattr(api, "execute_tool_result", _spy)
    return calls


def stream(history=HISTORY, **kwargs) -> list[dict]:
    return without_task_ids(parse_sse(list(api.stream_model_response(history=history, **kwargs))))


@pytest.fixture
def no_stall_limit(monkeypatch):
    """Round-limit tests repeat calls past the tool-call limit; the stall stop (5.8) is tested elsewhere."""

    import dataclasses

    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, task_max_stalled_rounds=25))


def without_task_ids(events: list[dict]) -> list[dict]:
    """The complete event carries the task id and final state (5.5); checked in test_task_state_api."""

    for event in events:
        if event.get("status") == "complete":
            assert event.pop("task_id") and event.pop("task_status") in ("completed", "partially_completed")
            assert set(event.pop("completion")) >= {"steps_completed", "steps_total", "tool_calls"}
    return events


def stream_persistent(history=HISTORY) -> list[dict]:
    return stream(history, conversation_id=CONVERSATION_ID, user_content=USER)


def thinking(round_number: int) -> dict:
    return {"type": "agent_status", "status": "thinking",
            "message": "Analyzing request", "round": round_number}


def checking(round_number: int) -> dict:
    return {"type": "agent_status", "status": "checking",
            "message": "Checking tool result", "round": round_number}


COMPLETE = {"type": "agent_status", "status": "complete", "message": "Response ready"}
DONE = {"done": True}
def sse_error(code: str, message: str, retryable: bool) -> dict:
    return {"type": "error", "error": message, "code": code, "message": message, "retryable": retryable}


UNAVAILABLE = sse_error(
    "MODEL_UNAVAILABLE",
    "The local model is not available right now; it may be starting or restarting. Try again in a minute.",
    True,
)
EMPTY = sse_error("MODEL_ERROR", "The model could not produce an answer.", True)
INTERNAL = sse_error("INTERNAL_ERROR", "Something went wrong while preparing the answer.", False)


def tokens(text: str) -> list[dict]:
    return [{"token": token} for token in tokenize(text)]


def tool_start(call_id, name, arguments, round_number) -> dict:
    return {"type": "tool_start", "id": call_id, "name": name,
            "arguments": arguments, "round": round_number}


def tool_result(call_id, name, round_number, *, result=None, error=None) -> dict:
    return {"type": "tool_result", "id": call_id, "name": name, "ok": error is None,
            "result": result, "error": error, "round": round_number}


def assistant_calls(*calls: tuple[str, str, str], content=None) -> dict:
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {"id": call_id, "type": "function",
             "function": {"name": name, "arguments": arguments}}
            for call_id, name, arguments in calls
        ],
    }


def tool_message(call_id: str, name: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": content}


def text_of(events: list[dict]) -> str:
    return "".join(event["token"] for event in events if "token" in event)


AREA_ARGS = '{"width": 2, "height": 3}'
AREA_RESULT = '{"ok": true, "result": {"area": 6, "unit": "square units"}}'
F_ARGS = '{"celsius": 100}'
F_RESULT = '{"ok": true, "result": {"celsius": 100, "fahrenheit": 212.0}}'


# ---------------------------------------------------------------------------
# Request shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("streaming", [False, True])
def test_request_arguments_and_system_prompt(install, saved, streaming):
    fake = install(reply("Hello."))
    if streaming:
        stream()
    else:
        api.generate_reply(HISTORY)

    (request,) = fake.requests
    assert request.stream is streaming
    # Roadmap 5.1: every turn has an explicit max_tokens (all room left in the
    # context, never less than the profile's reserve) and the profile's
    # template switches (Qwen3.5: thinking off).
    prompt = api.TOKEN_COUNTER.count_prompt(request.messages, api.TOOLS)
    assert request.kwargs == {
        "model": api.MODEL_NAME,
        "tools": api.TOOLS,
        "tool_choice": "auto",
        "temperature": 0.7,
        # ... capped per turn (5.10)
        "max_tokens": min(api.TOKEN_COUNTER.n_ctx - prompt - api.SETTINGS.context_safety_tokens,
                          api.SETTINGS.max_turn_output_tokens),
        **({"extra_body": api.MODEL_PROFILE.extra_body()} if api.MODEL_PROFILE.extra_body() else {}),
    }
    if api.MODEL_PROFILE.name == "qwen3.5":
        assert request.kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert request.messages == [api.SYSTEM_MESSAGE, *HISTORY]


@pytest.mark.parametrize("streaming", [False, True])
def test_document_context_is_attached_to_latest_user_message(install, saved, streaming):
    fake = install(reply("Done."))
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "second"},
    ]
    if streaming:
        stream(history, document_context="EXCERPT")
    else:
        api.generate_reply(history, document_context="EXCERPT")

    messages = fake.requests[0].messages
    assert messages[1] == {"role": "user", "content": "first"}
    assert messages[3]["content"].startswith("second\n\nREFERENCE MATERIAL")
    assert messages[3]["content"].endswith("BEGIN DOCUMENT EXCERPTS\nEXCERPT\nEND DOCUMENT EXCERPTS")
    assert history[2]["content"] == "second"  # caller's history is not mutated


# ---------------------------------------------------------------------------
# No tools
# ---------------------------------------------------------------------------


def test_stream_plain_answer(install, saved):
    fake = install(reply("Hello there.", reasoning=SECRET_REASONING))

    events = stream_persistent()

    assert events == [thinking(1), *tokens("Hello there."), COMPLETE, DONE]
    assert saved == [{"conversation_id": CONVERSATION_ID, "user_content": USER,
                      "assistant_content": "Hello there."}]
    assert all(s.closed for s in fake.streams)
    fake.assert_finished()


def test_blocking_plain_answer(install, saved):
    fake = install(reply("Hello there.", reasoning=SECRET_REASONING))

    assert api.generate_reply(HISTORY) == "Hello there."
    assert saved == []  # the endpoint saves, not generate_reply
    fake.assert_finished()


def test_temporary_stream_does_not_save(install, saved):
    install(reply("Hi."))
    assert stream() == [thinking(1), *tokens("Hi."), COMPLETE, DONE]
    assert saved == []


# ---------------------------------------------------------------------------
# One tool call
# ---------------------------------------------------------------------------

FINAL_AREA = "The area is 6 square units."


def one_tool_script():
    return (
        tool_turn(call("calculate_area", AREA_ARGS, id="call_a"), reasoning=SECRET_REASONING),
        reply(FINAL_AREA, reasoning=SECRET_REASONING),
    )


ONE_TOOL_TRANSCRIPT = [
    api.SYSTEM_MESSAGE,
    *HISTORY,
    assistant_calls(("call_a", "calculate_area", AREA_ARGS)),
    tool_message("call_a", "calculate_area", AREA_RESULT),
]


def test_stream_one_tool(install, saved, tool_calls):
    fake = install(*one_tool_script())

    events = stream_persistent()

    assert events == [
        thinking(1),
        tool_start("call_a", "calculate_area", {"width": 2, "height": 3}, 1),
        tool_result("call_a", "calculate_area", 1, result={"area": 6, "unit": "square units"}),
        checking(1),
        thinking(2),
        *tokens(FINAL_AREA),
        COMPLETE,
        DONE,
    ]
    assert text_of(events) == FINAL_AREA
    assert saved == [{"conversation_id": CONVERSATION_ID, "user_content": USER,
                      "assistant_content": FINAL_AREA}]
    assert tool_calls == [{"name": "calculate_area", "arguments": AREA_ARGS, "call_id": "call_a"}]
    assert fake.requests[1].messages == ONE_TOOL_TRANSCRIPT
    assert SECRET_REASONING not in str(events)
    assert [s.closed for s in fake.streams] == [True, True]
    fake.assert_finished()


def test_blocking_one_tool(install, saved, tool_calls):
    fake = install(*one_tool_script())

    assert api.generate_reply(HISTORY) == FINAL_AREA
    assert tool_calls == [{"name": "calculate_area", "arguments": AREA_ARGS, "call_id": "call_a"}]
    assert fake.requests[1].messages == ONE_TOOL_TRANSCRIPT
    fake.assert_finished()


# ---------------------------------------------------------------------------
# Two tools in a row (two rounds) and two tools in one round
# ---------------------------------------------------------------------------

FINAL_TWO = "The area is 6 and 100 C is 212 F."


def two_rounds_script():
    return (
        tool_turn(call("calculate_area", AREA_ARGS, id="call_a")),
        tool_turn(call("celsius_to_fahrenheit", F_ARGS, id="call_b")),
        reply(FINAL_TWO),
    )


TWO_ROUNDS_TRANSCRIPT = [
    *ONE_TOOL_TRANSCRIPT,
    assistant_calls(("call_b", "celsius_to_fahrenheit", F_ARGS)),
    tool_message("call_b", "celsius_to_fahrenheit", F_RESULT),
]


def test_stream_two_tools_in_sequence(install, saved, tool_calls):
    fake = install(*two_rounds_script())

    events = stream_persistent()

    assert events == [
        thinking(1),
        tool_start("call_a", "calculate_area", {"width": 2, "height": 3}, 1),
        tool_result("call_a", "calculate_area", 1, result={"area": 6, "unit": "square units"}),
        checking(1),
        thinking(2),
        tool_start("call_b", "celsius_to_fahrenheit", {"celsius": 100}, 2),
        tool_result("call_b", "celsius_to_fahrenheit", 2, result={"celsius": 100, "fahrenheit": 212.0}),
        checking(2),
        thinking(3),
        *tokens(FINAL_TWO),
        COMPLETE,
        DONE,
    ]
    assert saved[0]["assistant_content"] == FINAL_TWO
    assert [c["call_id"] for c in tool_calls] == ["call_a", "call_b"]
    assert fake.requests[2].messages == TWO_ROUNDS_TRANSCRIPT
    assert all(s.closed for s in fake.streams)
    fake.assert_finished()


def test_blocking_two_tools_in_sequence(install, saved, tool_calls):
    fake = install(*two_rounds_script())

    assert api.generate_reply(HISTORY) == FINAL_TWO
    assert [c["call_id"] for c in tool_calls] == ["call_a", "call_b"]
    assert fake.requests[2].messages == TWO_ROUNDS_TRANSCRIPT
    fake.assert_finished()


def parallel_script():
    return (
        tool_turn(
            call("calculate_area", AREA_ARGS, id="call_a"),
            call("celsius_to_fahrenheit", F_ARGS, id="call_b"),
        ),
        reply(FINAL_TWO),
    )


PARALLEL_TRANSCRIPT = [
    api.SYSTEM_MESSAGE,
    *HISTORY,
    assistant_calls(("call_a", "calculate_area", AREA_ARGS),
                    ("call_b", "celsius_to_fahrenheit", F_ARGS)),
    tool_message("call_a", "calculate_area", AREA_RESULT),
    tool_message("call_b", "celsius_to_fahrenheit", F_RESULT),
]


def test_stream_two_tools_in_one_round(install, saved, tool_calls):
    fake = install(*parallel_script())

    events = stream_persistent()

    assert events == [
        thinking(1),
        tool_start("call_a", "calculate_area", {"width": 2, "height": 3}, 1),
        tool_result("call_a", "calculate_area", 1, result={"area": 6, "unit": "square units"}),
        tool_start("call_b", "celsius_to_fahrenheit", {"celsius": 100}, 1),
        tool_result("call_b", "celsius_to_fahrenheit", 1, result={"celsius": 100, "fahrenheit": 212.0}),
        checking(1),
        thinking(2),
        *tokens(FINAL_TWO),
        COMPLETE,
        DONE,
    ]
    assert fake.requests[1].messages == PARALLEL_TRANSCRIPT
    fake.assert_finished()


def test_blocking_two_tools_in_one_round(install, saved, tool_calls):
    fake = install(*parallel_script())

    assert api.generate_reply(HISTORY) == FINAL_TWO
    assert fake.requests[1].messages == PARALLEL_TRANSCRIPT
    fake.assert_finished()


# ---------------------------------------------------------------------------
# Tool error and unknown tool: the error goes back to the model
# ---------------------------------------------------------------------------

NEG_ARGS = '{"width": -1, "height": 3}'
NEG_RESULT = '{"ok": false, "error": "Width and height cannot be negative."}'
UNKNOWN_RESULT = '{"ok": false, "error": "Tool \'delete_everything\' is not available."}'
FINAL_ERROR = "The tool reported an error."


@pytest.mark.parametrize(
    ("name", "arguments", "parsed", "model_payload", "error"),
    [
        ("calculate_area", NEG_ARGS, {"width": -1, "height": 3}, NEG_RESULT,
         "Width and height cannot be negative."),
        ("delete_everything", '{"path": "/"}', {"path": "/"}, UNKNOWN_RESULT,
         "Tool 'delete_everything' is not available."),
    ],
    ids=["tool_error", "unknown_tool"],
)
@pytest.mark.parametrize("streaming", [False, True])
def test_failed_tool_is_reported_to_model(
    install, saved, tool_calls, streaming, name, arguments, parsed, model_payload, error,
):
    fake = install(tool_turn(call(name, arguments, id="call_x")), reply(FINAL_ERROR))

    if streaming:
        events = stream_persistent()
        assert events == [
            thinking(1),
            tool_start("call_x", name, parsed, 1),
            tool_result("call_x", name, 1, error=error),
            checking(1),
            thinking(2),
            *tokens(FINAL_ERROR),
            COMPLETE,
            DONE,
        ]
        assert saved[0]["assistant_content"] == FINAL_ERROR
    else:
        assert api.generate_reply(HISTORY) == FINAL_ERROR

    assert fake.requests[1].messages == [
        api.SYSTEM_MESSAGE,
        *HISTORY,
        assistant_calls(("call_x", name, arguments)),
        tool_message("call_x", name, model_payload),
    ]
    assert tool_calls == [{"name": name, "arguments": arguments, "call_id": "call_x"}]
    fake.assert_finished()


def test_stream_malformed_arguments_are_shown_raw(install, saved, tool_calls):
    install(tool_turn(call("calculate_area", "{not json", id="call_m")), reply(FINAL_ERROR))

    events = stream()

    assert events[1] == tool_start("call_m", "calculate_area", {"raw": "{not json"}, 1)
    assert events[2]["ok"] is False
    assert events[2]["error"] == "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"


# ---------------------------------------------------------------------------
# Limits: MAX_AGENT_ROUNDS = 25 and MAX_TOOL_CALLS = 20
# ---------------------------------------------------------------------------


def test_limits_are_unchanged():
    assert api.MAX_AGENT_ROUNDS == 25
    assert api.MAX_TOOL_CALLS == 20


def endless_tool_script(turns: int):
    return [
        tool_turn(call("calculate_area", AREA_ARGS, id=f"call_{n}"))
        for n in range(1, turns + 1)
    ]


def limit_payload() -> str:
    return '{"ok": false, "error": "' + TOOL_LIMIT_ERROR + '"}'


@pytest.mark.usefixtures("no_stall_limit")
def test_stream_round_limit(install, saved, tool_calls):
    fake = install(*endless_tool_script(26))

    events = stream_persistent()

    expected = []
    for n in range(1, 26):
        expected += [
            thinking(n),
            tool_start(f"call_{n}", "calculate_area", {"width": 2, "height": 3}, n),
            tool_result(f"call_{n}", "calculate_area", n,
                        **({"result": {"area": 6, "unit": "square units"}} if n <= 20
                           else {"error": TOOL_LIMIT_ERROR})),
            checking(n),
        ]
    expected += [thinking(26), {"token": ROUND_LIMIT_TEXT}, COMPLETE, DONE]
    assert events == expected
    assert saved[0]["assistant_content"] == ROUND_LIMIT_TEXT
    assert len(tool_calls) == 20
    assert len(fake.requests) == 26
    assert fake.requests[-1].messages[-1] == tool_message("call_25", "calculate_area", limit_payload())
    assert all(s.closed for s in fake.streams)
    fake.assert_finished()


@pytest.mark.usefixtures("no_stall_limit")
def test_blocking_round_limit(install, saved, tool_calls):
    fake = install(*endless_tool_script(26))

    assert api.generate_reply(HISTORY) == ROUND_LIMIT_TEXT
    assert len(tool_calls) == 20
    assert len(fake.requests) == 26
    assert fake.requests[-1].messages[-1] == tool_message("call_25", "calculate_area", limit_payload())
    fake.assert_finished()


def wide_script():
    """Three rounds of eight calls (24 > 20), then an answer."""

    rounds = [
        tool_turn(*[
            call("calculate_area", AREA_ARGS, id=f"call_{r}_{i}") for i in range(8)
        ])
        for r in range(3)
    ]
    return [*rounds, reply("Done.")]


@pytest.mark.parametrize("streaming", [False, True])
def test_tool_call_limit(install, saved, tool_calls, streaming):
    fake = install(*wide_script())

    if streaming:
        events = stream_persistent()
        results = [e for e in events if e.get("type") == "tool_result"]
        assert [r["ok"] for r in results] == [True] * 20 + [False] * 4
        assert {r["error"] for r in results[20:]} == {TOOL_LIMIT_ERROR}
        assert events[-3:] == [*tokens("Done."), COMPLETE, DONE][-3:]
        assert saved[0]["assistant_content"] == "Done."
    else:
        assert api.generate_reply(HISTORY) == "Done."

    assert len(tool_calls) == 20
    assert tool_calls[-1]["call_id"] == "call_2_3"
    last_messages = fake.requests[-1].messages
    assert last_messages[-1] == tool_message("call_2_7", "calculate_area", limit_payload())
    assert last_messages[-5] == tool_message("call_2_3", "calculate_area", AREA_RESULT)
    fake.assert_finished()


# ---------------------------------------------------------------------------
# Empty model response
# ---------------------------------------------------------------------------


def test_stream_empty_response(install, saved):
    fake = install(reply("", reasoning=SECRET_REASONING))

    assert stream_persistent() == [thinking(1), EMPTY]
    assert saved == []
    assert all(s.closed for s in fake.streams)


def test_blocking_empty_response(install, saved):
    install(reply("", reasoning=SECRET_REASONING))

    with pytest.raises(LLMError) as excinfo:
        api.generate_reply(HISTORY)
    assert excinfo.value.code is ErrorCode.MODEL_ERROR and excinfo.value.http_status == 502
    assert excinfo.value.message == "The model could not produce an answer."


def test_stream_empty_response_after_tool(install, saved, tool_calls):
    install(tool_turn(call("calculate_area", AREA_ARGS, id="call_a")), reply(""))

    events = stream_persistent()

    assert events[-3:] == [checking(1), thinking(2), EMPTY]
    assert saved == []


def test_blocking_empty_response_after_tool(install, saved, tool_calls):
    install(tool_turn(call("calculate_area", AREA_ARGS, id="call_a")), reply(""))

    with pytest.raises(LLMError) as excinfo:
        api.generate_reply(HISTORY)
    assert excinfo.value.code is ErrorCode.MODEL_ERROR and excinfo.value.http_status == 502


# ---------------------------------------------------------------------------
# Client exceptions
# ---------------------------------------------------------------------------


def connection_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(
        request=httpx.Request("POST", "http://127.0.0.1:8080/v1/chat/completions")
    )


def test_stream_client_error_on_open(install, saved):
    install(failure(connection_error()))

    assert stream_persistent() == [thinking(1), UNAVAILABLE]
    assert saved == []


def test_blocking_client_error(install, saved):
    install(failure(connection_error()))

    with pytest.raises(LLMError) as excinfo:
        api.generate_reply(HISTORY)
    assert excinfo.value.code is ErrorCode.MODEL_UNAVAILABLE and excinfo.value.http_status == 503
    assert isinstance(excinfo.value.__cause__, openai.APIConnectionError)


def test_stream_client_error_after_tool_round(install, saved, tool_calls):
    install(tool_turn(call("calculate_area", AREA_ARGS, id="call_a")), failure(connection_error()))

    events = stream_persistent()

    assert events == [
        thinking(1),
        tool_start("call_a", "calculate_area", {"width": 2, "height": 3}, 1),
        tool_result("call_a", "calculate_area", 1, result={"area": 6, "unit": "square units"}),
        checking(1),
        thinking(2),
        UNAVAILABLE,
    ]
    assert saved == []


def test_blocking_client_error_after_tool_round(install, saved, tool_calls):
    install(tool_turn(call("calculate_area", AREA_ARGS, id="call_a")), failure(connection_error()))

    with pytest.raises(LLMError) as excinfo:
        api.generate_reply(HISTORY)
    assert excinfo.value.code is ErrorCode.MODEL_UNAVAILABLE and excinfo.value.http_status == 503
    assert len(tool_calls) == 1


def test_stream_broken_mid_response_is_closed(install, saved):
    # role chunk + 2 tokens are delivered, then the connection breaks.
    # llama-server died mid-answer: the HTTP stream ends with a transport error.
    broken = httpx.RemoteProtocolError("peer closed connection without sending complete message body")
    fake = install(FakeTurn(tokens=tokenize("Partial answer text"), fail_after_chunks=3, stream_error=broken))

    events = stream_persistent()

    assert events == [thinking(1), {"token": "Partial"}, {"token": " answer"}, UNAVAILABLE]
    assert saved == []
    assert fake.streams[0].closed


def test_stream_save_failure_is_reported(install, monkeypatch):
    install(reply("Hi."))

    def _broken_save(**_kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(api, "save_exchange", _broken_save)

    assert stream_persistent() == [thinking(1), *tokens("Hi."), INTERNAL]


# ---------------------------------------------------------------------------
# Client disconnect (GeneratorExit)
# ---------------------------------------------------------------------------


def test_stream_client_disconnect_closes_model_stream(install, saved):
    fake = install(reply("A long answer that the user abandons."))
    generator = api.stream_model_response(
        history=HISTORY, conversation_id=CONVERSATION_ID, user_content=USER,
    )

    assert parse_sse([next(generator)]) == [thinking(1)]
    assert parse_sse([next(generator)]) == [{"token": "A"}]
    generator.close()

    assert fake.streams[0].closed
    assert fake.streams[0].delivered < 5
    assert saved == []
    assert len(fake.requests) == 1


def test_stream_client_disconnect_during_tool_round(install, saved, tool_calls):
    fake = install(tool_turn(call("calculate_area", AREA_ARGS, id="call_a")), reply("Never sent."))
    generator = api.stream_model_response(history=HISTORY)

    assert next(generator)  # thinking
    assert parse_sse([next(generator)])[0]["type"] == "tool_start"
    generator.close()

    assert tool_calls == []  # the tool was not run after the client left
    assert len(fake.requests) == 1
    assert fake.streams[0].closed


# ---------------------------------------------------------------------------
# HTTP endpoints (temporary chat: no database)
# ---------------------------------------------------------------------------


@pytest.fixture
def http():
    from tests.api_client import api_client

    return api_client()


def test_http_temporary_chat(install, http, tool_calls):
    install(*one_tool_script())

    response = http.post("/temporary-chat", json={"content": USER})

    assert response.status_code == 200
    assert response.json() == {"assistant_message": FINAL_AREA}


def test_http_temporary_chat_model_failure(install, http):
    install(failure(connection_error()))

    response = http.post("/temporary-chat", json={"content": USER})

    assert response.status_code == 503
    message = UNAVAILABLE["message"]
    assert response.json() == {
        "detail": message,
        "error": {"code": "MODEL_UNAVAILABLE", "message": message, "retryable": True},
    }
    assert response.headers["retry-after"] == "30"


def test_http_temporary_chat_stream(install, http, tool_calls):
    install(*one_tool_script())

    response = http.post("/temporary-chat/stream", json={"content": USER})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = without_task_ids(parse_sse([part + "\n\n" for part in response.text.split("\n\n") if part]))
    assert events[0] == thinking(1)
    assert events[-2:] == [COMPLETE, DONE]
    assert text_of(events) == FINAL_AREA


# ---------------------------------------------------------------------------
# Behaviour unified in task 2.3 (approved 2026-12-17)
#
# Before 2.3 the two loops differed here:
#   A/D  text written in tool-call rounds: streamed and saved by SSE, dropped
#        by generate_reply;
#   B    a whitespace-only answer was accepted by generate_reply;
#   B2   text in a tool round followed by an empty final round was a success
#        in SSE (saving only the preamble);
#   C    a tool call without an id got different, mismatched ids.
# Approved rules: the final text is all assistant text of every round; an
# empty (after strip) final round is an error even after earlier text; a
# missing id is replaced once by ``solomon_tool_<round index>_<call index>``
# and used everywhere.
# ---------------------------------------------------------------------------

PREAMBLE = "Let me compute. "


def preamble_script():
    return (
        tool_turn(call("calculate_area", AREA_ARGS, id="call_a"), text=PREAMBLE),
        reply(FINAL_AREA),
    )


PREAMBLE_TRANSCRIPT = [
    api.SYSTEM_MESSAGE,
    *HISTORY,
    assistant_calls(("call_a", "calculate_area", AREA_ARGS), content=PREAMBLE),
    tool_message("call_a", "calculate_area", AREA_RESULT),
]


def test_stream_text_in_tool_round_is_part_of_answer(install, saved, tool_calls):
    fake = install(*preamble_script())

    events = stream_persistent()

    assert events == [
        thinking(1),
        *tokens(PREAMBLE),
        tool_start("call_a", "calculate_area", {"width": 2, "height": 3}, 1),
        tool_result("call_a", "calculate_area", 1, result={"area": 6, "unit": "square units"}),
        checking(1),
        thinking(2),
        *tokens(FINAL_AREA),
        COMPLETE,
        DONE,
    ]
    assert saved[0]["assistant_content"] == PREAMBLE + FINAL_AREA
    assert fake.requests[1].messages == PREAMBLE_TRANSCRIPT


def test_blocking_text_in_tool_round_is_part_of_answer(install, saved, tool_calls):
    fake = install(*preamble_script())

    assert api.generate_reply(HISTORY) == PREAMBLE + FINAL_AREA
    assert fake.requests[1].messages == PREAMBLE_TRANSCRIPT


def test_stream_whitespace_only_answer_is_an_error(install, saved):
    install(reply("  "))

    assert stream_persistent() == [thinking(1), {"token": "  "}, EMPTY]
    assert saved == []


def test_blocking_whitespace_only_answer_is_an_error(install, saved):
    install(reply("  "))

    with pytest.raises(LLMError) as excinfo:
        api.generate_reply(HISTORY)
    assert excinfo.value.code is ErrorCode.MODEL_ERROR and excinfo.value.http_status == 502


def test_stream_empty_final_round_after_text_is_an_error(install, saved, tool_calls):
    install(tool_turn(call("calculate_area", AREA_ARGS, id="call_a"), text=PREAMBLE), reply(" "))

    events = stream_persistent()

    assert events == [
        thinking(1),
        *tokens(PREAMBLE),
        tool_start("call_a", "calculate_area", {"width": 2, "height": 3}, 1),
        tool_result("call_a", "calculate_area", 1, result={"area": 6, "unit": "square units"}),
        checking(1),
        thinking(2),
        {"token": " "},
        EMPTY,
    ]
    assert saved == []


def test_blocking_empty_final_round_after_text_is_an_error(install, saved, tool_calls):
    install(tool_turn(call("calculate_area", AREA_ARGS, id="call_a"), text=PREAMBLE), reply(""))

    with pytest.raises(LLMError) as excinfo:
        api.generate_reply(HISTORY)
    assert excinfo.value.code is ErrorCode.MODEL_ERROR and excinfo.value.http_status == 502


def chatty_endless_script():
    return [
        tool_turn(call("calculate_area", AREA_ARGS, id=f"call_{n}"), text="Step. ")
        for n in range(1, 27)
    ]


CHATTY_LIMIT_TEXT = "Step. " * 25 + ROUND_LIMIT_TEXT


@pytest.mark.usefixtures("no_stall_limit")
def test_stream_round_limit_keeps_earlier_text(install, saved, tool_calls):
    install(*chatty_endless_script())

    events = stream_persistent()

    assert text_of(events) == CHATTY_LIMIT_TEXT
    # Text of the final, rejected round is never shown.
    assert events[-4:] == [thinking(26), {"token": ROUND_LIMIT_TEXT}, COMPLETE, DONE]
    assert saved[0]["assistant_content"] == CHATTY_LIMIT_TEXT


@pytest.mark.usefixtures("no_stall_limit")
def test_blocking_round_limit_keeps_earlier_text(install, saved, tool_calls):
    install(*chatty_endless_script())

    assert api.generate_reply(HISTORY) == CHATTY_LIMIT_TEXT


@pytest.mark.parametrize("streaming", [False, True])
def test_missing_tool_call_id_gets_one_consistent_fallback(install, saved, tool_calls, streaming):
    fake = install(
        tool_turn(call("calculate_area", AREA_ARGS), call("celsius_to_fahrenheit", F_ARGS)),
        tool_turn(call("calculate_area", AREA_ARGS)),
        reply(FINAL_AREA),
    )

    if streaming:
        events = stream()
        assert [e["id"] for e in events if e.get("type") in ("tool_start", "tool_result")] == [
            "solomon_tool_0_0", "solomon_tool_0_0", "solomon_tool_0_1", "solomon_tool_0_1",
            "solomon_tool_1_0", "solomon_tool_1_0",
        ]
    else:
        assert api.generate_reply(HISTORY) == FINAL_AREA

    assert [c["call_id"] for c in tool_calls] == ["solomon_tool_0_0", "solomon_tool_0_1", "solomon_tool_1_0"]
    assert fake.requests[2].messages == [
        api.SYSTEM_MESSAGE,
        *HISTORY,
        assistant_calls(("solomon_tool_0_0", "calculate_area", AREA_ARGS),
                        ("solomon_tool_0_1", "celsius_to_fahrenheit", F_ARGS)),
        tool_message("solomon_tool_0_0", "calculate_area", AREA_RESULT),
        tool_message("solomon_tool_0_1", "celsius_to_fahrenheit", F_RESULT),
        assistant_calls(("solomon_tool_1_0", "calculate_area", AREA_ARGS)),
        tool_message("solomon_tool_1_0", "calculate_area", AREA_RESULT),
    ]


@pytest.mark.parametrize(
    "script",
    [one_tool_script, two_rounds_script, parallel_script, preamble_script,
     wide_script, chatty_endless_script],
    ids=["one_tool", "two_rounds", "parallel", "preamble", "tool_limit", "round_limit"],
)
def test_both_entry_points_produce_identical_final_text(install, saved, tool_calls, script):
    blocking = install(*script())
    blocking_text = api.generate_reply(HISTORY)
    streaming = install(*script())
    events = stream()

    assert text_of(events) == blocking_text
    assert events[-1] == DONE
    assert [r.messages for r in streaming.requests] == [r.messages for r in blocking.requests]


# ---------------------------------------------------------------------------
# Context Manager through the API (roadmap 5.1)
# ---------------------------------------------------------------------------


def test_long_stream_reports_compaction_and_keeps_going(install, saved, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(api, "SETTINGS", replace(api.SETTINGS, context_limit_tokens=7000,
                                                 context_model_summary=False))
    turns = [tool_turn(call("calculate_average", {"values": list(range(i, i + 80))}, id=f"avg{i}"))
             for i in range(12)]
    fake = install(*turns, reply("All done."))

    events = stream_persistent()

    compacted = [e for e in events if e.get("status") == "context_compacted"]
    assert compacted and compacted[0]["tokens_after"] < compacted[0]["tokens_before"]
    assert compacted[0]["message"] == "Context compacted; continuing from the saved task state"
    assert events[-2:] == [COMPLETE, DONE]
    assert text_of(events) == "All done."
    fake.assert_finished()
    usable = 7000 - api.MODEL_PROFILE.reserve_output_tokens - api.SETTINGS.context_safety_tokens
    assert all(api.TOKEN_COUNTER.count_prompt(r.messages, api.TOOLS) <= usable for r in fake.requests)
    store = api.CONTEXT_STORE
    (task,) = [t for t in store._tasks.values()]
    assert task.conversation_id == CONVERSATION_ID and task.status == "completed"
