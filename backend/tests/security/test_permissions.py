"""Policy matrix for ``security.PermissionManager`` (roadmap 3.3)."""

from __future__ import annotations

import itertools

import pytest

from security.permissions import (
    Decision,
    PermissionManager,
    PermissionPolicy,
    PolicyDecision,
    PolicyError,
)
from settings import SettingsError, load_settings
from tools import RiskLevel, ToolErrorCode, ToolExecutor, ToolRegistry, ToolSpec, build_default_registry


pytestmark = [pytest.mark.unit, pytest.mark.security]

ALLOW, ASK, DENY = Decision.ALLOW, Decision.ASK, Decision.DENY


def spec(name="tool", risk=RiskLevel.LOW, permissions=()):
    return ToolSpec(
        name=name,
        description="Test tool.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda arguments: {"ran": True},
        risk_level=risk,
        permissions=frozenset(permissions),
    )


def decide(policy: PermissionPolicy, tool: ToolSpec) -> PolicyDecision:
    return PermissionManager(policy).decide(tool)


# ---------------------------------------------------------------------------
# Risk-level matrix
# ---------------------------------------------------------------------------

MATRIX = [
    # risk, medium setting, high setting, expected
    (risk, medium, high, {RiskLevel.LOW: ALLOW, RiskLevel.MEDIUM: medium, RiskLevel.HIGH: high}[risk])
    for risk, medium, high in itertools.product(RiskLevel, (ALLOW, ASK, DENY), (ASK, DENY))
]


@pytest.mark.parametrize(("risk", "medium", "high", "expected"), MATRIX)
def test_risk_level_matrix(risk, medium, high, expected):
    result = decide(PermissionPolicy(medium_risk=medium, high_risk=high), spec(risk=risk))

    assert result == PolicyDecision(expected, f"risk:{risk.value}")


def test_defaults_low_allow_medium_ask_high_ask():
    policy = PermissionPolicy()

    assert [decide(policy, spec(risk=r)).decision for r in RiskLevel] == [ALLOW, ASK, ASK]


# ---------------------------------------------------------------------------
# High risk can never be auto-allowed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [Decision.ALLOW, "allow"])
def test_policy_rejects_high_risk_allow(value):
    with pytest.raises(PolicyError, match="never be auto-allowed"):
        PermissionPolicy(high_risk=value)


@pytest.mark.parametrize("value", ["allow", "ALLOW", "Allow", " allow "])
def test_settings_reject_high_risk_allow(value):
    with pytest.raises(SettingsError) as excinfo:
        load_settings({"SOLOMON_HIGH_RISK_POLICY": value})
    assert str(excinfo.value).startswith("SOLOMON_HIGH_RISK_POLICY must be one of ask, deny")


def test_no_rule_type_can_loosen_high_risk():
    tool = spec(name="wipe", risk=RiskLevel.HIGH, permissions={"fs.delete"})
    # Every rule list mentions the tool; none of them can produce "allow".
    policy = PermissionPolicy(ask_tools=frozenset({"wipe"}), ask_permissions=frozenset({"fs.delete"}))

    assert decide(policy, tool).decision is ASK


def test_policy_has_no_allow_lists():
    assert not any("allow" in name for name in PermissionPolicy.__dataclass_fields__)


@pytest.mark.parametrize("value", ["maybe", "", None, 1])
def test_invalid_decisions_are_rejected(value):
    with pytest.raises(PolicyError):
        PermissionPolicy(medium_risk=value)


def test_rule_lists_must_be_collections_of_names():
    with pytest.raises(PolicyError):
        PermissionPolicy(deny_tools="calculate_area")
    with pytest.raises(PolicyError):
        PermissionPolicy(ask_permissions=frozenset({""}))


# ---------------------------------------------------------------------------
# Rules: strictest decision wins
# ---------------------------------------------------------------------------

RULES = [
    # policy kwargs, tool, expected decision, expected rule
    ({"deny_tools": {"t"}}, spec("t"), DENY, "tool:t"),
    ({"ask_tools": {"t"}}, spec("t"), ASK, "tool:t"),
    ({"deny_tools": {"t"}, "ask_tools": {"t"}}, spec("t"), DENY, "tool:t"),
    ({"ask_tools": {"other"}}, spec("t"), ALLOW, "risk:low"),
    ({"deny_permissions": {"p.x"}}, spec("t", permissions={"p.x", "p.y"}), DENY, "permission:p.x"),
    ({"ask_permissions": {"p.y"}}, spec("t", permissions={"p.x", "p.y"}), ASK, "permission:p.y"),
    ({"ask_permissions": {"p.x"}, "deny_permissions": {"p.y"}}, spec("t", permissions={"p.x", "p.y"}), DENY, "permission:p.y"),
    ({"ask_permissions": {"p.z"}}, spec("t", permissions={"p.x"}), ALLOW, "risk:low"),
    # A rule never weakens the risk decision.
    ({"ask_tools": {"t"}, "medium_risk": DENY}, spec("t", RiskLevel.MEDIUM), DENY, "risk:medium"),
    ({"ask_tools": {"t"}, "high_risk": DENY}, spec("t", RiskLevel.HIGH), DENY, "risk:high"),
    ({"ask_tools": {"t"}}, spec("t", RiskLevel.HIGH), ASK, "risk:high"),
    # A rule tightens an allowed medium-risk tool.
    ({"medium_risk": ALLOW, "deny_permissions": {"net.http"}}, spec("t", RiskLevel.MEDIUM, {"net.http"}), DENY, "permission:net.http"),
    ({"medium_risk": ALLOW}, spec("t", RiskLevel.MEDIUM, {"net.http"}), ALLOW, "risk:medium"),
]


@pytest.mark.parametrize(("kwargs", "tool", "decision", "rule"), RULES)
def test_rules_matrix(kwargs, tool, decision, rule):
    policy = PermissionPolicy(**{
        key: frozenset(value) if isinstance(value, set) else value for key, value in kwargs.items()
    })

    assert decide(policy, tool) == PolicyDecision(decision, rule)


# ---------------------------------------------------------------------------
# Settings → policy
# ---------------------------------------------------------------------------


def test_settings_defaults():
    s = load_settings({})

    assert (s.medium_risk_policy, s.high_risk_policy) == ("ask", "ask")
    assert (s.deny_tools, s.ask_tools, s.deny_permissions, s.ask_permissions) == ((), (), (), ())
    assert PermissionPolicy.from_settings(s) == PermissionPolicy()


def test_settings_parse_rules():
    s = load_settings({
        "SOLOMON_MEDIUM_RISK_POLICY": "Allow",
        "SOLOMON_HIGH_RISK_POLICY": "deny",
        "SOLOMON_DENY_TOOLS": " b_tool, a_tool ,,a_tool",
        "SOLOMON_ASK_PERMISSIONS": "net.http",
        "SOLOMON_DENY_PERMISSIONS": "process.spawn.libreoffice",
    })

    assert s.deny_tools == ("a_tool", "b_tool")
    assert PermissionPolicy.from_settings(s) == PermissionPolicy(
        medium_risk=ALLOW,
        high_risk=DENY,
        deny_tools=frozenset({"a_tool", "b_tool"}),
        ask_permissions=frozenset({"net.http"}),
        deny_permissions=frozenset({"process.spawn.libreoffice"}),
    )
    assert load_settings(s.to_environment()) == s


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        ("SOLOMON_MEDIUM_RISK_POLICY", "sometimes", "SOLOMON_MEDIUM_RISK_POLICY must be one of allow, ask, deny, got 'sometimes'."),
        ("SOLOMON_DENY_TOOLS", "ok, bad name", "SOLOMON_DENY_TOOLS contains an invalid name: 'bad name'."),
        ("SOLOMON_ASK_PERMISSIONS", "net/http", "SOLOMON_ASK_PERMISSIONS contains an invalid name: 'net/http'."),
    ],
)
def test_settings_reject_invalid_policy_values(variable, value, message):
    with pytest.raises(SettingsError) as excinfo:
        load_settings({variable: value})
    assert str(excinfo.value) == message


# ---------------------------------------------------------------------------
# Real tools and the executor
# ---------------------------------------------------------------------------


def test_all_current_tools_are_allowed_by_default():
    manager = PermissionManager()
    registry = build_default_registry()

    assert {name: manager.decide(registry.get(name)).decision for name in registry.names()} == {
        name: ALLOW for name in registry.names()
    }


def test_libreoffice_can_be_switched_off():
    manager = PermissionManager(PermissionPolicy(deny_permissions=frozenset({"process.spawn.libreoffice"})))
    registry = build_default_registry()

    denied = [name for name in registry.names() if manager.decide(registry.get(name)).decision is DENY]
    assert denied == ["validate_excel_workbook"]


@pytest.mark.parametrize(
    ("policy", "code"),
    [
        (PermissionPolicy(ask_tools=frozenset({"t"})), ToolErrorCode.APPROVAL_REQUIRED),
        (PermissionPolicy(deny_tools=frozenset({"t"})), ToolErrorCode.PERMISSION_DENIED),
    ],
)
def test_executor_never_runs_refused_tools(policy, code):
    calls = []
    tool = ToolSpec(
        name="t",
        description="Test tool.",
        input_schema={"type": "object"},
        handler=lambda arguments: calls.append(arguments) or {},
        risk_level=RiskLevel.LOW,
    )
    executor = ToolExecutor(ToolRegistry([tool]), permissions=PermissionManager(policy))

    result = executor.execute("t", {})

    assert result.error.code == code
    assert calls == []


def test_api_executor_uses_policy_from_settings():
    import api
    from settings import get_settings

    assert api.TOOL_EXECUTOR.permissions.policy == PermissionPolicy.from_settings(get_settings())


@pytest.mark.parametrize(
    "imports",
    [
        "import security.permissions; import tools",
        "import tools; import security.permissions",
        "from security.permissions import PermissionManager; import api",
        "import api",
    ],
)
def test_import_order_has_no_cycle(imports):
    """api.py imports security.permissions before tools; a cycle broke start-up once."""

    import os
    import subprocess
    import sys
    from pathlib import Path

    backend = Path(__file__).resolve().parents[2]
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    completed = subprocess.run(
        [sys.executable, "-B", "-c", imports],
        cwd=backend, env=environment, capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]


def test_unknown_risk_value_is_denied():
    assert PermissionPolicy().risk_decision("extreme") is DENY
