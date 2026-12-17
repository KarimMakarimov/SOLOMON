"""Approval gate (roadmap 3.4): store transitions, waiting, deciding, executor checks."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from security.approvals import (
    MAX_PREVIEW_CHARS,
    ApprovalGate,
    ApprovalStatus,
    DecisionError,
    InMemoryApprovalStore,
    PostgresApprovalStore,
    arguments_digest,
    arguments_preview,
)
from security.permissions import PermissionManager, PermissionPolicy
from tools import RiskLevel, ToolErrorCode, ToolExecutor, ToolRegistry, ToolSpec


pytestmark = [pytest.mark.security, pytest.mark.unit]


def make_gate(timeout_s: float = 5.0, store=None) -> ApprovalGate:
    return ApprovalGate(store or InMemoryApprovalStore(), timeout_s=timeout_s)


def open_request(gate: ApprovalGate, arguments=None, tool="echo"):
    return gate.open(
        call_id="call_1",
        tool=tool,
        risk_level="medium",
        policy_rule="risk:medium",
        arguments=arguments if arguments is not None else {"text": "hi"},
        conversation_id=None,
    )


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


def test_open_stores_pending_request():
    gate = make_gate()
    request = open_request(gate)
    stored = gate.store.get(request.id)
    assert stored.status is ApprovalStatus.PENDING
    assert uuid.UUID(request.id).version == 4
    assert stored.arguments_sha256 == arguments_digest({"text": "hi"})
    assert stored.expires_at - stored.created_at == timedelta(seconds=5)


@pytest.mark.parametrize("approve, status", [(True, ApprovalStatus.APPROVED), (False, ApprovalStatus.DENIED)])
def test_decide_then_wait_returns_decision(approve, status):
    gate = make_gate()
    request = open_request(gate)
    decided = gate.decide(request.id, approve=approve)
    assert decided.status is status
    outcome = gate.wait(request)
    assert outcome.status is status
    assert outcome.decided_at is not None
    assert gate.store.get(request.id).status is status


def test_decision_from_other_thread_wakes_waiter():
    gate = make_gate(timeout_s=10)
    request = open_request(gate)
    timer = threading.Timer(0.05, gate.decide, args=(request.id, True))
    timer.start()
    started = time.monotonic()
    outcome = gate.wait(request)
    assert outcome.status is ApprovalStatus.APPROVED
    assert time.monotonic() - started < 5


def test_wait_times_out_and_expires():
    gate = make_gate(timeout_s=0.05)
    request = open_request(gate)
    outcome = gate.wait(request)
    assert outcome.status is ApprovalStatus.EXPIRED
    with pytest.raises(DecisionError) as excinfo:
        gate.decide(request.id, approve=True)
    assert excinfo.value.status_code == 409


def test_second_decision_is_rejected():
    gate = make_gate()
    request = open_request(gate)
    gate.decide(request.id, approve=False)
    with pytest.raises(DecisionError) as excinfo:
        gate.decide(request.id, approve=True)
    assert excinfo.value.status_code == 409
    assert gate.wait(request).status is ApprovalStatus.DENIED


def test_decision_after_wait_finished_is_rejected():
    gate = make_gate()
    request = open_request(gate)
    gate.decide(request.id, approve=True)
    gate.wait(request)
    with pytest.raises(DecisionError) as excinfo:
        gate.decide(request.id, approve=False)
    assert excinfo.value.status_code == 409
    assert gate.store.get(request.id).status is ApprovalStatus.APPROVED


@pytest.mark.parametrize("approval_id", ["", "nope", "1", str(uuid.uuid4()), "../../etc/passwd"])
def test_unknown_or_malformed_id_is_not_found(approval_id):
    gate = make_gate()
    open_request(gate)
    with pytest.raises(DecisionError) as excinfo:
        gate.decide(approval_id, approve=True)
    assert excinfo.value.status_code == 404


def test_id_is_normalized_before_lookup():
    gate = make_gate()
    request = open_request(gate)
    decided = gate.decide(request.id.upper(), approve=True)
    assert decided.id == request.id


def test_cancel_marks_pending_request_cancelled():
    gate = make_gate()
    request = open_request(gate)
    gate.cancel(request)
    assert gate.store.get(request.id).status is ApprovalStatus.CANCELLED
    with pytest.raises(DecisionError) as excinfo:
        gate.decide(request.id, approve=True)
    assert excinfo.value.status_code == 409


def test_cancel_after_decision_keeps_decision():
    gate = make_gate()
    request = open_request(gate)
    gate.decide(request.id, approve=True)
    gate.cancel(request)
    assert gate.store.get(request.id).status is ApprovalStatus.APPROVED


def test_pending_rows_from_previous_run_are_expired_once(caplog):
    store = InMemoryApprovalStore()
    old = open_request(make_gate(store=store))
    gate = make_gate(store=store)
    with caplog.at_level(logging.WARNING, logger="solomon.approvals"):
        fresh = open_request(gate)
    assert store.get(old.id).status is ApprovalStatus.EXPIRED
    assert store.get(fresh.id).status is ApprovalStatus.PENDING
    assert "previous run" in caplog.text
    open_request(gate)
    assert store.get(fresh.id).status is ApprovalStatus.PENDING


def test_pending_without_waiter_cannot_be_approved():
    store = InMemoryApprovalStore()
    request = open_request(make_gate(store=store))
    other_process = make_gate(store=store)
    with pytest.raises(DecisionError) as excinfo:
        other_process.decide(request.id, approve=True)
    assert excinfo.value.status_code == 409
    assert store.get(request.id).status is ApprovalStatus.EXPIRED


@pytest.mark.parametrize("timeout", [0, -1])
def test_timeout_must_be_positive(timeout):
    with pytest.raises(ValueError):
        make_gate(timeout_s=timeout)


def test_audit_records_lifecycle_without_argument_values(caplog):
    gate = make_gate()
    with caplog.at_level(logging.INFO, logger="solomon.audit"):
        request = open_request(gate, arguments={"text": "top secret"})
        gate.decide(request.id, approve=True)
    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == "solomon.audit"]
    assert [r["event"] for r in records] == ["approval_requested", "approval_decided"]
    assert records[1]["status"] == "approved"
    assert "top secret" not in caplog.text


def test_preview_is_readable_and_bounded():
    assert arguments_preview({"b": 1, "a": "ü"}) == '{\n  "a": "ü",\n  "b": 1\n}'
    long = arguments_preview({"text": "x" * 10_000})
    assert len(long) == MAX_PREVIEW_CHARS
    assert long.endswith("(truncated)")


def test_digest_ignores_key_order_but_not_values():
    assert arguments_digest({"a": 1, "b": 2}) == arguments_digest({"b": 2, "a": 1})
    assert arguments_digest({"a": 1}) != arguments_digest({"a": 2})


def test_concurrent_decisions_have_one_winner():
    gate = make_gate()
    request = open_request(gate)
    results: list[str] = []

    def decide(approve):
        try:
            results.append(gate.decide(request.id, approve=approve).status.value)
        except DecisionError as exc:
            results.append(str(exc.status_code))

    threads = [threading.Thread(target=decide, args=(i % 2 == 0,)) for i in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results).count("409") == 15
    winner = gate.wait(request).status.value
    assert winner in results


# ---------------------------------------------------------------------------
# Executor with approvals
# ---------------------------------------------------------------------------


def echo_registry(runs: list) -> ToolRegistry:
    registry = ToolRegistry()

    def handler(arguments):
        runs.append(arguments)
        return {"echo": arguments["text"]}

    registry.register(ToolSpec(
        name="echo",
        description="Echo text.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        handler=handler,
        risk_level=RiskLevel.MEDIUM,
        permissions={"test.echo"},
    ))
    return registry


@pytest.fixture
def runs():
    return []


@pytest.fixture
def executor(runs):
    return ToolExecutor(echo_registry(runs))


def decided(status: ApprovalStatus, arguments=None, tool="echo"):
    gate = make_gate()
    request = open_request(gate, arguments=arguments, tool=tool)
    if status is ApprovalStatus.APPROVED:
        return gate.decide(request.id, approve=True)
    if status is ApprovalStatus.DENIED:
        return gate.decide(request.id, approve=False)
    if status is ApprovalStatus.CANCELLED:
        gate.cancel(request)
        return gate.store.get(request.id)
    if status is ApprovalStatus.EXPIRED:
        return gate.store.transition(request.id, ApprovalStatus.EXPIRED, datetime.now(timezone.utc))
    return request


def test_evaluate_reports_ask_without_running(executor, runs):
    evaluation = executor.evaluate("echo", '{"text": "hi"}')
    assert evaluation.policy.decision.value == "ask"
    assert evaluation.arguments == {"text": "hi"}
    assert runs == []


@pytest.mark.parametrize("name, raw", [("nope", "{}"), ("echo", "{bad"), ("echo", '{"x": 1}')])
def test_evaluate_returns_none_for_invalid_calls(executor, name, raw):
    assert executor.evaluate(name, raw) is None


def test_approved_call_runs(executor, runs):
    result = executor.execute("echo", '{"text": "hi"}', approval=decided(ApprovalStatus.APPROVED))
    assert result.ok and result.result == {"echo": "hi"}
    assert runs == [{"text": "hi"}]


@pytest.mark.parametrize("status, code, message", [
    (ApprovalStatus.DENIED, ToolErrorCode.APPROVAL_DENIED, "The user did not approve running tool 'echo'; it did not run."),
    (ApprovalStatus.CANCELLED, ToolErrorCode.APPROVAL_DENIED, "The user did not approve running tool 'echo'; it did not run."),
    (ApprovalStatus.EXPIRED, ToolErrorCode.APPROVAL_TIMEOUT, "Tool 'echo' was not approved in time and did not run."),
    (ApprovalStatus.PENDING, ToolErrorCode.APPROVAL_REQUIRED, None),
])
def test_unapproved_outcomes_do_not_run(executor, runs, status, code, message):
    result = executor.execute("echo", '{"text": "hi"}', approval=decided(status))
    assert not result.ok
    assert result.error.code is code
    if message:
        assert result.error.message == message
    assert runs == []


def test_approval_for_other_arguments_does_not_count(executor, runs):
    approval = decided(ApprovalStatus.APPROVED, arguments={"text": "harmless"})
    result = executor.execute("echo", '{"text": "something else"}', approval=approval)
    assert result.error.code is ToolErrorCode.APPROVAL_REQUIRED
    assert runs == []


def test_approval_for_other_tool_does_not_count(executor, runs):
    approval = decided(ApprovalStatus.APPROVED, tool="other")
    result = executor.execute("echo", '{"text": "hi"}', approval=approval)
    assert result.error.code is ToolErrorCode.APPROVAL_REQUIRED
    assert runs == []


def test_approval_never_overrides_deny(runs):
    policy = PermissionPolicy(deny_tools=("echo",))
    executor = ToolExecutor(echo_registry(runs), permissions=PermissionManager(policy))
    result = executor.execute("echo", '{"text": "hi"}', approval=decided(ApprovalStatus.APPROVED))
    assert result.error.code is ToolErrorCode.PERMISSION_DENIED
    assert runs == []


def test_audit_carries_approval(executor, caplog):
    approval = decided(ApprovalStatus.APPROVED)
    with caplog.at_level(logging.INFO, logger="solomon.audit"):
        executor.execute("echo", '{"text": "hi"}', call_id="c1", approval=approval)
    record = json.loads(caplog.records[-1].getMessage())
    assert record["approval_id"] == approval.id
    assert record["approval_status"] == "approved"
    assert record["policy"] == "ask"


# ---------------------------------------------------------------------------
# PostgreSQL store (needs the table from init_approvals_db.py; rolled back)
# ---------------------------------------------------------------------------


@pytest.fixture
def pg_store():
    psycopg = pytest.importorskip("psycopg")
    from database import get_connection

    try:
        connection = get_connection()
    except (ValueError, psycopg.Error) as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    try:
        exists = connection.execute("SELECT to_regclass('approvals')").fetchone()[0]
        if exists is None:
            pytest.skip("Table approvals does not exist; run init_approvals_db.py.")
        yield PostgresApprovalStore(connect=lambda: contextlib.nullcontext(connection))
    finally:
        connection.rollback()
        connection.close()


@pytest.mark.requires_db
def test_postgres_store_round_trip(pg_store):
    gate = ApprovalGate(pg_store, timeout_s=5)
    gate._stale_expired = True  # do not touch real pending rows of a running server
    request = open_request(gate, arguments={"text": "ü"})
    stored = pg_store.get(request.id)
    assert stored.status is ApprovalStatus.PENDING
    assert stored.arguments_preview == request.arguments_preview
    assert gate.decide(request.id, approve=True).status is ApprovalStatus.APPROVED
    assert pg_store.transition(request.id, ApprovalStatus.DENIED, datetime.now(timezone.utc)) is None
    assert gate.wait(request).status is ApprovalStatus.APPROVED
