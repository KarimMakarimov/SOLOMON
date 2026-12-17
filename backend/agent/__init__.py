"""Agent core: one tool-calling loop that yields typed events.

``api.generate_reply`` and ``api.stream_model_response`` are thin adapters
over ``run_agent``.
"""

from .events import (
    AgentEvent,
    AgentFinished,
    RoundFinished,
    RoundStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
)
from .loop import ROUND_LIMIT_REPLY, TOOL_LIMIT_ERROR, EmptyModelResponse, run_agent
from .model import ChatModel, ModelSettings, ModelToolCall

__all__ = [
    "AgentEvent",
    "AgentFinished",
    "ChatModel",
    "EmptyModelResponse",
    "ModelSettings",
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
