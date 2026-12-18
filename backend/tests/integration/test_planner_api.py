"""Planner through the agent endpoints (roadmap 5.2), on a scripted model."""

from __future__ import annotations

import dataclasses
import json

import pytest

import api
from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn

pytestmark = pytest.mark.integration

REQUEST = "Average of 1, 2, 3, please, with the tool."
HISTORY = [{"role": "user", "content": REQUEST}]

PLAN = {
    "mode": "plan", "objective": "Average of three numbers", "assumptions": [], "constraints": [],
    "missing_information": [], "question": None,
    "steps": [{"id": "s1", "title": "Average", "tool": "calculate_average", "calls": 1, "depends_on": [],
               "done_when": "average known"}],
    "acceptance_criteria": ["the answer gives the average from the tool"],
}
CLARIFY = {**PLAN, "mode": "clarify", "steps": [], "question": "Which numbers should I average?",
           "missing_information": ["the numbers"]}


@pytest.fixture
def planner_on(monkeypatch):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=True))


def install(monkeypatch, *turns):
    fake = FakeChatClient(list(turns))
    monkeypatch.setattr(api, "client", fake)
    return fake


def stream(**kwargs):
    return parse_sse(list(api.stream_model_response(history=HISTORY, **kwargs)))


def test_stream_plans_then_runs_with_the_plan_after_the_request(monkeypatch, planner_on):
    fake = install(monkeypatch, reply(json.dumps(PLAN)),
                   tool_turn(call("calculate_average", {"values": [1, 2, 3]})), reply("The average is 2."))

    events = stream()

    assert events[0] == {"type": "agent_status", "status": "planning", "message": "Planning the task"}
    plan = events[1]
    assert plan["type"] == "plan" and plan["mode"] == "plan" and plan["outcome"] == "planned"
    assert plan["steps"][0]["tool"] == "calculate_average" and plan["required_tools"] == ["calculate_average"]
    assert events[-1] == {"done": True}
    planner_request, first_turn = fake.requests[0], fake.requests[1]
    assert planner_request.kwargs["response_format"]["type"] == "json_schema" and not planner_request.stream
    user = [m for m in first_turn.messages if m["role"] == "user"][-1]["content"]
    assert user.startswith(REQUEST + "\n\n[SOLOMON plan, not written by the user]")
    store = api.TEMPORARY_CONTEXT_STORE
    assert store._tasks == {} and store._plans == {}  # temporary chats keep nothing


def test_clarify_asks_without_running_the_agent(monkeypatch, planner_on):
    fake = install(monkeypatch, reply(json.dumps(CLARIFY)))
    saved = []
    monkeypatch.setattr(api, "save_exchange", lambda **values: saved.append(values))

    events = stream(conversation_id=5, user_content=REQUEST)

    assert [e.get("token") for e in events if "token" in e] == ["Which numbers should I average?"]
    assert events[-1] == {"done": True} and len(fake.requests) == 1
    assert saved == [{"conversation_id": 5, "user_content": REQUEST,
                      "assistant_content": "Which numbers should I average?"}]
    task = api.CONTEXT_STORE.latest_task(5, ("completed",))
    assert task.plan_mode == "clarify" and task.active_plan_id


def test_a_planner_failure_falls_back_to_the_unplanned_loop(monkeypatch, planner_on):
    install(monkeypatch, reply("not json at all"), reply("still not json"), reply("Hello!"))

    events = stream()

    plan = next(e for e in events if e.get("type") == "plan")
    assert (plan["mode"], plan["outcome"]) == ("unplanned", "invalid")
    assert [e["token"] for e in events if "token" in e] == ["Hello!"]


def test_blocking_endpoint_returns_the_clarifying_question(monkeypatch, planner_on):
    install(monkeypatch, reply(json.dumps(CLARIFY)))
    assert api.generate_reply(HISTORY) == "Which numbers should I average?"


def test_task_representation_after_a_planned_run(monkeypatch, planner_on):
    install(monkeypatch, reply(json.dumps(PLAN)),
            tool_turn(call("calculate_average", {"values": [1, 2, 3]})), reply("The average is 2."))
    saved = []
    monkeypatch.setattr(api, "save_exchange", lambda **values: saved.append(values))
    stream(conversation_id=9, user_content=REQUEST)
    task = api.CONTEXT_STORE.latest_task(9, ("completed",))

    view = api.get_task(task.id)

    assert view["objective"] == "Average of three numbers" and view["status"] == "completed"
    assert view["planning"]["mode"] == "plan" and view["planning"]["plan_source"] == "model"
    assert [(s["step_id"], s["status"], s["done_calls"]) for s in view["steps"]] == [("s1", "completed", 1)]
    assert view["required_tools"] == ["calculate_average"] and view["required_capabilities"] == ["calculation"]
    assert view["risk_level"] == "low" and view["selected_agent"] == "calculator"
    assert view["routing"]["outcome"] == "single" and view["steps"][0]["agent"] == "calculator"
    assert view["tool_results"][0]["agent"] == "calculator" and view["tool_results"][0]["mechanism"] == "native"
    assert view["acceptance_criteria"] == ["the answer gives the average from the tool"]
    assert view["tool_results"][0]["result"]["result"]["average"] == 2
    assert view["budget"]["tool_calls_used"] == 1 and view["current_step"] is None
    for key in ("constraints", "artifacts", "verification", "current_state", "unplanned_executions"):
        assert key in view


def test_unknown_task_is_404():
    with pytest.raises(api.HTTPException) as raised:
        api.get_task("not-a-uuid")
    assert raised.value.status_code == 404
    with pytest.raises(api.HTTPException):
        api.get_task("00000000-0000-4000-8000-000000000000")


def test_an_answer_that_skips_a_planned_step_gets_a_note(monkeypatch, planner_on):
    install(monkeypatch, reply(json.dumps(PLAN)), reply("The average is 2, checked by the tool."))

    events = stream()

    tokens = "".join(e["token"] for e in events if "token" in e)
    assert tokens.startswith("The average is 2, checked by the tool.")
    assert "planned but not done: s1 \"Average\" (calculate_average: 0 of 1)" in tokens
