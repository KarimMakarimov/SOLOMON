"""The execution loop (roadmap 5.8): current step, progress, completion information."""

from __future__ import annotations

import dataclasses
import json

import pytest

import api
from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn

pytestmark = pytest.mark.integration

REQUEST = "Averages of 1, 2, 3 and of 4, 5, 6."
HISTORY = [{"role": "user", "content": REQUEST}]
PLAN = {"objective": "o", "acceptance_criteria": ["a"], "assumptions": [], "constraints": [],
        "missing_information": [], "question": None,
        "steps": [{"id": "s1", "title": "avg", "tool": "calculate_average", "calls": 2, "depends_on": []}]}


@pytest.fixture(autouse=True)
def planner_on(monkeypatch):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=True))
    monkeypatch.setattr(api, "save_exchange", lambda **values: SAVED.append(values))
    SAVED.clear()


SAVED: list[dict] = []


def install(monkeypatch, *turns):
    fake = FakeChatClient(list(turns))
    monkeypatch.setattr(api, "client", fake)
    return fake


def run(conversation_id):
    return parse_sse(list(api.stream_model_response(history=HISTORY, conversation_id=conversation_id,
                                                     user_content=REQUEST)))


def bad():
    return tool_turn(call("calculate_average", {"values": "not numbers"}))


def test_rounds_without_progress_end_the_tool_use_and_the_model_answers(monkeypatch):
    fake = install(monkeypatch, reply(json.dumps(PLAN)), bad(), bad(), bad(),
                   reply("I could not compute the averages: the values were not numbers."))

    events = run(71)

    # Three failed rounds in a row; the fourth turn is asked without tools.
    agent_requests = fake.requests[1:]
    assert [r.kwargs.get("tool_choice") for r in agent_requests] == ["auto", "auto", "auto", "none"]
    assert "Do not call tools again" in agent_requests[-1].messages[1]["content"]
    assert SAVED[0]["assistant_content"].startswith("I could not compute")
    complete = next(e for e in events if e.get("status") == "complete")
    assert complete["task_status"] == "partially_completed"
    assert complete["completion"] == {"steps_completed": 0, "steps_total": 1, "current_step": "s1",
                                      "tool_calls": 3, "model_calls": 5, "stopped_without_progress": True,
                                      "verification": "verification_failed"}
    task = api.CONTEXT_STORE.latest_task(71, ("partially_completed",))
    stall = [e for e in api.CONTEXT_STORE.task_events(task.id) if e.kind == "no_progress"]
    assert [e.details for e in stall] == [{"round": 3, "stalled_rounds": 3, "limit": 3}]


def test_a_model_that_still_calls_tools_gets_a_plain_stop(monkeypatch):
    install(monkeypatch, reply(json.dumps(PLAN)), bad(), bad(), bad(), bad())

    events = run(72)

    answer = "".join(e.get("token", "") for e in events)
    assert "my last steps made no progress" in answer
    assert next(e for e in events if e.get("status") == "complete")["task_status"] == "partially_completed"


def test_a_corrected_call_is_progress(monkeypatch):
    # Corrections count against the retry budget (5.6); here it is wide enough for all of them.
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, task_max_retries=10))
    fake = install(monkeypatch, reply(json.dumps(PLAN)), bad(), bad(),
                   tool_turn(call("calculate_average", {"values": [1, 2, 3]})), bad(), bad(),
                   tool_turn(call("calculate_average", {"values": [4, 5, 6]})), reply("2 and 5."))

    events = run(73)

    assert all(r.kwargs.get("tool_choice") == "auto" for r in fake.requests[1:])
    complete = next(e for e in events if e.get("status") == "complete")
    assert complete["task_status"] == "completed"
    assert complete["completion"]["steps_completed"] == 1 and not complete["completion"]["stopped_without_progress"]
    kinds = [e.kind for e in api.CONTEXT_STORE.task_events(api.CONTEXT_STORE.latest_task(73, ("completed",)).id)]
    assert kinds.count("step_started") == 1 and "no_progress" not in kinds
