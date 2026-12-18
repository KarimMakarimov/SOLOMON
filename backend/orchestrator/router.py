"""Agent Router (roadmap 5.3): which agents work on a task, and with which tools.

Deterministic, no model call. Input is the planner's outcome; output is a
``Routing`` that the Context Manager applies before the first model turn: the
tools the model is shown, and the only tools the task may execute.

Rules, in order:
- ``direct`` and ``clarify`` → the tool-less answering agent, no tools.
- ``unplanned`` (planner off or failed) → every agent, the union of their
  tools: the old behaviour, but never a tool that no agent was granted.
- ``plan`` → every tool step needs an agent that was granted its tool; if one
  agent covers all of them it does the whole task (no delegation). Otherwise
  the steps go, in order, to as few agents as possible: the current agent
  keeps the next step whenever it can, and a switch goes to the agent that
  covers the longest run of the following steps. Steps without a tool stay
  with the agent before them.
- A tool step no agent may run, a denied tool, or a context budget below an
  agent's requirement rejects the task, with the reason.

Coordination is sequential: the agents share one loop, one model slot and
one execution ledger, and hand results to each other only through recorded
tool results. Parallel agents are not supported (``max_parallel`` is 1).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterable

from .agents import AgentDefinition, AgentRegistry
from .plan import PlanBody


@dataclass(frozen=True)
class Assignment:
    agent_id: str
    steps: tuple[str, ...] = ()


@dataclass(frozen=True)
class Routing:
    outcome: str  # single | workflow | direct | unplanned | rejected
    assignments: tuple[Assignment, ...] = ()
    tools: tuple[str, ...] = ()
    reason: str = ""
    step_agents: dict[str, str] = field(default_factory=dict)
    tool_agents: dict[str, str] = field(default_factory=dict)  # which agent a tool call belongs to

    @property
    def rejected(self) -> bool:
        return self.outcome == "rejected"

    @property
    def agent_ids(self) -> list[str]:
        seen: list[str] = []
        for assignment in self.assignments:
            if assignment.agent_id not in seen:
                seen.append(assignment.agent_id)
        return seen

    @property
    def selected_agent(self) -> str | None:
        """One label for the task: the agent, or the agents joined with '+'."""

        return "+".join(self.agent_ids) or None

    def to_json(self) -> dict[str, Any]:
        return {"outcome": self.outcome, "agents": self.agent_ids,
                "assignments": [{"agent_id": a.agent_id, "steps": list(a.steps)} for a in self.assignments],
                "tools": list(self.tools), "tool_agents": dict(self.tool_agents), "reason": self.reason}


def _rejected(reason: str) -> Routing:
    return Routing("rejected", reason=reason)


def route(mode: str, plan: PlanBody | None, registry: AgentRegistry, *, denied: Iterable[str] = (),
          usable_tokens: int | None = None) -> Routing:
    denied = set(denied)
    if mode in ("direct", "clarify"):
        agent = registry.answerer()
        return _checked(Routing("direct", (Assignment(agent.id),)), [agent], usable_tokens)
    if mode != "plan" or plan is None:
        agents = [agent for agent in registry.all() if agent.allowed_tools]
        tools = _tools(agents, denied)
        if not agents:
            agents = [registry.answerer()]
        return _checked(Routing("unplanned", tuple(Assignment(a.id) for a in agents), tools), agents, usable_tokens)

    steps = list(plan.steps)
    candidates: dict[str, list[AgentDefinition]] = {}
    for step in steps:
        if step.tool is None:
            continue
        if step.tool in denied:
            return _rejected(f"step {step.id} needs {step.tool}, which the security policy denies")
        found = registry.for_tool(step.tool)
        if not found:
            return _rejected(f"step {step.id} needs {step.tool}, which no registered agent may use")
        candidates[step.id] = found

    tool_steps = [step for step in steps if step.tool is not None]
    if not tool_steps:
        agent = registry.answerer()
        return _checked(Routing("direct", (Assignment(agent.id, tuple(s.id for s in steps)),)), [agent],
                        usable_tokens)

    covering = [agent for agent in registry.all() if all(agent in candidates[s.id] for s in tool_steps)]
    if covering:
        agent = min(covering, key=_preference)
        routing = Routing("single", (Assignment(agent.id, tuple(s.id for s in steps)),),
                          _tools([agent], denied), step_agents={s.id: agent.id for s in steps})
        return _checked(routing, [agent], usable_tokens)

    owner: dict[str, str] = {}
    current: AgentDefinition | None = None
    for index, step in enumerate(steps):
        if step.tool is None:
            continue
        if current is None or current not in candidates[step.id]:
            following = [s for s in steps[index:] if s.tool is not None]

            def run_length(agent: AgentDefinition) -> int:
                length = 0
                for later in following:
                    if agent not in candidates[later.id]:
                        break
                    length += 1
                return length

            current = min(candidates[step.id], key=lambda agent: (-run_length(agent), *_preference(agent)))
        owner[step.id] = current.id
    # Steps without a tool stay with the agent before them (the first agent for leading ones).
    last = owner[tool_steps[0].id]
    for step in steps:
        last = owner.setdefault(step.id, last)

    assignments: list[Assignment] = []
    for step in steps:
        if assignments and assignments[-1].agent_id == owner[step.id]:
            assignments[-1] = Assignment(owner[step.id], (*assignments[-1].steps, step.id))
        else:
            assignments.append(Assignment(owner[step.id], (step.id,)))
    agents = [registry.get(agent_id) for agent_id in dict.fromkeys(owner[s.id] for s in steps)]
    routing = Routing("workflow", tuple(assignments), _tools(agents, denied), step_agents=owner)
    return _checked(routing, agents, usable_tokens)


def _preference(agent: AgentDefinition) -> tuple[int, str]:
    """Fewest tools first (least access), then by id for a stable choice."""

    return len(agent.allowed_tools), agent.id


def _tools(agents: Iterable[AgentDefinition], denied: set[str]) -> tuple[str, ...]:
    """The selected agents' tools. A denied tool stays out only when a plan step would need it
    (then the task is rejected): permission checks are the Security Manager's, at execution."""

    names: list[str] = []
    for agent in agents:
        for tool in agent.allowed_tools:
            if tool not in names:
                names.append(tool)
    return tuple(names)


def _checked(routing: Routing, agents: list[AgentDefinition], usable_tokens: int | None) -> Routing:
    owners: dict[str, str] = {}
    for agent in agents:
        for tool in agent.allowed_tools:
            if tool in routing.tools:
                owners.setdefault(tool, agent.id)
    routing = replace(routing, tool_agents=owners)
    if usable_tokens is not None:
        for agent in agents:
            if agent.context.min_context_tokens > usable_tokens:
                return _rejected(f"agent {agent.id} needs {agent.context.min_context_tokens} tokens of context; "
                                 f"the model offers {usable_tokens}")
    return routing
