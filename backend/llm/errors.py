"""Typed model errors (roadmap 4.4, TD-15; owner decision: the target set).

Every failure of a model call becomes one :class:`LLMError` with a code the
API maps to an HTTP status and the app to a message. ``retryable`` tells the
app whether to offer "Retry".
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    MODEL_BUSY = "MODEL_BUSY"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    CONTEXT_OVERFLOW = "CONTEXT_OVERFLOW"
    # Context Manager (roadmap 5.1): the task state could not be saved or restored.
    CONTEXT_CHECKPOINT_FAILED = "CONTEXT_CHECKPOINT_FAILED"
    CONTEXT_RESTORE_FAILED = "CONTEXT_RESTORE_FAILED"
    MODEL_ERROR = "MODEL_ERROR"
    # Agent Router (roadmap 5.3): no registered agent may do what the task needs.
    UNSUPPORTED_TASK = "UNSUPPORTED_TASK"
    # Task State Manager (roadmap 5.5): the user cancelled the task.
    TASK_CANCELLED = "TASK_CANCELLED"
    # Execution budgets (roadmap 5.6): a task used up one of its budgets.
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


HTTP_STATUS = {
    ErrorCode.MODEL_UNAVAILABLE: 503,
    ErrorCode.MODEL_BUSY: 503,
    ErrorCode.MODEL_TIMEOUT: 504,
    ErrorCode.CONTEXT_OVERFLOW: 413,
    ErrorCode.CONTEXT_CHECKPOINT_FAILED: 500,
    ErrorCode.CONTEXT_RESTORE_FAILED: 500,
    ErrorCode.MODEL_ERROR: 502,
    ErrorCode.UNSUPPORTED_TASK: 422,
    ErrorCode.TASK_CANCELLED: 409,
    ErrorCode.BUDGET_EXCEEDED: 422,
    ErrorCode.INTERNAL_ERROR: 500,
}

RETRYABLE = {ErrorCode.MODEL_UNAVAILABLE, ErrorCode.MODEL_BUSY, ErrorCode.MODEL_TIMEOUT, ErrorCode.MODEL_ERROR}

MESSAGES = {
    ErrorCode.MODEL_UNAVAILABLE: "The local model is not available right now; it may be starting or restarting. "
                                 "Try again in a minute.",
    ErrorCode.MODEL_BUSY: "The model is busy with another request. Try again shortly.",
    ErrorCode.MODEL_TIMEOUT: "The model took too long to answer.",
    ErrorCode.CONTEXT_OVERFLOW: "The conversation and selected documents are too long for the model. "
                                "Start a new chat or select fewer documents.",
    ErrorCode.CONTEXT_CHECKPOINT_FAILED: "SOLOMON could not save the task's progress, so it stopped the task "
                                         "instead of continuing without it. Completed steps are kept.",
    ErrorCode.CONTEXT_RESTORE_FAILED: "SOLOMON could not restore the task's progress after compacting the "
                                      "context, so it stopped the task. Completed steps are kept.",
    ErrorCode.MODEL_ERROR: "The model could not produce an answer.",
    ErrorCode.UNSUPPORTED_TASK: "SOLOMON has no agent that may do what this task needs.",
    ErrorCode.TASK_CANCELLED: "The task was cancelled. Completed steps are kept.",
    ErrorCode.BUDGET_EXCEEDED: "The task used up its execution budget and was stopped. Completed steps are kept.",
    ErrorCode.INTERNAL_ERROR: "Something went wrong while preparing the answer.",
}

# Retry-After (seconds) for retryable codes in HTTP responses.
RETRY_AFTER_S = {ErrorCode.MODEL_UNAVAILABLE: 30, ErrorCode.MODEL_BUSY: 10}


@dataclass
class LLMError(Exception):
    code: ErrorCode
    message: str = ""
    cause: str = ""  # internal detail for the log; never sent to the client

    def __post_init__(self) -> None:
        self.message = self.message or MESSAGES[self.code]
        super().__init__(self.message)

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE

    @property
    def http_status(self) -> int:
        return HTTP_STATUS[self.code]

    def body(self) -> dict[str, Any]:
        return {"code": self.code.value, "message": self.message, "retryable": self.retryable}


_CONTEXT_WORDS = ("context", "n_ctx", "too many tokens", "exceeds", "exceed the")


def overflow_details(error: BaseException) -> dict[str, int] | None:
    """``{"n_prompt_tokens", "n_ctx"}`` of llama-server's ``exceed_context_size_error``.

    llama-server answers an oversized prompt with HTTP 400 and
    ``{"error": {"type": "exceed_context_size_error", "n_prompt_tokens": N, "n_ctx": M, ...}}``
    (verified with build b13326, 2026-12-18). ``None`` for anything else.
    """

    body = getattr(error, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    if not isinstance(body, dict) or body.get("type") != "exceed_context_size_error":
        return None
    prompt, n_ctx = body.get("n_prompt_tokens"), body.get("n_ctx")
    if not isinstance(prompt, int) or not isinstance(n_ctx, int):
        return None
    return {"n_prompt_tokens": prompt, "n_ctx": n_ctx}


def classify(error: BaseException) -> LLMError:
    """Map an exception from the OpenAI client or its HTTP stream to a code."""

    if isinstance(error, LLMError):
        return error

    import openai

    try:  # the OpenAI SDK in use is built on httpx2; older ones on httpx
        import httpx2 as httpx
    except ImportError:  # pragma: no cover
        import httpx

    cause = f"{type(error).__name__}: {error}"
    if isinstance(error, (openai.APITimeoutError, httpx.TimeoutException)):
        return LLMError(ErrorCode.MODEL_TIMEOUT, cause=cause)
    if isinstance(error, (openai.APIConnectionError, httpx.TransportError)):
        # Refused, reset, or the server died in the middle of a stream.
        return LLMError(ErrorCode.MODEL_UNAVAILABLE, cause=cause)
    if isinstance(error, openai.APIStatusError):
        text = str(error).lower()
        if error.status_code == 503:  # llama-server: "Loading model"
            return LLMError(ErrorCode.MODEL_UNAVAILABLE, cause=cause)
        details = overflow_details(error)
        if details is not None:
            return LLMError(ErrorCode.CONTEXT_OVERFLOW,
                            cause=f"model server: prompt {details['n_prompt_tokens']} tokens > n_ctx {details['n_ctx']}")
        # Older servers or proxies: no structured body; fall back to the wording.
        if error.status_code in (400, 413) and any(word in text for word in _CONTEXT_WORDS):
            return LLMError(ErrorCode.CONTEXT_OVERFLOW, cause=cause)
        return LLMError(ErrorCode.MODEL_ERROR, cause=cause)
    return LLMError(ErrorCode.INTERNAL_ERROR, cause=cause)
