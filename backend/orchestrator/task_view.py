"""The task representation of master prompt §5.5, assembled from records (roadmap 5.2).

Every field comes from SOLOMON's own records: the ``tasks`` row, the active
plan (validated, with facts derived by code), the execution ledger and the
artifacts named in tool results. Nothing is taken from conversation text.
Fields whose source arrives in later tasks are present and say so
(``verification`` lists validation tool results until 5.9 checks criteria).
"""

from __future__ import annotations

from typing import Any

from context.artifacts import artifacts_in, download_url
from context.store import ContextStore
from security.redaction import redact, redact_text, truncate

from .plan import PlanBody, current_step, progress

REQUEST_CHARS = 4000
RESULT_PREVIEW_CHARS = 2000
MAX_EVENTS = 300  # the newest; events_total says how many there are


def _result_preview(result: Any) -> Any:
    if result is None:
        return None
    safe = redact(result)
    text = str(safe)
    return safe if len(text) <= RESULT_PREVIEW_CHARS else truncate(text, RESULT_PREVIEW_CHARS)


def _mechanism(lookup: Any, tool: str) -> str | None:
    spec = lookup(tool) if lookup is not None else None
    return spec.mechanism.value if spec is not None else None


def task_representation(store: ContextStore, task_id: str, *, max_rounds: int, max_tool_calls: int,
                        lookup: Any = None) -> dict[str, Any] | None:
    task = store.get_task(task_id)
    if task is None:
        return None
    executions = store.executions(task_id)
    events = store.task_events(task_id)
    record = store.get_plan(task.active_plan_id) if task.active_plan_id else None
    plan = PlanBody.model_validate(record.body) if record is not None else None
    derived = dict(record.derived) if record is not None else {}

    routing = task.routing or {}
    step_agents = {step: a["agent_id"] for a in routing.get("assignments", []) for step in a.get("steps", [])}
    tool_agents = routing.get("tool_agents", {})

    steps, unplanned, now = [], [], None
    if plan is not None:
        progressed, unplanned = progress(plan, executions, finished=task.status == "completed")
        by_id = {step.id: step for step in plan.steps}
        steps = [{**step.as_dict(), "depends_on": step.depends_on, "done_when": by_id[step.id].done_when,
                  "agent": step_agents.get(step.id)} for step in progressed]
        found = current_step(progressed)
        now = found.id if found is not None and task.status not in ("completed", "failed", "cancelled") else None

    tool_results, artifacts, verification = [], [], []
    for execution in executions:
        tool_results.append({
            "execution_id": execution.id, "round": execution.round, "tool": execution.tool,
            "agent": tool_agents.get(execution.tool),
            "mechanism": _mechanism(lookup, execution.tool),
            "status": execution.status, "ok": execution.ok, "idempotent": execution.idempotent,
            "arguments_preview": execution.arguments_preview, "deduplicated_from": execution.deduplicated_from,
            "result": _result_preview(execution.result),
            "started_at": execution.started_at.isoformat(),
            "finished_at": execution.finished_at.isoformat() if execution.finished_at else None,
        })
        if execution.status != "completed" or execution.deduplicated_from:
            continue
        for kind, ref in artifacts_in(execution.result):
            artifacts.append({"kind": kind, "ref": ref, "execution_id": execution.id,
                              "download_url": download_url(execution.result)})
        if execution.tool.startswith("validate_") and isinstance(execution.result, dict):
            inner = execution.result.get("result") if isinstance(execution.result.get("result"), dict) else {}
            verification.append({"execution_id": execution.id, "tool": execution.tool, "ok": execution.ok,
                                 "status": inner.get("status")})

    return {
        "task_id": task.id,
        "conversation_id": task.conversation_id,
        "request": truncate(redact_text(task.goal), REQUEST_CHARS),
        "objective": plan.objective if plan is not None else None,
        "constraints": plan.constraints if plan is not None else [],
        "assumptions": plan.assumptions if plan is not None else [],
        "acceptance_criteria": plan.acceptance_criteria if plan is not None else [],
        "status": task.status,
        "error_code": task.error_code,
        "planning": {"mode": task.plan_mode, "outcome": task.planning_outcome,
                     "plan_id": record.id if record is not None else None,
                     "plan_version": record.version if record is not None else None,
                     "plan_source": record.source if record is not None else None},
        "steps": steps,
        "current_step": now,
        "unplanned_executions": unplanned,
        "required_capabilities": derived.get("required_capabilities", []),
        "selected_agent": task.selected_agent,
        "agents": routing.get("agents", []),
        "routing": {"outcome": routing.get("outcome"), "assignments": routing.get("assignments", []),
                    "tools": routing.get("tools", []), "reason": routing.get("reason", "")} if routing else None,
        "required_tools": derived.get("required_tools", []),
        "risk_level": derived.get("risk_level"),
        "approval_expected_for": derived.get("approval_expected_for", []),
        "tool_selection": derived.get("tool_selection", []),
        "budget": {"max_rounds": max_rounds, "max_tool_calls": max_tool_calls,
                   "rounds_used": task.rounds_used, "tool_calls_used": task.tool_calls_used,
                   "prompt_tokens_total": task.prompt_tokens_total,
                   "completion_tokens_total": task.completion_tokens_total,
                   **(task.budget or {})},  # limits and usage of every budget (5.6)
        "current_state": {"status": task.status, "active_checkpoint_id": task.active_checkpoint_id,
                          "current_step": now},
        "tool_results": tool_results,
        "artifacts": artifacts,
        "verification": verification,
        "events": [{"seq": e.seq, "kind": e.kind, "from": e.from_status, "to": e.to_status, "details": e.details,
                    "at": e.created_at.isoformat()} for e in events[-MAX_EVENTS:]],
        "events_total": len(events),
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
    }
