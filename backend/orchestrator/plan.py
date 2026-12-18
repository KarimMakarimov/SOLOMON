"""Plan schema, validation, derived task facts and progress (roadmap 5.2).

A plan is written by the model (``orchestrator.planner``) and is untrusted
until :func:`validate_plan` accepts it: unknown fields, unknown or denied
tools, forward or self dependencies, too many steps or calls are rejected.
Facts SOLOMON knows itself — required tools and capabilities, risk, the
agent, the budget — are derived by :func:`derive`, never taken from the
model. Progress is derived from the execution ledger by :func:`progress`,
never from conversation text.

This module imports nothing from ``context`` (``context.checkpoint`` imports
it); executions are read through their attributes only.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from security.redaction import redact_text

MAX_STEPS_LIMIT = 12  # after merging repeated steps (settings: 1–12)
RAW_STEPS_LIMIT = 20  # what the model may write; small models write one step per item
MAX_CALLS_PER_STEP = 20
ANSWER_CAPABILITY = "answer"
GENERAL_AGENT = "general"
RISK_ORDER = ("low", "medium", "high")

TEXT_LIMITS = {"objective": 300, "question": 400, "title": 200, "done_when": 300, "item": 300}
LIST_LIMITS = {"assumptions": 5, "constraints": 8, "missing_information": 3, "acceptance_criteria": 6}

NOTE_HEADER = "[SOLOMON plan, not written by the user]"
EMPTY_ITEMS = frozenset({"", "null", "none", "n/a", "-", "нет"})
UUID_PATTERN = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanStep(_Strict):
    id: str = Field(pattern=r"^s[1-9][0-9]?$")  # s1 … s99
    title: str = Field(min_length=1, max_length=TEXT_LIMITS["title"])
    tool: str | None = None
    calls: int = Field(default=1, ge=1, le=MAX_CALLS_PER_STEP)
    depends_on: list[str] = Field(default_factory=list, max_length=RAW_STEPS_LIMIT)
    done_when: str = Field(default="", max_length=TEXT_LIMITS["done_when"])


class PlanBody(_Strict):
    # Derived by code from the content (see ``derive_mode``); a model's own value is ignored.
    mode: Literal["direct", "plan", "clarify"] = "direct"
    objective: str = Field(min_length=1, max_length=TEXT_LIMITS["objective"])
    assumptions: list[str] = Field(default_factory=list, max_length=LIST_LIMITS["assumptions"])
    constraints: list[str] = Field(default_factory=list, max_length=LIST_LIMITS["constraints"])
    missing_information: list[str] = Field(default_factory=list, max_length=LIST_LIMITS["missing_information"])
    question: str | None = Field(default=None, max_length=TEXT_LIMITS["question"])
    steps: list[PlanStep] = Field(default_factory=list, max_length=RAW_STEPS_LIMIT)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=LIST_LIMITS["acceptance_criteria"])


def response_schema(tool_names: Iterable[str], max_steps: int) -> dict[str, Any]:
    """JSON schema for llama-server's grammar: the model can only name known tools.

    There is no ``mode`` property and the steps come right after the
    objective: with a mode first, Qwen3.5-4B decided "no tools" before it
    considered the steps (5.2 evaluation); the mode is derived by code.
    """

    text_list = lambda n: {"type": "array", "items": {"type": "string"}, "maxItems": n}  # noqa: E731
    return {
        "type": "object",
        "properties": {
            "objective": {"type": "string"},
            "steps": {
                "type": "array",
                # Room for one step per item: merging (``merge_repeated_steps``)
                # runs before the step limit is checked. 5.2 evaluation: with
                # maxItems = 8 the model spent all 8 on averages and had no room
                # for the workbook steps.
                "maxItems": RAW_STEPS_LIMIT,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "title": {"type": "string"},
                        "tool": {"anyOf": [{"type": "string", "enum": sorted(tool_names)}, {"type": "null"}]},
                        "calls": {"type": "integer", "minimum": 1, "maximum": MAX_CALLS_PER_STEP},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                    },
                    # No per-step "done_when": it cost ~30 tokens a step and cut
                    # long plans off (5.2 evaluation); acceptance_criteria remain.
                    "required": ["id", "title", "tool", "calls", "depends_on"],
                },
            },
            "acceptance_criteria": text_list(LIST_LIMITS["acceptance_criteria"]),
            "assumptions": text_list(LIST_LIMITS["assumptions"]),
            "constraints": text_list(LIST_LIMITS["constraints"]),
            "missing_information": text_list(LIST_LIMITS["missing_information"]),
            "question": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        },
        "required": ["objective", "steps", "acceptance_criteria", "assumptions", "constraints",
                     "missing_information", "question"],
    }


def derive_mode(raw: dict[str, Any]) -> str:
    """plan when a step names a tool; clarify when there is only a question; else direct."""

    steps = raw.get("steps") if isinstance(raw.get("steps"), list) else []
    if any(isinstance(step, dict) and step.get("tool") for step in steps):
        return "plan"
    missing = raw.get("missing_information") if isinstance(raw.get("missing_information"), list) else []
    if isinstance(raw.get("question"), str) and raw["question"].strip() and missing:
        return "clarify"
    return "direct"


# ------------------------------------------------------------------ validate

class PlanInvalid(ValueError):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


def _clean_text(value: Any, limit: int) -> Any:
    if not isinstance(value, str):
        return value
    text = redact_text(" ".join(value.split()))
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def normalize(raw: Any) -> Any:
    """Redact and bound the model's text; structure is left for the schema to judge."""

    if not isinstance(raw, dict):
        return raw
    data = dict(raw)
    for key in ("objective", "question"):
        data[key] = _clean_text(data.get(key), TEXT_LIMITS[key]) if data.get(key) is not None else data.get(key)
    if isinstance(data.get("question"), str) and not data["question"]:
        data["question"] = None
    for key in LIST_LIMITS:
        if isinstance(data.get(key), list):
            data[key] = [text for text in (_clean_text(item, TEXT_LIMITS["item"]) for item in data[key])
                         if not isinstance(text, str) or text.strip().strip("[]\"'").lower() not in EMPTY_ITEMS]
    if isinstance(data.get("steps"), list):
        steps = []
        for step in data["steps"]:
            if isinstance(step, dict):
                step = dict(step)
                for key in ("title", "done_when"):
                    if key in step:
                        step[key] = _clean_text(step[key], TEXT_LIMITS[key])
            steps.append(step)
        data["steps"] = steps
    data["mode"] = derive_mode(data)
    return data


def merge_repeated_steps(plan: PlanBody) -> PlanBody:
    """Consecutive steps with the same tool and the same dependencies become one step.

    Small models often write one step per item ("average of set 1", "… set 2").
    The merged step does the same work with ``calls`` = the sum; later
    dependencies on a merged id point to the kept step.
    """

    steps: list[PlanStep] = []
    alias: dict[str, str] = {}
    for step in plan.steps:
        depends = list(dict.fromkeys(alias.get(d, d) for d in step.depends_on))
        last = steps[-1] if steps else None
        if (last is not None and step.tool is not None and step.tool == last.tool
                and depends == last.depends_on):
            steps[-1] = last.model_copy(update={"calls": min(MAX_CALLS_PER_STEP, last.calls + step.calls)})
            alias[step.id] = last.id
            continue
        steps.append(step.model_copy(update={"depends_on": depends}))
    if len(steps) == len(plan.steps):
        return plan
    return plan.model_copy(update={"steps": steps})


def validate_plan(
    raw: Any,
    *,
    tools: dict[str, Any],
    denied: Callable[[Any], bool],
    max_steps: int,
    max_tool_calls: int,
    clarify_allowed: bool,
    request: str = "",
    context_text: str = "",
) -> PlanBody:
    """Accept the model's plan or raise :class:`PlanInvalid` with every problem.

    ``tools`` maps registered names to their ``ToolSpec``; ``denied(spec)``
    says whether the permission policy refuses the tool outright.
    ``request`` and ``context_text`` (recent conversation) are checked for
    tools the user named and for ids a step needs.
    """

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise PlanInvalid(["the answer is not JSON"]) from None
    try:
        plan = PlanBody.model_validate(normalize(raw))
    except ValidationError as error:
        raise PlanInvalid([f"{'.'.join(str(p) for p in issue['loc'])}: {issue['msg']}"
                           for issue in error.errors()[:10]]) from None

    problems: list[str] = []
    if plan.mode == "direct":
        plan = plan.model_copy(update={"steps": [], "question": None, "missing_information": []})
    elif plan.mode == "clarify":
        if not clarify_allowed:
            problems.append("clarify is not allowed now: the previous reply already asked the user a question; "
                            "make a plan and state your assumptions instead")
        if not plan.question:
            problems.append("clarify needs a question for the user")
        if not plan.missing_information:
            problems.append("clarify needs the missing information listed")
        plan = plan.model_copy(update={"steps": []})
    else:
        plan = merge_repeated_steps(plan)
        if not plan.steps:
            problems.append("a plan needs at least one step")
        if len(plan.steps) > max_steps:
            problems.append(f"at most {max_steps} steps are allowed, got {len(plan.steps)}")
        seen: set[str] = set()
        planned_calls = 0
        for step in plan.steps:
            if step.id in seen:
                problems.append(f"step id {step.id} is used twice")
            for dependency in step.depends_on:
                if dependency == step.id:
                    problems.append(f"step {step.id} depends on itself")
                elif dependency not in seen:
                    problems.append(f"step {step.id} depends on {dependency}, which is not an earlier step")
            seen.add(step.id)
            if step.tool is None:
                continue
            spec = tools.get(step.tool)
            if spec is None:
                problems.append(f"step {step.id}: unknown tool {step.tool}")
            elif denied(spec):
                problems.append(f"step {step.id}: tool {step.tool} is not allowed by the security policy")
            planned_calls += step.calls
        planned = {step.tool for step in plan.steps if step.tool}
        for name in tools:
            if (name not in planned and not denied(tools[name])
                    and re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", request)):
                problems.append(f"the request names the tool {name}; the plan must include it")
        have_id = bool(UUID_PATTERN.search(request) or UUID_PATTERN.search(context_text))
        produced: set[str] = set()
        for step in plan.steps:
            spec = tools.get(step.tool) if step.tool else None
            if spec is None:
                continue
            for argument in (a for a in spec.input_schema.get("required") or [] if a.endswith("_id")):
                if argument not in produced and not have_id:
                    problems.append(f"step {step.id}: {step.tool} needs a {argument} that neither the request "
                                    "nor an earlier step provides")
            produced |= set(spec.produces)
        if planned_calls > max_tool_calls:
            problems.append(f"the plan needs {planned_calls} tool calls, the limit per request is {max_tool_calls}")
        if not plan.acceptance_criteria:
            problems.append("a plan needs at least one acceptance criterion")
        plan = plan.model_copy(update={"question": None, "missing_information": []})
    if problems:
        raise PlanInvalid(problems)
    return plan


def plan_digest(body: dict[str, Any]) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ derive

def derive(plan: PlanBody, *, tools: dict[str, Any], asks: Callable[[Any], bool],
           max_rounds: int, max_tool_calls: int) -> dict[str, Any]:
    """Task facts computed by code from the validated plan and the registry."""

    names: list[str] = []
    for step in plan.steps:
        if step.tool and step.tool not in names:
            names.append(step.tool)
    specs = [tools[name] for name in names if name in tools]
    capabilities = []
    for spec in specs:
        if spec.capability not in capabilities:
            capabilities.append(spec.capability)
    if plan.mode != "plan" or any(step.tool is None for step in plan.steps) or not capabilities:
        capabilities.append(ANSWER_CAPABILITY)
    risks = [spec.risk_level.value for spec in specs]
    return {
        "required_tools": names,
        "required_capabilities": capabilities,
        "risk_level": max(risks, key=RISK_ORDER.index) if risks else "low",
        "approval_expected_for": [spec.name for spec in specs if asks(spec)],
        "agent": GENERAL_AGENT,
        "planned_tool_calls": sum(step.calls for step in plan.steps if step.tool),
        "budget": {"max_rounds": max_rounds, "max_tool_calls": max_tool_calls},
    }


# ------------------------------------------------------------------ progress

@dataclass
class StepProgress:
    id: str
    title: str
    tool: str | None
    calls: int
    done_calls: int = 0
    failed_calls: int = 0
    status: str = "pending"  # pending | in_progress | completed
    depends_on: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"step_id": self.id, "title": self.title, "tool": self.tool, "calls": self.calls,
                "done_calls": self.done_calls, "failed_calls": self.failed_calls, "status": self.status}


def progress(plan: PlanBody, executions: Iterable[Any], *, finished: bool = False
             ) -> tuple[list[StepProgress], list[str]]:
    """Step status from the ledger: returns (steps, ids of unplanned executions).

    A successful execution of tool T counts for the first step with T that
    still needs calls, in plan order; replays of a recorded result do not
    count (nothing new happened). Steps without a tool complete when the
    task completes.
    """

    steps = [StepProgress(step.id, step.title, step.tool, step.calls, depends_on=list(step.depends_on))
             for step in plan.steps]
    unplanned: list[str] = []
    for record in executions:
        if getattr(record, "deduplicated_from", None):
            continue
        candidates = [step for step in steps if step.tool == record.tool and step.done_calls < step.calls]
        if record.status == "completed" and record.ok:
            if candidates:
                candidates[0].done_calls += 1
            else:
                unplanned.append(record.id)
        elif record.status in ("completed", "failed", "unknown"):
            if candidates:
                candidates[0].failed_calls += 1
            else:
                unplanned.append(record.id)
    for step in steps:
        if step.tool is None:
            step.status = "completed" if finished else "pending"
        elif step.done_calls >= step.calls:
            step.status = "completed"
        elif step.done_calls or step.failed_calls:
            step.status = "in_progress"
    return steps, unplanned


def current_step(steps: list[StepProgress]) -> StepProgress | None:
    done = {step.id for step in steps if step.status == "completed"}
    for step in steps:
        if step.status != "completed" and all(dependency in done for dependency in step.depends_on):
            return step
    return None


# ------------------------------------------------------------------ render

def _step_line(step: PlanStep | StepProgress, mark: str = "") -> str:
    tool = step.tool
    calls = step.calls
    how = f"tool {tool}, {calls} separate call(s)" if tool else "no tool (your answer)"
    after = f" (after {', '.join(step.depends_on)})" if step.depends_on else ""
    prefix = f"[{mark}] " if mark else ""
    return f"{prefix}{step.id}. {step.title} — {how}{after}"


def render_plan_note(plan: PlanBody, steps: list[StepProgress] | None = None) -> str:
    """The plan as a note after the user's request (static while a context lasts)."""

    lines = [f"{NOTE_HEADER} Made from the request above before any tool ran. Follow it in order; "
             "the request stays the authority if they differ.",
             f"Objective: {plan.objective}"]
    if steps is None:  # after a handoff the request and the step status say enough
        if plan.assumptions:
            lines.append("Assumptions: " + "; ".join(plan.assumptions))
        if plan.constraints:
            lines.append("Constraints: " + "; ".join(plan.constraints))
    lines.append("Steps:")
    if steps is None:
        lines += [f"- {_step_line(step)}" for step in plan.steps]
    else:
        nxt = current_step(steps)
        for step in steps:
            if step.status == "completed":
                mark = "done"
            elif step is nxt:
                mark = f"next, {step.done_calls}/{step.calls} done" if step.tool else "next"
            elif step.status == "in_progress":
                mark = f"{step.done_calls}/{step.calls} done"
            else:
                mark = "not started"
            lines.append(f"- {_step_line(step, mark)}")
    if plan.acceptance_criteria:
        lines.append("Done when: " + "; ".join(plan.acceptance_criteria))
    lines.append("Do every tool step by calling its tool; never write a tool's result yourself.")
    return "\n".join(lines)


def clarification_text(plan: PlanBody) -> str:
    return plan.question or ""


def completion_note(plan: PlanBody, executions: Iterable[Any], request: str) -> str:
    """Deterministic note about planned tool steps that did not run (empty when all ran).

    Appended to the answer, so a claim like "the workbook was validated" is
    never the only word when the ledger shows no validation (5.2 live run).
    """

    steps, _ = progress(plan, executions, finished=True)
    missing = [step for step in steps if step.tool and step.status != "completed"]
    if not missing:
        return ""
    russian = bool(re.search(r"[а-яё]", request, re.IGNORECASE))
    if russian:
        items = "; ".join(f"{s.id} «{s.title}» ({s.tool}: {s.done_calls} из {s.calls})" for s in missing)
        return (f"\n\n⚠️ SOLOMON: по плану не выполнено: {items}. "
                "Утверждения ответа об этих шагах не подтверждены записями.")
    items = "; ".join(f"{s.id} \"{s.title}\" ({s.tool}: {s.done_calls} of {s.calls})" for s in missing)
    return (f"\n\n⚠️ SOLOMON: planned but not done: {items}. "
            "Claims in the answer about these steps are not backed by records.")
