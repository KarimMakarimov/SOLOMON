"""Agent Registry and Agent Router (roadmap 5.3)."""

from __future__ import annotations

import dataclasses

import pytest

from orchestrator.agents import (BUILTIN_AGENTS, AgentDefinition, AgentRegistry, AgentRegistryError,
                                 ContextRequirements, PermissionRequirements, ResourceRequirements)
from orchestrator.plan import PlanBody, PlanStep
from orchestrator.router import route
from tools import build_default_registry
from tools.spec import RiskLevel, ToolSpec

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def specs():
    return build_default_registry().specs()


@pytest.fixture(scope="module")
def registry(specs):
    return AgentRegistry(BUILTIN_AGENTS, specs)


def plan(*steps):
    return PlanBody(mode="plan", objective="o", acceptance_criteria=["a"], steps=[
        PlanStep(id=f"s{i}", title=f"t{i}", tool=tool, calls=1, depends_on=[f"s{i - 1}"] if i > 1 else [])
        for i, tool in enumerate(steps, start=1)])


def agent(**changes):
    return dataclasses.replace(BUILTIN_AGENTS[1], **changes)


# ------------------------------------------------------------------ registry

def test_builtin_agents_register_and_cover_every_builtin_tool(registry):
    assert [a.id for a in registry.all()] == ["general", "calculator", "spreadsheet"]
    assert registry.ungranted == []
    assert registry.answerer().id == "general" and registry.get("general").allowed_tools == ()
    described = registry.get("spreadsheet").describe()
    assert {"id", "name", "description", "task_types", "capabilities", "allowed_tools", "input_schema",
            "output_schema", "context", "permissions", "risk_level", "resources", "verification"} <= set(described)
    assert described["resources"]["model"] == "primary"
    assert described["verification"][0]["id"] == "answer_present"


@pytest.mark.parametrize("change, problem", [
    ({"id": "Bad Id"}, "id must match"),
    ({"allowed_tools": ("calculate_average", "rm_rf")}, "'rm_rf' is not registered"),
    ({"allowed_tools": ("create_excel_workbook",)}, "capability 'spreadsheet.create', which the agent does not"),
    ({"verification": ("trust_me",)}, "unknown verification procedures"),
    ({"verification": ()}, "at least one verification procedure"),
    ({"resources": ResourceRequirements(model="second-model")}, "shared primary model"),
    ({"resources": ResourceRequirements(max_parallel=2)}, "max_parallel must be 1"),
    ({"input_schema": {"type": "array"}}, "input schema must describe an object"),
    ({"output_schema": {"type": 5}}, "output schema is invalid"),
    ({"context": ContextRequirements(min_context_tokens=-1)}, "must not be negative"),
    ({"allowed_tools": ("calculate_average", "calculate_average")}, "listed twice"),
])
def test_inconsistent_definitions_are_refused(specs, change, problem):
    with pytest.raises(AgentRegistryError, match=problem):
        AgentRegistry([BUILTIN_AGENTS[0], agent(**change)], specs)


def test_a_tool_above_the_agents_ceiling_is_refused(specs):
    risky = [dataclasses.replace(spec, risk_level=RiskLevel.HIGH) if spec.name == "calculate_area" else spec
             for spec in specs]
    with pytest.raises(AgentRegistryError, match="high risk, above the agent's ceiling low"):
        AgentRegistry(BUILTIN_AGENTS, risky)
    raised = agent(permissions=PermissionRequirements(max_risk=RiskLevel.HIGH))
    with pytest.raises(AgentRegistryError, match="riskier than the agent's risk level low"):
        AgentRegistry([BUILTIN_AGENTS[0], raised], risky)


def test_registry_needs_a_tool_less_answering_agent_and_unique_ids(specs):
    with pytest.raises(AgentRegistryError, match="no agent can answer without tools"):
        AgentRegistry([BUILTIN_AGENTS[1]], specs)
    with pytest.raises(AgentRegistryError, match="registered twice"):
        AgentRegistry([BUILTIN_AGENTS[0], BUILTIN_AGENTS[0]], specs)


def test_tools_granted_to_no_agent_are_listed(specs):
    extra = ToolSpec(name="ping_host", description="d", input_schema={"type": "object", "properties": {}},
                     handler=lambda a: {}, risk_level=RiskLevel.MEDIUM, capability="network")
    registry = AgentRegistry(BUILTIN_AGENTS, [*specs, extra])
    assert registry.ungranted == ["ping_host"]
    assert "ping_host" not in route("unplanned", None, registry).tools


# ------------------------------------------------------------------ router

def test_direct_and_clarify_go_to_the_answering_agent_without_tools(registry):
    for mode in ("direct", "clarify"):
        routing = route(mode, None, registry)
        assert routing.outcome == "direct" and routing.agent_ids == ["general"] and routing.tools == ()


def test_unplanned_gets_every_agents_tools_and_nothing_else(registry):
    routing = route("unplanned", None, registry)
    assert routing.outcome == "unplanned" and routing.agent_ids == ["calculator", "spreadsheet"]
    assert set(routing.tools) == {"calculate_average", "calculate_area", "celsius_to_fahrenheit",
                                  "create_excel_workbook", "read_excel_workbook", "validate_excel_workbook"}


def test_one_agent_does_the_whole_task_when_it_can(registry):
    routing = route("plan", plan("calculate_average", "calculate_area", None), registry)
    assert routing.outcome == "single" and routing.selected_agent == "calculator"
    assert routing.tools == ("calculate_average", "calculate_area", "celsius_to_fahrenheit")
    assert routing.step_agents == {"s1": "calculator", "s2": "calculator", "s3": "calculator"}


def test_mixed_steps_become_a_workflow_in_step_order(registry):
    routing = route("plan", plan("calculate_average", "create_excel_workbook", "validate_excel_workbook", None),
                    registry)
    assert routing.outcome == "workflow" and routing.selected_agent == "calculator+spreadsheet"
    assert [(a.agent_id, a.steps) for a in routing.assignments] == [("calculator", ("s1",)),
                                                                    ("spreadsheet", ("s2", "s3", "s4"))]
    assert routing.tool_agents["validate_excel_workbook"] == "spreadsheet"
    assert routing.tool_agents["calculate_average"] == "calculator"
    back = route("plan", plan("read_excel_workbook", "calculate_average", "create_excel_workbook"), registry)
    assert [a.agent_id for a in back.assignments] == ["spreadsheet", "calculator", "spreadsheet"]
    assert back.agent_ids == ["spreadsheet", "calculator"]


def test_leading_answer_steps_join_the_first_agent(registry):
    routing = route("plan", plan(None, "calculate_average"), registry)
    assert routing.step_agents == {"s1": "calculator", "s2": "calculator"}


def test_unsupported_tasks_are_rejected_with_the_reason(specs, registry):
    denied = route("plan", plan("calculate_average"), registry, denied={"calculate_average"})
    assert denied.rejected and "security policy denies" in denied.reason and denied.tools == ()
    only_calc = AgentRegistry([BUILTIN_AGENTS[0], BUILTIN_AGENTS[1]], specs)
    nobody = route("plan", plan("create_excel_workbook"), only_calc)
    assert nobody.rejected and "no registered agent may use" in nobody.reason
    small = route("plan", plan("create_excel_workbook"), registry, usable_tokens=2000)
    assert small.rejected and "needs 2560 tokens of context; the model offers 2000" in small.reason
    assert not route("plan", plan("calculate_average"), registry, usable_tokens=2000).rejected


def test_denied_tools_stay_for_the_security_manager_when_no_step_needs_them(registry):
    routing = route("plan", plan("calculate_average"), registry, denied={"calculate_area"})
    assert "calculate_area" in routing.tools  # offered; the executor denies it (and audits) if called


def test_routing_serialises_for_the_task_record(registry):
    data = route("plan", plan("calculate_average", "create_excel_workbook"), registry).to_json()
    assert data["outcome"] == "workflow" and data["agents"] == ["calculator", "spreadsheet"]
    assert data["assignments"][1] == {"agent_id": "spreadsheet", "steps": ["s2"]}


# ------------------------------------------------------------------ task states (5.5)

def test_state_machine_covers_the_master_prompt_states_and_has_no_way_out_of_an_end():
    from orchestrator import state

    suggested = {"created", "planning", "ready", "running", "waiting_for_tool", "waiting_for_approval",
                 "compacting", "restoring", "verifying", "recovering", "completed", "partially_completed",
                 "failed", "cancelled"}
    assert suggested | {"interrupted"} == state.ALL_STATES == set(state.TRANSITIONS)
    for end in state.TERMINAL:
        assert state.TRANSITIONS[end] == frozenset()
    for active in state.ACTIVE:
        assert {"failed", "cancelled", "interrupted"} <= state.TRANSITIONS[active]  # every run can end
    with pytest.raises(state.InvalidTransition, match="unknown state"):
        state.check_transition("t", "running", "sleeping")
    with pytest.raises(state.InvalidTransition):
        state.check_transition("t", "interrupted", "running")  # resuming goes through recovering
