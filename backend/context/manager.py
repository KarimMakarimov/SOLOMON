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

import logging
import threading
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

    def _clarify_allowed(self, conversation_id: int | None, history: list[dict[str, Any]]) -> bool:
        """The planner may ask the user at most once in a row (design P3)."""

        if conversation_id is None:
            # Temporary chats keep no tasks: a question as the last reply counts as one.
            last = next((m for m in reversed(history) if m.get("role") == "assistant"), None)
            return not (last and isinstance(last.get("content"), str) and last["content"].rstrip().endswith("?"))
        try:
            previous = self.store.latest_task(conversation_id, (
                "running", "compacting", "restoring", "waiting_for_approval", "interrupted",
                "completed", "failed", "cancelled"))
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
            self.store.update_task(task.id, status="failed", error_code="INTERRUPTED")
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

    def recover(self) -> list[str]:
        """Start-up scan: unfinished tasks become ``interrupted`` with a recovery checkpoint."""

        task_ids = self.store.interrupt_unfinished()
        for task_id in task_ids:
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
            except Exception:
                logger.exception("Could not store a recovery checkpoint for interrupted task %s", task_id)
        if task_ids:
            logger.warning("Marked %s unfinished task(s) as interrupted: %s", len(task_ids), ", ".join(task_ids))
        with self.stats.lock:
            self.stats.recovered_tasks += len(task_ids)
        return task_ids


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
        self.last_report: ContextReport | None = None
        self.compactions = 0
        self.floor = 0  # prompt tokens right after the last handoff
        self.finished = False
        self.clarify_allowed = True
        self.plan: PlanBody | None = None
        self.plan_record: PlanRecord | None = None
        self.routing: Routing | None = None
        self.session_id = str(uuid.uuid4())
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
            return outcome
        result = planner.plan(request=self.sections.request, history=self.sections.history,
                              documents=documents, clarify_allowed=self.clarify_allowed,
                              max_tool_calls=self.max_tool_calls)
        planner_ms = sum(attempt.ms for attempt in result.attempts)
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
        return self.manager.execute(tool_call, call_id=call_id, approval=approval)

    def completion_note(self) -> str:
        """Planned tool steps the ledger does not show as done (5.2); "" when none or unplanned."""

        if self.plan is None:
            return ""
        try:
            note = plan_completion_note(self.plan, self.store.executions(self.task_id), self.sections.request)
        except Exception:
            logger.exception("Task %s: could not check its plan", self.task_id)
            return ""
        if note:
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
        budget = self.manager.budget()
        fitted = self.manager.composer.fit(self._sections(messages), budget)
        report = fitted.report
        self.last_report = report
        self.prompt_tokens_total += report.prompt_tokens
        if round_number == 1:
            self._write(lambda: self.store.close_session(self.session_id, "active", report.prompt_tokens),
                        "update the context session")
        with self.manager.stats.lock:
            self.manager.stats.last_report = {"task_id": self.task_id, "round": round_number, **report.as_dict()}
        logger.info("Task %s round %s: prompt %s tokens (pinned %s, usable %s, compact at %s), max_tokens %s",
                    self.task_id, round_number, report.prompt_tokens, report.pinned_tokens, report.usable,
                    report.compact_at, fitted.max_tokens)
        return fitted.messages, fitted.max_tokens

    def turn_finished(self, round_number, finish_reason):
        self.rounds_used = max(self.rounds_used, round_number)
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
        content, execution_id = self.ledger.run(tool_call, call_id, round_number, self._routed_execute, approval)
        self.refs[call_id] = execution_id
        return content

    def round_finished(self, messages, round_number, tool_calls_used) -> list[AgentEvent]:
        self.rounds_used = max(self.rounds_used, round_number)
        self.tool_calls_used = tool_calls_used
        self._write(lambda: self.store.update_task(
            self.task_id, rounds_used=round_number, tool_calls_used=tool_calls_used,
            prompt_tokens_total=self.prompt_tokens_total,
        ), "update the task's counters")
        budget = self.manager.budget()
        sections = self._sections(messages)
        pinned = self.manager.composer.pinned_tokens(sections)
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

    def finish(self, status: str, error_code: str | None = None) -> None:
        if self.finished:
            return
        self.finished = True
        try:
            self.store.update_task(self.task_id, status=status, error_code=error_code,
                                   rounds_used=self.rounds_used, tool_calls_used=self.tool_calls_used,
                                   prompt_tokens_total=self.prompt_tokens_total)
            self.store.close_session(self.session_id, "retired" if status == "completed" else "failed")
            if status == "completed":
                self.store.prune_checkpoints(self.task_id, self.manager.settings.checkpoint_retention)
        except Exception:
            logger.exception("Task %s: could not record its final status %s", self.task_id, status)
        if self.manager.temporary and hasattr(self.store, "forget_task"):
            self.store.forget_task(self.task_id)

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
        try:
            self.store.update_task(self.task_id, status="running")
        except Exception:
            logger.exception("Task %s: could not reset its status after a failed compaction", self.task_id)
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
        self._write(lambda: store.update_task(self.task_id, status="compacting"), "mark the task compacting")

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
            store.update_task(self.task_id, status="restoring")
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
            self._write(lambda: store.update_task(self.task_id, status="running"), "resume the task")
            self.floor = pinned
            logger.info("Task %s: handoff skipped, the new context (%s tokens) is not smaller than %s",
                        self.task_id, fitted.report.pinned_tokens, pinned)
            return None

        # 3. Only now is the previous context retired (cleanup is safe after the checks passed).
        self._write(lambda: store.activate_checkpoint(self.task_id, stored.id), "activate the checkpoint")
        self._write(lambda: store.close_session(new_session, "active", fitted.report.prompt_tokens),
                    "activate the context session")
        self._write(lambda: store.close_session(self.session_id, "retired"), "retire the context session")
        self._write(lambda: store.update_task(self.task_id, status="running"), "resume the task")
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
