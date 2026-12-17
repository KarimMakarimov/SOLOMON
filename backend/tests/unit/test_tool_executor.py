import json
import logging

import pytest

from security.permissions import Decision, PermissionManager, PermissionPolicy
from tools import RiskLevel, ToolErrorCode, ToolExecutor, ToolRegistry, ToolSpec


pytestmark = pytest.mark.unit


def _spec(name="echo", handler=None, risk_level=RiskLevel.LOW, schema=None):
    return ToolSpec(
        name=name,
        description="Test tool.",
        input_schema=schema
        or {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        handler=handler or (lambda arguments: {"echo": arguments["text"]}),
        risk_level=risk_level,
        permissions={"test.permission"},
    )


def _executor(*specs):
    return ToolExecutor(ToolRegistry(specs or [_spec()]))


@pytest.mark.parametrize("raw", ['{"text": "hi"}', {"text": "hi"}])
def test_success_with_string_or_dict_arguments(raw):
    result = _executor().execute("echo", raw, call_id="abc")
    assert result.ok
    assert result.tool == "echo"
    assert result.call_id == "abc"
    assert result.result == {"echo": "hi"}
    assert result.error is None
    assert result.duration_ms >= 0


def test_call_id_is_generated_when_missing():
    assert _executor().execute("echo", {"text": "x"}).call_id.startswith("call_")


@pytest.mark.parametrize("name", [None, "", 42])
def test_invalid_name(name):
    result = _executor().execute(name, {})
    assert result.error.code == ToolErrorCode.INVALID_REQUEST
    assert result.to_model_payload() == {"ok": False, "error": "Tool name must be a non-empty string."}


def test_unknown_tool_keeps_legacy_message():
    result = _executor().execute("delete_everything", {})
    assert result.error.code == ToolErrorCode.UNKNOWN_TOOL
    assert result.to_model_payload()["error"] == "Tool 'delete_everything' is not available."


def test_unknown_tool_name_is_truncated():
    result = _executor().execute("x" * 1000, {})
    assert len(result.error.message) < 200


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "3", ["text"], 7])
def test_malformed_arguments(raw):
    result = _executor().execute("echo", raw)
    assert not result.ok
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS


def test_empty_arguments_are_treated_as_empty_object():
    result = _executor().execute("echo", "")
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert "text" in result.error.message


def test_schema_error_names_location():
    result = _executor().execute("echo", {"text": 5})
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert result.error.message.startswith("Invalid argument 'text'")


def test_schema_error_message_is_bounded():
    result = _executor().execute("echo", {"text": "x" * 10_000, "extra": "y" * 10_000})
    assert len(result.error.message) <= 500


def test_handler_value_error_is_reported():
    def handler(arguments):
        raise ValueError("Width and height cannot be negative.")

    result = _executor(_spec(handler=handler)).execute("echo", {"text": "x"})
    assert result.error.code == ToolErrorCode.TOOL_ERROR
    assert result.to_model_payload() == {"ok": False, "error": "Width and height cannot be negative."}


def test_unexpected_exception_is_hidden(caplog):
    def handler(arguments):
        raise RuntimeError("internal path /secret/location")

    with caplog.at_level(logging.ERROR, logger="jarvis"):
        result = _executor(_spec(handler=handler)).execute("echo", {"text": "x"})
    assert result.error.code == ToolErrorCode.INTERNAL_ERROR
    assert result.to_model_payload()["error"] == "Tool execution failed."
    assert "secret" not in result.to_model_json()


def test_non_json_output_is_rejected():
    result = _executor(_spec(handler=lambda arguments: {"value": object()})).execute("echo", {"text": "x"})
    assert result.error.code == ToolErrorCode.INVALID_OUTPUT


def test_nan_output_is_rejected():
    result = _executor(_spec(handler=lambda arguments: {"value": float("nan")})).execute("echo", {"text": "x"})
    assert result.error.code == ToolErrorCode.INVALID_OUTPUT


def test_high_risk_tool_is_refused_and_not_run():
    calls = []

    def handler(arguments):
        calls.append(arguments)
        return {}

    executor = _executor(_spec(handler=handler, risk_level=RiskLevel.HIGH))
    result = executor.execute("echo", {"text": "x"})
    assert result.error.code == ToolErrorCode.APPROVAL_REQUIRED
    assert calls == []


def test_medium_risk_tool_asks_by_default():
    # Default changed in task 3.3 (owner decision): medium risk needs approval.
    result = _executor(_spec(risk_level=RiskLevel.MEDIUM)).execute("echo", {"text": "x"})
    assert result.error.code == ToolErrorCode.APPROVAL_REQUIRED
    assert result.error.message == (
        "Tool 'echo' is medium-risk and requires explicit user approval, which is only available in the streaming chat."
    )


def test_medium_risk_can_be_allowed_by_policy():
    executor = ToolExecutor(
        ToolRegistry([_spec(risk_level=RiskLevel.MEDIUM)]),
        permissions=PermissionManager(PermissionPolicy(medium_risk=Decision.ALLOW)),
    )
    assert executor.execute("echo", {"text": "x"}).ok


def test_high_risk_can_never_be_auto_allowed():
    with pytest.raises(ValueError):
        PermissionPolicy(high_risk=Decision.ALLOW)


def test_denied_tool_is_refused_and_not_run():
    calls = []
    executor = ToolExecutor(
        ToolRegistry([_spec(handler=lambda arguments: calls.append(arguments) or {})]),
        permissions=PermissionManager(PermissionPolicy(deny_permissions=frozenset({"test.permission"}))),
    )

    result = executor.execute("echo", {"text": "x"})

    assert result.error.code == ToolErrorCode.PERMISSION_DENIED
    assert result.error.message == "Tool 'echo' is disabled by the security policy."
    assert calls == []


def test_tool_rule_asks_with_neutral_message():
    executor = ToolExecutor(
        ToolRegistry([_spec()]),
        permissions=PermissionManager(PermissionPolicy(ask_tools=frozenset({"echo"}))),
    )

    result = executor.execute("echo", {"text": "x"})

    assert result.error.code == ToolErrorCode.APPROVAL_REQUIRED
    assert result.error.message == "Tool 'echo' requires explicit user approval, which is only available in the streaming chat."


def test_unknown_rule_targets_are_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="jarvis"):
        ToolExecutor(
            ToolRegistry([_spec()]),
            permissions=PermissionManager(PermissionPolicy(
                deny_tools=frozenset({"no_such_tool"}),
                ask_permissions=frozenset({"no.such.permission", "test.permission"}),
            )),
        )
    assert "Permission rules match no registered tool or permission: tool:no_such_tool, permission:no.such.permission" in caplog.messages


def test_audit_record_contains_metadata_but_not_values(caplog):
    with caplog.at_level(logging.INFO, logger="solomon.audit"):
        _executor().execute("echo", {"text": "private user data"}, call_id="audit-1")

    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == "solomon.audit"]
    assert len(records) == 1
    record = records[0]
    assert record == {
        "event": "tool_call",
        "call_id": "audit-1",
        "tool": "echo",
        "registered": True,
        "risk_level": "low",
        "permissions": ["test.permission"],
        "policy": "allow",
        "policy_rule": "risk:low",
        "approval_id": None,
        "approval_status": None,
        "argument_keys": ["text"],
        "ok": True,
        "error_code": None,
        "duration_ms": record["duration_ms"],
    }
    assert "private user data" not in caplog.text


def test_rejected_argument_values_are_not_logged(caplog):
    with caplog.at_level(logging.DEBUG):
        result = _executor().execute("echo", {"text": ["sensitive-value-123"]})
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert "sensitive-value-123" in result.error.message  # the model still sees why
    assert "sensitive-value-123" not in caplog.text


def test_audit_record_for_rejected_call(caplog):
    with caplog.at_level(logging.INFO, logger="solomon.audit"):
        _executor().execute("unknown", "{}", call_id="audit-2")
    record = json.loads(next(r for r in caplog.records if r.name == "solomon.audit").getMessage())
    assert record["registered"] is False
    assert record["ok"] is False
    assert record["error_code"] == "UNKNOWN_TOOL"


class TestApiExecuteToolCall:
    """Legacy entry point used by both agent loops in api.py."""

    def test_success(self):
        import api

        payload = json.loads(api.execute_tool_call(
            {"function": {"name": "calculate_area", "arguments": '{"width": 2, "height": 3}'}}
        ))
        assert payload == {"ok": True, "result": {"area": 6, "unit": "square units"}}

    @pytest.mark.parametrize(
        ("tool_call", "message"),
        [
            ("not a dict", "Tool call must be a JSON object."),
            ({"function": "x"}, "Tool call 'function' must be a JSON object."),
        ],
    )
    def test_malformed_tool_call(self, tool_call, message):
        import api

        assert json.loads(api.execute_tool_call(tool_call)) == {"ok": False, "error": message}

    def test_uses_tool_call_id(self, caplog):
        import api

        with caplog.at_level(logging.INFO, logger="solomon.audit"):
            api.execute_tool_call({
                "id": "model-call-9",
                "function": {"name": "celsius_to_fahrenheit", "arguments": '{"celsius": 0}'},
            })
        record = json.loads(next(r for r in caplog.records if r.name == "solomon.audit").getMessage())
        assert record["call_id"] == "model-call-9"
