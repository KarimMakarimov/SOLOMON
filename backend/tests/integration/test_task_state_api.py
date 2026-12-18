"""Task State Manager through the API (roadmap 5.5), on a scripted model."""

from __future__ import annotations

import dataclasses
import json

import pytest

import api
from context import manager as context_manager_module
from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn

pytestmark = pytest.mark.integration

REQUEST = "Average of 1, 2, 3 and of 4, 5, 6 with the tool."
HISTORY = [{"role": "user", "content": REQUEST}]


def plan(*tools):
    return {"objective": "o", "acceptance_criteria": ["a"], "assumptions": [], "constraints": [],
            "missing_information": [], "question": None,
            "steps": [{"id": f"s{i}", "title": f"step {i}", "tool": tool, "calls": calls,
                       "depends_on": [f"s{i - 1}"] if i > 1 else []}
                      for i, (tool, calls) in enumerate(tools, start=1)]}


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


def history(task_id):
    return [(e.kind, e.from_status, e.to_status) for e in api.CONTEXT_STORE.task_events(task_id)]


def counting_executor(monkeypatch):
    calls = []
    original = api.TOOL_EXECUTOR.execute

    def execute(name, raw_arguments, call_id=None, approval=None):
        calls.append(name)
        return original(name, raw_arguments, call_id=call_id, approval=approval)

    monkeypatch.setattr(api.TOOL_EXECUTOR, "execute", execute)
    return calls


def test_a_planned_run_leaves_a_full_auditable_history(monkeypatch):
    install(monkeypatch, reply(json.dumps(plan(("calculate_average", 1)))),
            tool_turn(call("calculate_average", {"values": [1, 2, 3]}, id="c1")), reply("It is 2."))

    events = run(41)

    complete = next(e for e in events if e.get("status") == "complete")
    assert complete["task_status"] == "completed"
    task_id = complete["task_id"]
    assert next(e for e in events if e.get("type") == "plan")["task_id"] == task_id  # known early, to cancel
    assert history(task_id) == [
        ("created", None, "created"), ("state", "created", "planning"), ("state", "planning", "ready"),
        ("routed", None, None), ("state", "ready", "running"), ("step_started", None, None),
        ("state", "running", "waiting_for_tool"),
        ("state", "waiting_for_tool", "running"), ("step_completed", None, None),
        ("state", "running", "verifying"), ("verification", None, None), ("state", "verifying", "completed")]
    events_by_kind = {e.kind: e for e in api.CONTEXT_STORE.task_events(task_id)}
    assert events_by_kind["step_completed"].details == {"step": "s1", "tool": "calculate_average", "calls": 1}
    assert events_by_kind["verification"].details["outcome"] == "completed"
    view = api.get_task(task_id)
    assert view["events_total"] == 12 and view["events"][-1]["to"] == "completed"
    finished = [e for e in view["events"] if e["to"] == "running" and e["from"] == "waiting_for_tool"][0]
    assert finished["details"]["ok"] is True and finished["details"]["step"] == "s1"


def test_an_answer_without_a_planned_step_ends_partially_completed(monkeypatch):
    install(monkeypatch, reply(json.dumps(plan(("calculate_average", 1), ("create_excel_workbook", 1)))),
            tool_turn(call("calculate_average", {"values": [1, 2, 3]})), reply("Done, workbook made."))

    events = run(42)

    complete = next(e for e in events if e.get("status") == "complete")
    assert complete["task_status"] == "partially_completed"
    kinds = [e.kind for e in api.CONTEXT_STORE.task_events(complete["task_id"])]
    assert kinds[-4:] == ["state", "verification", "step_failed", "state"]
    failed = [e for e in api.CONTEXT_STORE.task_events(complete["task_id"]) if e.kind == "step_failed"][0]
    assert failed.details == {"step": "s2", "tool": "create_excel_workbook", "task_ended": "partially_completed"}


def test_a_question_ends_the_task_from_planning(monkeypatch):
    install(monkeypatch, reply(json.dumps({**plan(), "question": "Which numbers?", "missing_information": ["n"]})))

    run(43)

    task = api.CONTEXT_STORE.latest_task(43, ("completed",))
    assert history(task.id)[-1] == ("state", "planning", "completed")


def test_cancelling_a_running_task_stops_before_the_next_tool_call(monkeypatch):
    install(monkeypatch, reply(json.dumps(plan(("calculate_average", 2)))),
            tool_turn(call("calculate_average", {"values": [1, 2, 3]}, id="c1"),
                      call("calculate_average", {"values": [4, 5, 6]}, id="c2")),
            reply("never sent"))
    calls = counting_executor(monkeypatch)
    original = api.TOOL_EXECUTOR.execute

    def cancel_during_first(name, raw_arguments, call_id=None, approval=None):
        result = original(name, raw_arguments, call_id=call_id, approval=approval)
        [task_id] = list(context_manager_module._LIVE)
        assert api.cancel_task(task_id) == {"task_id": task_id, "cancellation": "requested"}
        return result

    monkeypatch.setattr(api.TOOL_EXECUTOR, "execute", cancel_during_first)

    events = run(44)

    error = events[-1]
    assert error["code"] == "TASK_CANCELLED" and error["retryable"] is False
    task = api.CONTEXT_STORE.latest_task(44, ("cancelled",))
    assert task.error_code == "TASK_CANCELLED" and SAVED == []
    assert [e.tool for e in api.CONTEXT_STORE.executions(task.id)] == ["calculate_average"]  # c2 never ran
    kinds = [e.kind for e in api.CONTEXT_STORE.task_events(task.id)]
    assert "cancel_requested" in kinds and history(task.id)[-1][2] == "cancelled"
    assert not context_manager_module._LIVE
    with pytest.raises(api.HTTPException) as again:
        api.cancel_task(task.id)
    assert again.value.status_code == 409


def test_cancel_unknown_and_interrupted_tasks(monkeypatch):
    with pytest.raises(api.HTTPException) as unknown:
        api.cancel_task("00000000-0000-0000-0000-000000000000")
    assert unknown.value.status_code == 404
    with pytest.raises(api.HTTPException) as malformed:
        api.cancel_task("x")
    assert malformed.value.status_code == 404
    store = api.CONTEXT_STORE
    from context import TaskRecord

    task = TaskRecord(id="11111111-1111-1111-1111-111111111111", conversation_id=45, goal="g", status="running")
    store.create_task(task)
    store.interrupt_unfinished()

    assert api.cancel_task(task.id) == {"task_id": task.id, "cancellation": "cancelled"}
    assert store.get_task(task.id).status == "cancelled"
    assert history(task.id)[-1] == ("cancelled", "interrupted", "cancelled")


def test_an_interrupted_task_resumes_under_its_id_without_repeating_work(monkeypatch):
    install(monkeypatch, reply(json.dumps(plan(("calculate_average", 2)))),
            tool_turn(call("calculate_average", {"values": [1, 2, 3]}, id="c1")),
            # after the restart: the model asks for the first call again, then the second
            tool_turn(call("calculate_average", {"values": [1, 2, 3]}, id="r1")),
            tool_turn(call("calculate_average", {"values": [4, 5, 6]}, id="r2")),
            reply("2 and 5."))
    calls = counting_executor(monkeypatch)
    # As a side effect (not idempotent) the ledger must never run the same call twice.
    lookup = api.TOOL_REGISTRY.get
    monkeypatch.setattr(api.TOOL_REGISTRY, "get", lambda name: dataclasses.replace(lookup(name), idempotent=False)
                        if lookup(name) is not None else None)
    crashed = api.stream_model_response(history=HISTORY, conversation_id=46, user_content=REQUEST)
    for chunk in crashed:  # run until the first tool result, then "the process dies"
        if '"tool_result"' in chunk:
            break
    [task_id] = list(context_manager_module._LIVE)
    dead = context_manager_module._LIVE.pop(task_id)
    dead.finished = True
    assert api.context_manager().recover() == [task_id]
    assert api.CONTEXT_STORE.get_task(task_id).status == "interrupted"

    task = api.context_manager().resume_task(task_id, system=api.SYSTEM_MESSAGE["content"], tools=api.TOOLS,
                                             max_rounds=api.MAX_AGENT_ROUNDS, max_tool_calls=api.MAX_TOOL_CALLS)
    events = parse_sse(list(api.stream_task_resume(task)))

    assert events[0]["status"] == "resuming" and events[-1] == {"done": True}
    complete = next(e for e in events if e.get("status") == "complete")
    assert complete["task_id"] == task_id and complete["task_status"] == "completed"
    assert calls == ["calculate_average", "calculate_average"]  # c1 once, r2 once: r1 was answered from the ledger
    assert SAVED == [{"conversation_id": 46, "user_content": REQUEST, "assistant_content": "2 and 5."}]
    kinds = history(task_id)
    assert ("state", "running", "interrupted") in kinds and ("resumed", "interrupted", "recovering") in kinds
    assert ("state", "recovering", "running") in kinds and kinds[-1] == ("state", "verifying", "completed")
    with pytest.raises(api.HTTPException) as again:
        api.resume_task_stream(task_id)
    assert again.value.status_code == 409
    crashed.close()


def test_a_failed_call_records_its_error_code(monkeypatch):
    install(monkeypatch, reply(json.dumps(plan(("calculate_average", 1)))),
            tool_turn(call("calculate_average", {"values": "x"})), reply("No."))

    events = run(47)

    task_id = next(e for e in events if e.get("type") == "plan")["task_id"]
    back = [e for e in api.CONTEXT_STORE.task_events(task_id) if e.from_status == "waiting_for_tool"][0]
    assert back.details["ok"] is False and back.details["error_code"] == "INVALID_ARGUMENTS"
