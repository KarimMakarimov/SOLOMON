"""Execution budgets through the API (roadmap 5.6), on a scripted model."""

from __future__ import annotations

import dataclasses
import json

import pytest

import api
from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn

pytestmark = pytest.mark.integration

REQUEST = "Average of 1, 2, 3 with the tool."
HISTORY = [{"role": "user", "content": REQUEST}]
PLAN = {"objective": "o", "acceptance_criteria": ["a"], "assumptions": [], "constraints": [],
        "missing_information": [], "question": None,
        "steps": [{"id": "s1", "title": "avg", "tool": "calculate_average", "calls": 1, "depends_on": []}]}


def configure(monkeypatch, **settings):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=True, **settings))
    monkeypatch.setattr(api, "save_exchange", lambda **values: None)


def install(monkeypatch, *turns):
    fake = FakeChatClient(list(turns))
    monkeypatch.setattr(api, "client", fake)
    return fake


def run(conversation_id):
    return parse_sse(list(api.stream_model_response(history=HISTORY, conversation_id=conversation_id,
                                                     user_content=REQUEST)))


def test_the_model_call_budget_stops_the_task_and_is_recorded(monkeypatch):
    configure(monkeypatch, task_max_llm_calls=2)  # planning + one agent turn
    install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
            reply("never asked"))

    events = run(51)

    error = events[-1]
    assert error["code"] == "BUDGET_EXCEEDED" and error["retryable"] is False
    assert "model calls budget is used up (2 of 2)" in error["message"]
    task = api.CONTEXT_STORE.latest_task(51, ("interrupted",))  # resumable once the limit is raised (5.7)
    assert task.error_code == "BUDGET_EXCEEDED"
    assert task.budget["usage"]["llm_calls"] == 2 and task.budget["limits"]["llm_calls"] == 2
    exceeded = [e for e in api.CONTEXT_STORE.task_events(task.id) if e.kind == "budget_exceeded"]
    assert exceeded[0].details == {"budget": "model calls", "used": 2, "limit": 2}
    assert len(api.CONTEXT_STORE.executions(task.id)) == 1  # the completed call is kept


def test_the_output_budget_caps_each_turn(monkeypatch):
    configure(monkeypatch, task_max_output_tokens=1000)
    fake = install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
                   reply("It is 2."))

    run(52)

    agent_turns = fake.requests[1:]
    assert all(request.kwargs["max_tokens"] <= 1000 for request in agent_turns)
    task = api.CONTEXT_STORE.latest_task(52, ("completed",))
    usage = task.budget["usage"]
    assert usage["llm_calls"] == 3 and usage["output_tokens"] > 0 and usage["input_tokens"] > 0
    assert task.completion_tokens_total == usage["output_tokens"]
    view = api.get_task(task.id)
    assert view["budget"]["limits"]["output_tokens"] == 1000 and view["budget"]["usage"]["tool_calls"] == 1


def test_a_repeatedly_failing_tool_is_refused_past_the_retry_budget(monkeypatch):
    configure(monkeypatch, task_max_retries=1)
    bad = {"values": "not a list"}
    install(monkeypatch, reply(json.dumps(PLAN)),
            tool_turn(call("calculate_average", bad, id="a1")),
            tool_turn(call("calculate_average", bad, id="a2")),
            tool_turn(call("calculate_average", bad, id="a3")),
            reply("I could not compute it."))
    ran = []
    original = api.TOOL_EXECUTOR.execute
    monkeypatch.setattr(api.TOOL_EXECUTOR, "execute",
                        lambda name, raw, call_id=None, approval=None: ran.append(call_id)
                        or original(name, raw, call_id=call_id, approval=approval))

    events = run(53)

    assert ran == ["a1", "a2"]  # a3 was refused by the budget, not run
    third = [e for e in events if e.get("type") == "tool_result"][2]
    assert "Retry budget used up (1 of 1)" in third["error"]
    task = api.CONTEXT_STORE.latest_task(53, ("partially_completed",))
    assert task.budget["usage"]["retries"] == 1


def test_one_turn_may_not_write_more_than_the_turn_cap(monkeypatch):
    configure(monkeypatch, max_turn_output_tokens=300)
    fake = install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
                   reply("It is 2."))

    run(54)

    assert [request.kwargs["max_tokens"] for request in fake.requests[1:]] == [300, 300]
