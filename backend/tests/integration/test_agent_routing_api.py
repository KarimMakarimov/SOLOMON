"""Agent Router through the agent endpoints (roadmap 5.3), on a scripted model."""

from __future__ import annotations

import dataclasses
import json

import pytest

import api
from orchestrator.agents import BUILTIN_AGENTS, AgentRegistry
from security import audit
from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn

pytestmark = pytest.mark.integration

REQUEST = "Average of 1, 2, 3 with the tool, then a workbook."
HISTORY = [{"role": "user", "content": REQUEST}]


def plan(*tools):
    return {"objective": "o", "acceptance_criteria": ["a"], "assumptions": [], "constraints": [],
            "missing_information": [], "question": None,
            "steps": [{"id": f"s{i}", "title": f"step {i}", "tool": tool, "calls": 1,
                       "depends_on": [f"s{i - 1}"] if i > 1 else []} for i, tool in enumerate(tools, start=1)]}


@pytest.fixture(autouse=True)
def planner_on(monkeypatch):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=True))


def install(monkeypatch, *turns):
    fake = FakeChatClient(list(turns))
    monkeypatch.setattr(api, "client", fake)
    return fake


def stream(**kwargs):
    return parse_sse(list(api.stream_model_response(history=HISTORY, **kwargs)))


def offered(request) -> list[str]:
    return [schema["function"]["name"] for schema in request.kwargs.get("tools") or []]


def test_a_single_agent_task_shows_the_model_only_that_agents_tools(monkeypatch):
    fake = install(monkeypatch, reply(json.dumps(plan("calculate_average"))),
                   tool_turn(call("calculate_average", {"values": [1, 2, 3]})), reply("It is 2."))

    events = stream()

    plan_event = next(e for e in events if e.get("type") == "plan")
    assert plan_event["agents"] == ["calculator"] and plan_event["routing"] == "single"
    assert set(offered(fake.requests[1])) == {"calculate_area", "calculate_average", "celsius_to_fahrenheit"}
    assert events[-1] == {"done": True}


def test_a_direct_answer_sends_no_tools(monkeypatch):
    fake = install(monkeypatch, reply(json.dumps({**plan(), "steps": [
        {"id": "s1", "title": "answer", "tool": None, "calls": 1, "depends_on": []}]})), reply("Hello!"))

    events = stream()

    assert next(e for e in events if e.get("type") == "plan")["agents"] == ["general"]
    assert "tools" not in fake.requests[1].kwargs and "tool_choice" not in fake.requests[1].kwargs
    assert [e["token"] for e in events if "token" in e] == ["Hello!"]


def test_a_workflow_routes_steps_to_two_agents(monkeypatch):
    install(monkeypatch, reply(json.dumps(plan("calculate_average", "create_excel_workbook"))),
            tool_turn(call("calculate_average", {"values": [1, 2, 3]})), reply("Done."))
    saved = []
    monkeypatch.setattr(api, "save_exchange", lambda **values: saved.append(values))

    stream(conversation_id=31, user_content=REQUEST)

    task = api.CONTEXT_STORE.latest_task(31, ("partially_completed",))  # s2 never ran
    assert task.selected_agent == "calculator+spreadsheet" and task.routing["outcome"] == "workflow"
    assert task.routing["assignments"] == [{"agent_id": "calculator", "steps": ["s1"]},
                                           {"agent_id": "spreadsheet", "steps": ["s2"]}]


def test_a_tool_outside_the_routing_is_refused_recorded_and_audited(monkeypatch, tmp_path):
    records = []
    monkeypatch.setattr(audit, "record", lambda event, **fields: records.append((event, fields)))
    install(monkeypatch, reply(json.dumps(plan("calculate_average"))),
            tool_turn(call("create_excel_workbook", {"file_name": "x", "sheets": []}, id="c_x")),
            reply("I could not."))
    saved = []
    monkeypatch.setattr(api, "save_exchange", lambda **values: saved.append(values))

    events = stream(conversation_id=32, user_content=REQUEST)

    result = next(e for e in events if e.get("type") == "tool_result")
    assert result["ok"] is False and "not available to this task's agents (calculator)" in result["error"]
    task = api.CONTEXT_STORE.latest_task(32, ("partially_completed",))
    [execution] = api.CONTEXT_STORE.executions(task.id)
    assert execution.tool == "create_excel_workbook" and execution.ok is False
    assert "PERMISSION_DENIED" in json.dumps(execution.result)
    refused = [fields for event, fields in records if event == "tool_call_not_routed"]
    assert refused == [{"task_id": task.id, "call_id": "c_x", "tool": "create_excel_workbook",
                        "agents": ["calculator"], "routing": "single"}]
    assert not [fields for event, fields in records if event == "tool_call"]  # never reached the executor


def test_an_unsupported_task_is_rejected_before_any_model_turn(monkeypatch):
    only_calculator = AgentRegistry(BUILTIN_AGENTS[:2], api.TOOL_REGISTRY.specs())
    monkeypatch.setattr(api, "AGENT_REGISTRY", only_calculator)
    fake = install(monkeypatch, reply(json.dumps(plan("create_excel_workbook"))))
    saved = []
    monkeypatch.setattr(api, "save_exchange", lambda **values: saved.append(values))

    events = stream(conversation_id=33, user_content=REQUEST)

    error = events[-1]
    assert error["type"] == "error" and error["code"] == "UNSUPPORTED_TASK" and error["retryable"] is False
    assert "no registered agent may use" in error["message"]
    assert len(fake.requests) == 1 and saved == []  # only the planning call
    task = api.CONTEXT_STORE.latest_task(33, ("failed",))
    assert task.error_code == "UNSUPPORTED_TASK" and task.routing["outcome"] == "rejected"


def test_blocking_reply_rejects_too(monkeypatch):
    monkeypatch.setattr(api, "AGENT_REGISTRY", AgentRegistry(BUILTIN_AGENTS[:2], api.TOOL_REGISTRY.specs()))
    install(monkeypatch, reply(json.dumps(plan("create_excel_workbook"))))

    with pytest.raises(api.LLMError) as raised:
        api.generate_reply(HISTORY)

    assert raised.value.code.value == "UNSUPPORTED_TASK" and raised.value.http_status == 422


def test_planner_off_routes_to_every_agents_tools(monkeypatch):
    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, planner=False))
    fake = install(monkeypatch, reply("Fine."))

    stream()

    assert set(offered(fake.requests[0])) == {spec.name for spec in api.TOOL_REGISTRY.specs()}


def test_a_planned_gui_tool_moves_to_the_native_tool_for_the_same_work(monkeypatch):
    from tools import ToolRegistry
    from tools.spec import Mechanism, RiskLevel, ToolSpec

    gui = ToolSpec(name="excel_gui_create", description="Create a workbook by driving the Excel window.",
                   input_schema={"type": "object", "properties": {}}, handler=lambda arguments: {},
                   risk_level=RiskLevel.MEDIUM, capability="spreadsheet.create", mechanism=Mechanism.GUI)
    tools = ToolRegistry([*api.TOOL_REGISTRY.specs(), gui])
    spreadsheet = dataclasses.replace(BUILTIN_AGENTS[2], allowed_tools=(*BUILTIN_AGENTS[2].allowed_tools,
                                                                        "excel_gui_create"),
                                      risk_level=gui.risk_level,
                                      permissions=dataclasses.replace(BUILTIN_AGENTS[2].permissions,
                                                                      max_risk=gui.risk_level))
    monkeypatch.setattr(api, "TOOL_REGISTRY", tools)
    monkeypatch.setattr(api, "AGENT_REGISTRY", AgentRegistry([*BUILTIN_AGENTS[:2], spreadsheet], tools.specs()))
    install(monkeypatch, reply(json.dumps(plan("excel_gui_create"))), reply("Planned."))
    saved = []
    monkeypatch.setattr(api, "save_exchange", lambda **values: saved.append(values))

    events = stream(conversation_id=34, user_content=REQUEST)

    assert next(e for e in events if e.get("type") == "plan")["steps"][0]["tool"] == "create_excel_workbook"
    task = api.CONTEXT_STORE.latest_task(34, ("partially_completed",))
    view = api.get_task(task.id)
    assert view["steps"][0]["tool"] == "create_excel_workbook"
    assert view["tool_selection"] == [{"step": "s1", "planned": "excel_gui_create", "planned_mechanism": "gui",
                                       "chosen": "create_excel_workbook", "mechanism": "native",
                                       "reason": "same capability through a preferred mechanism"}]
