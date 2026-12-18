"""Error recovery through the API (roadmap 5.7), on a scripted model."""

from __future__ import annotations

import dataclasses
import json

import httpx2 as httpx
import openai
import pytest

import api
from tests.fakes.fake_llm import FakeChatClient, call, failure, parse_sse, reply, tool_turn
from tools.spec import ToolUnavailable

pytestmark = pytest.mark.integration

REQUEST = "Average of 1, 2, 3 with the tool."
HISTORY = [{"role": "user", "content": REQUEST}]
PLAN = {"objective": "o", "acceptance_criteria": ["a"], "assumptions": [], "constraints": [],
        "missing_information": [], "question": None,
        "steps": [{"id": "s1", "title": "avg", "tool": "calculate_average", "calls": 1, "depends_on": []}]}


def down():
    return failure(openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:8080/v1")))


@pytest.fixture(autouse=True)
def recovery_on(monkeypatch):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=True, model_retries=3))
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


def kinds(task_id):
    return [(e.kind, e.details) for e in api.CONTEXT_STORE.task_events(task_id)]


def test_a_model_turn_is_repeated_after_a_wait_when_the_server_is_down(monkeypatch, instant_recovery_waits):
    install(monkeypatch, reply(json.dumps(PLAN)), down(), down(),
            tool_turn(call("calculate_average", {"values": [1, 2, 3]})), reply("It is 2."))

    events = run(61)

    retries = [e for e in events if e.get("status") == "retrying_model"]
    assert [(e["attempt"], e["round"]) for e in retries] == [(1, 1), (2, 1)]
    assert "trying again in 5 s" in retries[0]["message"]
    assert instant_recovery_waits == [5.0, 10.0]
    assert SAVED[0]["assistant_content"] == "It is 2."
    task = api.CONTEXT_STORE.latest_task(61, ("completed",))
    retry_events = [d for k, d in kinds(task.id) if k == "retry"]
    assert [(d["what"], d["error_code"], d["failure"]) for d in retry_events] == \
        [("model_turn", "MODEL_UNAVAILABLE", "model_unavailable")] * 2


def test_retries_are_bounded_and_the_task_stays_resumable(monkeypatch, instant_recovery_waits):
    install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
            down(), down(), down(), down())

    events = run(62)

    assert events[-1]["code"] == "MODEL_UNAVAILABLE"
    assert instant_recovery_waits == [5.0, 10.0, 20.0]
    task = api.CONTEXT_STORE.latest_task(62, ("interrupted",))
    assert task.error_code == "MODEL_UNAVAILABLE" and task.active_checkpoint_id is not None
    ending = [d for k, d in kinds(task.id) if k == "failure"][0]
    assert ending["failure"] == "model_unavailable" and ending["task_recovery"] == "resume"
    assert SAVED == []

    # The model is back: the task resumes under its id. As a side effect (not idempotent)
    # the completed average is answered from the ledger, not run again.
    lookup = api.TOOL_REGISTRY.get
    monkeypatch.setattr(api.TOOL_REGISTRY, "get", lambda name: dataclasses.replace(lookup(name), idempotent=False)
                        if lookup(name) is not None else None)
    install(monkeypatch, tool_turn(call("calculate_average", {"values": [1, 2, 3]})), reply("It is 2."))
    resumed = api.context_manager().resume_task(task.id, system=api.SYSTEM_MESSAGE["content"], tools=api.TOOLS,
                                                max_rounds=api.MAX_AGENT_ROUNDS, max_tool_calls=api.MAX_TOOL_CALLS)
    done = parse_sse(list(api.stream_task_resume(resumed)))
    assert next(e for e in done if e.get("status") == "complete")["task_status"] == "completed"
    assert len([r for r in api.CONTEXT_STORE.executions(task.id) if r.deduplicated_from is None]) == 1


def test_a_budget_stop_resumes_after_the_limit_is_raised(monkeypatch):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, task_max_llm_calls=2))
    install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})))

    assert run(63)[-1]["code"] == "BUDGET_EXCEEDED"
    task = api.CONTEXT_STORE.latest_task(63, ("interrupted",))

    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, task_max_llm_calls=4))
    install(monkeypatch, reply("It is 2."))
    resumed = api.context_manager().resume_task(task.id, system=api.SYSTEM_MESSAGE["content"], tools=api.TOOLS,
                                                max_rounds=api.MAX_AGENT_ROUNDS, max_tool_calls=api.MAX_TOOL_CALLS)
    done = parse_sse(list(api.stream_task_resume(resumed)))
    assert next(e for e in done if e.get("status") == "complete")["task_status"] == "completed"
    usage = api.CONTEXT_STORE.get_task(task.id).budget["usage"]
    assert usage["llm_calls"] == 3  # counted on from the first run


def flaky(monkeypatch, *, idempotent, failures):
    """calculate_average reports its application unavailable ``failures`` times, then works."""

    lookup = api.TOOL_REGISTRY.get
    original = lookup("calculate_average")
    ran = []

    def handler(arguments):
        ran.append(arguments)
        if len(ran) <= failures:
            raise ToolUnavailable("The calculator service is not running.")
        return original.handler(arguments)

    spec = dataclasses.replace(original, handler=handler, idempotent=idempotent)
    monkeypatch.setattr(api.TOOL_REGISTRY, "get", lambda name: spec if name == "calculate_average" else lookup(name))
    return ran


def test_an_idempotent_call_is_repeated_when_its_application_is_unavailable(monkeypatch, instant_recovery_waits):
    install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
            reply("It is 2."))
    ran = flaky(monkeypatch, idempotent=True, failures=1)

    events = run(64)

    assert len(ran) == 2 and instant_recovery_waits == [1.0]
    result = [e for e in events if e.get("type") == "tool_result"][0]
    assert result["ok"] is True
    task = api.CONTEXT_STORE.latest_task(64, ("completed",))
    retry = [d for k, d in kinds(task.id) if k == "retry"][0]
    assert (retry["what"], retry["tool"], retry["error_code"]) == ("tool_call", "calculate_average",
                                                                   "APPLICATION_UNAVAILABLE")
    assert task.budget["usage"]["retries"] == 1


def test_a_non_idempotent_call_is_never_repeated_automatically(monkeypatch, instant_recovery_waits):
    install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
            reply("The calculator is not running."))
    ran = flaky(monkeypatch, idempotent=False, failures=1)

    events = run(65)

    assert len(ran) == 1 and instant_recovery_waits == []
    result = [e for e in events if e.get("type") == "tool_result"][0]
    assert result["ok"] is False and "not running" in result["error"]
    task = api.CONTEXT_STORE.latest_task(65, ("partially_completed",))
    back = [d for k, d in kinds(task.id) if k == "state" and d.get("error_code")][0]
    assert back["failure"] == "application_unavailable"



def test_counting_the_prompt_is_repeated_too(monkeypatch, instant_recovery_waits):
    """Counting needs llama-server: a restart between turns must not end the task."""

    from llm.errors import ErrorCode, LLMError

    install(monkeypatch, reply(json.dumps(PLAN)), tool_turn(call("calculate_average", {"values": [1, 2, 3]})),
            reply("It is 2."))
    counter = api.TOKEN_COUNTER
    original = counter.count_prompt
    raised = []

    def flaky(*args, **kwargs):
        ran = any(api.CONTEXT_STORE.executions(t.id) for t in api.CONTEXT_STORE._tasks.values())
        if ran and len(raised) < 2:  # the compaction check after the tool round, then the next turn
            raised.append(1)
            raise LLMError(ErrorCode.MODEL_UNAVAILABLE, cause="llama-server restarting")
        return original(*args, **kwargs)

    monkeypatch.setattr(counter, "count_prompt", flaky)

    events = run(66)

    assert [e["attempt"] for e in events if e.get("status") == "retrying_model"] == [1]
    assert SAVED[0]["assistant_content"] == "It is 2."
    task = api.CONTEXT_STORE.latest_task(66, ("completed",))
    assert task.budget["usage"]["llm_calls"] == 3  # the failed count was not a model call
    retries = [d for k, d in kinds(task.id) if k == "retry"]
    assert [d["what"] for d in retries] == ["compaction_check", "model_turn"]
