"""Tool declarations and structured execution results."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from pydantic import BaseModel


TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CAPABILITY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")


class RiskLevel(str, Enum):
    """Risk classification from the SOLOMON security policy.

    LOW    - calculations, reading authorised data, creating new files in
             managed output storage.
    MEDIUM - network requests, bulk processing, configuration changes,
             package installation.
    HIGH   - deleting or overwriting user data, shell execution, secrets,
             source-code modification, publishing user data. Always needs
             explicit user approval.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Mechanism(str, Enum):
    """How a tool acts on the world (roadmap 5.4), in the master prompt's order of preference.

    NATIVE          - SOLOMON's own in-process code or a file-format library
                      (the "existing registered tool" of the order).
    APPLICATION_API - an application's official API (HTTP, D-Bus, COM, …).
    SDK             - an application's official SDK.
    SCRIPTING       - an application's scripting interface (macros, UNO, AppleScript).
    CLI             - a command-line program started as a separate process.
    BROWSER         - a web page through its DOM or accessibility tree.
    GUI             - mouse and keyboard automation of a desktop application.
    """

    NATIVE = "native"
    APPLICATION_API = "application_api"
    SDK = "sdk"
    SCRIPTING = "scripting"
    CLI = "cli"
    BROWSER = "browser"
    GUI = "gui"


MECHANISM_ORDER: tuple[Mechanism, ...] = tuple(Mechanism)
# Driving a browser or a desktop application can reach anything the user can:
# such tools may never be classified as low risk.
UI_MECHANISMS = frozenset({Mechanism.BROWSER, Mechanism.GUI})


class ToolErrorCode(str, Enum):
    UNKNOWN_TOOL = "UNKNOWN_TOOL"
    INVALID_REQUEST = "INVALID_REQUEST"
    INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    APPROVAL_DENIED = "APPROVAL_DENIED"
    APPROVAL_TIMEOUT = "APPROVAL_TIMEOUT"
    TIMEOUT = "TIMEOUT"
    TOOL_ERROR = "TOOL_ERROR"
    INVALID_OUTPUT = "INVALID_OUTPUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"  # refused before running (roadmap 5.6)
    APPLICATION_UNAVAILABLE = "APPLICATION_UNAVAILABLE"  # the application a tool drives is not there (5.7)
    NETWORK_ERROR = "NETWORK_ERROR"  # a network call of the tool failed (5.7)


class ToolUnavailable(Exception):
    """Raised by a handler when its application (or, with ``network=True``, the network) is unavailable.

    Error recovery (5.7) repeats such a call after a short wait, but only for
    idempotent tools.
    """

    def __init__(self, message: str, *, network: bool = False) -> None:
        super().__init__(message)
        self.code = ToolErrorCode.NETWORK_ERROR if network else ToolErrorCode.APPLICATION_UNAVAILABLE


ToolHandler = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class ToolSpec:
    """Declaration of one tool the model may call.

    ``input_schema`` is a JSON Schema (draft 2020-12) object schema. It is sent
    to the model and enforced by the executor before the handler runs.
    ``timeout_s`` is the execution budget enforced by the executor; it
    includes time spent waiting for a free worker.
    ``idempotent`` (roadmap 5.1) says that running the same call twice has the
    same effect as running it once (pure calculations, reads). It defaults to
    ``False``: the execution ledger never repeats such a call whose outcome is
    unknown, and returns the recorded result of a completed identical call.
    ``capability`` (roadmap 5.2) is the kind of work the tool does, e.g.
    ``calculation`` or ``spreadsheet.create``; the planner derives a task's
    required capabilities from it, and the agent registry (5.3) matches it.
    ``produces`` names result fields that later calls can use as arguments
    (``create_excel_workbook`` produces ``workbook_id``); the plan validator
    refuses a step that needs an id nothing provides.
    ``mechanism`` (roadmap 5.4) is how the tool acts; the Tool Router prefers
    the earliest mechanism in :data:`MECHANISM_ORDER` among tools that do the
    same work. ``evidence_fields`` (roadmap 5.9) are the result fields that
    carry the tool's answer, which the verifier looks for in artifacts.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    risk_level: RiskLevel
    permissions: frozenset[str] = field(default_factory=frozenset)
    timeout_s: float = 30.0
    idempotent: bool = False
    capability: str = "general"
    produces: frozenset[str] = field(default_factory=frozenset)
    mechanism: Mechanism = Mechanism.NATIVE
    # Roadmap 5.9: result fields that are the tool's answer. The verifier checks
    # that a workbook built in the same task carries these values.
    evidence_fields: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not TOOL_NAME_PATTERN.fullmatch(self.name):
            raise ValueError(f"Invalid tool name: {self.name!r}")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError(f"Tool {self.name!r} needs a description.")
        if not isinstance(self.input_schema, dict) or self.input_schema.get("type") != "object":
            raise ValueError(f"Tool {self.name!r} input_schema must be an object schema.")
        if not callable(self.handler):
            raise ValueError(f"Tool {self.name!r} handler must be callable.")
        if not isinstance(self.risk_level, RiskLevel):
            raise ValueError(f"Tool {self.name!r} must declare a RiskLevel.")
        if not isinstance(self.timeout_s, (int, float)) or self.timeout_s <= 0:
            raise ValueError(f"Tool {self.name!r} timeout_s must be positive.")
        if not isinstance(self.idempotent, bool):
            raise ValueError(f"Tool {self.name!r} idempotent must be a bool.")
        if not isinstance(self.capability, str) or not CAPABILITY_PATTERN.fullmatch(self.capability):
            raise ValueError(f"Tool {self.name!r} capability must match {CAPABILITY_PATTERN.pattern}.")
        if not isinstance(self.mechanism, Mechanism):
            raise ValueError(f"Tool {self.name!r} must declare a Mechanism.")
        if self.mechanism in UI_MECHANISMS and self.risk_level is RiskLevel.LOW:
            raise ValueError(f"Tool {self.name!r} uses {self.mechanism.value} automation and cannot be low risk.")
        # Normalise permissions so callers may pass any iterable of strings.
        object.__setattr__(self, "permissions", frozenset(self.permissions))
        object.__setattr__(self, "produces", frozenset(self.produces))

    def to_openai_schema(self) -> dict[str, Any]:
        """Return the OpenAI-compatible function declaration for the model."""

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


class ToolError(BaseModel):
    code: ToolErrorCode
    message: str


class ToolResult(BaseModel):
    """Structured outcome of one tool call."""

    ok: bool
    tool: str
    call_id: str
    result: Any = None
    error: ToolError | None = None
    duration_ms: int = 0

    def to_model_payload(self) -> dict[str, Any]:
        """Payload returned to the model and the UI.

        The shape is kept identical to the pre-registry executor:
        ``{"ok": true, "result": ...}`` or ``{"ok": false, "error": "..."}``.
        """

        if self.ok:
            return {"ok": True, "result": self.result}
        message = self.error.message if self.error else "Tool execution failed."
        return {"ok": False, "error": message}

    def to_model_json(self) -> str:
        return json.dumps(self.to_model_payload(), ensure_ascii=False)
