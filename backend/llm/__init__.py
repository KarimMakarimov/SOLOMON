"""LLM Gateway (roadmap 4.4, TD-13, TD-15): the one way to the model server.

``errors`` holds the typed error codes shown to the API and the app;
``gateway`` limits concurrent model turns and classifies failures.
"""

from llm.errors import ErrorCode, LLMError, classify
from llm.gateway import LLMGateway, Reservation

__all__ = ["ErrorCode", "LLMError", "LLMGateway", "Reservation", "classify"]
