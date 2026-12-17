"""Permission Manager: decides whether a tool call may run (roadmap 3.3).

Every call gets one of three decisions:

* ``allow`` -- run it;
* ``ask``   -- run it only after explicit user approval. Approval gates do
  not exist yet (roadmap 3.4), so until then the executor refuses the call
  with ``APPROVAL_REQUIRED``;
* ``deny``  -- never run it.

The decision is the strictest of:

1. the tool's risk level: ``low`` -> allow; ``medium`` -> configurable
   (default ``ask``); ``high`` -> ``ask`` or ``deny``, **never allow**;
2. per-tool rules (``deny_tools``, ``ask_tools``);
3. per-permission rules (``deny_permissions``, ``ask_permissions``) matched
   against the permissions the tool declares.

Rules can only make the policy stricter: there is no ``allow`` rule, and a
policy that would auto-allow high-risk tools cannot be constructed.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Type-only: tools.executor imports this module, so a runtime import of
    # the tools package here would be circular.
    from settings import Settings
    from tools.spec import RiskLevel, ToolSpec


class Decision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"

    @property
    def strictness(self) -> int:
        return _STRICTNESS[self]


_STRICTNESS = {Decision.ALLOW: 0, Decision.ASK: 1, Decision.DENY: 2}


class PolicyError(ValueError):
    """The policy configuration is invalid (e.g. high risk set to allow)."""


@dataclass(frozen=True)
class PolicyDecision:
    """Outcome for one tool. ``rule`` says which rule decided, for the audit log."""

    decision: Decision
    rule: str


def _names(values: Iterable[str], label: str) -> frozenset[str]:
    if isinstance(values, str):
        raise PolicyError(f"{label} must be a collection of names, not a string.")
    names = frozenset(values)
    if any(not isinstance(name, str) or not name for name in names):
        raise PolicyError(f"{label} must contain non-empty names.")
    return names


@dataclass(frozen=True)
class PermissionPolicy:
    medium_risk: Decision = Decision.ASK
    high_risk: Decision = Decision.ASK
    deny_tools: frozenset[str] = field(default_factory=frozenset)
    ask_tools: frozenset[str] = field(default_factory=frozenset)
    deny_permissions: frozenset[str] = field(default_factory=frozenset)
    ask_permissions: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        for name in ("medium_risk", "high_risk"):
            value = getattr(self, name)
            try:
                object.__setattr__(self, name, Decision(value))
            except ValueError:
                raise PolicyError(f"{name} must be allow, ask or deny, got {value!r}.") from None
        if self.high_risk is Decision.ALLOW:
            raise PolicyError("High-risk tools can never be auto-allowed.")
        for name in ("deny_tools", "ask_tools", "deny_permissions", "ask_permissions"):
            object.__setattr__(self, name, _names(getattr(self, name), name))

    @classmethod
    def from_settings(cls, settings: "Settings") -> "PermissionPolicy":
        return cls(
            medium_risk=Decision(settings.medium_risk_policy),
            high_risk=Decision(settings.high_risk_policy),
            deny_tools=frozenset(settings.deny_tools),
            ask_tools=frozenset(settings.ask_tools),
            deny_permissions=frozenset(settings.deny_permissions),
            ask_permissions=frozenset(settings.ask_permissions),
        )

    def risk_decision(self, risk: "RiskLevel | str") -> Decision:
        level = getattr(risk, "value", risk)
        decisions = {"low": Decision.ALLOW, "medium": self.medium_risk, "high": self.high_risk}
        if level not in decisions:
            # Unknown levels are treated as the strictest configured level.
            return Decision.DENY
        return decisions[level]

    def describe(self) -> dict[str, Any]:
        return {
            "low_risk": Decision.ALLOW.value,
            "medium_risk": self.medium_risk.value,
            "high_risk": self.high_risk.value,
            "deny_tools": sorted(self.deny_tools),
            "ask_tools": sorted(self.ask_tools),
            "deny_permissions": sorted(self.deny_permissions),
            "ask_permissions": sorted(self.ask_permissions),
        }


class PermissionManager:
    """Applies a ``PermissionPolicy`` to tool declarations."""

    def __init__(self, policy: PermissionPolicy | None = None) -> None:
        self.policy = policy or PermissionPolicy()

    @classmethod
    def from_settings(cls) -> "PermissionManager":
        from settings import get_settings

        return cls(PermissionPolicy.from_settings(get_settings()))

    def decide(self, spec: ToolSpec) -> PolicyDecision:
        policy = self.policy
        candidates = [PolicyDecision(policy.risk_decision(spec.risk_level), f"risk:{spec.risk_level.value}")]

        if spec.name in policy.deny_tools:
            candidates.append(PolicyDecision(Decision.DENY, f"tool:{spec.name}"))
        elif spec.name in policy.ask_tools:
            candidates.append(PolicyDecision(Decision.ASK, f"tool:{spec.name}"))

        for permission in sorted(spec.permissions):
            if permission in policy.deny_permissions:
                candidates.append(PolicyDecision(Decision.DENY, f"permission:{permission}"))
            elif permission in policy.ask_permissions:
                candidates.append(PolicyDecision(Decision.ASK, f"permission:{permission}"))

        # Strictest wins; on a tie the first (risk, then tool, then permission) is reported.
        return max(candidates, key=lambda candidate: candidate.decision.strictness)

    def unknown_rule_targets(
        self, tool_names: Iterable[str], permissions: Iterable[str]
    ) -> list[str]:
        """Rule entries that match no registered tool or declared permission."""

        tools, perms = set(tool_names), set(permissions)
        policy = self.policy
        unknown = [f"tool:{name}" for name in sorted(policy.deny_tools | policy.ask_tools) if name not in tools]
        unknown += [
            f"permission:{name}"
            for name in sorted(policy.deny_permissions | policy.ask_permissions)
            if name not in perms
        ]
        return unknown
