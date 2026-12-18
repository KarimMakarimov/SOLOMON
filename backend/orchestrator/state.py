"""Task states and their allowed transitions (roadmap 5.5).

The master prompt's suggested states, written in the project's lower-case
convention, plus ``interrupted``: a task that a restart or crash left
unfinished. It waits there until it is resumed, cancelled or superseded.

Every change of ``tasks.status`` goes through the store's
``transition_task``. It checks the move against :data:`TRANSITIONS` and the
status the caller expects, updates the task and appends a ``task_events``
row, all in one database transaction. The event history is append-only:
the database refuses updates.

Conversation history is never task state. Status, plan, routing, the
execution ledger, checkpoints and these events are.
"""

from __future__ import annotations

from typing import Any

CREATED = "created"
PLANNING = "planning"
READY = "ready"
RUNNING = "running"
WAITING_FOR_TOOL = "waiting_for_tool"
WAITING_FOR_APPROVAL = "waiting_for_approval"
COMPACTING = "compacting"
RESTORING = "restoring"
VERIFYING = "verifying"
RECOVERING = "recovering"
INTERRUPTED = "interrupted"
COMPLETED = "completed"
PARTIALLY_COMPLETED = "partially_completed"
FAILED = "failed"
CANCELLED = "cancelled"

TERMINAL = frozenset({COMPLETED, PARTIALLY_COMPLETED, FAILED, CANCELLED})
# States a process works in: a restart finds them unfinished and marks them interrupted.
ACTIVE = frozenset({CREATED, PLANNING, READY, RUNNING, WAITING_FOR_TOOL, WAITING_FOR_APPROVAL, COMPACTING,
                    RESTORING, VERIFYING, RECOVERING})
ALL_STATES = ACTIVE | TERMINAL | {INTERRUPTED}

_ENDINGS = {FAILED, CANCELLED, INTERRUPTED}
TRANSITIONS: dict[str, frozenset[str]] = {
    CREATED: frozenset({PLANNING, READY} | _ENDINGS),
    PLANNING: frozenset({READY, COMPLETED} | _ENDINGS),  # completed: the plan is a question to the user
    READY: frozenset({RUNNING, COMPLETED} | _ENDINGS),
    RUNNING: frozenset({WAITING_FOR_TOOL, WAITING_FOR_APPROVAL, COMPACTING, VERIFYING} | _ENDINGS),
    WAITING_FOR_APPROVAL: frozenset({WAITING_FOR_TOOL, RUNNING} | _ENDINGS),
    WAITING_FOR_TOOL: frozenset({RUNNING} | _ENDINGS),
    COMPACTING: frozenset({RESTORING, RUNNING} | _ENDINGS),
    RESTORING: frozenset({RUNNING} | _ENDINGS),
    VERIFYING: frozenset({COMPLETED, PARTIALLY_COMPLETED} | _ENDINGS),
    INTERRUPTED: frozenset({RECOVERING, FAILED, CANCELLED}),
    RECOVERING: frozenset({RUNNING} | _ENDINGS),
    COMPLETED: frozenset(),
    PARTIALLY_COMPLETED: frozenset(),
    FAILED: frozenset(),
    CANCELLED: frozenset(),
}

EVENT_KIND_PATTERN = r"^[a-z][a-z_]{0,39}$"
MAX_DETAIL_CHARS = 2000


class InvalidTransition(RuntimeError):
    """A move the state machine does not allow, or a status that changed meanwhile."""

    def __init__(self, task_id: str, current: str | None, target: str, why: str = "") -> None:
        self.task_id, self.current, self.target = task_id, current, target
        super().__init__(f"task {task_id}: {current} → {target} is not allowed{': ' + why if why else ''}")


def check_transition(task_id: str, current: str | None, target: str) -> None:
    if target not in ALL_STATES:
        raise InvalidTransition(task_id, current, target, "unknown state")
    if current is None or target not in TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(task_id, current, target)


def bounded_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """Event details are short facts (ids, names, counts), never tool output or prompts."""

    from security.redaction import redact

    clean: dict[str, Any] = {}
    for key, value in (details or {}).items():
        if isinstance(value, str) and len(value) > MAX_DETAIL_CHARS:
            value = value[: MAX_DETAIL_CHARS - 1] + "…"
        clean[str(key)] = value
    return redact(clean)
