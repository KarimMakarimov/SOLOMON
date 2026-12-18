"""Tool Router (roadmap 5.4): mechanism preference, plan refinement, dispatch checks."""

from __future__ import annotations

import pytest

from orchestrator.plan import PlanBody, PlanStep
from orchestrator.tool_router import ToolRouter
from tools import build_default_registry
from tools.spec import MECHANISM_ORDER, Mechanism, RiskLevel, ToolSpec

pytestmark = pytest.mark.unit


def spec(name, mechanism, capability="spreadsheet.create", risk=RiskLevel.MEDIUM):
    return ToolSpec(name=name, description="d", input_schema={"type": "object", "properties": {}},
                    handler=lambda arguments: {}, risk_level=risk, capability=capability, mechanism=mechanism)


EXCEL_GUI = spec("excel_gui_create", Mechanism.GUI)
EXCEL_CLI = spec("excel_cli_create", Mechanism.CLI)
EXCEL_SDK = spec("excel_sdk_create", Mechanism.SDK)


def plan(*tools):
    return PlanBody(mode="plan", objective="o", acceptance_criteria=["a"], steps=[
        PlanStep(id=f"s{i}", title=f"t{i}", tool=tool, calls=1) for i, tool in enumerate(tools, start=1)])


def test_the_order_is_the_master_prompts():
    assert [m.value for m in MECHANISM_ORDER] == ["native", "application_api", "sdk", "scripting", "cli",
                                                  "browser", "gui"]


def test_builtin_tools_declare_how_they_act():
    mechanisms = {s.name: s.mechanism for s in build_default_registry().specs()}
    assert mechanisms["validate_excel_workbook"] is Mechanism.CLI  # headless LibreOffice process
    assert {mechanisms[n] for n in ("create_excel_workbook", "read_excel_workbook", "calculate_average")} == \
        {Mechanism.NATIVE}


def test_ui_automation_can_never_be_low_risk():
    for mechanism in (Mechanism.BROWSER, Mechanism.GUI):
        with pytest.raises(ValueError, match="cannot be low risk"):
            spec("ui_tool", mechanism, risk=RiskLevel.LOW)
    with pytest.raises(ValueError, match="must declare a Mechanism"):
        spec("bad", "gui")


def test_selection_prefers_the_earliest_mechanism_then_lower_risk():
    native = build_default_registry().get("create_excel_workbook")
    router = ToolRouter([EXCEL_GUI, EXCEL_CLI, EXCEL_SDK, native])
    choice = router.select("spreadsheet.create")
    assert choice.tool == "create_excel_workbook" and choice.mechanism == "native"
    assert choice.alternatives == ("excel_sdk_create", "excel_cli_create", "excel_gui_create")
    assert router.select("spreadsheet.create", denied={"create_excel_workbook"}).tool == "excel_sdk_create"
    assert router.select("spreadsheet.create", allowed={"excel_gui_create"}).tool == "excel_gui_create"
    assert router.select("spreadsheet.print") is None
    risky = spec("sdk_risky", Mechanism.SDK, risk=RiskLevel.HIGH)
    assert ToolRouter([risky, EXCEL_SDK]).select("spreadsheet.create").tool == "excel_sdk_create"


def test_a_plan_step_moves_to_the_preferred_tool_with_the_same_capability():
    router = ToolRouter([EXCEL_GUI, EXCEL_CLI, *build_default_registry().specs()])
    refined, decisions = router.refine(plan("excel_gui_create", "calculate_average", None))
    assert [s.tool for s in refined.steps] == ["create_excel_workbook", "calculate_average", None]
    assert decisions[0] == {"step": "s1", "planned": "excel_gui_create", "planned_mechanism": "gui",
                            "chosen": "create_excel_workbook", "mechanism": "native",
                            "reason": "same capability through a preferred mechanism"}
    assert decisions[1]["chosen"] == "calculate_average" and decisions[1]["reason"] == "preferred mechanism"
    kept, _ = router.refine(plan("excel_gui_create"), denied={"create_excel_workbook", "excel_cli_create"})
    assert kept.steps[0].tool == "excel_gui_create"  # the only runnable tool stays


def test_dispatch_needs_the_tool_to_be_routed_unknown_names_go_to_the_executor():
    router = ToolRouter(build_default_registry().specs())
    assert router.check_call("calculate_average", ["calculate_average"]).allowed
    refused = router.check_call("create_excel_workbook", ["calculate_average"])
    assert not refused.allowed and refused.mechanism == "native" and "not given" in refused.reason
    assert router.check_call("rm_rf", ["calculate_average"]).allowed  # executor answers UNKNOWN_TOOL
    assert router.check_call("create_excel_workbook", None).allowed  # no routing: nothing to restrict
