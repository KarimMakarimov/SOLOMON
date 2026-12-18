"""Typed events produced by the agent loop.

The loop yields these in order; adapters turn them into an HTTP response
(``generate_reply``) or Server-Sent Events (``stream_model_response``).
Rounds are numbered from 1.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Union


@dataclass(frozen=True)
class RoundStarted:
    """A model turn is about to be requested."""

    round: int


@dataclass(frozen=True)
class TextDelta:
    """Assistant text that belongs to the final answer."""

    text: str
    round: int


@dataclass(frozen=True)
class ToolStarted:
    """A tool call is about to run. ``arguments`` is the raw model string."""

    call_id: str
    name: str
    arguments: str
    round: int


@dataclass(frozen=True)
class ApprovalRequested:
    """The call needs the user's approval; the loop waits after this event."""

    approval_id: str
    call_id: str
    name: str
    risk_level: str
    reason: str
    arguments_preview: str
    expires_in_s: int
    round: int


@dataclass(frozen=True)
class ApprovalResolved:
    """The approval wait ended: approved, denied, expired or cancelled."""

    approval_id: str
    call_id: str
    name: str
    status: str
    round: int


@dataclass(frozen=True)
class ToolFinished:
    """A tool call finished. ``content`` is the JSON string sent to the model:
    ``{"ok": true, "result": ...}`` or ``{"ok": false, "error": "..."}``."""

    call_id: str
    name: str
    content: str
    round: int

    def payload(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.content)
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, dict):
            return {"ok": False, "error": "Tool returned an invalid result."}
        return payload


@dataclass(frozen=True)
class ModelRetrying:
    """A model turn failed before any output; it is repeated after ``delay_s`` (roadmap 5.7)."""

    round: int
    attempt: int
    delay_s: float
    code: str


@dataclass(frozen=True)
class ModelWaiting:
    """The model is busy with another request; this turn waits for a slot (roadmap 4.4)."""

    round: int


@dataclass(frozen=True)
class RoundFinished:
    """All tool calls of a round ran; the next model turn follows."""

    round: int


@dataclass(frozen=True)
class ContextCompacted:
    """The context was compacted at a round boundary and handed off (roadmap 5.1).

    The task continues in a new logical context built from a validated
    checkpoint; ``prompt_tokens`` is the new context's exact size.
    """

    round: int
    checkpoint_id: str
    sequence: int
    tokens_before: int
    prompt_tokens: int


@dataclass(frozen=True)
class AgentFinished:
    """The final answer: every ``TextDelta`` of the run, joined."""

    text: str
    hit_round_limit: bool = False


AgentEvent = Union[
    RoundStarted,
    ModelRetrying,
    ModelWaiting,
    TextDelta,
    ToolStarted,
    ApprovalRequested,
    ApprovalResolved,
    ToolFinished,
    RoundFinished,
    ContextCompacted,
    AgentFinished,
]
