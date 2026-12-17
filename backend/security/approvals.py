"""Approval gate: a tool call that needs approval waits for the user (roadmap 3.4).

Flow (streaming chat only):

1. The permission policy returns ``ask`` for a tool call.
2. ``ApprovalGate.open()`` stores a *pending* request (PostgreSQL table
   ``approvals``) and registers an in-process waiter.
3. The UI receives an SSE ``approval_required`` event and shows a dialog.
4. ``POST /approvals/{id}`` calls ``ApprovalGate.decide()``, which moves the
   request from *pending* to *approved* or *denied* (atomically, once) and
   wakes the waiter.
5. ``ApprovalGate.wait()`` returns the outcome; without a decision within
   the timeout the request becomes *expired*. If the client disconnects the
   request becomes *cancelled*.

Only *approved* lets the tool run; every other outcome refuses it. A
request can be decided only while this process is waiting for it: pending
rows left by a previous process are expired on first use.

Detached requests (roadmap 3.9) serve HTTP actions such as
``DELETE /documents/{id}``, where no stream waits: ``open(detached=True)``
stores the request without a waiter, ``decide()`` accepts it until
``expires_at``, and ``redeem()`` lets the action run once, only for an
approved request with the same action and argument digest, within the
timeout after the decision and in the same process.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Protocol

from . import audit


logger = logging.getLogger("solomon.approvals")

MAX_PREVIEW_CHARS = 4000


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


FINAL_STATUSES = frozenset(set(ApprovalStatus) - {ApprovalStatus.PENDING})


def arguments_preview(arguments: Any, limit: int = MAX_PREVIEW_CHARS) -> str:
    """Readable JSON of the arguments for the dialog, cut to ``limit`` chars."""

    text = json.dumps(arguments, ensure_ascii=False, indent=2, sort_keys=True, default=str)
    suffix = "\n… (truncated)"
    return text if len(text) <= limit else text[: limit - len(suffix)] + suffix


def arguments_digest(arguments: Any) -> str:
    canonical = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    call_id: str
    tool: str
    risk_level: str
    policy_rule: str
    arguments_preview: str
    arguments_sha256: str
    conversation_id: int | None
    created_at: datetime
    expires_at: datetime
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_at: datetime | None = None


class ApprovalStore(Protocol):
    def create(self, request: ApprovalRequest) -> None: ...

    def transition(
        self, approval_id: str, status: ApprovalStatus, decided_at: datetime
    ) -> ApprovalRequest | None:
        """Move a *pending* request to ``status``; ``None`` if it is not pending."""

    def get(self, approval_id: str) -> ApprovalRequest | None: ...

    def expire_all_pending(self, decided_at: datetime) -> int: ...


@dataclass
class InMemoryApprovalStore:
    """Store for tests and for running without a database."""

    rows: dict[str, ApprovalRequest] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def create(self, request: ApprovalRequest) -> None:
        with self._lock:
            self.rows[request.id] = request

    def transition(self, approval_id, status, decided_at):
        with self._lock:
            row = self.rows.get(approval_id)
            if row is None or row.status is not ApprovalStatus.PENDING:
                return None
            row = replace(row, status=status, decided_at=decided_at)
            self.rows[approval_id] = row
            return row

    def get(self, approval_id):
        with self._lock:
            return self.rows.get(approval_id)

    def expire_all_pending(self, decided_at):
        with self._lock:
            pending = [key for key, row in self.rows.items() if row.status is ApprovalStatus.PENDING]
            for key in pending:
                self.rows[key] = replace(self.rows[key], status=ApprovalStatus.EXPIRED, decided_at=decided_at)
            return len(pending)


_COLUMNS = (
    "id, call_id, tool, risk_level, policy_rule, arguments_preview, arguments_sha256, "
    "conversation_id, created_at, expires_at, status, decided_at"
)


def _from_row(row: tuple) -> ApprovalRequest:
    return ApprovalRequest(
        id=str(row[0]),
        call_id=row[1],
        tool=row[2],
        risk_level=row[3],
        policy_rule=row[4],
        arguments_preview=row[5],
        arguments_sha256=row[6],
        conversation_id=row[7],
        created_at=row[8],
        expires_at=row[9],
        status=ApprovalStatus(row[10]),
        decided_at=row[11],
    )


class PostgresApprovalStore:
    """Table ``approvals`` (created by ``migrations/0001_baseline.sql``)."""

    def __init__(self, connect=None) -> None:
        if connect is None:
            from database import get_connection as connect
        self._connect = connect

    def create(self, request: ApprovalRequest) -> None:
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO approvals ({_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    request.id, request.call_id, request.tool, request.risk_level,
                    request.policy_rule, request.arguments_preview, request.arguments_sha256,
                    request.conversation_id, request.created_at, request.expires_at,
                    request.status.value, request.decided_at,
                ),
            )

    def transition(self, approval_id, status, decided_at):
        with self._connect() as connection:
            row = connection.execute(
                f"UPDATE approvals SET status = %s, decided_at = %s "
                f"WHERE id = %s AND status = 'pending' RETURNING {_COLUMNS}",
                (status.value, decided_at, approval_id),
            ).fetchone()
        return _from_row(row) if row else None

    def get(self, approval_id):
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT {_COLUMNS} FROM approvals WHERE id = %s", (approval_id,)
            ).fetchone()
        return _from_row(row) if row else None

    def expire_all_pending(self, decided_at):
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE approvals SET status = 'expired', decided_at = %s WHERE status = 'pending'",
                (decided_at,),
            )
            return cursor.rowcount


class DecisionError(Exception):
    """``decide()`` failed; ``status_code`` is the HTTP status to return."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass
class _Waiter:
    event: threading.Event = field(default_factory=threading.Event)
    outcome: ApprovalRequest | None = None


class ApprovalGate:
    def __init__(self, store: ApprovalStore, timeout_s: float, clock=None) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive.")
        self.store = store
        self.timeout_s = float(timeout_s)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._waiters: dict[str, _Waiter] = {}
        self._detached: set[str] = set()
        self._lock = threading.Lock()
        self._stale_expired = False

    def _expire_stale_once(self) -> None:
        with self._lock:
            if self._stale_expired:
                return
            self._stale_expired = True
        count = self.store.expire_all_pending(self._clock())
        if count:
            logger.warning("Expired %s approval request(s) left pending by a previous run.", count)

    def open(
        self,
        *,
        call_id: str,
        tool: str,
        risk_level: str,
        policy_rule: str,
        arguments: Any,
        conversation_id: int | None = None,
        detached: bool = False,
    ) -> ApprovalRequest:
        """Store a pending request and register the waiter for it.

        ``detached=True``: nobody waits; the action asks ``redeem()`` later.
        """

        self._expire_stale_once()
        now = self._clock()
        request = ApprovalRequest(
            id=str(uuid.uuid4()),
            call_id=call_id,
            tool=tool,
            risk_level=risk_level,
            policy_rule=policy_rule,
            arguments_preview=arguments_preview(arguments),
            arguments_sha256=arguments_digest(arguments),
            conversation_id=conversation_id,
            created_at=now,
            expires_at=now + timedelta(seconds=self.timeout_s),
        )
        self.store.create(request)
        with self._lock:
            if detached:
                self._detached.add(request.id)
            else:
                self._waiters[request.id] = _Waiter()
        self._audit(request, "approval_requested")
        return request

    def wait(self, request: ApprovalRequest) -> ApprovalRequest:
        """Block until decided or expired; returns the final request."""

        with self._lock:
            waiter = self._waiters.get(request.id)
        if waiter is None:
            raise KeyError("No waiter for this approval request.")
        try:
            if not waiter.event.wait(self.timeout_s):
                expired = self.store.transition(request.id, ApprovalStatus.EXPIRED, self._clock())
                if expired is not None:
                    self._audit(expired, "approval_expired")
                    return expired
                # A decision landed between the timeout and the update.
                waiter.event.wait(5)
            return waiter.outcome or self.store.get(request.id) or request
        finally:
            with self._lock:
                self._waiters.pop(request.id, None)

    def cancel(self, request: ApprovalRequest) -> None:
        """The client went away: a still-pending request can no longer be approved."""

        with self._lock:
            self._waiters.pop(request.id, None)
        try:
            cancelled = self.store.transition(request.id, ApprovalStatus.CANCELLED, self._clock())
        except Exception:
            logger.exception("Could not cancel approval request %s", request.id)
            return
        if cancelled is not None:
            self._audit(cancelled, "approval_cancelled")

    def decide(self, approval_id: str, approve: bool) -> ApprovalRequest:
        """Record the user's decision; raises ``DecisionError`` otherwise."""

        try:
            approval_id = str(uuid.UUID(str(approval_id)))
        except ValueError:
            raise DecisionError(404, "Approval request not found.") from None

        with self._lock:
            waiter = self._waiters.get(approval_id)
            detached = approval_id in self._detached
        if detached:
            existing = self.store.get(approval_id)
            if (
                existing is not None
                and existing.status is ApprovalStatus.PENDING
                and self._clock() >= existing.expires_at
            ):
                self._expire_detached(approval_id)
                raise DecisionError(409, "Approval request is no longer waiting for a decision.")
        elif waiter is None:
            existing = self.store.get(approval_id)
            if existing is None:
                raise DecisionError(404, "Approval request not found.")
            if existing.status is ApprovalStatus.PENDING:
                # Pending in the store but nobody waits (e.g. process restarted).
                self.store.transition(approval_id, ApprovalStatus.EXPIRED, self._clock())
            raise DecisionError(409, "Approval request is no longer waiting for a decision.")

        status = ApprovalStatus.APPROVED if approve else ApprovalStatus.DENIED
        decided = self.store.transition(approval_id, status, self._clock())
        if decided is None:
            raise DecisionError(409, "Approval request is no longer waiting for a decision.")
        if waiter is not None:
            waiter.outcome = decided
            waiter.event.set()
        self._audit(decided, "approval_decided")
        return decided

    def _expire_detached(self, approval_id: str) -> None:
        with self._lock:
            self._detached.discard(approval_id)
        expired = self.store.transition(approval_id, ApprovalStatus.EXPIRED, self._clock())
        if expired is not None:
            self._audit(expired, "approval_expired")

    def redeem(self, approval_id: str, *, tool: str, arguments: Any) -> ApprovalRequest:
        """Use an approved detached request once; raises ``DecisionError`` otherwise.

        403: the request is for another action or other arguments.
        404: unknown request. 409: not approved (yet), expired, or already used.
        """

        try:
            approval_id = str(uuid.UUID(str(approval_id)))
        except ValueError:
            raise DecisionError(404, "Approval request not found.") from None
        request = self.store.get(approval_id)
        if request is None:
            raise DecisionError(404, "Approval request not found.")
        if request.tool != tool or request.arguments_sha256 != arguments_digest(arguments):
            raise DecisionError(403, "Approval request is for a different action.")
        with self._lock:
            usable = approval_id in self._detached
        if not usable:
            raise DecisionError(409, "Approval request cannot be used (already used or from a previous run).")
        now = self._clock()
        if request.status is ApprovalStatus.PENDING:
            if now >= request.expires_at:
                self._expire_detached(approval_id)
                raise DecisionError(409, "Approval request expired.")
            raise DecisionError(409, "Approval request has not been approved yet.")
        if request.status is not ApprovalStatus.APPROVED:
            with self._lock:
                self._detached.discard(approval_id)
            raise DecisionError(409, f"Approval request was {request.status.value}.")
        if request.decided_at is None or now > request.decided_at + timedelta(seconds=self.timeout_s):
            with self._lock:
                self._detached.discard(approval_id)
            raise DecisionError(409, "Approval expired; ask again.")
        with self._lock:
            if approval_id not in self._detached:
                raise DecisionError(409, "Approval request cannot be used (already used or from a previous run).")
            self._detached.discard(approval_id)
        self._audit(request, "approval_redeemed")
        return request

    @staticmethod
    def _audit(request: ApprovalRequest, event: str) -> None:
        audit.record(
            event,
            approval_id=request.id,
            call_id=request.call_id,
            tool=request.tool,
            risk_level=request.risk_level,
            policy_rule=request.policy_rule,
            arguments_sha256=request.arguments_sha256,
            conversation_id=request.conversation_id,
            status=request.status.value,
        )
