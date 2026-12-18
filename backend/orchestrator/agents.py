"""Agent definitions and the Agent Registry (roadmap 5.3).

An agent is a declared role: what it can do (capabilities, task types), what
it may use (an explicit tool list), what it needs (context, permissions,
resources) and how its work is checked (verification procedures). Agents
are data, not separate programs: every agent runs in the shared agent loop on
the shared primary model through the LLM Gateway (master prompt: no
independent model instances by default).

Registration grants nothing by itself. The registry is checked once, at
start-up, against the tool registry: an agent may list only registered
tools, every tool's capability must be one the agent declares, and no tool
may be riskier than the agent's permission ceiling. A task is then offered
only the tools of the agents the router selected for it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from tools.spec import RiskLevel, ToolSpec

logger = logging.getLogger(__name__)

AGENT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
ANSWER = "answer"
PRIMARY_MODEL = "primary"
RISK_ORDER = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}

# Verification procedures an agent may name. Declared here so a definition
# cannot name a check that does not exist; they are carried out by the
# verification stage (roadmap 5.9), which reads tool evidence from the ledger.
VERIFICATION_PROCEDURES = {
    "answer_present": "The final answer is not empty.",
    "numbers_from_tool_results": "Every computed number in the answer matches a successful tool result.",
    "planned_steps_done": "Every planned tool step has its successful calls in the execution ledger.",
    "workbook_validated": "Every created workbook was validated successfully after its last change.",
    "workbook_matches_results": "The workbook's values match the tool results they were taken from.",
    "link_to_created_workbook": "The answer links a workbook that this task created.",
    "answer_cites_sources": "Web facts are cited, and every cited web page was retrieved by this task.",
    "scene_matches_request": "The saved .blend, reopened in a new Blender process, contains what was asked.",
    "link_to_created_scene": "Files the answer links are scenes this task created.",
}

TASK_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["request"],
    "properties": {
        "request": {"type": "string", "minLength": 1},
        "steps": {"type": "array", "items": {"type": "string"}},
        "documents": {"type": "boolean"},
    },
}

ANSWER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer"],
    "properties": {
        "answer": {"type": "string", "minLength": 1},
        "artifacts": {"type": "array", "items": {"type": "string"}},
    },
}


class AgentRegistryError(ValueError):
    """An agent definition is inconsistent with itself or with the tool registry."""


@dataclass(frozen=True)
class ContextRequirements:
    documents: bool = True  # may read the user's selected documents
    history: bool = True  # sees the earlier conversation
    min_context_tokens: int = 0  # usable budget it needs (system, its tools, request, state)


@dataclass(frozen=True)
class PermissionRequirements:
    max_risk: RiskLevel = RiskLevel.LOW  # no tool above this may be granted
    # Approval follows the tool's own policy; an agent can never lower it.
    approval: str = "tool policy"


@dataclass(frozen=True)
class ResourceRequirements:
    model: str = PRIMARY_MODEL  # the shared primary model, through the LLM Gateway
    max_parallel: int = 1  # model turns at once; the gateway has one slot
    max_tool_calls: int | None = None  # None: the task budget


@dataclass(frozen=True)
class AgentDefinition:
    id: str
    name: str
    description: str
    task_types: tuple[str, ...]
    capabilities: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    risk_level: RiskLevel
    verification: tuple[str, ...]
    input_schema: Mapping[str, Any] = field(default_factory=lambda: TASK_INPUT_SCHEMA)
    output_schema: Mapping[str, Any] = field(default_factory=lambda: ANSWER_OUTPUT_SCHEMA)
    context: ContextRequirements = ContextRequirements()
    permissions: PermissionRequirements = PermissionRequirements()
    resources: ResourceRequirements = ResourceRequirements()

    def covers(self, capability: str) -> bool:
        """``spreadsheet`` covers ``spreadsheet.create``; ``answer`` is a capability like any other."""

        return any(capability == own or capability.startswith(own + ".") for own in self.capabilities)

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "task_types": list(self.task_types), "capabilities": list(self.capabilities),
            "allowed_tools": list(self.allowed_tools), "risk_level": self.risk_level.value,
            "verification": [{"id": name, "description": VERIFICATION_PROCEDURES[name]}
                             for name in self.verification],
            "input_schema": dict(self.input_schema), "output_schema": dict(self.output_schema),
            "context": vars(self.context).copy(),
            "permissions": {"max_risk": self.permissions.max_risk.value, "approval": self.permissions.approval},
            "resources": vars(self.resources).copy(),
        }


BUILTIN_AGENTS: tuple[AgentDefinition, ...] = (
    AgentDefinition(
        id="general",
        name="General assistant",
        description="Answers, explains and asks for missing information. Uses no tools.",
        task_types=("conversation", "explanation", "clarification"),
        capabilities=(ANSWER,),
        allowed_tools=(),
        risk_level=RiskLevel.LOW,
        verification=("answer_present",),
        context=ContextRequirements(min_context_tokens=1024),
    ),
    AgentDefinition(
        id="calculator",
        name="Calculator",
        description="Computes averages, areas and temperature conversions with the calculation tools.",
        task_types=("calculation", "unit_conversion"),
        capabilities=("calculation", ANSWER),
        allowed_tools=("calculate_average", "calculate_area", "celsius_to_fahrenheit"),
        risk_level=RiskLevel.LOW,
        verification=("answer_present", "planned_steps_done", "numbers_from_tool_results"),
        context=ContextRequirements(min_context_tokens=1536),
    ),
    AgentDefinition(
        id="spreadsheet",
        name="Spreadsheet",
        description="Creates, reads and validates Excel workbooks in SOLOMON's managed storage.",
        task_types=("spreadsheet_creation", "spreadsheet_reading", "report"),
        capabilities=("spreadsheet", ANSWER),
        allowed_tools=("create_excel_workbook", "read_excel_workbook", "validate_excel_workbook"),
        risk_level=RiskLevel.LOW,
        verification=("answer_present", "planned_steps_done", "workbook_validated",
                      "workbook_matches_results", "link_to_created_workbook"),
        context=ContextRequirements(min_context_tokens=2560),
    ),
)

# Roadmap 6.6: only offered when the internet is turned on (SOLOMON_INTERNET=on).
RESEARCH_AGENT = AgentDefinition(
    id="researcher",
    name="Web researcher",
    description="Finds current information on the internet and answers with cited, dated sources.",
    task_types=("research", "current_information", "fact_check"),
    capabilities=("research", ANSWER),
    allowed_tools=("research_web", "web_search", "read_web_page"),
    risk_level=RiskLevel.MEDIUM,
    verification=("answer_present", "planned_steps_done", "answer_cites_sources"),
    context=ContextRequirements(min_context_tokens=4096),
    permissions=PermissionRequirements(max_risk=RiskLevel.MEDIUM),
)


# Roadmap 6.8: only offered when the Blender connector is available.
BLENDER_AGENT = AgentDefinition(
    id="blender",
    name="3D scene builder",
    description="Builds, changes, renders and exports 3D scenes in Blender through SOLOMON's Blender connector.",
    task_types=("scene3d_creation", "scene3d_modification", "rendering", "model_export"),
    capabilities=("scene3d", ANSWER),
    allowed_tools=("create_blender_scene", "modify_blender_scene", "inspect_blender_scene", "export_blender_scene"),
    risk_level=RiskLevel.LOW,
    verification=("answer_present", "planned_steps_done", "scene_matches_request", "link_to_created_scene"),
    context=ContextRequirements(min_context_tokens=4096),
)


def builtin_agents(*, internet: bool, blender: bool = False) -> tuple[AgentDefinition, ...]:
    return BUILTIN_AGENTS + ((RESEARCH_AGENT,) if internet else ()) + ((BLENDER_AGENT,) if blender else ())


class AgentRegistry:
    """Validated agent definitions, in a stable order."""

    def __init__(self, definitions: Iterable[AgentDefinition], tools: Iterable[ToolSpec]) -> None:
        self._tools = {spec.name: spec for spec in tools}
        self._agents: dict[str, AgentDefinition] = {}
        problems: list[str] = []
        for agent in definitions:
            problems += [f"agent {agent.id!r}: {problem}" for problem in self._problems(agent)]
            if agent.id in self._agents:
                problems.append(f"agent {agent.id!r} is registered twice")
            self._agents[agent.id] = agent
        if not any(not agent.allowed_tools and agent.covers(ANSWER) for agent in self._agents.values()):
            problems.append("no agent can answer without tools")
        if problems:
            raise AgentRegistryError("; ".join(problems))
        granted = {tool for agent in self._agents.values() for tool in agent.allowed_tools}
        self.ungranted = sorted(set(self._tools) - granted)
        if self.ungranted:
            # Registered but not granted: no task is ever offered these.
            logger.warning("Tools granted to no agent (never offered): %s", ", ".join(self.ungranted))

    def _problems(self, agent: AgentDefinition) -> list[str]:
        problems = []
        if not AGENT_ID_PATTERN.match(agent.id):
            problems.append("id must match ^[a-z][a-z0-9_]{1,31}$")
        if not agent.name.strip() or not agent.description.strip():
            problems.append("name and description are required")
        if not agent.task_types or not agent.capabilities:
            problems.append("task types and capabilities are required")
        if len(set(agent.allowed_tools)) != len(agent.allowed_tools):
            problems.append("a tool is listed twice")
        for name in agent.allowed_tools:
            spec = self._tools.get(name)
            if spec is None:
                problems.append(f"tool {name!r} is not registered")
                continue
            if not agent.covers(spec.capability):
                problems.append(f"tool {name!r} has capability {spec.capability!r}, which the agent does not declare")
            if RISK_ORDER[spec.risk_level] > RISK_ORDER[agent.permissions.max_risk]:
                problems.append(f"tool {name!r} is {spec.risk_level.value} risk, above the agent's ceiling "
                                f"{agent.permissions.max_risk.value}")
            if RISK_ORDER[spec.risk_level] > RISK_ORDER[agent.risk_level]:
                problems.append(f"tool {name!r} is riskier than the agent's risk level {agent.risk_level.value}")
        unknown = [name for name in agent.verification if name not in VERIFICATION_PROCEDURES]
        if unknown:
            problems.append(f"unknown verification procedures: {unknown}")
        if not agent.verification:
            problems.append("at least one verification procedure is required")
        if agent.resources.model != PRIMARY_MODEL:
            problems.append("agents use the shared primary model; a separate model instance needs an explicit "
                            "design decision")
        if agent.resources.max_parallel != 1:
            problems.append("the LLM Gateway has one model slot: max_parallel must be 1")
        for label, schema in (("input", agent.input_schema), ("output", agent.output_schema)):
            try:
                Draft202012Validator.check_schema(dict(schema))
            except SchemaError as error:
                problems.append(f"{label} schema is invalid: {error.message}")
            if schema.get("type") != "object":
                problems.append(f"{label} schema must describe an object")
        if agent.context.min_context_tokens < 0:
            problems.append("min_context_tokens must not be negative")
        return problems

    def get(self, agent_id: str) -> AgentDefinition | None:
        return self._agents.get(agent_id)

    def all(self) -> list[AgentDefinition]:
        return list(self._agents.values())

    def for_tool(self, tool: str) -> list[AgentDefinition]:
        return [agent for agent in self._agents.values() if tool in agent.allowed_tools]

    def answerer(self) -> AgentDefinition:
        """The tool-less agent that answers (the registry guarantees one)."""

        return min((agent for agent in self._agents.values() if not agent.allowed_tools and agent.covers(ANSWER)),
                   key=lambda agent: agent.id)

    def tool_spec(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def tool_specs(self) -> list[ToolSpec]:
        return list(self._tools.values())
