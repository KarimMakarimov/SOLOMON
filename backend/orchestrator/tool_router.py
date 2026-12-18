"""Tool Router (roadmap 5.4): which tool, by which mechanism, does a piece of work.

Two jobs, both deterministic and both separate from permission checking:

1. **Selection.** Among the tools that do the same work (the same
   ``capability``), prefer the earliest mechanism in the master prompt's
   order: an existing native tool, then an official application API, an
   official SDK, an application's scripting interface, a CLI, the browser
   DOM / accessibility tree, and GUI automation last. A validated plan's
   step is moved to a better tool when one exists (recorded as a decision);
   ``select`` answers the same question for a capability on its own.
2. **Dispatch.** Every tool call of a task goes through ``check_call`` before
   the executor: the tool must be one the task's agents were given (5.3).
   The executor then runs the fixed pipeline — schema validation, security
   authorization (policy, approval), the handler, output checks — so no
   action runs without both.

The router never reads the permission policy to decide what is allowed; it
only avoids choosing a tool the policy already denies outright, so a plan is
not moved onto a tool that cannot run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from tools.spec import MECHANISM_ORDER, RiskLevel, ToolSpec

from .plan import PlanBody

RISK_RANK = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}
MECHANISM_RANK = {mechanism: rank for rank, mechanism in enumerate(MECHANISM_ORDER)}


@dataclass(frozen=True)
class ToolChoice:
    tool: str
    mechanism: str
    capability: str
    alternatives: tuple[str, ...] = ()  # same capability, less preferred, in order

    def to_json(self) -> dict[str, Any]:
        return {"tool": self.tool, "mechanism": self.mechanism, "capability": self.capability,
                "alternatives": list(self.alternatives)}


@dataclass(frozen=True)
class CallCheck:
    allowed: bool
    tool: str
    mechanism: str | None = None
    reason: str = ""


class ToolRouter:
    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        self._specs = {spec.name: spec for spec in specs}

    def spec(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    @staticmethod
    def _order(spec: ToolSpec) -> tuple[int, int, str]:
        """Preferred mechanism first, then lower risk, then name (stable)."""

        return MECHANISM_RANK[spec.mechanism], RISK_RANK[spec.risk_level], spec.name

    def candidates(self, capability: str, *, allowed: Iterable[str] | None = None,
                   denied: Iterable[str] = ()) -> list[ToolSpec]:
        allowed = None if allowed is None else set(allowed)
        denied = set(denied)
        found = [spec for spec in self._specs.values() if spec.capability == capability
                 and spec.name not in denied and (allowed is None or spec.name in allowed)]
        return sorted(found, key=self._order)

    def select(self, capability: str, *, allowed: Iterable[str] | None = None,
               denied: Iterable[str] = ()) -> ToolChoice | None:
        ranked = self.candidates(capability, allowed=allowed, denied=denied)
        if not ranked:
            return None
        best = ranked[0]
        return ToolChoice(best.name, best.mechanism.value, capability, tuple(spec.name for spec in ranked[1:]))

    def refine(self, plan: PlanBody, *, denied: Iterable[str] = ()) -> tuple[PlanBody, list[dict[str, Any]]]:
        """The plan with each tool step on the preferred tool for its capability, and the decisions.

        Only a tool with exactly the same capability can replace the planned
        one, so the step's arguments and the plan's validation still hold.
        """

        denied = set(denied)
        decisions: list[dict[str, Any]] = []
        steps = []
        for step in plan.steps:
            spec = self._specs.get(step.tool) if step.tool else None
            if spec is None:
                steps.append(step)
                continue
            choice = self.select(spec.capability, denied=denied)
            if choice is not None and choice.tool != spec.name and \
                    MECHANISM_RANK[self._specs[choice.tool].mechanism] < MECHANISM_RANK[spec.mechanism]:
                decisions.append({"step": step.id, "planned": spec.name, "planned_mechanism": spec.mechanism.value,
                                  "chosen": choice.tool, "mechanism": choice.mechanism,
                                  "reason": "same capability through a preferred mechanism"})
                steps.append(step.model_copy(update={"tool": choice.tool}))
            else:
                decisions.append({"step": step.id, "planned": spec.name, "chosen": spec.name,
                                  "mechanism": spec.mechanism.value, "reason": "preferred mechanism"})
                steps.append(step)
        return plan.model_copy(update={"steps": steps}), decisions

    def check_call(self, name: Any, routed_tools: Iterable[str] | None) -> CallCheck:
        """Dispatch check for one call; unknown names go on to the executor (UNKNOWN_TOOL)."""

        spec = self._specs.get(name) if isinstance(name, str) else None
        if spec is None:
            return CallCheck(True, str(name))
        if routed_tools is not None and name not in set(routed_tools):
            return CallCheck(False, name, spec.mechanism.value, "not given to this task's agents")
        return CallCheck(True, name, spec.mechanism.value)
