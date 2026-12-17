"""Approval gates in the chat API (roadmap 3.4), driven by the scripted fake LLM.

``calculate_area`` is put under an ``ask`` rule; the gate uses an in-memory
store, so no database is needed.
"""

from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

import api
from security.approvals import ApprovalGate, ApprovalStatus, InMemoryApprovalStore
from security.permissions import PermissionManager, PermissionPolicy
from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn
from tools import ToolExecutor


pytestmark = pytest.mark.integration

HISTORY = [{"role": "user", "content": "Area of 2 by 3, and the average of 2 and 6?"}]
AREA = call("calculate_area", {"width": 2, "height": 3}, id="call_area")
AVERAGE = call("calculate_average", {"values": [2, 6]}, id="call_avg")
http = TestClient(api.app)


@pytest.fixture
def gate(monkeypatch):
    policy = PermissionPolicy(ask_tools=("calculate_area",))
    monkeypatch.setattr(api, "TOOL_EXECUTOR", ToolExecutor(api.TOOL_REGISTRY, permissions=PermissionManager(policy)))
    gate = ApprovalGate(InMemoryApprovalStore(), timeout_s=5)
    monkeypatch.setattr(api, "APPROVAL_GATE", gate)
    monkeypatch.setattr(api, "save_exchange", lambda *args: None)
    return gate


@pytest.fixture
def model(monkeypatch):
    def _install(*turns):
        fake = FakeChatClient(list(turns))
        monkeypatch.setattr(api, "client", fake)
        return fake

    return _install


def run_stream(on_approval=None, **kwargs) -> list[dict]:
    """Iterate the SSE generator; ``on_approval(event)`` runs while it is paused."""

    events: list[dict] = []
    generator = api.stream_model_response(history=HISTORY, **kwargs)
    for chunk in generator:
        for event in parse_sse([chunk]):
            events.append(event)
            if event.get("type") == "approval_required" and on_approval:
                on_approval(event)
    return events


def decide_via_http(decision: str):
    def _decide(event):
        response = http.post(f"/approvals/{event['id']}", json={"decision": decision})
        assert response.status_code == 200, response.text
        assert response.json() == {"id": event["id"], "tool": "calculate_area", "status": {"approve": "approved", "deny": "denied"}[decision]}
    return _decide


def of_type(events, kind):
    return [event for event in events if event.get("type") == kind]


def tool_results(events):
    return {event["name"]: event for event in of_type(events, "tool_result")}


def test_approved_tool_runs(gate, model):
    fake = model(tool_turn(AREA, AVERAGE), reply("6 and 4."))
    events = run_stream(decide_via_http("approve"))

    types = [event["type"] for event in events if "type" in event]
    assert types[:5] == ["agent_status", "tool_start", "approval_required", "approval_result", "tool_result"]
    required = of_type(events, "approval_required")[0]
    assert required["call_id"] == "call_area"
    assert required["name"] == "calculate_area"
    assert required["risk"] == "low"
    assert required["reason"] == "tool:calculate_area"
    assert json.loads(required["arguments"]) == {"height": 3, "width": 2}
    assert required["expires_in_s"] == 5
    assert of_type(events, "approval_result")[0]["status"] == "approved"

    results = tool_results(events)
    assert results["calculate_area"]["ok"] is True
    assert results["calculate_area"]["result"]["area"] == 6
    assert results["calculate_average"]["ok"] is True
    assert len(of_type(events, "approval_required")) == 1  # no ask rule for calculate_average
    assert events[-1] == {"done": True}
    tool_messages = [m for m in fake.requests[1].messages if m["role"] == "tool"]
    assert json.loads(tool_messages[0]["content"])["ok"] is True
    assert gate.store.get(required["id"]).status is ApprovalStatus.APPROVED


def test_denied_tool_is_reported_to_model(gate, model):
    fake = model(tool_turn(AREA), reply("You declined."))
    events = run_stream(decide_via_http("deny"))

    assert of_type(events, "approval_result")[0]["status"] == "denied"
    result = tool_results(events)["calculate_area"]
    assert result["ok"] is False
    assert result["error"] == "The user did not approve running tool 'calculate_area'; it did not run."
    tool_message = [m for m in fake.requests[1].messages if m["role"] == "tool"][0]
    assert json.loads(tool_message["content"]) == {"ok": False, "error": result["error"]}
    assert events[-1] == {"done": True}


def test_unanswered_request_expires(gate, model, monkeypatch):
    monkeypatch.setattr(gate, "timeout_s", 0.05)
    model(tool_turn(AREA), reply("No answer."))
    events = run_stream()

    assert of_type(events, "approval_result")[0]["status"] == "expired"
    assert tool_results(events)["calculate_area"]["error"] == (
        "Tool 'calculate_area' was not approved in time and did not run."
    )
    approval_id = of_type(events, "approval_required")[0]["id"]
    response = http.post(f"/approvals/{approval_id}", json={"decision": "approve"})
    assert response.status_code == 409


def test_client_disconnect_cancels_pending_request(gate, model):
    fake = model(tool_turn(AREA), reply("unused"))
    generator = api.stream_model_response(history=HISTORY)
    approval = None
    for chunk in generator:
        events = parse_sse([chunk])
        if events and events[0].get("type") == "approval_required":
            approval = events[0]
            break
    generator.close()

    assert gate.store.get(approval["id"]).status is ApprovalStatus.CANCELLED
    assert len(fake.requests) == 1
    assert fake.streams[0].closed
    response = http.post(f"/approvals/{approval['id']}", json={"decision": "approve"})
    assert response.status_code == 409


def test_blocking_endpoint_refuses_ask_without_waiting(gate, model):
    fake = model(tool_turn(AREA), reply("Needs approval."))
    response = http.post("/temporary-chat", json={"content": HISTORY[0]["content"]})
    assert response.status_code == 200
    tool_message = [m for m in fake.requests[1].messages if m["role"] == "tool"][0]
    assert json.loads(tool_message["content"]) == {
        "ok": False,
        "error": "Tool 'calculate_area' requires explicit user approval, "
        "which is only available in the streaming chat.",
    }
    assert gate.store.rows == {}


def test_store_failure_refuses_tool(gate, model, monkeypatch):
    def broken(request):
        raise RuntimeError("database down")

    monkeypatch.setattr(gate.store, "create", broken)
    model(tool_turn(AREA), reply("Could not ask."))
    events = run_stream()
    assert of_type(events, "approval_required") == []
    assert "requires explicit user approval" in tool_results(events)["calculate_area"]["error"]


def test_invalid_arguments_skip_approval(gate, model):
    bad = call("calculate_area", {"width": "two"}, id="call_bad")
    model(tool_turn(bad), reply("Bad args."))
    events = run_stream()
    assert of_type(events, "approval_required") == []
    assert tool_results(events)["calculate_area"]["ok"] is False
    assert gate.store.rows == {}


def test_http_stream_with_approval_from_other_client(gate, model):
    model(tool_turn(AREA), reply("Area is 6."))
    decisions = []

    def approver():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if gate._waiters:
                approval_id = next(iter(gate._waiters))
                decisions.append(TestClient(api.app).post(
                    f"/approvals/{approval_id}", json={"decision": "approve"}
                ).status_code)
                return
            time.sleep(0.01)

    thread = threading.Thread(target=approver)
    thread.start()
    response = http.post("/temporary-chat/stream", json={"content": HISTORY[0]["content"]})
    thread.join()

    events = parse_sse([part + "\n\n" for part in response.text.split("\n\n") if part])
    assert decisions == [200]
    assert tool_results(events)["calculate_area"]["ok"] is True
    assert events[-1] == {"done": True}


# ---------------------------------------------------------------------------
# Endpoint guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("origin", ["http://evil.example", "null", "http://127.0.0.1:8001"])
def test_requests_with_origin_are_rejected(gate, origin):
    request = gate.open(
        call_id="c", tool="calculate_area", risk_level="low",
        policy_rule="tool:calculate_area", arguments={},
    )
    response = http.post(
        f"/approvals/{request.id}", json={"decision": "approve"}, headers={"Origin": origin}
    )
    assert response.status_code == 403
    assert gate.store.get(request.id).status is ApprovalStatus.PENDING


@pytest.mark.parametrize("body", [{}, {"decision": "yes"}, {"decision": True}, "approve"])
def test_invalid_body_is_rejected(gate, body):
    request = gate.open(
        call_id="c", tool="calculate_area", risk_level="low",
        policy_rule="tool:calculate_area", arguments={},
    )
    response = http.post(f"/approvals/{request.id}", json=body)
    assert response.status_code == 422
    assert gate.store.get(request.id).status is ApprovalStatus.PENDING


def test_unknown_id_is_not_found(gate):
    response = http.post("/approvals/00000000-0000-4000-8000-000000000000", json={"decision": "approve"})
    assert response.status_code == 404
    assert http.post("/approvals/not-a-uuid", json={"decision": "deny"}).status_code == 404


def test_form_encoded_body_is_rejected(gate):
    request = gate.open(
        call_id="c", tool="calculate_area", risk_level="low",
        policy_rule="tool:calculate_area", arguments={},
    )
    response = http.post(
        f"/approvals/{request.id}",
        content="decision=approve",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 422
    assert gate.store.get(request.id).status is ApprovalStatus.PENDING
