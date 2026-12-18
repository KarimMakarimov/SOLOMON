"""Request bodies of the HTTP API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class MessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    document_ids: list[str] = Field(default_factory=list, max_length=5)


class RenameChatRequest(BaseModel):
    title: str = Field(min_length=1, max_length=80)


class HistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=20000)


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "deny"]


class TemporaryChatRequest(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    history: list[HistoryMessage] = Field(default_factory=list, max_length=20)
    document_ids: list[str] = Field(default_factory=list, max_length=5)
