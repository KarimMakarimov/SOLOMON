"""Failure classes and recovery policies (roadmap 5.7)."""

from __future__ import annotations

import pytest

from llm.errors import ErrorCode
from orchestrator import recovery
from orchestrator.recovery import Failure
from tools.spec import ToolErrorCode

pytestmark = pytest.mark.unit


def test_every_failure_has_a_complete_bounded_policy():
    rows = recovery.table()
    assert [row["failure"] for row in rows] == [f.value for f in Failure]
    for failure in Failure:
        rule = recovery.policy(failure)
        assert rule.retry in {"automatic", "model", "none"}
        assert rule.approval in {"policy", "user", "none"}
        assert rule.task_recovery in {"resume", "continue", "none"}
        assert 0 <= rule.max_retries <= 3 and rule.action and rule.compensation
        if rule.retry == "automatic":
            assert 0 < len(rule.delays_s) <= rule.max_retries and all(d > 0 for d in rule.delays_s)
        else:
            assert rule.delays_s == ()
        if rule.retry == "none":
            assert rule.max_retries == 0


def test_the_master_prompt_failure_list_is_covered():
    named = {"model_unavailable", "context_overflow", "invalid_arguments", "permission_denied", "tool_failure",
             "application_unavailable", "network_failure", "budget_exhausted", "verification_failure",
             "missing_information"}
    assert named <= {f.value for f in Failure}


@pytest.mark.parametrize("code, failure", [
    (ErrorCode.MODEL_UNAVAILABLE, Failure.MODEL_UNAVAILABLE),
    (ErrorCode.MODEL_BUSY, Failure.MODEL_UNAVAILABLE),
    (ErrorCode.MODEL_TIMEOUT, Failure.MODEL_UNAVAILABLE),
    (ErrorCode.MODEL_ERROR, Failure.INTERNAL),  # may be deterministic: never repeated
    (ErrorCode.CONTEXT_OVERFLOW, Failure.CONTEXT_OVERFLOW),
    (ErrorCode.CONTEXT_CHECKPOINT_FAILED, Failure.STATE_FAILURE),
    (ErrorCode.BUDGET_EXCEEDED, Failure.BUDGET_EXHAUSTED),
    (ErrorCode.TASK_CANCELLED, Failure.CANCELLED),
])
def test_model_errors(code, failure):
    assert recovery.classify_model_error(code) is failure


def test_every_error_code_is_classified():
    for code in ErrorCode:
        assert isinstance(recovery.classify_model_error(code), Failure)
    for code in ToolErrorCode:
        assert recovery.classify_tool_error(code) is not None
    assert recovery.classify_tool_error(None) is None
    assert recovery.classify_tool_error("OUTCOME_UNKNOWN") is Failure.TOOL_FAILURE


def test_non_idempotent_operations_are_never_repeated_automatically():
    for failure in Failure:
        rule = recovery.policy(failure)
        if rule.idempotent_only:
            assert recovery.automatic_retry_delays(failure, idempotent=False) == ()
    assert recovery.automatic_retry_delays(Failure.APPLICATION_UNAVAILABLE, idempotent=True) == (1.0, 3.0)
    assert recovery.automatic_retry_delays(Failure.NETWORK_FAILURE, idempotent=False) == ()
    assert recovery.automatic_retry_delays(Failure.TOOL_FAILURE, idempotent=True) == ()  # the model decides
    assert recovery.automatic_retry_delays(Failure.MODEL_UNAVAILABLE, idempotent=True) == (5.0, 10.0, 20.0)
    assert recovery.automatic_retry_delays(None, idempotent=True) == ()


def test_which_stops_leave_a_resumable_task():
    resumable = {code for code in ErrorCode if recovery.ends_resumable(code)}
    assert resumable == {ErrorCode.MODEL_UNAVAILABLE, ErrorCode.MODEL_BUSY, ErrorCode.MODEL_TIMEOUT,
                         ErrorCode.BUDGET_EXCEEDED}
