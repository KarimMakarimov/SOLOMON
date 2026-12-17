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
    MODEL_ERROR = "MODEL_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


HTTP_STATUS = {
    ErrorCode.MODEL_UNAVAILABLE: 503,
    ErrorCode.MODEL_BUSY: 503,
    ErrorCode.MODEL_TIMEOUT: 504,
    ErrorCode.CONTEXT_OVERFLOW: 413,
    ErrorCode.MODEL_ERROR: 502,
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
    ErrorCode.MODEL_ERROR: "The model could not produce an answer.",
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
        if error.status_code in (400, 413) and any(word in text for word in _CONTEXT_WORDS):
            return LLMError(ErrorCode.CONTEXT_OVERFLOW, cause=cause)
        return LLMError(ErrorCode.MODEL_ERROR, cause=cause)
    return LLMError(ErrorCode.INTERNAL_ERROR, cause=cause)
