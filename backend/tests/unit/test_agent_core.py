"""Unit tests for the agent core (``agent.run_agent``) and its typed events."""

from __future__ import annotations

import pytest

from agent import (
    AgentFinished,
    ChatModel,
    EmptyModelResponse,
    ModelSettings,
    RoundFinished,
    RoundStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
    run_agent,
)
from agent.events import ToolFinished as ToolFinishedEvent
from tests.fakes.fake_llm import FakeChatClient, call, reply, tool_turn


pytestmark = pytest.mark.unit

SETTINGS = ModelSettings(model="m", tools=[])


def _run(fake, *, stream, execute=None, max_rounds=3, max_tool_calls=5):
    calls = []

    def _execute(tool_call, call_id=None):
        calls.append((tool_call, call_id))
        return execute(tool_call) if execute else '{"ok": true, "result": 1}'

    messages = [{"role": "user", "content": "q"}]
    events = list(run_agent(
        messages,
        model=ChatModel(client=fake, settings=SETTINGS, stream=stream),
        execute_tool=_execute,
        max_rounds=max_rounds,
        max_tool_calls=max_tool_calls,
    ))
    return events, calls, messages


@pytest.mark.parametrize("stream", [False, True])
def test_event_sequence_is_the_same_with_and_without_streaming(stream):
    fake = FakeChatClient([tool_turn(call("t", {"a": 1}, id="c1")), reply("Answer.")])

    events, calls, messages = _run(fake, stream=stream)

    kinds = [type(e) for e in events]
    assert kinds[:5] == [RoundStarted, ToolStarted, ToolFinished, RoundFinished, RoundStarted]
    assert isinstance(events[-1], AgentFinished)
    assert events[-1].text == "Answer."
    assert events[1] == ToolStarted("c1", "t", '{"a": 1}', 1)
    assert calls == [({"id": "c1", "type": "function",
                       "function": {"name": "t", "arguments": '{"a": 1}'}}, "c1")]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool"]


@pytest.mark.parametrize("stream", [False, True])
def test_empty_answer_raises(stream):
    with pytest.raises(EmptyModelResponse):
        _run(FakeChatClient([reply(" \n")]), stream=stream)


def test_round_limit_is_configurable():
    fake = FakeChatClient([tool_turn(call("t", id=f"c{n}")) for n in range(3)])

    events, calls, _ = _run(fake, stream=True, max_rounds=2)

    assert len(calls) == 2
    assert events[-1] == AgentFinished(events[-2].text, hit_round_limit=True)
    assert isinstance(events[-2], TextDelta)


def test_tool_call_limit_is_configurable():
    fake = FakeChatClient([tool_turn(*[call("t", id=f"c{n}") for n in range(3)]), reply("ok")])

    events, calls, _ = _run(fake, stream=False, max_tool_calls=1)

    assert len(calls) == 1
    results = [e for e in events if isinstance(e, ToolFinished)]
    assert [r.payload()["ok"] for r in results] == [True, False, False]


def test_closing_the_run_closes_the_model_stream():
    fake = FakeChatClient([reply("one two three")])
    run = run_agent(
        [{"role": "user", "content": "q"}],
        model=ChatModel(client=fake, settings=SETTINGS, stream=True),
        execute_tool=lambda *a, **k: "{}",
        max_rounds=1,
        max_tool_calls=1,
    )

    assert isinstance(next(run), RoundStarted)
    assert next(run) == TextDelta("one", 1)
    run.close()

    assert fake.streams[0].closed


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"ok": true, "result": 3}', {"ok": True, "result": 3}),
        ("not json", {"ok": False, "error": "Tool returned an invalid result."}),
        ("[1]", {"ok": False, "error": "Tool returned an invalid result."}),
    ],
)
def test_tool_finished_payload(content, expected):
    assert ToolFinishedEvent("c", "t", content, 1).payload() == expected
