"""Failure classes and their recovery policies (roadmap 5.7).

Every failure SOLOMON can meet is mapped to one class, and every class has
one fixed policy. Code reads the policy; nothing improvises a retry.

Guarantees:
- A non-idempotent action is never repeated automatically. The execution
  ledger (5.1) also refuses identical repeats whose outcome is unknown.
- Every automatic retry is bounded (``max_retries``) and also counts against
  the task's budgets (5.6), so no retry or correction loop can run forever.
- Corrections by the model (new arguments after an error) are bounded by
  the retry budget (5.6).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from llm.errors import ErrorCode
from tools.spec import ToolErrorCode


class Failure(str, Enum):
    MODEL_UNAVAILABLE = "model_unavailable"
    CONTEXT_OVERFLOW = "context_overflow"
    INVALID_ARGUMENTS = "invalid_arguments"
    PERMISSION_DENIED = "permission_denied"
    TOOL_FAILURE = "tool_failure"
    APPLICATION_UNAVAILABLE = "application_unavailable"
    NETWORK_FAILURE = "network_failure"
    BUDGET_EXHAUSTED = "budget_exhausted"
    VERIFICATION_FAILURE = "verification_failure"
    MISSING_INFORMATION = "missing_information"
    STATE_FAILURE = "state_failure"  # the task's records could not be saved or restored
    CANCELLED = "cancelled"
    INTERNAL = "internal"


@dataclass(frozen=True)
class RecoveryPolicy:
    retry: str  # "automatic" | "model" (the model may correct and call again) | "none"
    max_retries: int  # automatic retries (or model corrections) for one operation
    delays_s: tuple[float, ...]  # wait before each automatic retry
    idempotent_only: bool  # automatic retry only for idempotent operations
    approval: str  # "policy" (as the tool's security policy says) | "user" (needs the user's decision) | "none"
    task_recovery: str  # "resume" (the task can be resumed later) | "continue" (in the same run) | "none"
    compensation: str  # what undoes or limits the effect
    action: str  # what SOLOMON does

    def describe(self) -> dict[str, Any]:
        return {"retry": self.retry, "max_retries": self.max_retries, "delays_s": list(self.delays_s),
                "idempotent_only": self.idempotent_only, "approval": self.approval,
                "task_recovery": self.task_recovery, "compensation": self.compensation, "action": self.action}


NO_COMPENSATION = "none needed: nothing was changed"

POLICIES: dict[Failure, RecoveryPolicy] = {
    Failure.MODEL_UNAVAILABLE: RecoveryPolicy(
        "automatic", 3, (5.0, 10.0, 20.0), False, "none", "resume", NO_COMPENSATION,
        "wait and repeat the model turn if nothing was shown yet (a model turn has no side effects; the "
        "waits cover a llama-server restart); then stop the task as interrupted, resumable"),
    Failure.CONTEXT_OVERFLOW: RecoveryPolicy(
        "none", 0, (), False, "none", "continue", NO_COMPENSATION,
        "compact and hand off (5.1) before it happens; if the task state alone does not fit, stop the task"),
    Failure.INVALID_ARGUMENTS: RecoveryPolicy(
        "model", 3, (), False, "policy", "continue", NO_COMPENSATION,
        "return the validation error to the model, which may correct the call; bounded by the retry budget"),
    Failure.PERMISSION_DENIED: RecoveryPolicy(
        "none", 0, (), False, "user", "continue", NO_COMPENSATION,
        "do not run; the model answers without the tool; the user decides (approval or policy change)"),
    Failure.TOOL_FAILURE: RecoveryPolicy(
        "model", 3, (), True, "policy", "continue",
        "the ledger marks the outcome; a non-idempotent call whose outcome is unknown is never repeated",
        "return the error to the model; it may try again only for idempotent tools or different arguments"),
    Failure.APPLICATION_UNAVAILABLE: RecoveryPolicy(
        "automatic", 2, (1.0, 3.0), True, "policy", "continue",
        "only idempotent calls are repeated; others are reported as failed",
        "repeat an idempotent call after a short wait; then report the failure to the model"),
    Failure.NETWORK_FAILURE: RecoveryPolicy(
        "automatic", 2, (1.0, 3.0), True, "policy", "continue",
        "only idempotent calls are repeated; others are reported as failed",
        "repeat an idempotent call after a short wait; then report the failure to the model"),
    Failure.BUDGET_EXHAUSTED: RecoveryPolicy(
        "none", 0, (), False, "user", "resume", "completed steps are kept",
        "stop the task as interrupted; it can be resumed after the limit is raised"),
    Failure.VERIFICATION_FAILURE: RecoveryPolicy(
        "none", 0, (), False, "user", "none", "the failed checks are reported, never hidden",
        "end partially completed with the verifier's checks and evidence (5.9); the user decides what to redo"),
    Failure.MISSING_INFORMATION: RecoveryPolicy(
        "none", 0, (), False, "user", "continue", NO_COMPENSATION,
        "ask the user once (the planner's question); never ask twice in a row"),
    Failure.STATE_FAILURE: RecoveryPolicy(
        "none", 0, (), False, "none", "none", "completed steps are kept in the ledger",
        "stop: SOLOMON never continues without its records"),
    Failure.CANCELLED: RecoveryPolicy(
        "none", 0, (), False, "none", "none", "completed steps are kept",
        "stop at the next model turn or tool call"),
    Failure.INTERNAL: RecoveryPolicy(
        "none", 0, (), False, "none", "none", "completed steps are kept",
        "stop and log; nothing is retried"),
}

_LLM = {
    ErrorCode.MODEL_UNAVAILABLE: Failure.MODEL_UNAVAILABLE,
    ErrorCode.MODEL_BUSY: Failure.MODEL_UNAVAILABLE,
    ErrorCode.MODEL_TIMEOUT: Failure.MODEL_UNAVAILABLE,
    ErrorCode.MODEL_ERROR: Failure.INTERNAL,  # any other model-server answer; may be deterministic
    ErrorCode.CONTEXT_OVERFLOW: Failure.CONTEXT_OVERFLOW,
    ErrorCode.CONTEXT_CHECKPOINT_FAILED: Failure.STATE_FAILURE,
    ErrorCode.CONTEXT_RESTORE_FAILED: Failure.STATE_FAILURE,
    ErrorCode.UNSUPPORTED_TASK: Failure.PERMISSION_DENIED,
    ErrorCode.TASK_CANCELLED: Failure.CANCELLED,
    ErrorCode.BUDGET_EXCEEDED: Failure.BUDGET_EXHAUSTED,
    ErrorCode.INTERNAL_ERROR: Failure.INTERNAL,
}

_TOOL = {
    ToolErrorCode.INVALID_ARGUMENTS: Failure.INVALID_ARGUMENTS,
    ToolErrorCode.INVALID_REQUEST: Failure.INVALID_ARGUMENTS,
    ToolErrorCode.UNKNOWN_TOOL: Failure.INVALID_ARGUMENTS,
    ToolErrorCode.PERMISSION_DENIED: Failure.PERMISSION_DENIED,
    ToolErrorCode.APPROVAL_REQUIRED: Failure.PERMISSION_DENIED,
    ToolErrorCode.APPROVAL_DENIED: Failure.PERMISSION_DENIED,
    ToolErrorCode.APPROVAL_TIMEOUT: Failure.PERMISSION_DENIED,
    ToolErrorCode.TIMEOUT: Failure.TOOL_FAILURE,
    ToolErrorCode.TOOL_ERROR: Failure.TOOL_FAILURE,
    ToolErrorCode.INVALID_OUTPUT: Failure.TOOL_FAILURE,
    ToolErrorCode.INTERNAL_ERROR: Failure.TOOL_FAILURE,
    ToolErrorCode.APPLICATION_UNAVAILABLE: Failure.APPLICATION_UNAVAILABLE,
    ToolErrorCode.NETWORK_ERROR: Failure.NETWORK_FAILURE,
    ToolErrorCode.BUDGET_EXCEEDED: Failure.BUDGET_EXHAUSTED,
}


def classify_model_error(code: ErrorCode) -> Failure:
    return _LLM.get(code, Failure.INTERNAL)


def classify_tool_error(code: str | ToolErrorCode | None) -> Failure | None:
    if code is None:
        return None
    try:
        return _TOOL.get(ToolErrorCode(code), Failure.TOOL_FAILURE)
    except ValueError:
        return Failure.TOOL_FAILURE  # e.g. the ledger's OUTCOME_UNKNOWN: never repeated


def policy(failure: Failure) -> RecoveryPolicy:
    return POLICIES[failure]


def automatic_retry_delays(failure: Failure | None, *, idempotent: bool) -> tuple[float, ...]:
    """Waits before each automatic retry of one operation; empty when it must not be repeated."""

    if failure is None:
        return ()
    rule = POLICIES[failure]
    if rule.retry != "automatic" or (rule.idempotent_only and not idempotent):
        return ()
    return rule.delays_s[: rule.max_retries]


def ends_resumable(code: ErrorCode) -> bool:
    """A task stopped by this error ends ``interrupted`` (resumable), not ``failed``."""

    return POLICIES[classify_model_error(code)].task_recovery == "resume"


def table() -> list[dict[str, Any]]:
    return [{"failure": failure.value, **POLICIES[failure].describe()} for failure in Failure]
