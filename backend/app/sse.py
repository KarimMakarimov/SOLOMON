"""Server-sent events: the stream contract and the agent-event serialization."""

from __future__ import annotations

import json
from typing import Any

from agent import (
    AgentEvent,
    ApprovalRequested,
    ApprovalResolved,
    ContextCompacted,
    ModelRetrying,
    ModelWaiting,
    RoundFinished,
    RoundStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
)


def _safe_event_arguments(raw_arguments: Any) -> Any:
    """Return parsed tool arguments suitable for the UI activity feed."""
    try:
        parsed = json.loads(raw_arguments or "{}") if isinstance(raw_arguments, str) else raw_arguments
        return parsed if isinstance(parsed, (dict, list, str, int, float, bool)) or parsed is None else str(parsed)
    except (json.JSONDecodeError, TypeError):
        return {"raw": str(raw_arguments)}


def _sse_payload(event: AgentEvent) -> dict[str, Any]:
    """Map an agent event (other than ``AgentFinished``) to its SSE payload."""

    if isinstance(event, RoundStarted):
        return {
            "type": "agent_status",
            "status": "thinking",
            "message": "Analyzing request",
            "round": event.round,
        }
    if isinstance(event, ModelRetrying):
        return {
            "type": "agent_status",
            "status": "retrying_model",
            "message": f"The model is not available ({event.code}); trying again in {event.delay_s:g} s",
            "round": event.round,
            "attempt": event.attempt,
        }
    if isinstance(event, ModelWaiting):
        return {
            "type": "agent_status",
            "status": "waiting_for_model",
            "message": "Waiting for the model (busy with another chat)",
            "round": event.round,
        }
    if isinstance(event, TextDelta):
        return {"token": event.text}
    if isinstance(event, ToolStarted):
        return {
            "type": "tool_start",
            "id": event.call_id,
            "name": event.name,
            "arguments": _safe_event_arguments(event.arguments),
            "round": event.round,
        }
    if isinstance(event, ApprovalRequested):
        return {
            "type": "approval_required",
            "id": event.approval_id,
            "call_id": event.call_id,
            "name": event.name,
            "risk": event.risk_level,
            "reason": event.reason,
            "arguments": event.arguments_preview,
            "expires_in_s": event.expires_in_s,
            "round": event.round,
        }
    if isinstance(event, ApprovalResolved):
        return {
            "type": "approval_result",
            "id": event.approval_id,
            "call_id": event.call_id,
            "name": event.name,
            "status": event.status,
            "round": event.round,
        }
    if isinstance(event, ToolFinished):
        result_payload = event.payload()
        return {
            "type": "tool_result",
            "id": event.call_id,
            "name": event.name,
            "ok": result_payload.get("ok") is True,
            "result": result_payload.get("result"),
            "error": result_payload.get("error"),
            "round": event.round,
        }
    if isinstance(event, ContextCompacted):
        return {
            "type": "agent_status",
            "status": "context_compacted",
            "message": "Context compacted; continuing from the saved task state",
            "round": event.round,
            "checkpoint_id": event.checkpoint_id,
            "tokens_before": event.tokens_before,
            "tokens_after": event.prompt_tokens,
        }
    if isinstance(event, RoundFinished):
        return {
            "type": "agent_status",
            "status": "checking",
            "message": "Checking tool result",
            "round": event.round,
        }
    raise TypeError(f"Unexpected agent event: {event!r}")


def make_sse_event(data: dict[str, Any]) -> str:
    """Convert a Python dictionary into a Server-Sent Event."""

    return "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"


