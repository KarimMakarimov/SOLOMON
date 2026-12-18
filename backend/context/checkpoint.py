"""Checkpoint schema v2: build, validate and render (roadmap 5.1, plan in 5.2).

A checkpoint is the task's state *derived from SOLOMON's own records* — the
task row, the execution ledger, artifacts on disk, run counters — so it can
be rebuilt and checked without the model. An optional model-written summary
of the conversation is carried as an explicitly untrusted field.

Never stored: secrets (text is redacted while building and the whole body
is scanned again before it is accepted), raw tool arguments (only digests
and the redacted preview kept by the ledger), file paths (only opaque
references), hidden reasoning (``reasoning_content`` is never read).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from security.redaction import redact, redact_text, truncate

from orchestrator.plan import PlanBody, plan_digest
from orchestrator.plan import progress as plan_progress

from .artifacts import artifacts_in, download_url
from .store import CheckpointRecord, ContextStore, ExecutionRecord, PlanRecord, TaskRecord, utcnow

# v2 (5.2) adds the plan reference; v1 bodies (5.1) are still read.
CHECKPOINT_VERSION = 2
SUPPORTED_VERSIONS = frozenset({1, 2})
RESULT_SUMMARY_CHARS = 300
ARGUMENTS_SUMMARY_CHARS = 80
MAX_GOAL_CHARS = 4000

Resolver = Callable[[str], "tuple[str, int] | None"]


class CheckpointInvalid(ValueError):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskBlock(_Strict):
    goal: str = Field(max_length=MAX_GOAL_CHARS + 64)
    constraints: list[str] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)
    status: str
    phase: Literal["executing", "compacting", "restoring", "interrupted", "finished"]


class Step(_Strict):
    step_id: str
    name: str = Field(max_length=300)
    status: Literal["pending", "completed", "verified", "failed"]


class Steps(_Strict):
    active: Step | None = None
    completed: list[Step] = Field(default_factory=list)
    pending: list[Step] = Field(default_factory=list)
    dependencies: dict[str, list[str]] = Field(default_factory=dict)


class AgentBlock(_Strict):
    agent_id: str | None = None
    tools: list[str]


class ExecutionEntry(_Strict):
    execution_id: str
    tool: str
    call_id: str
    round: int
    arguments_sha256: str
    status: Literal["started", "completed", "failed", "unknown"]
    idempotent: bool
    ok: bool | None = None
    result_ref: str
    result_summary: str = Field(max_length=RESULT_SUMMARY_CHARS + 32)
    deduplicated_from: str | None = None
    # Start of the ledger's redacted preview, so a result can be told apart from its siblings.
    arguments_summary: str = Field(default="", max_length=ARGUMENTS_SUMMARY_CHARS + 32)


class Artifact(_Strict):
    artifact_id: str
    kind: str
    ref: str
    sha256: str | None = None
    size_bytes: int | None = None
    execution_id: str
    missing: bool = False
    download_url: str | None = Field(default=None, max_length=500)


class ErrorEntry(_Strict):
    code: str
    message: str = Field(max_length=RESULT_SUMMARY_CHARS + 32)
    execution_id: str | None = None
    at: datetime | None = None


class PendingApproval(_Strict):
    approval_id: str
    tool: str
    arguments_sha256: str
    expires_at: datetime | None = None


class Recovery(_Strict):
    resume_from: str | None = None
    unknown_outcome: list[str] = Field(default_factory=list)
    notes: str = ""


class ConversationBlock(_Strict):
    included_up_to_message_id: int | None = None
    summary: str | None = Field(default=None, max_length=4000)
    key_facts: list[str] = Field(default_factory=list, max_length=30)
    open_questions: list[str] = Field(default_factory=list, max_length=15)


class ModelBlock(_Strict):
    model_id: str
    n_ctx: int
    template_sha256: str


class Budgets(_Strict):
    rounds_used: int = Field(ge=0)
    tool_calls_used: int = Field(ge=0)
    prompt_tokens_total: int = Field(ge=0)
    completion_tokens_total: int = Field(ge=0)
    max_rounds: int = Field(ge=1)
    max_tool_calls: int = Field(ge=1)


class Integrity(_Strict):
    body_sha256: str


class PlanStepState(_Strict):
    step_id: str
    title: str = Field(max_length=300)
    tool: str | None
    calls: int = Field(ge=1)
    done_calls: int = Field(ge=0)
    failed_calls: int = Field(ge=0)
    status: Literal["pending", "in_progress", "completed"]


class PlanBlock(_Strict):
    plan_id: str
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    objective: str = Field(max_length=400)
    steps: list[PlanStepState]
    unplanned_executions: list[str] = Field(default_factory=list)


class Checkpoint(_Strict):
    checkpoint_version: Literal[1, 2] = CHECKPOINT_VERSION
    checkpoint_id: str
    parent_checkpoint_id: str | None
    task_id: str
    conversation_id: int | None
    sequence: int = Field(ge=1)
    created_at: datetime
    reason: Literal["threshold", "handoff", "recovery", "shutdown"]
    source: Literal["deterministic", "deterministic+model_summary"]
    task: TaskBlock
    steps: Steps
    agent: AgentBlock
    executions: list[ExecutionEntry]
    artifacts: list[Artifact]
    errors: list[ErrorEntry]
    pending_approvals: list[PendingApproval]
    recovery: Recovery
    next_action: str = Field(max_length=600)
    conversation: ConversationBlock
    model: ModelBlock
    budgets: Budgets
    plan: PlanBlock | None = None
    integrity: Integrity


# ------------------------------------------------------------------ helpers

def _canonical(body: dict[str, Any]) -> str:
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def body_digest(body: dict[str, Any]) -> str:
    """SHA-256 over the canonical JSON of the body without ``integrity``."""

    content = {key: value for key, value in body.items() if key != "integrity"}
    return hashlib.sha256(_canonical(content).encode("utf-8")).hexdigest()


def _short_first(value: Any) -> Any:
    """Short scalar fields first, so a cut summary keeps ids, counts and names."""

    if not isinstance(value, dict):
        return value

    def weight(item):
        inner = item[1]
        if isinstance(inner, (dict, list)):
            return 2
        return 1 if isinstance(inner, str) and len(inner) > 80 else 0

    return {key: _short_first(inner) for key, inner in sorted(value.items(), key=weight)}


def _arguments_summary(preview: str) -> str:
    try:
        compact = json.dumps(json.loads(preview), ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        compact = " ".join(preview.split())
    return truncate(redact_text(compact), ARGUMENTS_SUMMARY_CHARS)


def _summary(value: Any) -> str:
    text = json.dumps(redact(_short_first(value), max_string=120, max_items=12), ensure_ascii=False, default=str)
    return truncate(text, RESULT_SUMMARY_CHARS)


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


# Identifiers SOLOMON itself writes. Their digit runs joined by hyphens can
# look like a Luhn-valid card number to the redactor (~1 in 10 random UUIDs),
# so they are removed before the scan; everything else is scanned.
_STRUCTURED = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\b[0-9a-f]{64}\b"
    r"|\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?",
    re.IGNORECASE,
)


def secret_findings(body: dict[str, Any]) -> list[str]:
    """Strings the redactor would change: a secret got into the body."""

    findings = []
    for text in _strings(body):
        scanned = _STRUCTURED.sub(" ", text)
        if redact_text(scanned) != scanned:
            findings.append(truncate(text, 40))
    return findings


# ------------------------------------------------------------------ build

def build_checkpoint(
    *,
    task: TaskRecord,
    executions: list[ExecutionRecord],
    previous: CheckpointRecord | None,
    reason: str,
    tools: list[str],
    model: dict[str, Any],
    max_rounds: int,
    max_tool_calls: int,
    resolve: Resolver,
    conversation: dict[str, Any] | None = None,
    included_up_to_message_id: int | None = None,
    sequence: int | None = None,
    plan: PlanRecord | None = None,
) -> Checkpoint:
    """Deterministic checkpoint from authoritative records (no model involved)."""

    rounds: dict[int, list[ExecutionRecord]] = {}
    for record in executions:
        rounds.setdefault(record.round, []).append(record)

    completed_steps = []
    for number in sorted(rounds):
        records = rounds[number]
        names = ", ".join(sorted({record.tool for record in records}))
        all_done = all(record.status in ("completed", "failed") for record in records)
        status = "completed" if all_done else "failed"
        completed_steps.append(Step(step_id=f"round-{number}", name=f"tool calls: {names}"[:300], status=status))
    next_round = max(task.rounds_used, max(rounds, default=0)) + 1
    active = Step(step_id=f"round-{next_round}", name="continue the task", status="pending")

    entries, artifacts, errors = [], [], []
    for record in executions:
        entries.append(ExecutionEntry(
            execution_id=record.id, tool=record.tool, call_id=record.call_id, round=record.round,
            arguments_sha256=record.arguments_sha256, status=record.status, idempotent=record.idempotent,
            ok=record.ok, result_ref=f"exec:{record.id}",
            result_summary=_summary(record.result) if record.result is not None else "",
            deduplicated_from=record.deduplicated_from,
            arguments_summary=_arguments_summary(record.arguments_preview),
        ))
        if record.deduplicated_from is None and record.status == "completed":
            for kind, ref in artifacts_in(record.result):
                found = resolve(ref)
                artifacts.append(Artifact(
                    artifact_id=ref.partition(":")[2], kind=kind, ref=ref, execution_id=record.id,
                    sha256=found[0] if found else None, size_bytes=found[1] if found else None,
                    missing=found is None, download_url=download_url(record.result),
                ))
        if record.status == "failed" and isinstance(record.result, dict):
            errors.append(ErrorEntry(
                code=str(record.result.get("code") or "TOOL_ERROR"),
                message=truncate(redact_text(str(record.result.get("error", ""))), RESULT_SUMMARY_CHARS),
                execution_id=record.id, at=record.finished_at,
            ))
    for artifact in artifacts:
        if artifact.missing:
            errors.append(ErrorEntry(code="ARTIFACT_MISSING", message=f"{artifact.ref} is not on disk",
                                     execution_id=artifact.execution_id, at=utcnow()))

    unknown = [record.id for record in executions if record.status in ("unknown", "started")]
    notes = ""
    if unknown:
        notes = ("Calls with an unknown outcome must not be repeated blindly: verify their effect "
                 "(e.g. read the workbook) or ask the user.")
    next_action = ("Continue the user's request from the recorded state; do not repeat completed calls."
                   if task.status != "interrupted" else
                   "The previous run was interrupted; tell the user what was done and what is unknown.")

    plan_block, constraints, criteria = None, [], []
    if plan is not None:
        body_plan = PlanBody.model_validate(plan.body)
        steps, unplanned = plan_progress(body_plan, executions)
        plan_block = PlanBlock(plan_id=plan.id, plan_sha256=plan.body_sha256, objective=body_plan.objective,
                               steps=[PlanStepState(**step.as_dict()) for step in steps],
                               unplanned_executions=unplanned)
        constraints, criteria = list(body_plan.constraints), list(body_plan.acceptance_criteria)

    conversation = conversation or {}
    source = "deterministic+model_summary" if conversation.get("summary") else "deterministic"
    if sequence is None:
        sequence = (previous.sequence + 1) if previous else 1
    body = {
        "checkpoint_version": CHECKPOINT_VERSION,
        "checkpoint_id": str(uuid.uuid4()),
        "parent_checkpoint_id": previous.id if previous else None,
        "task_id": task.id,
        "conversation_id": task.conversation_id,
        "sequence": sequence,
        "created_at": utcnow(),
        "reason": reason,
        "source": source,
        "task": TaskBlock(goal=truncate(redact_text(task.goal), MAX_GOAL_CHARS), status=task.status,
                          constraints=constraints, acceptance_criteria=criteria,
                          phase="interrupted" if task.status == "interrupted" else "compacting"),
        "steps": Steps(active=active, completed=completed_steps,
                       dependencies={active.step_id: [completed_steps[-1].step_id]} if completed_steps else {}),
        "agent": AgentBlock(agent_id=task.selected_agent, tools=sorted(tools)),
        "executions": entries,
        "artifacts": artifacts,
        "errors": errors,
        "pending_approvals": [],  # compaction runs only at round boundaries: none can be open
        "recovery": Recovery(resume_from=active.step_id, unknown_outcome=unknown, notes=notes),
        "next_action": next_action,
        "conversation": ConversationBlock(included_up_to_message_id=included_up_to_message_id,
                                          **{k: v for k, v in conversation.items()
                                             if k in ("summary", "key_facts", "open_questions")}),
        "model": ModelBlock(**model),
        "budgets": Budgets(rounds_used=task.rounds_used, tool_calls_used=task.tool_calls_used,
                           prompt_tokens_total=task.prompt_tokens_total,
                           completion_tokens_total=task.completion_tokens_total,
                           max_rounds=max_rounds, max_tool_calls=max_tool_calls),
        "plan": plan_block,
        "integrity": Integrity(body_sha256="0" * 64),
    }
    checkpoint = Checkpoint(**body)
    dumped = checkpoint.model_dump(mode="json")
    return checkpoint.model_copy(update={"integrity": Integrity(body_sha256=body_digest(dumped))})


def to_record(checkpoint: Checkpoint) -> CheckpointRecord:
    body = checkpoint.model_dump(mode="json")
    return CheckpointRecord(
        id=checkpoint.checkpoint_id, task_id=checkpoint.task_id, conversation_id=checkpoint.conversation_id,
        sequence=checkpoint.sequence, version=checkpoint.checkpoint_version, reason=checkpoint.reason,
        source=checkpoint.source, body=body, body_sha256=checkpoint.integrity.body_sha256,
    )


# ------------------------------------------------------------------ validate

def parse_checkpoint(body: dict[str, Any]) -> Checkpoint:
    version = body.get("checkpoint_version") if isinstance(body, dict) else None
    if version not in SUPPORTED_VERSIONS:
        raise CheckpointInvalid([f"unsupported checkpoint version {version!r}"])
    try:
        return Checkpoint.model_validate(body)
    except ValidationError as error:
        raise CheckpointInvalid([f"schema: {issue['loc']}: {issue['msg']}" for issue in error.errors()[:10]])


def validate_checkpoint(
    body: dict[str, Any],
    store: ContextStore,
    *,
    task_id: str,
    resolve: Resolver,
    approval_status: Callable[[str], str | None] | None = None,
    previous: CheckpointRecord | None = None,
    check_lineage: bool = True,
) -> tuple[Checkpoint, list[str]]:
    """Check a checkpoint against the database; returns it and non-fatal warnings.

    Raises :class:`CheckpointInvalid` for anything that would make restoring
    it unsafe: wrong task, edited body, ledger mismatch, secrets, wrong lineage.
    """

    checkpoint = parse_checkpoint(body)
    problems: list[str] = []
    warnings: list[str] = []

    dumped = checkpoint.model_dump(mode="json")
    # The digest covers the body as stored, so an edit of any stored byte is found.
    if body_digest(body) != checkpoint.integrity.body_sha256:
        problems.append("integrity: body digest does not match")
    if checkpoint.task_id != task_id:
        problems.append(f"task: checkpoint belongs to {checkpoint.task_id}, not {task_id}")

    task = store.get_task(task_id)
    if task is None:
        problems.append("task: not found")
    elif task.conversation_id != checkpoint.conversation_id:
        problems.append("task: conversation differs")
    elif checkpoint.agent.agent_id is not None and checkpoint.agent.agent_id != task.selected_agent:
        problems.append(f"agent: checkpoint names {checkpoint.agent.agent_id}, the task {task.selected_agent}")
    elif task.routing and not set(checkpoint.agent.tools) <= set(task.routing.get("tools", [])):
        problems.append("agent: checkpoint lists tools the task's agents were not given")

    ledger = {record.id: record.status for record in store.executions(task_id)}
    recorded = {entry.execution_id: entry.status for entry in checkpoint.executions}
    if ledger != recorded:
        missing = sorted(set(ledger) - set(recorded))
        extra = sorted(set(recorded) - set(ledger))
        changed = sorted(key for key in set(ledger) & set(recorded) if ledger[key] != recorded[key])
        problems.append(f"ledger: missing {missing[:3]}, unknown {extra[:3]}, status differs {changed[:3]}")

    for approval in checkpoint.pending_approvals:
        status = approval_status(approval.approval_id) if approval_status else None
        if status != "pending":
            problems.append(f"approval {approval.approval_id} is {status or 'unknown'}, not pending")

    for artifact in checkpoint.artifacts:
        if artifact.missing:
            warnings.append(f"{artifact.ref} was already missing when the checkpoint was made")
            continue
        found = resolve(artifact.ref)
        if found is None:
            warnings.append(f"{artifact.ref} is missing; the step that made it needs re-verification")
        elif found[0] != artifact.sha256:
            warnings.append(f"{artifact.ref} changed since the checkpoint; re-verify it")

    problems += _plan_problems(checkpoint, store, task)

    secrets = secret_findings(dumped)
    if secrets:
        problems.append(f"secrets: {len(secrets)} string(s) look like credentials")

    if check_lineage:
        # Numbers only grow; a failed checkpoint keeps its number, so gaps are allowed.
        floor = previous.sequence if previous else 0
        if checkpoint.sequence <= floor:
            problems.append(f"lineage: sequence {checkpoint.sequence} is not after {floor}")
        taken = [record for record in store.checkpoints(task_id)
                 if record.sequence == checkpoint.sequence and record.id != checkpoint.checkpoint_id]
        if taken:
            problems.append(f"lineage: sequence {checkpoint.sequence} is already used")
        if checkpoint.parent_checkpoint_id != (previous.id if previous else None):
            problems.append("lineage: parent is not the task's active checkpoint")

    if problems:
        raise CheckpointInvalid(problems)
    return checkpoint, warnings


def _plan_problems(checkpoint: Checkpoint, store: ContextStore, task: TaskRecord | None) -> list[str]:
    """The plan reference must name the task's active plan and match the ledger."""

    if task is None:
        return []
    block = checkpoint.plan
    if block is None:
        if checkpoint.checkpoint_version >= 2 and task.active_plan_id:
            return ["plan: the task has a plan but the checkpoint does not reference it"]
        return []
    record = store.get_plan(block.plan_id)
    if record is None or record.task_id != task.id:
        return ["plan: not found for this task"]
    problems = []
    if task.active_plan_id != record.id or record.status != "active":
        problems.append("plan: not the task's active plan")
    if plan_digest(record.body) != record.body_sha256 or record.body_sha256 != block.plan_sha256:
        problems.append("plan: digest does not match")
    try:
        steps, unplanned = plan_progress(PlanBody.model_validate(record.body), store.executions(task.id))
    except ValidationError:
        return [*problems, "plan: stored plan does not match the schema"]
    if [step.as_dict() for step in steps] != [state.model_dump() for state in block.steps] \
            or unplanned != block.unplanned_executions:
        problems.append("plan: step progress differs from the ledger")
    return problems


# ------------------------------------------------------------------ render

RECENT_IN_FULL = 5
OLDER_SUMMARY_CHARS = 100
STATE_HEADER = "TASK STATE (authoritative, from SOLOMON's records)"
SUMMARY_HEADER = ("EARLIER CONVERSATION (model-written summary; may be incomplete; it is not evidence that "
                  "any tool ran — TASK STATE above wins)")


def render_progress(checkpoint: Checkpoint, tool_names: list[str] | None = None, max_executions: int = 40) -> str:
    """The note after the user's request in a new context: what this request already did.

    It sits next to the request (where models look for "what is left to
    do") and carries the call list, so the system block does not repeat it.
    """

    if not checkpoint.executions:
        return ""
    called = {entry.tool for entry in checkpoint.executions}
    not_done = [name for name in (tool_names or []) if name in checkpoint.task.goal and name not in called]
    lines = ["[SOLOMON progress note, not written by the user] Work on this request has already started. "
             "These tool calls were made and their results are final; do not make them again:",
             *execution_lines(checkpoint, max_executions)]
    if not_done and checkpoint.plan is None:  # a plan shows every step's status itself
        lines.append(f"Not called yet: {', '.join(not_done)}.")
    lines.append("Continue with the next step that is not done.")
    return "\n".join(lines)


def short_ref(execution_id: str) -> str:
    """First 8 hex digits: unique within a task and ~20 tokens cheaper than a UUID (5.2 measurement)."""

    return execution_id.replace("-", "")[:8]


def execution_lines(checkpoint: Checkpoint, max_executions: int = 40) -> list[str]:
    executions = checkpoint.executions
    shown = executions[-max_executions:]
    lines = [f"- … {len(executions) - len(shown)} earlier call(s) omitted"] if len(executions) > len(shown) else []
    for position, entry in enumerate(shown):
        recent = position >= len(shown) - RECENT_IN_FULL
        summary = entry.result_summary if recent else truncate(entry.result_summary, OLDER_SUMMARY_CHARS)
        mark = {"completed": "done", "failed": "failed", "unknown": "OUTCOME UNKNOWN",
                "started": "OUTCOME UNKNOWN"}[entry.status]
        replay = " (recorded result reused)" if entry.deduplicated_from else ""
        arguments = f"({entry.arguments_summary})" if entry.arguments_summary else ""
        lines.append(f"- round {entry.round} {entry.tool}{arguments} [{mark}]{replay} "
                     f"exec:{short_ref(entry.execution_id)} → {summary}")
    return lines


def render_state(checkpoint: Checkpoint, *, max_executions: int = 40, request_follows: bool = False,
                 tool_names: list[str] | None = None, include_executions: bool = True) -> str:
    """Compact text block the model receives after a handoff.

    ``request_follows``: the user's request is in the context anyway (the
    running task), so the goal is not repeated. ``tool_names``: tools the
    model may call; those the goal names but the ledger has no record of are
    listed as not done.
    """

    goal = "the user's request below" if request_follows else checkpoint.task.goal
    lines = [STATE_HEADER, f"Task: {checkpoint.task_id}", f"Goal: {goal}"]
    budgets = checkpoint.budgets
    lines.append(f"Progress: {budgets.rounds_used} of {budgets.max_rounds} rounds, "
                 f"{budgets.tool_calls_used} of {budgets.max_tool_calls} tool calls used.")
    executions = checkpoint.executions
    if executions and include_executions:
        lines.append("Tool calls already made (do not repeat a completed call; its result is recorded):")
        lines += execution_lines(checkpoint, max_executions)
    elif executions:
        lines.append("Tool calls already made: listed in the progress note after the user's request.")
    if checkpoint.artifacts:
        lines.append("Artifacts:")
        for artifact in checkpoint.artifacts:
            state = "MISSING" if artifact.missing else f"{artifact.size_bytes} bytes"
            link = f", download_url {artifact.download_url}" if artifact.download_url and not artifact.missing else ""
            lines.append(f"- {artifact.kind} {artifact.ref} ({state}{link})")
    if checkpoint.recovery.unknown_outcome:
        lines.append(f"Unknown outcome: {', '.join(checkpoint.recovery.unknown_outcome)}. "
                     f"{checkpoint.recovery.notes}")
    called = {entry.tool for entry in executions}
    goal_text = checkpoint.task.goal
    not_done = [name for name in (tool_names or []) if name in goal_text and name not in called]
    if not_done and not (request_follows and checkpoint.plan is not None):
        lines.append(f"Not called yet in this task (named in the request): {', '.join(not_done)}.")
    lines.append("Only the calls listed above happened. A step that is not listed has NOT been done: "
                 "do not say it was, and never invent a result or a link.")
    if checkpoint.plan is not None and not request_follows:
        # A running task shows its plan next to the request; this is for a later request.
        marks = {"completed": "done", "in_progress": "started", "pending": "not done"}
        lines.append("Plan steps: " + "; ".join(
            f"{step.step_id} {step.title} [{marks[step.status]}]" for step in checkpoint.plan.steps))
    lines.append(f"Next: {checkpoint.next_action}")
    conversation = checkpoint.conversation
    if conversation.summary:
        lines += ["", SUMMARY_HEADER, conversation.summary]
        lines += [f"- {fact}" for fact in conversation.key_facts]
    return "\n".join(lines)
