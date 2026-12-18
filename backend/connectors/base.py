"""Application connector framework (roadmap 6.8, master prompt §6.4).

A connector describes one external application completely, so that SOLOMON
can offer, run, check and explain it the same way for every application:

- **identity**: id, display name, the application and its detected version;
- **capabilities** it provides (matched by agents and the planner);
- **operations**, each with an input and an output JSON Schema, a risk level,
  permissions, whether it is idempotent, its time budget;
- **authentication**: what it needs (``none`` for local applications), and
  how credentials are kept away from the model (they never are arguments);
- **execution method**: a :class:`tools.spec.Mechanism` (API, SDK, scripting,
  CLI, browser, GUI), preferred in the master prompt's order;
- **failure handling**: which failures are retried, which are explained;
- **verification**: how a result is checked after the operation.

:meth:`Connector.tool_specs` turns the operations into ordinary
:class:`ToolSpec` objects, so connectors go through the same executor,
permission manager, approvals, audit log, ledger and budgets as every tool.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from tools.spec import Mechanism, RiskLevel, ToolSpec


@dataclass(frozen=True)
class Operation:
    name: str  # becomes the tool name
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    capability: str
    risk_level: RiskLevel = RiskLevel.LOW
    permissions: frozenset[str] = frozenset()
    idempotent: bool = False
    timeout_s: float = 120.0
    produces: frozenset[str] = frozenset()
    evidence_fields: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Authentication:
    kind: str = "none"  # none | os_user | token_file | oauth
    detail: str = "Runs locally as the user; no credentials."
    # Credentials, when a connector needs them, are read by the connector from a
    # file or the OS keyring. They are never tool arguments and never reach the model.


@dataclass(frozen=True)
class FailureHandling:
    retried: tuple[str, ...] = ()  # failure classes that may be retried (only for idempotent operations)
    explained: tuple[str, ...] = ()  # failures returned to the model as an explanation
    notes: str = ""


@dataclass
class Connector:
    id: str
    name: str
    application: str
    mechanism: Mechanism
    capabilities: tuple[str, ...]
    operations: tuple[Operation, ...]
    verification: str
    authentication: Authentication = field(default_factory=Authentication)
    failures: FailureHandling = field(default_factory=FailureHandling)
    version: str | None = None  # detected; None while the application is not available
    unavailable_reason: str = ""

    @property
    def available(self) -> bool:
        return self.version is not None

    def tool_specs(self) -> list[ToolSpec]:
        return [ToolSpec(name=op.name, description=op.description, input_schema=op.input_schema,
                         handler=op.handler, risk_level=op.risk_level, permissions=op.permissions,
                         timeout_s=op.timeout_s, idempotent=op.idempotent, capability=op.capability,
                         produces=op.produces, mechanism=self.mechanism, evidence_fields=op.evidence_fields)
                for op in self.operations]

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "application": self.application, "version": self.version,
            "available": self.available, "unavailable_reason": self.unavailable_reason,
            "mechanism": self.mechanism.value, "capabilities": list(self.capabilities),
            "authentication": vars(self.authentication).copy(),
            "failure_handling": {"retried": list(self.failures.retried), "explained": list(self.failures.explained),
                                 "notes": self.failures.notes},
            "verification": self.verification,
            "operations": [{"name": op.name, "description": op.description, "capability": op.capability,
                            "risk_level": op.risk_level.value, "permissions": sorted(op.permissions),
                            "idempotent": op.idempotent, "timeout_s": op.timeout_s,
                            "input_schema": op.input_schema, "output_schema": op.output_schema}
                           for op in self.operations],
        }


class ConnectorRegistry:
    """Connectors known to SOLOMON; only available ones contribute tools."""

    def __init__(self, connectors: list[Connector]) -> None:
        ids = [c.id for c in connectors]
        if len(set(ids)) != len(ids):
            raise ValueError("A connector id is registered twice.")
        names = [op.name for c in connectors for op in c.operations]
        if len(set(names)) != len(names):
            raise ValueError("An operation name is used by two connectors.")
        self.connectors = connectors

    def tool_specs(self) -> list[ToolSpec]:
        return [spec for c in self.connectors if c.available for spec in c.tool_specs()]

    def describe(self) -> list[dict[str, Any]]:
        return [c.describe() for c in self.connectors]
