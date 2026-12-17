"""Validated, policy-checked and audited tool execution."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from jsonschema.exceptions import best_match

from .registry import ToolRegistry
from .spec import RiskLevel, ToolError, ToolErrorCode, ToolResult, ToolSpec


logger = logging.getLogger("jarvis")
audit_logger = logging.getLogger("solomon.audit")

MAX_ERROR_MESSAGE_CHARS = 500
MAX_LOGGED_NAME_CHARS = 80

# Until approval gates exist (roadmap task 3.4) high-risk tools are refused.
DEFAULT_AUTO_ALLOWED_RISKS = frozenset({RiskLevel.LOW, RiskLevel.MEDIUM})


def _truncate(text: str, limit: int = MAX_ERROR_MESSAGE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


class ToolExecutor:
    """Run one tool call through the standard pipeline.

    lookup -> argument parsing -> JSON Schema validation -> risk policy ->
    handler -> output check -> audit record -> ToolResult

    Never raises for tool-related failures; every outcome is a ToolResult.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        auto_allowed_risks: frozenset[RiskLevel] = DEFAULT_AUTO_ALLOWED_RISKS,
    ) -> None:
        if RiskLevel.HIGH in auto_allowed_risks:
            raise ValueError("High-risk tools can never be auto-allowed.")
        self._registry = registry
        self._auto_allowed_risks = frozenset(auto_allowed_risks)

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    def execute(
        self,
        name: Any,
        raw_arguments: Any,
        call_id: str | None = None,
    ) -> ToolResult:
        call_id = call_id or f"call_{uuid.uuid4().hex[:12]}"
        started = time.monotonic()
        spec: ToolSpec | None = None
        arguments: dict[str, Any] | None = None

        try:
            spec = self._lookup(name)
            arguments = self._parse_arguments(raw_arguments)
            self._validate_arguments(spec, arguments)
            self._check_policy(spec)
            result = spec.handler(arguments)
            self._check_output(result)
            outcome = self._result(spec.name, call_id, started, result=result)

        except _ToolFailure as failure:
            outcome = self._failure(
                spec.name if spec else self._display_name(name),
                call_id,
                started,
                failure.code,
                failure.message,
            )
            # Validation messages can quote argument values (user data), so
            # only the error code is logged; the model still gets the message.
            logger.warning(
                "Tool call rejected (%s): %s",
                outcome.tool,
                failure.code.value,
            )

        except (ValueError, TypeError) as error:
            # Tools signal invalid input or unmet preconditions this way.
            outcome = self._failure(
                spec.name if spec else self._display_name(name),
                call_id,
                started,
                ToolErrorCode.TOOL_ERROR,
                _truncate(str(error)),
            )
            logger.warning("Tool call rejected (%s): %s", outcome.tool, error)

        except Exception:
            outcome = self._failure(
                spec.name if spec else self._display_name(name),
                call_id,
                started,
                ToolErrorCode.INTERNAL_ERROR,
                "Tool execution failed.",
            )
            logger.exception("Unexpected error while executing tool: %s", outcome.tool)

        self._audit(outcome, spec, arguments)
        if outcome.ok:
            logger.info("Tool executed: %s", outcome.tool)
        return outcome

    # ------------------------------------------------------------------
    # Pipeline steps
    # ------------------------------------------------------------------

    def _lookup(self, name: Any) -> ToolSpec:
        if not isinstance(name, str) or not name:
            raise _ToolFailure(
                ToolErrorCode.INVALID_REQUEST,
                "Tool name must be a non-empty string.",
            )
        spec = self._registry.get(name)
        if spec is None:
            raise _ToolFailure(
                ToolErrorCode.UNKNOWN_TOOL,
                f"Tool '{self._display_name(name)}' is not available.",
            )
        return spec

    @staticmethod
    def _parse_arguments(raw_arguments: Any) -> dict[str, Any]:
        if raw_arguments is None or raw_arguments == "":
            arguments: Any = {}
        elif isinstance(raw_arguments, str):
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError as error:
                raise _ToolFailure(
                    ToolErrorCode.INVALID_ARGUMENTS,
                    _truncate(str(error)),
                ) from error
        else:
            arguments = raw_arguments

        if not isinstance(arguments, dict):
            raise _ToolFailure(
                ToolErrorCode.INVALID_ARGUMENTS,
                "Tool arguments must be a JSON object.",
            )
        return arguments

    def _validate_arguments(self, spec: ToolSpec, arguments: dict[str, Any]) -> None:
        error = best_match(self._registry.validator(spec.name).iter_errors(arguments))
        if error is None:
            return
        location = "/".join(str(part) for part in error.absolute_path)
        prefix = f"Invalid argument '{location}'" if location else "Invalid arguments"
        raise _ToolFailure(
            ToolErrorCode.INVALID_ARGUMENTS,
            _truncate(f"{prefix}: {error.message}"),
        )

    def _check_policy(self, spec: ToolSpec) -> None:
        if spec.risk_level not in self._auto_allowed_risks:
            raise _ToolFailure(
                ToolErrorCode.APPROVAL_REQUIRED,
                f"Tool '{spec.name}' is {spec.risk_level.value}-risk and requires "
                "explicit user approval, which is not available yet.",
            )

    @staticmethod
    def _check_output(result: Any) -> None:
        try:
            json.dumps(result, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise _ToolFailure(
                ToolErrorCode.INVALID_OUTPUT,
                "Tool returned a result that is not valid JSON data.",
            ) from error

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _display_name(name: Any) -> str:
        return _truncate(str(name), MAX_LOGGED_NAME_CHARS)

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int((time.monotonic() - started) * 1000)

    def _result(self, tool: str, call_id: str, started: float, result: Any) -> ToolResult:
        return ToolResult(
            ok=True,
            tool=tool,
            call_id=call_id,
            result=result,
            duration_ms=self._elapsed_ms(started),
        )

    def _failure(
        self,
        tool: str,
        call_id: str,
        started: float,
        code: ToolErrorCode,
        message: str,
    ) -> ToolResult:
        return ToolResult(
            ok=False,
            tool=tool,
            call_id=call_id,
            error=ToolError(code=code, message=message),
            duration_ms=self._elapsed_ms(started),
        )

    @staticmethod
    def _audit(
        outcome: ToolResult,
        spec: ToolSpec | None,
        arguments: dict[str, Any] | None,
    ) -> None:
        # Argument values may contain user data; only keys are recorded.
        record = {
            "event": "tool_call",
            "call_id": outcome.call_id,
            "tool": outcome.tool,
            "registered": spec is not None,
            "risk_level": spec.risk_level.value if spec else None,
            "permissions": sorted(spec.permissions) if spec else [],
            "argument_keys": sorted(arguments) if arguments is not None else None,
            "ok": outcome.ok,
            "error_code": outcome.error.code.value if outcome.error else None,
            "duration_ms": outcome.duration_ms,
        }
        audit_logger.info(json.dumps(record, ensure_ascii=False))


class _ToolFailure(Exception):
    def __init__(self, code: ToolErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
