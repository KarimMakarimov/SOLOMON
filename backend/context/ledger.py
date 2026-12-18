"""Execution ledger: every tool call of a task, recorded before it runs (roadmap 5.1, TD-05).

The ledger is what lets SOLOMON compact the context, hand it off or restart
without running a side effect twice. Before a call runs, the latest record
of the same ``(task, tool, arguments digest)`` decides:

=============  =====================  ==========================================
previous       idempotent tool        non-idempotent tool
=============  =====================  ==========================================
none           run                    run
completed      run                    recorded result (never run again)
failed         run (retry)            run only if the failure happened before the
                                      handler (validation, policy, approval);
                                      otherwise ``OUTCOME_UNKNOWN``
unknown        run                    not run: ``OUTCOME_UNKNOWN``
=============  =====================  ==========================================

Idempotent calls always run (deviation from the first design table, which
replayed them): a read must observe the current state — ``read_excel_workbook``
after ``validate_excel_workbook`` replaced the file must not return the
earlier read — and running them again cannot duplicate a side effect.

``started`` is written before the handler runs; a record still ``started``
at start-up becomes ``unknown`` (``store.interrupt_unfinished``): the call
may or may not have taken effect, and only the tool's own verification or
the user can tell.

A ledger that cannot be written stops the task (``CONTEXT_CHECKPOINT_FAILED``)
instead of running a call it could not record.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from llm.errors import ErrorCode, LLMError
from security.approvals import arguments_digest, arguments_preview
from security.redaction import redact_text
from tools.spec import ToolErrorCode, ToolResult, ToolSpec

from .store import ContextStore, ExecutionRecord, utcnow

logger = logging.getLogger("solomon.context.ledger")

MAX_RESULT_BYTES = 256 * 1024
OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"

# Failures reported before the handler ran: nothing can have happened.
PRE_HANDLER_FAILURES = frozenset({
    ToolErrorCode.UNKNOWN_TOOL, ToolErrorCode.INVALID_REQUEST, ToolErrorCode.INVALID_ARGUMENTS,
    ToolErrorCode.APPROVAL_REQUIRED, ToolErrorCode.PERMISSION_DENIED, ToolErrorCode.APPROVAL_DENIED,
    ToolErrorCode.APPROVAL_TIMEOUT, ToolErrorCode.BUDGET_EXCEEDED,
})

DEDUPLICATED_NOTE = ("This exact call already ran earlier in this task; this is its recorded result. "
                     "It was not run again.")
UNKNOWN_NOTE = ("This exact call was started earlier in this task but its outcome is unknown "
                "(SOLOMON stopped while it ran or its failure came from inside the tool). "
                "It was not run again, so nothing is duplicated. Check its effect or ask the user before repeating it.")


class LedgerError(LLMError):
    def __init__(self, cause: str) -> None:
        super().__init__(ErrorCode.CONTEXT_CHECKPOINT_FAILED, cause=cause)


@dataclass(frozen=True)
class CallKey:
    tool: str
    arguments_sha256: str
    arguments_preview: str


def call_key(tool_call: dict[str, Any]) -> CallKey:
    function = tool_call.get("function") if isinstance(tool_call, dict) else None
    function = function if isinstance(function, dict) else {}
    name = function.get("name")
    raw = function.get("arguments", "{}")
    try:
        arguments = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        arguments = None
    if arguments is None:
        text = raw if isinstance(raw, str) else repr(raw)
        return CallKey(str(name), hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
                       redact_text(text[:2000]))
    return CallKey(str(name), arguments_digest(arguments), redact_text(arguments_preview(arguments)))


def _payload(result: ToolResult) -> dict[str, Any]:
    payload = result.to_model_payload()
    if result.error is not None:
        payload["code"] = result.error.code.value
    return payload


def _bounded(payload: dict[str, Any]) -> tuple[dict[str, Any], str, bool]:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(text.encode()).hexdigest()
    if len(text.encode()) <= MAX_RESULT_BYTES:
        return payload, digest, False
    # Escaping inside the stored string adds bytes: shrink until the row fits.
    limit = MAX_RESULT_BYTES
    while True:
        head = text.encode()[:limit].decode("utf-8", "ignore")
        stored = {"ok": payload.get("ok"), "truncated_json": head}
        if len(json.dumps(stored, ensure_ascii=False).encode()) <= MAX_RESULT_BYTES:
            return stored, digest, True
        limit = int(limit * 0.9)


def model_content(payload: dict[str, Any]) -> str:
    """The JSON the model sees: the established ``{"ok", "result"|"error"}`` shape."""

    visible = {key: value for key, value in payload.items() if key != "code"}
    return json.dumps(visible, ensure_ascii=False)


class ExecutionLedger:
    """Records and guards the tool calls of one task."""

    def __init__(self, store: ContextStore, task_id: str, lookup: Callable[[str], ToolSpec | None]) -> None:
        self.store = store
        self.task_id = task_id
        self._lookup = lookup

    def _idempotent(self, tool: str) -> bool:
        spec = self._lookup(tool)
        # An unknown tool is refused before any handler runs: nothing to protect.
        return spec.idempotent if spec is not None else True

    def _previous(self, key: CallKey) -> ExecutionRecord | None:
        matches = [record for record in self.store.executions(self.task_id)
                   if record.tool == key.tool and record.arguments_sha256 == key.arguments_sha256]
        return matches[-1] if matches else None

    def decide(self, key: CallKey) -> tuple[str, ExecutionRecord | None]:
        """``("run" | "replay" | "unknown", previous record)`` for a call."""

        previous = self._previous(key)
        if previous is None or self._idempotent(key.tool):
            return "run", previous
        if previous.status == "completed":
            return "replay", previous
        if previous.status == "failed":
            code = (previous.result or {}).get("code") if isinstance(previous.result, dict) else None
            if code in {c.value for c in PRE_HANDLER_FAILURES}:
                return "run", previous
        return "unknown", previous

    def recorded_content(self, tool_call: dict[str, Any], call_id: str,
                         round_number: int) -> tuple[str, str] | None:
        """``(content, execution id)`` to give instead of running the call, or ``None`` to run it.

        Called before approval is asked, so a call that will not run never
        asks the user.
        """

        key = call_key(tool_call)
        decision, previous = self.decide(key)
        if decision == "run":
            return None
        if decision == "replay":
            payload = dict(previous.result) if isinstance(previous.result, dict) else {"ok": previous.ok}
            payload["note"] = DEDUPLICATED_NOTE
            status, ok = "completed", previous.ok
        else:
            payload = {"ok": False, "error": UNKNOWN_NOTE, "code": OUTCOME_UNKNOWN,
                       "execution_ref": f"exec:{previous.deduplicated_from or previous.id}"}
            status, ok = "failed", False
        stored, digest, truncated = _bounded(payload)
        execution_id = str(uuid.uuid4())
        self._write(lambda: self.store.begin_execution(ExecutionRecord(
            id=execution_id, task_id=self.task_id, call_id=call_id, round=round_number,
            tool=key.tool, arguments_sha256=key.arguments_sha256, arguments_preview=key.arguments_preview,
            idempotent=self._idempotent(key.tool), status=status, ok=ok, result=stored,
            result_sha256=digest, result_truncated=truncated,
            deduplicated_from=previous.deduplicated_from or previous.id, finished_at=utcnow(),
        )), "record a replayed call")
        logger.info("Task %s: %s of %s not run again (%s)", self.task_id, call_id, key.tool, decision)
        return model_content(payload), execution_id

    def run(
        self,
        tool_call: dict[str, Any],
        call_id: str,
        round_number: int,
        execute: Callable[..., ToolResult],
        approval: Any = None,
    ) -> tuple[str, str]:
        """Record, run and record the outcome; returns ``(model content, execution id)``."""

        key = call_key(tool_call)
        execution_id = str(uuid.uuid4())
        self._write(lambda: self.store.begin_execution(ExecutionRecord(
            id=execution_id, task_id=self.task_id, call_id=call_id, round=round_number, tool=key.tool,
            arguments_sha256=key.arguments_sha256, arguments_preview=key.arguments_preview,
            idempotent=self._idempotent(key.tool),
            approval_id=str(getattr(approval, "id", "")) or None,
        )), "record a call before running it")

        result = execute(tool_call, call_id=call_id, approval=approval)
        payload = _payload(result)
        stored, digest, truncated = _bounded(payload)
        self._write(lambda: self.store.finish_execution(
            execution_id, status="completed" if result.ok else "failed", ok=result.ok, result=stored,
            result_sha256=digest, result_truncated=truncated, finished_at=utcnow(),
        ), "record a call's outcome")
        return model_content(payload), execution_id

    def _write(self, operation: Callable[[], None], what: str) -> None:
        try:
            operation()
        except LLMError:
            raise
        except Exception as error:
            logger.exception("Task %s: could not %s", self.task_id, what)
            raise LedgerError(f"ledger: could not {what}: {type(error).__name__}: {error}") from error
