"""Context Manager: one task's model context from request to answer (roadmap 5.1).

``ContextManager`` is process-wide (one per store). ``start_task`` records a
task (in 5.1 one user request is one task) and returns a ``TaskContext``,
the ``agent.RunContext`` collaborator of the agent loop:

* ``prepare_turn``: the prompt of the next model turn, fitted to the budget
  with exact token counts, and its ``max_tokens``;
* ``recorded_result`` / ``execute``: tool calls through the execution ledger
  (nothing runs twice; see ``context.ledger``);
* ``round_finished``: at a round boundary, when the pinned context reaches
  the compaction threshold, a deterministic checkpoint is built, validated,
  stored, read back, and the task continues in a new logical context built
  from it (handoff) — only after programmatic restoration checks pass;
  llama-server is never restarted;
* ``finish``: final task status and checkpoint retention.

Recovery: ``ContextManager.recover()`` at start-up marks unfinished tasks
``interrupted`` and their started calls ``unknown``, and stores a recovery
checkpoint for each; the next request in that conversation receives the
interrupted task's state so the model does not redo or invent its steps.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from agent.events import AgentEvent, ContextCompacted
from llm.errors import ErrorCode, LLMError
from security import audit
from llm.profiles import ModelProfile
from tools.spec import ToolError, ToolErrorCode, ToolResult, ToolSpec

from .artifacts import resolve_artifact
from .budget import ContextBudget
from .checkpoint import (
    Checkpoint,
    CheckpointInvalid,
    build_checkpoint,
    render_progress,
    render_state,
    to_record,
    validate_checkpoint,
)
from .composer import ContextComposer, ContextReport, Sections, transcript_rounds
from .ledger import ExecutionLedger
from orchestrator.plan import PlanBody, derive, plan_digest, render_plan_note
from orchestrator.plan import progress as plan_progress
from orchestrator.plan import completion_note as plan_completion_note
from orchestrator.plan import normalize as normalize_plan
from orchestrator.router import Routing, route
from orchestrator.tool_router import ToolRouter
from orchestrator import state as states
from orchestrator import recovery, verification
from orchestrator.budget import BudgetExceeded, BudgetLimits, BudgetTracker

from .store import ContextStore, PlanRecord, TaskRecord
from .tokens import TokenCounter

logger = logging.getLogger("solomon.context")

INTERRUPTED_HEADER = (
    "THE PREVIOUS TASK IN THIS CHAT WAS INTERRUPTED (SOLOMON stopped while it ran). "
    "Its recorded state follows; do not claim it finished, and do not repeat calls with an unknown outcome "
    "without checking or asking the user."
)


@dataclass
class ContextStats:
    tasks: int = 0
    compactions: int = 0
    checkpoint_failures: int = 0
    restore_failures: int = 0
    recovered_tasks: int = 0
    last_report: dict[str, Any] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def as_dict(self) -> dict[str, Any]:
        with self.lock:
            return {"tasks": self.tasks, "compactions": self.compactions,
                    "checkpoint_failures": self.checkpoint_failures, "restore_failures": self.restore_failures,
                    "recovered_tasks": self.recovered_tasks, "last_turn": self.last_report}


@dataclass
class PlanOutcome:
    """What the planner decided for a request (5.2)."""

    mode: str  # direct | plan | clarify | unplanned
    outcome: str  # planned | repaired | disabled | skipped:… | failed:… | invalid
    plan: PlanBody | None = None
    plan_id: str | None = None
    derived: dict[str, Any] = field(default_factory=dict)
    planner_ms: int = 0

    def event(self, routing: Routing | None = None) -> dict[str, Any]:
        event: dict[str, Any] = {"type": "plan", "mode": self.mode, "outcome": self.outcome,
                                 "plan_id": self.plan_id, "planner_ms": self.planner_ms}
        if routing is not None:
            event["agents"] = routing.agent_ids
            event["routing"] = routing.outcome
        if self.plan is not None:
            event.update(
                objective=self.plan.objective, assumptions=self.plan.assumptions,
                steps=[{"id": step.id, "title": step.title, "tool": step.tool, "calls": step.calls,
                        "depends_on": step.depends_on} for step in self.plan.steps],
                acceptance_criteria=self.plan.acceptance_criteria,
                required_tools=self.derived.get("required_tools", []),
                risk_level=self.derived.get("risk_level"),
            )
        return event


class ContextManager:
    def __init__(
        self,
        *,
        store: ContextStore,
        counter: TokenCounter,
        settings: Any,
        profile: ModelProfile,
        lookup: Callable[[str], ToolSpec | None],
        execute: Callable[..., ToolResult],
        resolve: Callable[[str], tuple[str, int] | None] = resolve_artifact,
        summarizer: Any = None,
        approval_status: Callable[[str], str | None] | None = None,
        temporary: bool = False,
        planner: Any = None,
        agents: Any = None,
        denied_tools: frozenset[str] = frozenset(),
        tool_router: ToolRouter | None = None,
    ) -> None:
        self.store = store
        self.counter = counter
        self.settings = settings
        self.profile = profile
        self.lookup = lookup
        self.execute = execute
        self.resolve = resolve
        self.summarizer = summarizer
        self.approval_status = approval_status
        self.temporary = temporary
        self.agents = agents
        self.denied_tools = frozenset(denied_tools)
        # Roadmap 5.4: tool selection and dispatch; built from the agents' tool registry when not given.
        self.tool_router = tool_router or (ToolRouter(agents.tool_specs()) if agents is not None else None)
        self.planner = planner
        self.composer = ContextComposer(counter, keep_tool_rounds=settings.context_keep_tool_rounds,
                                        elide_tool_tokens=settings.context_elide_tool_tokens)
        self.stats = ContextStats()

    def sleep(self, seconds: float) -> None:
        """An error-recovery wait (5.7)."""

        _recovery_sleep(seconds)

    def budget(self) -> ContextBudget:
        info = self.counter.context_info()
        return ContextBudget.build(n_ctx=info.n_ctx, settings=self.settings, profile=self.profile)

    def model_block(self) -> dict[str, Any]:
        info = self.counter.context_info()
        return {"model_id": info.model_id or "unknown", "n_ctx": info.n_ctx, "template_sha256": info.template_sha256}

    # ---------------------------------------------------------------- tasks

    def start_task(
        self,
        *,
        conversation_id: int | None,
        system: str,
        tools: list[dict[str, Any]],
        request: str,
        documents: str = "",
        history: list[dict[str, Any]] | None = None,
        max_rounds: int,
        max_tool_calls: int,
    ) -> "TaskContext":
        state = self.interrupted_state(conversation_id) if conversation_id is not None else None
        clarify_allowed = self._clarify_allowed(conversation_id, history or [])
        task = TaskRecord(id=str(uuid.uuid4()), conversation_id=conversation_id, goal=request)
        try:
            self.store.create_task(task)
        except Exception as error:
            raise LLMError(ErrorCode.CONTEXT_CHECKPOINT_FAILED,
                           cause=f"could not record the task: {type(error).__name__}: {error}") from error
        with self.stats.lock:
            self.stats.tasks += 1
        sections = Sections(system=system, tools=tools, request=request, state=state, documents=documents,
                            history=list(history or []))
        context = TaskContext(self, task, sections, max_rounds=max_rounds, max_tool_calls=max_tool_calls)
        context.clarify_allowed = clarify_allowed
        return context

    def resume_task(self, task_id: str, *, system: str, tools: list[dict[str, Any]], max_rounds: int,
                    max_tool_calls: int) -> "TaskContext":
        """Continue an interrupted task under its own id (5.5).

        The new context is built from the task's records only: the validated
        active checkpoint, its plan with progress from the ledger, and its
        routing. Conversation history is not used. Because the task id is the
        same, the execution ledger returns recorded results for calls that
        already completed and never re-runs a call whose outcome is unknown.
        """

        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        if task.status != states.INTERRUPTED:
            raise states.InvalidTransition(task_id, task.status, states.RECOVERING, "only interrupted tasks resume")
        stored = self.store.get_checkpoint(task.active_checkpoint_id) if task.active_checkpoint_id else None
        if stored is None:
            raise LLMError(ErrorCode.CONTEXT_RESTORE_FAILED, cause="the interrupted task has no checkpoint")
        try:
            checkpoint, warnings = validate_checkpoint(stored.body, self.store, task_id=task_id,
                                                       resolve=self.resolve, approval_status=self.approval_status,
                                                       check_lineage=False)
        except CheckpointInvalid as error:
            raise LLMError(ErrorCode.CONTEXT_RESTORE_FAILED, cause=f"checkpoint: {error}") from error
        for warning in warnings:
            logger.warning("Task %s resume: %s", task_id, warning)

        routing = _routing_from(task.routing)
        if routing is not None:
            tools = [schema for schema in tools if schema["function"]["name"] in set(routing.tools)]
        names = [schema["function"]["name"] for schema in tools]
        sections = Sections(
            system=system, tools=tools, request=task.goal,
            state=render_state(checkpoint, request_follows=True, tool_names=names, include_executions=False),
            progress=render_progress(checkpoint, names, 40), documents="", history=[],
        )
        context = TaskContext(self, task, sections, max_rounds=max_rounds, max_tool_calls=max_tool_calls)
        context.routing = routing
        context.base_rounds, context.base_tool_calls = task.rounds_used, task.tool_calls_used
        context.rounds_used, context.tool_calls_used = task.rounds_used, task.tool_calls_used
        context.prompt_tokens_total = task.prompt_tokens_total
        context.completion_tokens_total = task.completion_tokens_total
        context.budget = BudgetTracker.restore(context.budget.limits, task.budget)
        context.clarify_allowed = False
        record = self.store.get_plan(task.active_plan_id) if task.active_plan_id else None
        if record is not None and record.mode == "plan":
            context.plan_record, context.plan = record, PlanBody.model_validate(record.body)
            steps, _ = plan_progress(context.plan, self.store.executions(task_id))
            context.steps_done = {s.id for s in steps if s.status == "completed"}
            sections.plan = context._plan_note()
        context._transition(states.RECOVERING, expected=[states.INTERRUPTED], kind="resumed",
                            details={"checkpoint_id": stored.id, "sequence": stored.sequence})
        with self.stats.lock:
            self.stats.tasks += 1
        return context

    def _clarify_allowed(self, conversation_id: int | None, history: list[dict[str, Any]]) -> bool:
        """The planner may ask the user at most once in a row (design P3)."""

        if conversation_id is None:
            # Temporary chats keep no tasks: a question as the last reply counts as one.
            last = next((m for m in reversed(history) if m.get("role") == "assistant"), None)
            return not (last and isinstance(last.get("content"), str) and last["content"].rstrip().endswith("?"))
        try:
            previous = self.store.latest_task(conversation_id, states.ALL_STATES)
        except Exception:
            logger.exception("Could not read the previous task of conversation %s", conversation_id)
            return False
        return previous is None or previous.plan_mode != "clarify"

    def interrupted_state(self, conversation_id: int) -> str | None:
        """State of the conversation's interrupted task, reported once."""

        try:
            task = self.store.latest_task(conversation_id, ("interrupted",))
            if task is None:
                return None
            checkpoint = self.store.get_checkpoint(task.active_checkpoint_id) if task.active_checkpoint_id else None
            self.store.transition_task(task.id, states.FAILED, expected=[states.INTERRUPTED], kind="superseded",
                                       details={"reason": "a new request in the conversation"},
                                       error_code="INTERRUPTED")
        except Exception:
            logger.exception("Could not read the interrupted task of conversation %s", conversation_id)
            return None
        if checkpoint is None:
            return f"{INTERRUPTED_HEADER}\nTask {task.id}: no recorded state."
        try:
            parsed, _ = validate_checkpoint(checkpoint.body, self.store, task_id=task.id, resolve=self.resolve,
                                            check_lineage=False)
        except CheckpointInvalid as error:
            logger.warning("Interrupted task %s has an invalid checkpoint: %s", task.id, error)
            return f"{INTERRUPTED_HEADER}\nTask {task.id}: its recorded state could not be verified."
        return f"{INTERRUPTED_HEADER}\n{render_state(parsed)}"

    # ---------------------------------------------------------------- recovery

    def cancel_task(self, task_id: str, reason: str = "user") -> str:
        """Cancel a task: a running one stops at its next model turn or tool call ("requested");
        an interrupted one is cancelled at once ("cancelled"). Finished tasks cannot be cancelled."""

        live = live_task(task_id)
        if live is not None and live.store is self.store:
            live.request_cancel(reason)
            return "requested"
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        if task.status in states.TERMINAL:
            raise states.InvalidTransition(task_id, task.status, states.CANCELLED, "the task has ended")
        # Not running in this process (interrupted, or left over): end it here, recorded.
        self.store.transition_task(task_id, states.CANCELLED, expected=[task.status], kind="cancelled",
                                   details={"reason": reason, "was": task.status}, error_code="TASK_CANCELLED")
        return "cancelled"

    def recover(self) -> list[str]:
        """Start-up scan: unfinished tasks become ``interrupted`` with a recovery checkpoint."""

        task_ids = self.store.interrupt_unfinished()
        for task_id in task_ids:
            self.store_recovery_checkpoint(task_id)
        if task_ids:
            logger.warning("Marked %s unfinished task(s) as interrupted: %s", len(task_ids), ", ".join(task_ids))
        with self.stats.lock:
            self.stats.recovered_tasks += len(task_ids)
        return task_ids

    def store_recovery_checkpoint(self, task_id: str) -> bool:
        """Checkpoint an interrupted task from its records so it can be resumed (5.1, 5.5, 5.7)."""

        try:
            task = self.store.get_task(task_id)
            previous = self.store.get_checkpoint(task.active_checkpoint_id) if task.active_checkpoint_id else None
            try:
                model = self.model_block()
            except LLMError:
                model = {"model_id": "unknown", "n_ctx": 0, "template_sha256": ""}
            checkpoint = build_checkpoint(
                task=task, executions=self.store.executions(task_id), previous=previous, reason="recovery",
                plan=self.store.get_plan(task.active_plan_id) if task.active_plan_id else None,
                tools=[], model=model, max_rounds=max(task.rounds_used, 1),
                max_tool_calls=max(task.tool_calls_used, 1), resolve=self.resolve,
                sequence=max((c.sequence for c in self.store.checkpoints(task_id)), default=0) + 1,
            )
            validate_checkpoint(checkpoint.model_dump(mode="json"), self.store, task_id=task_id,
                                resolve=self.resolve, previous=previous)
            self.store.insert_checkpoint(to_record(checkpoint))
            self.store.activate_checkpoint(task_id, checkpoint.checkpoint_id)
            return True
        except Exception:
            logger.exception("Could not store a recovery checkpoint for interrupted task %s", task_id)
            return False


class _SelfValidation:
    """Lets the verifier run a read-only validation tool itself, through the ledger (5.9)."""

    def __init__(self, context: "TaskContext") -> None:
        self.context = context

    def __call__(self, workbook_id: str) -> None:
        self._run(verification.VALIDATE_WORKBOOK, {"workbook_id": workbook_id})

    def read_back(self, workbook_id: str) -> tuple[list[float], str] | None:
        """Document inspection: the workbook's numbers, read with the read-only tool."""

        ran = self._run("read_excel_workbook", {"workbook_id": workbook_id, "include_formulas": False})
        if ran is None:
            return None
        content, execution_id = ran
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict) or not payload.get("ok"):
            return None
        sheets = (payload.get("result") or {}).get("sheets") or []
        return verification.numbers_in([sheet.get("preview_rows") for sheet in sheets]), execution_id

    def _run(self, tool: str, arguments: dict[str, Any]) -> tuple[str, str] | None:
        """Run a read-only tool for the verifier, through the ledger, if this task may use it."""

        context = self.context
        spec = context.manager.lookup(tool)
        routing = context.routing
        if spec is None or not spec.idempotent or (routing is not None and tool not in routing.tools):
            return None  # not available to this task: the check shows as unavailable
        call_id = f"verify_{uuid.uuid4().hex[:12]}"
        tool_call = {"id": call_id, "type": "function",
                     "function": {"name": tool, "arguments": json.dumps(arguments)}}
        context._event("verification_run", {"tool": tool, "workbook_id": arguments.get("workbook_id"),
                                             "call_id": call_id})
        try:
            return context.ledger.run(tool_call, call_id, context.rounds_used, context._routed_execute, None)
        except Exception:
            logger.exception("Task %s: the verifier's own %s failed", context.task_id, tool)
            return None

    def executions(self) -> list[Any]:
        return self.context.store.executions(self.context.task_id)


NO_PROGRESS_NOTE = ("SOLOMON: the last tool calls made no progress. Do not call tools again. Answer now with "
                    "what the tool results show, and say plainly what is not done.")


def _recovery_sleep(seconds: float) -> None:
    time.sleep(seconds)  # module-level so the tests can make recovery waits instant


def _routing_from(data: dict[str, Any] | None) -> Routing | None:
    if not data:
        return None
    from orchestrator.router import Assignment

    return Routing(outcome=data.get("outcome", "unplanned"),
                   assignments=tuple(Assignment(a["agent_id"], tuple(a.get("steps", [])))
                                     for a in data.get("assignments", [])),
                   tools=tuple(data.get("tools", [])), reason=data.get("reason", ""),
                   tool_agents=dict(data.get("tool_agents", {})))


# Tasks running in this process, for cancellation (5.5). One API process runs a task at most once.
_LIVE: dict[str, "TaskContext"] = {}
_LIVE_LOCK = threading.Lock()


class _AlreadyEnded(Exception):
    pass


def live_task(task_id: str) -> "TaskContext | None":
    with _LIVE_LOCK:
        return _LIVE.get(task_id)


class TaskContext:
    """The ``agent.RunContext`` of one task."""

    def __init__(self, manager: ContextManager, task: TaskRecord, sections: Sections, *,
                 max_rounds: int, max_tool_calls: int) -> None:
        self.manager = manager
        self.store = manager.store
        self.task_id = task.id
        self.conversation_id = task.conversation_id
        self.sections = sections
        self.max_rounds = max_rounds
        self.max_tool_calls = max_tool_calls
        self.ledger = ExecutionLedger(manager.store, task.id, manager.lookup)
        self.refs: dict[str, str] = {}
        self.prefix = 0
        self.rounds_used = 0
        self.tool_calls_used = 0
        self.prompt_tokens_total = 0
        self.completion_tokens_total = 0
        self.last_report: ContextReport | None = None
        self.compactions = 0
        self.floor = 0  # prompt tokens right after the last handoff
        self.finished = False
        self.clarify_allowed = True
        self.plan: PlanBody | None = None
        self.plan_record: PlanRecord | None = None
        self.routing: Routing | None = None
        self.state = task.status
        self.budget = BudgetTracker(BudgetLimits.from_settings(manager.settings, tool_calls=max_tool_calls))
        # Execution loop (5.8): progress per tool round and the current plan step.
        self.round_progress = False
        self.stalled_rounds = 0
        self.answer_now = False
        self.current_step: str | None = None
        self.steps_started: set[str] = set()
        self.verification: str | None = None  # verdict of 5.9, once finished
        self.turn_started = 0.0
        self.base_rounds = 0  # a resumed task (5.5) counts on from its earlier runs
        self.base_tool_calls = 0
        self.cancel_requested = False
        self.steps_done: set[str] = set()
        self.session_id = str(uuid.uuid4())
        with _LIVE_LOCK:
            _LIVE[task.id] = self
        self._write(lambda: self.store.open_session(self.session_id, self.task_id, None), "open a context session")

    # ---------------------------------------------------------------- planning

    def plan_request(self, *, documents: int = 0) -> PlanOutcome:
        """Run the planner once for this task's request (5.2); never raises.

        Every attempt with an answer is stored (rejected ones too, for audit);
        an accepted ``plan`` becomes the task's active plan and is shown to the
        executing model as a note after the request.
        """

        planner = self.manager.planner
        if planner is None:
            outcome = PlanOutcome("unplanned", "disabled")
            self._record_planning(outcome)
            self._transition(states.READY, details={"planning": "disabled"})
            return outcome
        self._transition(states.PLANNING, expected=[states.CREATED])
        result = planner.plan(request=self.sections.request, history=self.sections.history,
                              documents=documents, clarify_allowed=self.clarify_allowed,
                              max_tool_calls=self.max_tool_calls)
        planner_ms = sum(attempt.ms for attempt in result.attempts)
        for attempt in result.attempts:  # planning calls count against the task's model budgets (5.6)
            if attempt.prompt_tokens or attempt.completion_tokens or attempt.raw is not None:
                self.budget.record_call(prompt_tokens=attempt.prompt_tokens, output_tokens=attempt.completion_tokens,
                                        seconds=attempt.ms / 1000)
                self.prompt_tokens_total += attempt.prompt_tokens
                self.completion_tokens_total += attempt.completion_tokens
        if result.plan is not None:
            self.budget.usage.steps_planned = len(result.plan.steps)
        accepted = result.accepted
        tool_selection: list[dict[str, Any]] = []
        if result.plan is not None and self.manager.tool_router is not None:
            # 5.4: each step on the preferred mechanism for its capability, before the plan is stored.
            result.plan, tool_selection = self.manager.tool_router.refine(result.plan,
                                                                          denied=self.manager.denied_tools)
        plan_id = None
        try:
            for version, attempt in enumerate(result.attempts, start=1):
                if attempt.raw is None:
                    continue
                is_accepted = attempt is accepted
                body = (result.plan.model_dump(mode="json") if is_accepted
                        else normalize_plan(attempt.raw) if isinstance(attempt.raw, dict)
                        else {"unparsed": str(attempt.raw)[:2000]})
                mode = body.get("mode") if body.get("mode") in ("direct", "plan", "clarify") else "plan"
                record = PlanRecord(
                    id=str(uuid.uuid4()), task_id=self.task_id, version=version, mode=mode, source=attempt.source,
                    status="active" if is_accepted else "rejected", body=body, body_sha256=plan_digest(body),
                    validation_errors=list(attempt.errors), planner_ms=attempt.ms,
                    prompt_tokens=attempt.prompt_tokens, completion_tokens=attempt.completion_tokens,
                )
                if is_accepted:
                    record.derived = derive(result.plan, tools=planner.tools, asks=planner.asks,
                                            max_rounds=self.max_rounds, max_tool_calls=self.max_tool_calls)
                    if tool_selection:
                        record.derived["tool_selection"] = tool_selection
                    plan_id = record.id
                    self.plan_record = record
                self.store.insert_plan(record)
        except Exception:
            logger.exception("Task %s: could not store its plan; running unplanned", self.task_id)
            outcome = PlanOutcome("unplanned", "failed:plan not stored", planner_ms=planner_ms)
            self.plan_record = None
            self._record_planning(outcome)
            self._transition(states.READY, details={"mode": outcome.mode, "outcome": outcome.outcome})
            return outcome

        if result.plan is None:
            outcome = PlanOutcome("unplanned", result.outcome, planner_ms=planner_ms)
        else:
            outcome = PlanOutcome(result.plan.mode, result.outcome, result.plan, plan_id,
                                  self.plan_record.derived if self.plan_record else {}, planner_ms)
            if result.plan.mode == "plan":
                self.plan = result.plan
                self.sections.plan = render_plan_note(result.plan)
        self._record_planning(outcome)
        if outcome.mode != "clarify":  # a question ends the task from planning
            self._transition(states.READY, details={"mode": outcome.mode, "outcome": outcome.outcome,
                                                    "plan_id": plan_id, "planner_ms": planner_ms})
        logger.info("Task %s: planner %s → %s in %s ms%s", self.task_id, result.outcome, outcome.mode, planner_ms,
                    f" ({len(result.plan.steps)} steps)" if result.plan is not None and result.plan.steps else "")
        return outcome

    # ---------------------------------------------------------------- routing

    def route(self, outcome: PlanOutcome) -> Routing | None:
        """Choose the task's agents and restrict its tools to theirs (5.3); None without a registry.

        A rejected routing changes nothing here: the caller ends the task.
        Never raises for a store failure (the routing is still applied).
        """

        registry = self.manager.agents
        if registry is None:
            return None
        try:
            usable = self.manager.budget().usable
        except Exception:  # the counter needs the model server; the composer still guards the budget
            usable = None
        routing = route(outcome.mode, outcome.plan if outcome.mode == "plan" else None, registry,
                        denied=self.manager.denied_tools, usable_tokens=usable)
        self.routing = routing
        if not routing.rejected:
            allowed = set(routing.tools)
            self.sections.tools = [schema for schema in self.sections.tools
                                   if schema["function"]["name"] in allowed]
        self._write(lambda: self.store.update_task(self.task_id, selected_agent=routing.selected_agent,
                                                   routing=routing.to_json()), "record the task's agents")
        self._event("routed", {"outcome": routing.outcome, "agents": routing.agent_ids,
                               "tools": list(routing.tools), "reason": routing.reason})
        logger.info("Task %s: routed %s → %s, %s tools%s", self.task_id, routing.outcome,
                    routing.selected_agent, len(routing.tools), f" ({routing.reason})" if routing.reason else "")
        return routing

    def _routed_execute(self, tool_call, *, call_id=None, approval=None) -> ToolResult:
        """Run a tool only if the task's agents were given it; registered alone is not enough."""

        routing = self.routing
        name = tool_call.get("function", {}).get("name") if isinstance(tool_call, dict) else None
        router = self.manager.tool_router
        if router is not None:
            allowed = router.check_call(name, routing.tools if routing is not None else None).allowed
        else:  # no registry: only the routing (if any) restricts
            allowed = routing is None or name in routing.tools or self.manager.lookup(str(name)) is None
        refusal = self.budget.retry_refusal(str(name)) if allowed else None
        if refusal is not None:
            self._event("budget_exceeded", {"budget": "retries", "tool": name, "used": self.budget.usage.retries,
                                            "limit": self.budget.limits.retries})
            return ToolResult(ok=False, tool=str(name), call_id=str(call_id or ""),
                              error=ToolError(code=ToolErrorCode.BUDGET_EXCEEDED, message=refusal))
        # Unknown names go on to the executor, which answers UNKNOWN_TOOL as before.
        if not allowed:
            logger.warning("Task %s: refused %s, not given to agents %s", self.task_id, name,
                           routing.selected_agent)
            audit.record("tool_call_not_routed", task_id=self.task_id, call_id=str(call_id or ""), tool=name,
                         agents=routing.agent_ids, routing=routing.outcome)
            return ToolResult(ok=False, tool=str(name), call_id=str(call_id or ""), error=ToolError(
                code=ToolErrorCode.PERMISSION_DENIED,
                message=f"Tool {name!r} is not available to this task's agents ({routing.selected_agent}).",
            ))
        result = self.manager.execute(tool_call, call_id=call_id, approval=approval)
        spec = self.manager.lookup(str(name))
        failure = recovery.classify_tool_error(result.error.code if result.error is not None else None)
        delays = recovery.automatic_retry_delays(failure, idempotent=spec is not None and spec.idempotent)
        for attempt, delay in enumerate(delays, start=1):
            if self.budget.usage.retries >= self.budget.limits.retries:
                break
            self._event("retry", {"what": "tool_call", "tool": name, "call_id": call_id, "attempt": attempt,
                                  "delay_s": delay, "error_code": result.error.code.value,
                                  "failure": failure.value})
            self.wait(delay)
            self.budget.usage.retries += 1
            result = self.manager.execute(tool_call, call_id=call_id, approval=approval)
            if result.ok or recovery.classify_tool_error(result.error.code) is not failure:
                break
        return result

    # ---------------------------------------------------------------- error recovery (5.7)

    def model_retry(self, round_number: int, error: LLMError, attempt: int) -> float | None:
        """Loop hook: the wait before repeating a failed model turn, or ``None`` to stop."""

        failure = recovery.classify_model_error(error.code)
        delays = recovery.automatic_retry_delays(failure, idempotent=True)
        delays = delays[: getattr(self.manager.settings, "model_retries", len(delays))]
        if attempt >= len(delays) or self.cancel_requested:
            return None
        delay = delays[attempt]
        if self.budget.seconds() + delay > self.budget.limits.task_seconds:
            return None
        self._event("retry", {"what": "model_turn", "round": round_number, "attempt": attempt + 1,
                              "delay_s": delay, "error_code": error.code.value, "failure": failure.value})
        logger.warning("Task %s round %s: %s; trying again in %.0f s (attempt %s of %s)", self.task_id,
                       round_number, error.code.value, delay, attempt + 1, len(delays))
        return delay

    def wait(self, seconds: float) -> None:
        """An error-recovery wait; a cancellation requested meanwhile stops the task afterwards."""

        self.manager.sleep(seconds)
        self._check_cancel()

    def completion_note(self, answer: str = "") -> str:
        """SOLOMON's own notes after the answer: the pages read when the model cited none (6.5), and
        planned tool steps the ledger does not show as done (5.2); "" when there is nothing to add."""

        try:
            sources = verification.citation_footer(self.store.executions(self.task_id), answer, self.sections.request)
        except Exception:
            logger.exception("Task %s: could not list its sources", self.task_id)
            sources = ""
        if self.plan is None:
            return sources
        try:
            note = sources + plan_completion_note(self.plan, self.store.executions(self.task_id),
                                                  self.sections.request)
        except Exception:
            logger.exception("Task %s: could not check its plan", self.task_id)
            return sources
        if note != sources:
            logger.warning("Task %s: answered with planned steps not done", self.task_id)
            self._record_planning(PlanOutcome("plan", "answered with planned steps not done", self.plan,
                                              self.plan_record.id if self.plan_record else None))
        return note

    def _record_planning(self, outcome: PlanOutcome) -> None:
        try:
            self.store.update_task(self.task_id, plan_mode=outcome.mode, active_plan_id=outcome.plan_id,
                                   planning_outcome=outcome.outcome[:200])
        except Exception:
            logger.exception("Task %s: could not record its planning outcome", self.task_id)

    # ---------------------------------------------------------------- loop API

    def initial_messages(self) -> list[dict[str, Any]]:
        """Messages to start the loop with; the loop appends the run transcript."""

        messages = self.manager.composer._assemble(self.sections, [], self.sections.history, self.sections.documents)
        self.prefix = len(messages)
        return messages

    def _sections(self, messages: list[dict[str, Any]]) -> Sections:
        self.sections.transcript = messages[self.prefix:]
        self.sections.refs = self.refs
        return self.sections

    def prepare_turn(self, messages, round_number):
        self._check_cancel()
        if self.state == states.CREATED:  # a run that was not planned first (planner not asked)
            self._transition(states.READY, details={"planning": "not requested"})
        if self.state in (states.READY, states.RECOVERING):
            self._transition(states.RUNNING, details={"round": round_number})
        budget = self.manager.budget()
        fitted = self.manager.composer.fit(self._sections(messages), budget)
        report = fitted.report
        try:
            output_left = self.budget.check_turn(report.prompt_tokens)
        except BudgetExceeded as exceeded:
            self._budget_stop(exceeded)
        # One turn may not write more than the per-turn cap (5.10: a repetition loop at
        # temperature 0.2 wrote 26 818 tokens for 13 minutes) nor more than the task has left.
        turn_cap = getattr(self.manager.settings, "max_turn_output_tokens", output_left)
        max_tokens = fitted.max_tokens if fitted.max_tokens is None else min(fitted.max_tokens, output_left,
                                                                                turn_cap)
        self.budget.record_call(prompt_tokens=report.prompt_tokens)
        self.turn_started = self.budget.clock()
        self.last_report = report
        self.prompt_tokens_total += report.prompt_tokens
        if round_number == 1:
            self._write(lambda: self.store.close_session(self.session_id, "active", report.prompt_tokens),
                        "update the context session")
        with self.manager.stats.lock:
            self.manager.stats.last_report = {"task_id": self.task_id, "round": round_number, **report.as_dict()}
        logger.info("Task %s round %s: prompt %s tokens (pinned %s, usable %s, compact at %s), max_tokens %s",
                    self.task_id, round_number, report.prompt_tokens, report.pinned_tokens, report.usable,
                    report.compact_at, max_tokens)
        return fitted.messages, max_tokens

    def turn_output(self, round_number: int, text: str, tool_calls: list[Any]) -> None:
        """Loop hook: count what the model wrote this turn (the output-token budget, 5.6)."""

        written = text + "".join(f"{getattr(c, 'name', '')}{getattr(c, 'arguments', '')}" for c in tool_calls or [])
        try:
            tokens = self.manager.counter.count_text(written) if written else 0
        except Exception:  # the count needs the model server; estimate rather than stop the task
            tokens = len(written) // 3
        self.budget.record_output(tokens, self.budget.clock() - self.turn_started)
        self.completion_tokens_total += tokens

    def _budget_stop(self, exceeded: BudgetExceeded) -> None:
        self._event("budget_exceeded", {"budget": exceeded.budget, "used": exceeded.used, "limit": exceeded.limit})
        logger.warning("Task %s: %s", self.task_id, exceeded)
        raise LLMError(ErrorCode.BUDGET_EXCEEDED, message=f"SOLOMON stopped the task: {exceeded}. Completed "
                       "steps are kept.", cause=str(exceeded))

    def turn_finished(self, round_number, finish_reason):
        self.rounds_used = max(self.rounds_used, self.base_rounds + round_number)
        if finish_reason == "length":
            logger.warning("Task %s round %s: the answer reached max_tokens and was cut off",
                           self.task_id, round_number)

    def recorded_result(self, tool_call, call_id, round_number):
        found = self.ledger.recorded_content(tool_call, call_id, round_number)
        if found is None:
            return None
        content, execution_id = found
        self.refs[call_id] = execution_id
        return content

    def execute(self, tool_call, *, call_id, round_number, approval=None):
        self._check_cancel()
        name = tool_call.get("function", {}).get("name") if isinstance(tool_call, dict) else None
        step = self._step_of(name)
        if step is not None and step not in self.steps_started:
            self.steps_started.add(step)
            self._event("step_started", {"step": step, "tool": name, "round": round_number})
        if step is not None:
            self.current_step = step
        if self.state == states.WAITING_FOR_APPROVAL:
            self._transition(states.WAITING_FOR_TOOL, details={"call_id": call_id, "tool": name, "step": step,
                                                               "round": round_number})
        else:
            self._transition(states.WAITING_FOR_TOOL, expected=[states.RUNNING],
                             details={"call_id": call_id, "tool": name, "step": step, "round": round_number})
        started = self.budget.clock()
        try:
            content, execution_id = self.ledger.run(tool_call, call_id, round_number, self._routed_execute,
                                                    approval)
        except BaseException:
            self._transition(states.RUNNING, details={"call_id": call_id, "tool": name, "outcome": "not recorded"},
                             quiet=True)
            raise
        self.refs[call_id] = execution_id
        record = self.store.get_execution(execution_id)
        ok = bool(record.ok) if record is not None else None
        # The ledger stores the tool's payload with the error code beside the message.
        error_code = (record.result or {}).get("code") if record is not None and isinstance(record.result, dict) \
            else None
        if error_code != ToolErrorCode.BUDGET_EXCEEDED.value:
            self.budget.record_tool(str(name), bool(ok), self.budget.clock() - started)
        if ok and record is not None and record.deduplicated_from is None:
            self.round_progress = True  # new successful work: a replayed or failed call is none
        self._transition(states.RUNNING, details={
            "call_id": call_id, "tool": name, "step": step, "execution_id": execution_id, "ok": ok,
            "error_code": error_code,
            "failure": getattr(recovery.classify_tool_error(error_code), "value", None)})
        self._record_steps()
        return content

    # ---------------------------------------------------------------- state (5.5)

    def _transition(self, to: str, *, kind: str = "state", details: dict[str, Any] | None = None,
                    expected: list[str] | None = None, quiet: bool = False, **fields: Any) -> None:
        """Move the task to ``to`` in the store (checked, with an event); the store is the authority."""

        try:
            self.store.transition_task(self.task_id, to, expected=expected, kind=kind, details=details, **fields)
        except Exception as error:
            if quiet:
                logger.exception("Task %s: could not record %s → %s", self.task_id, self.state, to)
                return
            if isinstance(error, states.InvalidTransition):
                raise LLMError(ErrorCode.INTERNAL_ERROR, cause=str(error)) from error
            raise LLMError(ErrorCode.CONTEXT_CHECKPOINT_FAILED,
                           cause=f"could not record the task state {to}: {type(error).__name__}: {error}") from error
        self.state = to

    def _event(self, kind: str, details: dict[str, Any] | None = None) -> None:
        try:
            self.store.append_task_event(self.task_id, kind, details)
        except Exception:
            logger.exception("Task %s: could not record event %s", self.task_id, kind)

    def approval_requested(self, call_id: str, name: str, approval_id: str) -> None:
        """Loop hook: the call waits for the user's decision."""

        self._transition(states.WAITING_FOR_APPROVAL, expected=[states.RUNNING],
                         details={"call_id": call_id, "tool": name, "approval_id": approval_id})

    def approval_resolved(self, call_id: str, status: str) -> None:
        self._event("approval_resolved", {"call_id": call_id, "status": status})

    def request_cancel(self, reason: str = "user") -> None:
        """Cancellation takes effect at the next model turn or tool call (never inside one)."""

        if not self.cancel_requested:
            self.cancel_requested = True
            self._event("cancel_requested", {"reason": reason, "state": self.state})

    def _check_cancel(self) -> None:
        if self.cancel_requested:
            raise LLMError(ErrorCode.TASK_CANCELLED, cause="cancelled on request")

    def _step_of(self, tool: str | None) -> str | None:
        if self.plan is None or tool is None:
            return None
        try:
            steps, _ = plan_progress(self.plan, self.store.executions(self.task_id))
        except Exception:
            return None
        for step in steps:
            if step.tool == tool and step.status != "completed":
                return step.id
        return next((step.id for step in steps if step.tool == tool), None)

    def _record_steps(self) -> None:
        """A ``step_completed`` event when the ledger first shows a planned step done."""

        if self.plan is None:
            return
        try:
            steps, _ = plan_progress(self.plan, self.store.executions(self.task_id))
        except Exception:
            logger.exception("Task %s: could not read its plan progress", self.task_id)
            return
        for step in steps:
            if step.tool and step.status == "completed" and step.id not in self.steps_done:
                self.steps_done.add(step.id)
                self.budget.step_advanced()
                self._event("step_completed", {"step": step.id, "tool": step.tool, "calls": step.done_calls})

    def _verify(self, answer: str) -> tuple[str, dict[str, Any]]:
        """The final state from evidence (5.9): ledger records and SOLOMON's own validation runs."""

        executions = self.store.executions(self.task_id)
        steps = plan_progress(self.plan, executions, finished=True)[0] if self.plan is not None else []
        try:
            report = verification.verify(plan_steps=steps, executions=executions, answer=answer,
                                         validate=_SelfValidation(self), fields_of=self._evidence_fields,
                                         inspect=_SelfValidation(self).read_back)
        except Exception:  # verification must never lose the answer; it cannot vouch for it either
            logger.exception("Task %s: verification failed to run", self.task_id)
            report = verification.VerificationReport(verification.Verdict.VERIFICATION_UNAVAILABLE, [
                verification.Check("verifier", "task", verification.UNAVAILABLE, [], "the verifier failed")])
        self.verification = report.verdict.value
        return report.task_status, report.as_dict()

    def _evidence_fields(self, tool: str) -> frozenset[str]:
        spec = self.manager.lookup(tool)
        return getattr(spec, "evidence_fields", frozenset()) if spec is not None else frozenset()

    def _check_progress(self, round_number: int) -> None:
        """A tool round without new successful work is stalled; too many in a row end the tool use (5.8)."""

        if self.round_progress:
            self.stalled_rounds = 0
        else:
            self.stalled_rounds += 1
            limit = getattr(self.manager.settings, "task_max_stalled_rounds", 3)
            if self.stalled_rounds >= limit and not self.answer_now:
                self.answer_now = True
                self.sections.progress = f"{self.sections.progress}\n\n{NO_PROGRESS_NOTE}".strip()
                self._event("no_progress", {"round": round_number, "stalled_rounds": self.stalled_rounds,
                                            "limit": limit})
                logger.warning("Task %s: %s tool rounds without progress; asking for the answer",
                               self.task_id, self.stalled_rounds)
        self.round_progress = False

    def completion(self) -> dict[str, Any]:
        """What the run achieved, for the client's final status (5.8)."""

        steps_total = sum(1 for step in self.plan.steps if step.tool) if self.plan is not None else 0
        done = len(self.steps_done)
        return {"steps_completed": min(done, steps_total), "steps_total": steps_total,
                "current_step": self.current_step, "tool_calls": self.tool_calls_used,
                "model_calls": self.budget.usage.llm_calls, "stopped_without_progress": self.answer_now,
                "verification": self.verification}

    def round_finished(self, messages, round_number, tool_calls_used) -> list[AgentEvent]:
        self._check_progress(round_number)
        self.rounds_used = max(self.rounds_used, self.base_rounds + round_number)
        self.tool_calls_used = self.base_tool_calls + tool_calls_used
        self._write(lambda: self.store.update_task(
            self.task_id, rounds_used=self.rounds_used, tool_calls_used=self.tool_calls_used,
            prompt_tokens_total=self.prompt_tokens_total, completion_tokens_total=self.completion_tokens_total,
            budget=self.budget.snapshot(),
        ), "update the task's counters")
        budget = self.manager.budget()
        sections = self._sections(messages)
        try:
            pinned = self.manager.composer.pinned_tokens(sections)
        except LLMError as error:
            if recovery.classify_model_error(error.code) is not recovery.Failure.MODEL_UNAVAILABLE:
                raise
            # Counting needs llama-server (5.7): decide about compaction after the next
            # turn instead; that turn waits for the server and fits its prompt anyway.
            logger.warning("Task %s round %s: could not count the context (%s); compaction check postponed",
                           self.task_id, round_number, error.code.value)
            self._event("retry", {"what": "compaction_check", "round": round_number,
                                  "error_code": error.code.value, "postponed": True})
            return []
        if pinned < budget.compact_at:
            return []
        # Compacting must free real room. Right after a handoff the context is
        # at its floor (system, tool schemas, request, task state); when that
        # floor is itself above the threshold, compacting every round would
        # only repeat the same handoff (seen in the 5.1 live run with a 6 000
        # token limit). Compact again only once the transcript has grown by
        # ``min_gain`` since the floor, or when the next round could overflow.
        min_gain = max(256, budget.usable // 8)
        near_limit = pinned >= budget.usable - min_gain // 2
        if pinned - self.floor < min_gain and not near_limit:
            return []
        rounds_here = len(transcript_rounds(sections.transcript))
        if rounds_here <= self.manager.composer.keep_tool_rounds and not near_limit:
            return []
        logger.info("Task %s: pinned context %s tokens ≥ compaction threshold %s; compacting",
                    self.task_id, pinned, budget.compact_at)
        event = self._compact_and_handoff(messages, round_number, pinned, budget)
        return [event] if event else []

    def finish(self, status: str, error_code: str | None = None, *, answer: str = "") -> str:
        """End the task; a "completed" run is verified first and may end partially completed.

        Returns the final state. Never raises: the answer is already with the user.
        """

        if self.finished:
            return self.state
        self.finished = True
        with _LIVE_LOCK:
            _LIVE.pop(self.task_id, None)
        counters = {"rounds_used": self.rounds_used, "tool_calls_used": self.tool_calls_used,
                    "prompt_tokens_total": self.prompt_tokens_total,
                    "completion_tokens_total": self.completion_tokens_total, "budget": self.budget.snapshot()}
        try:
            if self.state in states.TERMINAL:
                raise _AlreadyEnded
            if status == states.COMPLETED and self.state == states.RUNNING:
                self._transition(states.VERIFYING)
                status, report = self._verify(answer)
                self._event("verification", report)
            if status != states.COMPLETED and self.plan is not None:
                done = {s.id for s in plan_progress(self.plan, self.store.executions(self.task_id),
                                                    finished=True)[0] if s.status == "completed"}
                for step in self.plan.steps:
                    if step.tool and step.id not in done:
                        self._event("step_failed", {"step": step.id, "tool": step.tool, "task_ended": status})
            if error_code is not None and error_code in ErrorCode.__members__:
                failure = recovery.classify_model_error(ErrorCode(error_code))
                rule = recovery.policy(failure)
                self._event("failure", {"error_code": error_code, "failure": failure.value,
                                        "task_recovery": rule.task_recovery, "action": rule.action})
            self._transition(status, error_code=error_code, **counters)
            if status == states.INTERRUPTED and not self.manager.temporary:
                self.manager.store_recovery_checkpoint(self.task_id)
            self.store.close_session(self.session_id, "retired" if status in (states.COMPLETED,
                                                                             states.PARTIALLY_COMPLETED)
                                     else "failed")
            if status in (states.COMPLETED, states.PARTIALLY_COMPLETED):
                self.store.prune_checkpoints(self.task_id, self.manager.settings.checkpoint_retention)
        except _AlreadyEnded:
            pass
        except Exception:
            logger.exception("Task %s: could not record its final status %s", self.task_id, status)
        if self.manager.temporary and hasattr(self.store, "forget_task"):
            self.store.forget_task(self.task_id)
        return self.state

    # ---------------------------------------------------------------- compaction

    def _write(self, operation: Callable[[], Any], what: str) -> Any:
        try:
            return operation()
        except LLMError:
            raise
        except Exception as error:
            logger.exception("Task %s: could not %s", self.task_id, what)
            raise LLMError(ErrorCode.CONTEXT_CHECKPOINT_FAILED,
                           cause=f"could not {what}: {type(error).__name__}: {error}") from error

    def _keep_previous_or_fail(self, code: ErrorCode, cause: str, pinned: int, budget: ContextBudget) -> None:
        """A failed compaction keeps the current context while it still fits."""

        with self.manager.stats.lock:
            if code is ErrorCode.CONTEXT_CHECKPOINT_FAILED:
                self.manager.stats.checkpoint_failures += 1
            else:
                self.manager.stats.restore_failures += 1
        self._transition(states.RUNNING, details={"compaction_failed": code.value}, quiet=True)
        if pinned <= budget.usable:
            logger.warning("Task %s: %s (%s); continuing in the current context (%s ≤ %s tokens)",
                           self.task_id, code.value, cause, pinned, budget.usable)
            return
        raise LLMError(code, cause=cause)

    def _next_sequence(self) -> int:
        # Invalid (failed) checkpoints keep their number, so the next one is
        # numbered after every checkpoint of the task, not after the active one.
        return max((record.sequence for record in self.store.checkpoints(self.task_id)), default=0) + 1

    def _summary(self) -> dict[str, Any] | None:
        summarizer = self.manager.summarizer
        if summarizer is None:
            return None
        # Only the earlier conversation is summarised. What this task did comes
        # from the ledger: a model retelling of its own steps is where claims
        # like "the file was checked" come from (seen in the 5.1 live run).
        leaving = list(self.sections.history)
        if not leaving:
            return None
        known = {self.task_id, *(record.id for record in self.store.executions(self.task_id))}
        return summarizer.summarize(leaving, known)

    def _compact_and_handoff(self, messages, round_number, pinned, budget) -> ContextCompacted | None:
        store = self.store
        self._transition(states.COMPACTING, expected=[states.RUNNING], details={"round": round_number,
                                                                               "pinned_tokens": pinned})

        # 1. Deterministic checkpoint from the authoritative records, validated before it is stored.
        try:
            task = store.get_task(self.task_id)
            previous = store.get_checkpoint(task.active_checkpoint_id) if task.active_checkpoint_id else None
            checkpoint = build_checkpoint(
                task=task, executions=store.executions(self.task_id), previous=previous, reason="threshold",
                tools=[schema["function"]["name"] for schema in self.sections.tools],
                model=self.manager.model_block(), max_rounds=self.max_rounds, max_tool_calls=self.max_tool_calls,
                resolve=self.manager.resolve, conversation=self._summary(),
                sequence=self._next_sequence(), plan=self._active_plan_record(),
            )
            validate_checkpoint(checkpoint.model_dump(mode="json"), store, task_id=self.task_id,
                                resolve=self.manager.resolve, approval_status=self.manager.approval_status,
                                previous=previous)
            store.insert_checkpoint(to_record(checkpoint))
        except LLMError:
            raise
        except Exception as error:
            self._keep_previous_or_fail(ErrorCode.CONTEXT_CHECKPOINT_FAILED,
                                        f"checkpoint: {type(error).__name__}: {error}", pinned, budget)
            return None

        # 2. Handoff: read back from the store (not from memory) and validate again.
        new_session = str(uuid.uuid4())
        try:
            self._transition(states.RESTORING, details={"checkpoint_id": checkpoint.checkpoint_id})
            stored = store.get_checkpoint(checkpoint.checkpoint_id)
            if stored is None:
                raise CheckpointInvalid(["checkpoint not found after it was stored"])
            restored, warnings = validate_checkpoint(
                stored.body, store, task_id=self.task_id, resolve=self.manager.resolve,
                approval_status=self.manager.approval_status, previous=previous,
            )
            for warning in warnings:
                logger.warning("Task %s restore: %s", self.task_id, warning)
            store.open_session(new_session, self.task_id, stored.id)
            new_sections, tail, fitted = self._rebuild(restored, budget)
            self._restoration_checks(restored, new_sections, tail, fitted, budget)
        except Exception as error:  # CheckpointInvalid, LLMError (overflow) or a store failure
            for cleanup in (lambda: store.close_session(new_session, "failed"),
                            lambda: store.set_checkpoint_status(checkpoint.checkpoint_id, "invalid")):
                try:
                    cleanup()
                except Exception:
                    pass
            code = (error.code if isinstance(error, LLMError) and error.code is ErrorCode.CONTEXT_OVERFLOW
                    else ErrorCode.CONTEXT_RESTORE_FAILED)
            self._keep_previous_or_fail(code, f"restore: {type(error).__name__}: {error}", pinned, budget)
            return None

        if fitted.report.pinned_tokens >= pinned:
            # The new context would not be smaller (fixed parts dominate): keep the
            # current one. The checkpoint stays as the task's recovery point.
            self._write(lambda: store.activate_checkpoint(self.task_id, stored.id), "activate the checkpoint")
            self._write(lambda: store.close_session(new_session, "retired"), "close the unused context session")
            self._transition(states.RUNNING, details={"handoff": "skipped, not smaller"})
            self.floor = pinned
            logger.info("Task %s: handoff skipped, the new context (%s tokens) is not smaller than %s",
                        self.task_id, fitted.report.pinned_tokens, pinned)
            return None

        # 3. Only now is the previous context retired (cleanup is safe after the checks passed).
        self._write(lambda: store.activate_checkpoint(self.task_id, stored.id), "activate the checkpoint")
        self._write(lambda: store.close_session(new_session, "active", fitted.report.prompt_tokens),
                    "activate the context session")
        self._write(lambda: store.close_session(self.session_id, "retired"), "retire the context session")
        self._transition(states.RUNNING, details={"handoff": "done", "checkpoint_id": stored.id})
        try:
            store.prune_checkpoints(self.task_id, self.manager.settings.checkpoint_retention)
        except Exception:
            logger.exception("Task %s: could not prune old checkpoints", self.task_id)

        self.session_id = new_session
        self.sections = new_sections
        head = self.manager.composer._assemble(new_sections, [], [], "")
        messages[:] = [*head, *tail]  # the retired context's messages are dropped here
        self.prefix = len(head)
        self.floor = fitted.report.pinned_tokens
        self.compactions += 1
        with self.manager.stats.lock:
            self.manager.stats.compactions += 1
        logger.info("Task %s: handoff to context session %s from checkpoint %s (#%s): %s → %s tokens",
                    self.task_id, new_session, stored.id, stored.sequence, pinned, fitted.report.prompt_tokens)
        return ContextCompacted(round=round_number, checkpoint_id=stored.id, sequence=stored.sequence,
                                tokens_before=pinned, prompt_tokens=fitted.report.prompt_tokens)

    def _active_plan_record(self) -> PlanRecord | None:
        return self.store.get_plan(self.plan_record.id) if self.plan_record is not None else None

    def _plan_note(self) -> str:
        if self.plan is None:
            return ""
        steps, _ = plan_progress(self.plan, self.store.executions(self.task_id))
        return render_plan_note(self.plan, steps)

    def _rebuild(self, checkpoint: Checkpoint, budget: ContextBudget):
        """New sections from the checkpoint: system, state, request, the newest whole rounds."""

        transcript = self.sections.transcript
        rounds = transcript_rounds(transcript)
        keep = self.manager.composer.keep_tool_rounds
        # Smallest change first. The newest round stays (shortened if needed)
        # whenever it fits, so the model sees that the task is under way;
        # without it the request is the last message and a model starts over
        # (seen in the 5.1 live run).
        options = [(keep, keep, 40), (1, 1, 40), (1, 0, 40), (1, 0, 10), (0, 0, 40), (0, 0, 10)]
        names = [schema["function"]["name"] for schema in self.sections.tools]
        plan_note = self._plan_note()
        fitting = []
        for tail_rounds, keep_rounds, max_executions in options:
            groups = rounds[-tail_rounds:] if tail_rounds else []
            tail = [transcript[index] for group in groups for index in group]
            sections = Sections(
                system=self.sections.system, tools=self.sections.tools, request=self.sections.request,
                state=render_state(checkpoint, request_follows=True, tool_names=names, include_executions=False),
                progress=render_progress(checkpoint, names, max_executions),
                documents=self.sections.documents, history=[], transcript=tail, refs=self.refs,
                plan=plan_note,
            )
            pinned = self.manager.composer.pinned_tokens(sections, keep_rounds)
            if pinned <= budget.usable:
                fitting.append((pinned, sections, tail, keep_rounds, tail_rounds))
            if pinned < budget.compact_at:
                break
        # The first option below the threshold, else the smallest that keeps a round, else the smallest.
        best = None
        if fitting and fitting[-1][0] < budget.compact_at:
            best = fitting[-1]
        elif fitting:
            with_tail = [option for option in fitting if option[4]]
            best = min(with_tail or fitting, key=lambda option: option[0])
        if best is None:
            raise LLMError(ErrorCode.CONTEXT_OVERFLOW,
                           cause="the restored task state alone does not fit the context budget")
        _, sections, tail, keep_rounds, _ = best
        if keep_rounds != keep:
            # Elide what the composer would keep whole, so the new context stays small.
            tail, _ = self.manager.composer.elide(sections, keep_rounds)
            sections.transcript = tail
        fitted = self.manager.composer.fit(sections, budget)
        return sections, tail, fitted

    def _restoration_checks(self, checkpoint: Checkpoint, sections: Sections, tail, fitted, budget) -> None:
        """Programmatic checks that the new context continues the same task."""

        problems = []
        task = self.store.get_task(self.task_id)
        executions = self.store.executions(self.task_id)
        if checkpoint.task_id != self.task_id or task is None:
            problems.append("task id differs")
        elif task.status != "restoring":
            problems.append(f"task status is {task.status}, not restoring")
        ledger_rounds = sorted({record.round for record in executions})
        if [int(step.step_id.split("-")[1]) for step in checkpoint.steps.completed] != ledger_rounds:
            problems.append("completed steps differ from the ledger")
        expected_active = f"round-{max([self.rounds_used, *ledger_rounds]) + 1}"
        if checkpoint.steps.active is None or checkpoint.steps.active.step_id != expected_active:
            problems.append(f"active step is not {expected_active}")
        if task is not None and (checkpoint.budgets.rounds_used != task.rounds_used
                                 or checkpoint.budgets.tool_calls_used != task.tool_calls_used):
            problems.append("budget counters were not carried over")
        loaded = {schema["function"]["name"] for schema in sections.tools}
        if not set(checkpoint.agent.tools) <= loaded:
            problems.append(f"tools missing from the new context: {sorted(set(checkpoint.agent.tools) - loaded)}")
        open_calls: set[str] = set()
        for message in tail:
            if message.get("role") == "assistant":
                open_calls = {call["id"] for call in message.get("tool_calls") or []}
            elif message.get("role") == "tool" and message.get("tool_call_id") not in open_calls:
                problems.append("a tool result in the new context lost its call")
                break
        if self.plan_record is not None:
            if checkpoint.plan is None or checkpoint.plan.plan_id != self.plan_record.id:
                problems.append("the checkpoint lost the task's plan")
            if not sections.plan:
                problems.append("the plan is missing from the new context")
        if fitted.report.prompt_tokens > budget.usable:
            problems.append("the new context does not fit")
        if fitted.messages[0].get("role") != "system" or checkpoint.task_id not in fitted.messages[0]["content"]:
            problems.append("the task state block is missing from the new context")
        if problems:
            raise CheckpointInvalid(problems)
