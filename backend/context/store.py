"""Storage of tasks, the execution ledger, checkpoints and context sessions.

``PostgresContextStore`` is authoritative for saved conversations (owner
decision D3: PostgreSQL only, tables from ``migrations/0002_context_manager.sql``
and ``0003_task_plans.sql``).
``InMemoryContextStore`` has the same behaviour for temporary chats, which
promise that nothing reaches the database, and for tests.

Every multi-row change (activating a checkpoint, the start-up recovery scan)
runs in one transaction, so a crash leaves either the old or the new state.
"""

from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol

from psycopg.types.json import Jsonb

from orchestrator.state import ACTIVE, CREATED, INTERRUPTED, InvalidTransition, bounded_details, check_transition

# A restart finds tasks in these states unfinished (5.5: every state a process works in).
RESUMABLE_STATUSES = tuple(sorted(ACTIVE))
FINAL_STATUSES = ("completed", "failed", "cancelled")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class TaskRecord:
    id: str
    conversation_id: int | None
    goal: str
    status: str = CREATED
    active_checkpoint_id: str | None = None
    rounds_used: int = 0
    tool_calls_used: int = 0
    prompt_tokens_total: int = 0
    completion_tokens_total: int = 0
    error_code: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    plan_mode: str | None = None  # direct | plan | clarify | unplanned (5.2)
    active_plan_id: str | None = None
    planning_outcome: str | None = None  # why there is no plan, or how it was made
    selected_agent: str | None = None  # the agent, or a workflow's agents joined with '+' (5.3)
    routing: dict[str, Any] | None = None  # the Agent Router's decision (5.3)
    budget: dict[str, Any] | None = None  # {"limits", "usage"} (5.6)


@dataclass
class ExecutionRecord:
    id: str
    task_id: str
    call_id: str
    round: int
    tool: str
    arguments_sha256: str
    arguments_preview: str
    idempotent: bool
    status: str = "started"  # started | completed | failed | unknown
    ok: bool | None = None
    result: Any = None
    result_sha256: str | None = None
    result_truncated: bool = False
    approval_id: str | None = None
    deduplicated_from: str | None = None
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime | None = None


@dataclass
class CheckpointRecord:
    id: str
    task_id: str
    conversation_id: int | None
    sequence: int
    version: int
    reason: str
    source: str
    body: dict[str, Any]
    body_sha256: str
    status: str = "validated"  # validated | active | superseded | invalid
    created_at: datetime = field(default_factory=utcnow)


@dataclass
class TaskEventRecord:
    """One entry of a task's append-only history (5.5)."""

    task_id: str
    seq: int
    kind: str  # created | state | step_completed | step_failed | verification | cancel_requested | …
    from_status: str | None = None
    to_status: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class PlanRecord:
    id: str
    task_id: str
    version: int
    mode: str  # direct | plan | clarify
    source: str  # model | repaired
    status: str  # active | rejected | superseded
    body: dict[str, Any]
    body_sha256: str
    derived: dict[str, Any] = field(default_factory=dict)
    validation_errors: list[str] = field(default_factory=list)
    planner_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    created_at: datetime = field(default_factory=utcnow)


class ContextStore(Protocol):
    def create_task(self, task: TaskRecord) -> None: ...
    def get_task(self, task_id: str) -> TaskRecord | None: ...
    def update_task(self, task_id: str, **fields: Any) -> None: ...
    def latest_task(self, conversation_id: int, statuses: Iterable[str]) -> TaskRecord | None: ...
    def transition_task(self, task_id: str, to: str, *, expected: Iterable[str] | None = None,
                        kind: str = "state", details: dict[str, Any] | None = None, **fields: Any) -> str: ...
    def append_task_event(self, task_id: str, kind: str, details: dict[str, Any] | None = None) -> None: ...
    def task_events(self, task_id: str) -> list[TaskEventRecord]: ...

    def begin_execution(self, record: ExecutionRecord) -> None: ...
    def finish_execution(self, execution_id: str, **fields: Any) -> None: ...
    def executions(self, task_id: str) -> list[ExecutionRecord]: ...
    def get_execution(self, execution_id: str) -> ExecutionRecord | None: ...

    def insert_checkpoint(self, record: CheckpointRecord) -> None: ...
    def get_checkpoint(self, checkpoint_id: str) -> CheckpointRecord | None: ...
    def checkpoints(self, task_id: str) -> list[CheckpointRecord]: ...
    def activate_checkpoint(self, task_id: str, checkpoint_id: str) -> None: ...
    def set_checkpoint_status(self, checkpoint_id: str, status: str) -> None: ...
    def prune_checkpoints(self, task_id: str, keep: int) -> int: ...

    def open_session(self, session_id: str, task_id: str, checkpoint_id: str | None) -> None: ...
    def close_session(self, session_id: str, status: str, prompt_tokens: int | None = None) -> None: ...
    def sessions(self, task_id: str) -> list[dict[str, Any]]: ...

    def insert_plan(self, record: PlanRecord) -> None: ...
    def get_plan(self, plan_id: str) -> PlanRecord | None: ...
    def plans(self, task_id: str) -> list[PlanRecord]: ...

    def interrupt_unfinished(self) -> list[str]: ...


# ====================================================================== memory

class InMemoryContextStore:
    """Thread-safe store in process memory (temporary chats, tests)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskRecord] = {}
        self._executions: dict[str, ExecutionRecord] = {}
        self._checkpoints: dict[str, CheckpointRecord] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._plans: dict[str, PlanRecord] = {}
        self._events: list[TaskEventRecord] = []
        self.fail_next: dict[str, Exception] = {}  # tests: method name -> error raised once

    def _maybe_fail(self, name: str) -> None:
        error = self.fail_next.pop(name, None)
        if error is not None:
            raise error

    # tasks
    def create_task(self, task):
        with self._lock:
            self._maybe_fail("create_task")
            if task.id in self._tasks:
                raise ValueError(f"task {task.id} exists")
            self._tasks[task.id] = copy.deepcopy(task)
            self._event(task.id, "created", None, task.status, {"conversation_id": task.conversation_id})

    def _event(self, task_id, kind, from_status, to_status, details):
        seq = 1 + max((e.seq for e in self._events if e.task_id == task_id), default=0)
        self._events.append(TaskEventRecord(task_id, seq, kind, from_status, to_status, bounded_details(details)))

    def transition_task(self, task_id, to, *, expected=None, kind="state", details=None, **fields):
        _no_status(fields)
        with self._lock:
            self._maybe_fail("transition_task")
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"task {task_id} does not exist")
            _expect(task_id, task.status, to, expected)
            check_transition(task_id, task.status, to)
            self._tasks[task_id] = replace(task, **fields, status=to, updated_at=utcnow())
            self._event(task_id, kind, task.status, to, details)
            return task.status

    def append_task_event(self, task_id, kind, details=None):
        with self._lock:
            self._maybe_fail("append_task_event")
            if task_id not in self._tasks:
                raise KeyError(f"task {task_id} does not exist")
            self._event(task_id, kind, None, None, details)

    def task_events(self, task_id):
        with self._lock:
            return copy.deepcopy(sorted((e for e in self._events if e.task_id == task_id), key=lambda e: e.seq))

    def get_task(self, task_id):
        with self._lock:
            task = self._tasks.get(task_id)
            return copy.deepcopy(task) if task else None

    def update_task(self, task_id, **fields):
        _no_status(fields)
        with self._lock:
            self._maybe_fail("update_task")
            self._tasks[task_id] = replace(self._tasks[task_id], **fields, updated_at=utcnow())

    def latest_task(self, conversation_id, statuses):
        statuses = set(statuses)
        with self._lock:
            found = [t for t in self._tasks.values() if t.conversation_id == conversation_id and t.status in statuses]
        return copy.deepcopy(max(found, key=lambda t: t.created_at)) if found else None

    # executions
    def begin_execution(self, record):
        with self._lock:
            self._maybe_fail("begin_execution")
            self._executions[record.id] = copy.deepcopy(record)

    def finish_execution(self, execution_id, **fields):
        with self._lock:
            self._maybe_fail("finish_execution")
            self._executions[execution_id] = replace(self._executions[execution_id], **fields)

    def executions(self, task_id):
        with self._lock:
            rows = [copy.deepcopy(r) for r in self._executions.values() if r.task_id == task_id]
        return sorted(rows, key=lambda r: r.started_at)

    def get_execution(self, execution_id):
        with self._lock:
            record = self._executions.get(execution_id)
            return copy.deepcopy(record) if record else None

    # checkpoints
    def insert_checkpoint(self, record):
        with self._lock:
            self._maybe_fail("insert_checkpoint")
            if any(c.task_id == record.task_id and c.sequence == record.sequence
                   for c in self._checkpoints.values()):
                raise ValueError(f"checkpoint sequence {record.sequence} exists for task {record.task_id}")
            self._checkpoints[record.id] = copy.deepcopy(record)

    def get_checkpoint(self, checkpoint_id):
        with self._lock:
            record = self._checkpoints.get(checkpoint_id)
            return copy.deepcopy(record) if record else None

    def checkpoints(self, task_id):
        with self._lock:
            rows = [copy.deepcopy(c) for c in self._checkpoints.values() if c.task_id == task_id]
        return sorted(rows, key=lambda c: c.sequence)

    def activate_checkpoint(self, task_id, checkpoint_id):
        with self._lock:
            self._maybe_fail("activate_checkpoint")
            target = self._checkpoints[checkpoint_id]
            if target.task_id != task_id or target.status != "validated":
                raise ValueError("only a validated checkpoint of the task can become active")
            for key, record in self._checkpoints.items():
                if record.task_id == task_id and record.status == "active":
                    self._checkpoints[key] = replace(record, status="superseded")
            self._checkpoints[checkpoint_id] = replace(target, status="active")
            self._tasks[task_id] = replace(self._tasks[task_id], active_checkpoint_id=checkpoint_id,
                                           updated_at=utcnow())

    def set_checkpoint_status(self, checkpoint_id, status):
        with self._lock:
            self._checkpoints[checkpoint_id] = replace(self._checkpoints[checkpoint_id], status=status)

    def prune_checkpoints(self, task_id, keep):
        with self._lock:
            task = self._tasks.get(task_id)
            rows = sorted((c for c in self._checkpoints.values() if c.task_id == task_id),
                          key=lambda c: c.sequence, reverse=True)
            removable = [c for c in rows[keep:]
                         if c.status != "active" and (task is None or c.id != task.active_checkpoint_id)]
            for record in removable:
                del self._checkpoints[record.id]
        return len(removable)

    # sessions
    def open_session(self, session_id, task_id, checkpoint_id):
        with self._lock:
            self._sessions[session_id] = {"id": session_id, "task_id": task_id, "checkpoint_id": checkpoint_id,
                                          "status": "building", "prompt_tokens": None,
                                          "started_at": utcnow(), "ended_at": None}

    def close_session(self, session_id, status, prompt_tokens=None):
        with self._lock:
            row = self._sessions[session_id]
            row["status"] = status
            if prompt_tokens is not None:
                row["prompt_tokens"] = prompt_tokens
            if status in ("retired", "failed"):
                row["ended_at"] = utcnow()

    def sessions(self, task_id):
        with self._lock:
            rows = [dict(r) for r in self._sessions.values() if r["task_id"] == task_id]
        return sorted(rows, key=lambda r: r["started_at"])

    # plans
    def insert_plan(self, record):
        with self._lock:
            self._maybe_fail("insert_plan")
            if record.task_id not in self._tasks:
                raise ValueError(f"task {record.task_id} does not exist")
            if any(p.task_id == record.task_id and p.version == record.version for p in self._plans.values()):
                raise ValueError(f"plan version {record.version} exists for task {record.task_id}")
            self._plans[record.id] = copy.deepcopy(record)

    def get_plan(self, plan_id):
        with self._lock:
            record = self._plans.get(plan_id)
            return copy.deepcopy(record) if record else None

    def plans(self, task_id):
        with self._lock:
            found = [p for p in self._plans.values() if p.task_id == task_id]
        return copy.deepcopy(sorted(found, key=lambda p: p.version))

    def forget_task(self, task_id):
        """Drop a finished temporary task from memory (temporary chats keep nothing)."""

        with self._lock:
            self._tasks.pop(task_id, None)
            for table in (self._executions, self._checkpoints, self._plans):
                for key in [key for key, record in table.items() if record.task_id == task_id]:
                    del table[key]
            for key in [key for key, row in self._sessions.items() if row["task_id"] == task_id]:
                del self._sessions[key]
            self._events = [event for event in self._events if event.task_id != task_id]

    # recovery
    def interrupt_unfinished(self):
        with self._lock:
            ids = [t.id for t in self._tasks.values() if t.status in RESUMABLE_STATUSES]
            for task_id in ids:
                previous = self._tasks[task_id].status
                self._tasks[task_id] = replace(self._tasks[task_id], status=INTERRUPTED, updated_at=utcnow())
                self._event(task_id, "state", previous, INTERRUPTED, {"reason": "found unfinished at start-up"})
            for key, record in self._executions.items():
                if record.status == "started":
                    self._executions[key] = replace(record, status="unknown")
            for row in self._sessions.values():
                if row["status"] in ("building", "active"):
                    row["status"], row["ended_at"] = "failed", utcnow()
        return ids


# =================================================================== postgres

_TASK_COLUMNS = ("id, conversation_id, goal, status, active_checkpoint_id, rounds_used, tool_calls_used, "
                 "prompt_tokens_total, completion_tokens_total, error_code, created_at, updated_at, "
                 "plan_mode, active_plan_id, planning_outcome, selected_agent, routing, budget")
_PLAN_COLUMNS = ("id, task_id, version, mode, source, status, body, body_sha256, derived, validation_errors, "
                 "planner_ms, prompt_tokens, completion_tokens, created_at")
_EXECUTION_COLUMNS = ("id, task_id, call_id, round, tool, arguments_sha256, arguments_preview, idempotent, "
                      "status, ok, result, result_sha256, result_truncated, approval_id, deduplicated_from, "
                      "started_at, finished_at")
_CHECKPOINT_COLUMNS = ("id, task_id, conversation_id, sequence, version, reason, source, body, body_sha256, "
                       "status, created_at")

_TASK_FIELDS = frozenset(_TASK_COLUMNS.replace(" ", "").split(",")) - {"id", "created_at", "updated_at"}
_EXECUTION_FIELDS = frozenset({"status", "ok", "result", "result_sha256", "result_truncated", "approval_id",
                               "deduplicated_from", "finished_at"})


def _str(value: Any) -> str | None:
    return None if value is None else str(value)


_JSON_TASK_FIELDS = frozenset({"routing", "budget"})


def _no_status(fields: dict[str, Any]) -> None:
    if "status" in fields:
        raise ValueError("task status changes only through transition_task (5.5)")


def _expect(task_id: str, current: str, to: str, expected: Iterable[str] | None) -> None:
    if expected is not None and current not in set(expected):
        raise InvalidTransition(task_id, current, to, f"expected {sorted(set(expected))}")


def _insert_event(connection, task_id: str, kind: str, from_status: str | None, to_status: str | None,
                  details: dict[str, Any] | None) -> None:
    connection.execute(
        "INSERT INTO task_events (task_id, seq, kind, from_status, to_status, details) "
        "SELECT %s, COALESCE(MAX(seq), 0) + 1, %s, %s, %s, %s FROM task_events WHERE task_id = %s",
        (task_id, kind, from_status, to_status, Jsonb(bounded_details(details)), task_id),
    )


def _task(row) -> TaskRecord:
    return TaskRecord(str(row[0]), row[1], row[2], row[3], _str(row[4]), *row[5:12], row[12], _str(row[13]),
                      row[14], row[15], row[16], row[17])


def _plan(row) -> PlanRecord:
    values = list(row)
    values[0], values[1] = str(values[0]), str(values[1])
    return PlanRecord(*values)


def _execution(row) -> ExecutionRecord:
    values = list(row)
    values[0], values[1] = str(values[0]), str(values[1])
    values[13], values[14] = _str(values[13]), _str(values[14])
    return ExecutionRecord(*values)


def _checkpoint(row) -> CheckpointRecord:
    values = list(row)
    values[0], values[1] = str(values[0]), str(values[1])
    return CheckpointRecord(*values)


class PostgresContextStore:
    """Tables of ``migrations/0002_context_manager.sql``."""

    def __init__(self, connect=None) -> None:
        if connect is None:
            from database import get_connection as connect
        self._connect = connect

    # tasks
    def create_task(self, task):
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO tasks ({_TASK_COLUMNS}) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (task.id, task.conversation_id, task.goal, task.status, task.active_checkpoint_id,
                 task.rounds_used, task.tool_calls_used, task.prompt_tokens_total,
                 task.completion_tokens_total, task.error_code, task.created_at, task.updated_at,
                 task.plan_mode, task.active_plan_id, task.planning_outcome, task.selected_agent,
                 Jsonb(task.routing) if task.routing is not None else None,
                 Jsonb(task.budget) if task.budget is not None else None),
            )
            _insert_event(connection, task.id, "created", None, task.status, {"conversation_id": task.conversation_id})

    def transition_task(self, task_id, to, *, expected=None, kind="state", details=None, **fields):
        _no_status(fields)
        unknown = set(fields) - _TASK_FIELDS
        if unknown:
            raise ValueError(f"unknown task fields: {sorted(unknown)}")
        with self._connect() as connection, connection.transaction():
            row = connection.execute("SELECT status FROM tasks WHERE id = %s FOR UPDATE", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"task {task_id} does not exist")
            current = row[0]
            _expect(task_id, current, to, expected)
            check_transition(task_id, current, to)
            names = ["status", *fields]
            values = [to, *(Jsonb(v) if n in _JSON_TASK_FIELDS and v is not None else v for n, v in fields.items())]
            connection.execute(
                f"UPDATE tasks SET {', '.join(f'{name} = %s' for name in names)}, updated_at = NOW() WHERE id = %s",
                (*values, task_id),
            )
            _insert_event(connection, task_id, kind, current, to, details)
        return current

    def append_task_event(self, task_id, kind, details=None):
        with self._connect() as connection, connection.transaction():
            if connection.execute("SELECT 1 FROM tasks WHERE id = %s FOR UPDATE", (task_id,)).fetchone() is None:
                raise KeyError(f"task {task_id} does not exist")
            _insert_event(connection, task_id, kind, None, None, details)

    def task_events(self, task_id):
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT task_id, seq, kind, from_status, to_status, details, created_at FROM task_events "
                "WHERE task_id = %s ORDER BY seq", (task_id,),
            ).fetchall()
        return [TaskEventRecord(str(r[0]), r[1], r[2], r[3], r[4], r[5] or {}, r[6]) for r in rows]

    def get_task(self, task_id):
        with self._connect() as connection:
            row = connection.execute(f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = %s", (task_id,)).fetchone()
        return _task(row) if row else None

    def update_task(self, task_id, **fields):
        _no_status(fields)
        unknown = set(fields) - _TASK_FIELDS
        if unknown:
            raise ValueError(f"unknown task fields: {sorted(unknown)}")
        assignments = ", ".join(f"{name} = %s" for name in fields)
        values = [Jsonb(value) if name in _JSON_TASK_FIELDS and value is not None else value
                  for name, value in fields.items()]
        with self._connect() as connection:
            connection.execute(
                f"UPDATE tasks SET {assignments}, updated_at = NOW() WHERE id = %s",
                (*values, task_id),
            )

    def latest_task(self, conversation_id, statuses):
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE conversation_id = %s AND status = ANY(%s) "
                "ORDER BY created_at DESC LIMIT 1",
                (conversation_id, list(statuses)),
            ).fetchone()
        return _task(row) if row else None

    # executions
    def begin_execution(self, record):
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO tool_executions ({_EXECUTION_COLUMNS}) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (record.id, record.task_id, record.call_id, record.round, record.tool,
                 record.arguments_sha256, record.arguments_preview, record.idempotent, record.status,
                 record.ok, None if record.result is None else Jsonb(record.result), record.result_sha256,
                 record.result_truncated, record.approval_id, record.deduplicated_from,
                 record.started_at, record.finished_at),
            )

    def finish_execution(self, execution_id, **fields):
        unknown = set(fields) - _EXECUTION_FIELDS
        if unknown:
            raise ValueError(f"unknown execution fields: {sorted(unknown)}")
        if "result" in fields and fields["result"] is not None:
            fields["result"] = Jsonb(fields["result"])
        assignments = ", ".join(f"{name} = %s" for name in fields)
        with self._connect() as connection:
            connection.execute(f"UPDATE tool_executions SET {assignments} WHERE id = %s",
                               (*fields.values(), execution_id))

    def executions(self, task_id):
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT {_EXECUTION_COLUMNS} FROM tool_executions WHERE task_id = %s ORDER BY started_at, id",
                (task_id,),
            ).fetchall()
        return [_execution(row) for row in rows]

    def get_execution(self, execution_id):
        with self._connect() as connection:
            row = connection.execute(f"SELECT {_EXECUTION_COLUMNS} FROM tool_executions WHERE id = %s",
                                     (execution_id,)).fetchone()
        return _execution(row) if row else None

    # checkpoints
    # plans
    def insert_plan(self, record):
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO task_plans ({_PLAN_COLUMNS}) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (record.id, record.task_id, record.version, record.mode, record.source, record.status,
                 Jsonb(record.body), record.body_sha256, Jsonb(record.derived), Jsonb(record.validation_errors),
                 record.planner_ms, record.prompt_tokens, record.completion_tokens, record.created_at),
            )

    def get_plan(self, plan_id):
        with self._connect() as connection:
            row = connection.execute(f"SELECT {_PLAN_COLUMNS} FROM task_plans WHERE id = %s", (plan_id,)).fetchone()
        return _plan(row) if row else None

    def plans(self, task_id):
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT {_PLAN_COLUMNS} FROM task_plans WHERE task_id = %s ORDER BY version", (task_id,),
            ).fetchall()
        return [_plan(row) for row in rows]

    def insert_checkpoint(self, record):
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO context_checkpoints ({_CHECKPOINT_COLUMNS}) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (record.id, record.task_id, record.conversation_id, record.sequence, record.version,
                 record.reason, record.source, Jsonb(record.body), record.body_sha256, record.status,
                 record.created_at),
            )

    def get_checkpoint(self, checkpoint_id):
        with self._connect() as connection:
            row = connection.execute(f"SELECT {_CHECKPOINT_COLUMNS} FROM context_checkpoints WHERE id = %s",
                                     (checkpoint_id,)).fetchone()
        return _checkpoint(row) if row else None

    def checkpoints(self, task_id):
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT {_CHECKPOINT_COLUMNS} FROM context_checkpoints WHERE task_id = %s ORDER BY sequence",
                (task_id,),
            ).fetchall()
        return [_checkpoint(row) for row in rows]

    def activate_checkpoint(self, task_id, checkpoint_id):
        with self._connect() as connection, connection.transaction():
            row = connection.execute(
                "SELECT status FROM context_checkpoints WHERE id = %s AND task_id = %s FOR UPDATE",
                (checkpoint_id, task_id),
            ).fetchone()
            if row is None or row[0] != "validated":
                raise ValueError("only a validated checkpoint of the task can become active")
            connection.execute(
                "UPDATE context_checkpoints SET status = 'superseded' WHERE task_id = %s AND status = 'active'",
                (task_id,),
            )
            connection.execute("UPDATE context_checkpoints SET status = 'active' WHERE id = %s", (checkpoint_id,))
            connection.execute("UPDATE tasks SET active_checkpoint_id = %s, updated_at = NOW() WHERE id = %s",
                               (checkpoint_id, task_id))

    def set_checkpoint_status(self, checkpoint_id, status):
        with self._connect() as connection:
            connection.execute("UPDATE context_checkpoints SET status = %s WHERE id = %s", (status, checkpoint_id))

    def prune_checkpoints(self, task_id, keep):
        with self._connect() as connection:
            cursor = connection.execute(
                """
                DELETE FROM context_checkpoints
                WHERE task_id = %s AND status <> 'active'
                  AND id IS DISTINCT FROM (SELECT active_checkpoint_id FROM tasks WHERE id = %s)
                  AND id NOT IN (SELECT id FROM context_checkpoints WHERE task_id = %s
                                 ORDER BY sequence DESC LIMIT %s)
                """,
                (task_id, task_id, task_id, keep),
            )
            return cursor.rowcount

    # sessions
    def open_session(self, session_id, task_id, checkpoint_id):
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO context_sessions (id, task_id, checkpoint_id, status) VALUES (%s, %s, %s, 'building')",
                (session_id, task_id, checkpoint_id),
            )

    def close_session(self, session_id, status, prompt_tokens=None):
        ended = status in ("retired", "failed")
        with self._connect() as connection:
            connection.execute(
                "UPDATE context_sessions SET status = %s, prompt_tokens = COALESCE(%s, prompt_tokens), "
                "ended_at = CASE WHEN %s THEN NOW() ELSE ended_at END WHERE id = %s",
                (status, prompt_tokens, ended, session_id),
            )

    def sessions(self, task_id):
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, task_id, checkpoint_id, status, prompt_tokens, started_at, ended_at "
                "FROM context_sessions WHERE task_id = %s ORDER BY started_at",
                (task_id,),
            ).fetchall()
        keys = ("id", "task_id", "checkpoint_id", "status", "prompt_tokens", "started_at", "ended_at")
        return [{key: (_str(value) if key in ("id", "task_id", "checkpoint_id") else value)
                 for key, value in zip(keys, row)} for row in rows]

    # recovery
    def interrupt_unfinished(self):
        with self._connect() as connection, connection.transaction():
            rows = connection.execute(
                "WITH old AS (SELECT id, status FROM tasks WHERE status = ANY(%s) FOR UPDATE) "
                "UPDATE tasks t SET status = 'interrupted', updated_at = NOW() FROM old WHERE t.id = old.id "
                "RETURNING t.id, old.status",
                (list(RESUMABLE_STATUSES),),
            ).fetchall()
            for task_id, previous in rows:
                _insert_event(connection, str(task_id), "state", previous, INTERRUPTED,
                              {"reason": "found unfinished at start-up"})
            connection.execute("UPDATE tool_executions SET status = 'unknown' WHERE status = 'started'")
            connection.execute(
                "UPDATE context_sessions SET status = 'failed', ended_at = NOW() WHERE status IN ('building', 'active')"
            )
        return [str(row[0]) for row in rows]
