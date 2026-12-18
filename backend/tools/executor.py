"""Validated, policy-checked and audited tool execution."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any

from jsonschema.exceptions import best_match

from security import audit
from security.approvals import ApprovalRequest, ApprovalStatus, arguments_digest
from security.permissions import Decision, PermissionManager, PolicyDecision
from security.redaction import redact_text

from .registry import ToolRegistry
from .spec import ToolError, ToolErrorCode, ToolResult, ToolSpec, ToolUnavailable


logger = logging.getLogger("solomon")

MAX_ERROR_MESSAGE_CHARS = 500
MAX_LOGGED_NAME_CHARS = 80

# Upper bound on tool handlers running at the same time.
DEFAULT_MAX_WORKERS = 4


@dataclass(frozen=True)
class Evaluation:
    """A call that passed lookup and validation, with its policy decision."""

    spec: ToolSpec
    arguments: dict[str, Any]
    policy: PolicyDecision


def _truncate(text: str, limit: int = MAX_ERROR_MESSAGE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


class ToolExecutor:
    """Run one tool call through the standard pipeline.

    lookup -> argument parsing -> JSON Schema validation -> permission policy ->
    handler (bounded worker pool, time budget) -> output check ->
    audit record -> ToolResult

    Never raises for tool-related failures; every outcome is a ToolResult.

    Time budgets: the caller waits at most ``ToolSpec.timeout_s`` (queueing
    included) and then receives a TIMEOUT result. A call that has not started
    yet is cancelled and never runs. Python threads cannot be killed, so a
    handler that is already running is *abandoned*: it keeps its worker until
    it returns, its late completion is logged and audited, and
    ``abandoned_runs`` reports how many are still running. Tools that may
    hang must therefore enforce their own internal limits as well (the Excel
    validator stops LibreOffice after 120 s).

    Permissions: ``security.PermissionManager`` decides allow / ask / deny.
    Approval gates do not exist yet (roadmap 3.4), so ``ask`` is refused with
    APPROVAL_REQUIRED and ``deny`` with PERMISSION_DENIED; the handler never
    runs in either case. With an approval gate (streaming chat, roadmap 3.4)
    the caller first ``evaluate()``s the call, obtains the user's decision and
    passes it as ``approval``: only an *approved* request for the same tool
    and the same arguments lets an ``ask`` call run.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        permissions: PermissionManager | None = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        if not isinstance(max_workers, int) or max_workers < 1:
            raise ValueError("max_workers must be a positive integer.")
        self._registry = registry
        self._permissions = permissions or PermissionManager()
        specs = [registry.get(name) for name in registry.names()]
        unknown = self._permissions.unknown_rule_targets(
            (spec.name for spec in specs),
            (permission for spec in specs for permission in spec.permissions),
        )
        if unknown:
            logger.warning("Permission rules match no registered tool or permission: %s", ", ".join(unknown))
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="solomon-tool",
        )
        self._abandoned_lock = threading.Lock()
        self._abandoned_runs = 0

    @property
    def abandoned_runs(self) -> int:
        """Handlers that exceeded their budget and are still running."""

        with self._abandoned_lock:
            return self._abandoned_runs

    def shutdown(self, wait: bool = True) -> None:
        """Stop accepting work; optionally wait for running handlers."""

        self._pool.shutdown(wait=wait, cancel_futures=True)

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    @property
    def permissions(self) -> PermissionManager:
        return self._permissions

    def evaluate(self, name: Any, raw_arguments: Any) -> Evaluation | None:
        """Look up, parse and validate a call and decide its policy, without running it.

        Returns ``None`` when the call is invalid; ``execute()`` then reports why.
        """

        try:
            spec = self._lookup(name)
            arguments = self._parse_arguments(raw_arguments)
            self._validate_arguments(spec, arguments)
        except _ToolFailure:
            return None
        return Evaluation(spec, arguments, self._permissions.decide(spec))

    def execute(
        self,
        name: Any,
        raw_arguments: Any,
        call_id: str | None = None,
        approval: ApprovalRequest | None = None,
    ) -> ToolResult:
        call_id = call_id or f"call_{uuid.uuid4().hex[:12]}"
        started = time.monotonic()
        spec: ToolSpec | None = None
        arguments: dict[str, Any] | None = None
        policy: PolicyDecision | None = None

        try:
            spec = self._lookup(name)
            arguments = self._parse_arguments(raw_arguments)
            self._validate_arguments(spec, arguments)
            policy = self._permissions.decide(spec)
            self._check_policy(spec, policy, arguments, approval)
            result = self._run_handler(spec, arguments, call_id)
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

        except (ToolUnavailable, ConnectionError) as error:
            outcome = self._failure(
                spec.name if spec else self._display_name(name),
                call_id,
                started,
                error.code if isinstance(error, ToolUnavailable) else ToolErrorCode.NETWORK_ERROR,
                _truncate(str(error)) or "The application or network is unavailable.",
            )
            logger.warning("Tool %s: %s", outcome.tool, outcome.error.code.value)

        except (ValueError, TypeError) as error:
            # Tools signal invalid input or unmet preconditions this way.
            outcome = self._failure(
                spec.name if spec else self._display_name(name),
                call_id,
                started,
                ToolErrorCode.TOOL_ERROR,
                _truncate(str(error)),
            )
            logger.warning("Tool call rejected (%s): %s", outcome.tool, redact_text(_truncate(str(error))))

        except Exception:
            outcome = self._failure(
                spec.name if spec else self._display_name(name),
                call_id,
                started,
                ToolErrorCode.INTERNAL_ERROR,
                "Tool execution failed.",
            )
            logger.exception("Unexpected error while executing tool: %s", outcome.tool)

        self._audit(outcome, spec, arguments, policy, approval, raw_arguments)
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

    @staticmethod
    def _check_policy(
        spec: ToolSpec,
        policy: PolicyDecision,
        arguments: dict[str, Any],
        approval: ApprovalRequest | None,
    ) -> None:
        if policy.decision is Decision.ALLOW:
            return
        if policy.decision is Decision.DENY:
            raise _ToolFailure(
                ToolErrorCode.PERMISSION_DENIED,
                f"Tool '{spec.name}' is disabled by the security policy.",
            )
        if approval is not None and approval.tool == spec.name and (
            approval.arguments_sha256 == arguments_digest(arguments)
        ):
            if approval.status is ApprovalStatus.APPROVED:
                return
            if approval.status is ApprovalStatus.EXPIRED:
                raise _ToolFailure(
                    ToolErrorCode.APPROVAL_TIMEOUT,
                    f"Tool '{spec.name}' was not approved in time and did not run.",
                )
            if approval.status in (ApprovalStatus.DENIED, ApprovalStatus.CANCELLED):
                raise _ToolFailure(
                    ToolErrorCode.APPROVAL_DENIED,
                    f"The user did not approve running tool '{spec.name}'; it did not run.",
                )
        if policy.rule.startswith("risk:"):
            reason = f"is {spec.risk_level.value}-risk and requires"
        else:
            reason = "requires"
        raise _ToolFailure(
            ToolErrorCode.APPROVAL_REQUIRED,
            f"Tool '{spec.name}' {reason} explicit user approval, which is only available in the streaming chat.",
        )

    def _run_handler(self, spec: ToolSpec, arguments: dict[str, Any], call_id: str) -> Any:
        future = self._pool.submit(spec.handler, arguments)
        try:
            return future.result(timeout=spec.timeout_s)
        except TimeoutError:
            pass

        if future.cancel():
            logger.warning(
                "Tool %s (%s) timed out before a worker was free; it will not run.",
                spec.name,
                call_id,
            )
        elif future.done():
            # Finished in the instant between the timeout and the check.
            return future.result()
        else:
            with self._abandoned_lock:
                self._abandoned_runs += 1
            future.add_done_callback(partial(self._on_abandoned_done, spec.name, call_id))
            logger.warning(
                "Tool %s (%s) exceeded its %g s budget and was abandoned while running.",
                spec.name,
                call_id,
                spec.timeout_s,
            )

        raise _ToolFailure(
            ToolErrorCode.TIMEOUT,
            f"Tool '{spec.name}' did not finish within {spec.timeout_s:g} seconds.",
        )

    def _on_abandoned_done(self, tool: str, call_id: str, future: Future) -> None:
        with self._abandoned_lock:
            self._abandoned_runs -= 1
        error = future.exception()
        audit.record(
            "abandoned_tool_call_finished",
            call_id=call_id,
            tool=tool,
            ok=error is None,
            error_type=type(error).__name__ if error else None,
        )
        logger.warning(
            "Abandoned tool %s (%s) finished after its timeout (ok=%s).",
            tool,
            call_id,
            error is None,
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
        policy: PolicyDecision | None = None,
        approval: ApprovalRequest | None = None,
        raw_arguments: Any = None,
    ) -> None:
        # Argument values are recorded after secret redaction and truncation
        # (security.redaction); the raw text only when it could not be parsed.
        record = {
            "call_id": outcome.call_id,
            "tool": outcome.tool,
            "registered": spec is not None,
            "risk_level": spec.risk_level.value if spec else None,
            "mechanism": spec.mechanism.value if spec else None,
            "permissions": sorted(spec.permissions) if spec else [],
            "policy": policy.decision.value if policy else None,
            "policy_rule": policy.rule if policy else None,
            "approval_id": approval.id if approval else None,
            "approval_status": approval.status.value if approval else None,
            "argument_keys": sorted(arguments) if arguments is not None else None,
            "arguments": arguments,
            "ok": outcome.ok,
            "error_code": outcome.error.code.value if outcome.error else None,
            "error_message": outcome.error.message if outcome.error else None,
            "duration_ms": outcome.duration_ms,
        }
        if arguments is None and raw_arguments not in (None, ""):
            record["raw_arguments"] = raw_arguments if isinstance(raw_arguments, str) else repr(raw_arguments)
        audit.record("tool_call", **record)


class _ToolFailure(Exception):
    def __init__(self, code: ToolErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
