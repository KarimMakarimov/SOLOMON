"""Agent core: one tool-calling loop that yields typed events.

``api.generate_reply`` and ``api.stream_model_response`` are thin adapters
over ``run_agent``.
"""

from .events import (
    AgentEvent,
    AgentFinished,
    ApprovalRequested,
    ApprovalResolved,
    ModelWaiting,
    RoundFinished,
    RoundStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
)
from .loop import ROUND_LIMIT_REPLY, TOOL_LIMIT_ERROR, ApprovalBroker, EmptyModelResponse, run_agent
from .model import ChatModel, ModelSettings, ModelToolCall

__all__ = [
    "AgentEvent",
    "AgentFinished",
    "ApprovalBroker",
    "ApprovalRequested",
    "ApprovalResolved",
    "ChatModel",
    "EmptyModelResponse",
    "ModelSettings",
    "ModelWaiting",
    "ModelToolCall",
    "ROUND_LIMIT_REPLY",
    "RoundFinished",
    "RoundStarted",
    "TOOL_LIMIT_ERROR",
    "TextDelta",
    "ToolFinished",
    "ToolStarted",
    "run_agent",
]
