"""Execution budgets of one task (roadmap 5.6).

Limits come from settings (``SOLOMON_TASK_*``); usage is counted by the
Context Manager at the points where work happens, and stored with the task
(``tasks.budget``) so a resumed task keeps counting from where it was.

| Budget | Counted | Enforced |
|---|---|---|
| total duration | wall time of the task's runs | before each model turn: the task stops |
| step duration | since the current plan step (or the run) started | before each model turn: the task stops |
| steps | planned steps | by the planner (``SOLOMON_PLANNER_MAX_STEPS``), recorded here |
| LLM calls | planning attempts and agent turns | before each model turn: the task stops |
| tool calls | executed calls | the agent loop refuses further calls (``SOLOMON``'s existing limit) |
| retries | a call to a tool whose previous call failed | that call is refused, not run; the model can still answer |
| input tokens | prompt tokens of every call (llama-server's own count) | before each model turn, with the prompt about to be sent |
| output tokens | tokens the model wrote (planning usage, agent turn text + tool calls) | each turn's ``max_tokens`` is capped by what is left |
| resources | model seconds and tool seconds | recorded only |

There is no concurrency here: every model call still goes through the LLM
Gateway's single slot, and tool calls of one round run one after another
(they are fast, and parallel calls would complicate approvals and the
ledger for no measurable gain).
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

MIN_OUTPUT_TOKENS = 64  # below this a turn cannot produce a useful answer or call


@dataclass(frozen=True)
class BudgetLimits:
    task_seconds: int = 1800
    step_seconds: int = 600
    max_steps: int = 8
    llm_calls: int = 40
    tool_calls: int = 20
    retries: int = 3
    input_tokens: int = 1_000_000
    output_tokens: int = 60_000

    @classmethod
    def from_settings(cls, settings: Any, *, tool_calls: int) -> "BudgetLimits":
        return cls(
            task_seconds=getattr(settings, "task_max_seconds", cls.task_seconds),
            step_seconds=getattr(settings, "step_max_seconds", cls.step_seconds),
            max_steps=getattr(settings, "planner_max_steps", cls.max_steps),
            llm_calls=getattr(settings, "task_max_llm_calls", cls.llm_calls),
            tool_calls=tool_calls,
            retries=getattr(settings, "task_max_retries", cls.retries),
            input_tokens=getattr(settings, "task_max_input_tokens", cls.input_tokens),
            output_tokens=getattr(settings, "task_max_output_tokens", cls.output_tokens),
        )


@dataclass
class BudgetUsage:
    seconds: float = 0.0  # earlier runs (a resumed task)
    llm_calls: int = 0
    tool_calls: int = 0
    retries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    model_seconds: float = 0.0
    tool_seconds: float = 0.0
    steps_planned: int = 0


class BudgetExceeded(Exception):
    def __init__(self, budget: str, used: float, limit: float) -> None:
        self.budget, self.used, self.limit = budget, used, limit
        super().__init__(f"the task's {budget} budget is used up ({_number(used)} of {_number(limit)})")


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


@dataclass
class BudgetTracker:
    limits: BudgetLimits
    usage: BudgetUsage = field(default_factory=BudgetUsage)
    clock: Callable[[], float] = time.monotonic
    failed_tools: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.run_started = self.clock()
        self.step_started = self.run_started

    # ------------------------------------------------------------ reading
    def seconds(self) -> float:
        return self.usage.seconds + (self.clock() - self.run_started)

    def snapshot(self) -> dict[str, Any]:
        usage = asdict(self.usage)
        usage["seconds"] = round(self.seconds(), 1)
        usage["model_seconds"] = round(usage["model_seconds"], 1)
        usage["tool_seconds"] = round(usage["tool_seconds"], 1)
        return {"limits": asdict(self.limits), "usage": usage}

    @classmethod
    def restore(cls, limits: BudgetLimits, stored: dict[str, Any] | None, **kwargs: Any) -> "BudgetTracker":
        usage = BudgetUsage()
        for key, value in ((stored or {}).get("usage") or {}).items():
            if hasattr(usage, key) and isinstance(value, (int, float)):
                setattr(usage, key, value)
        return cls(limits, usage, **kwargs)

    # ------------------------------------------------------------ model calls
    def check_turn(self, prompt_tokens: int) -> int:
        """Before a model turn: raises if a budget is used up; returns the output tokens left."""

        limits, usage = self.limits, self.usage
        if self.seconds() > limits.task_seconds:
            raise BudgetExceeded("duration (seconds)", self.seconds(), limits.task_seconds)
        step = self.clock() - self.step_started
        if step > limits.step_seconds:
            raise BudgetExceeded("step duration (seconds)", step, limits.step_seconds)
        if usage.llm_calls >= limits.llm_calls:
            raise BudgetExceeded("model calls", usage.llm_calls, limits.llm_calls)
        if usage.input_tokens + prompt_tokens > limits.input_tokens:
            raise BudgetExceeded("input tokens", usage.input_tokens + prompt_tokens, limits.input_tokens)
        left = limits.output_tokens - usage.output_tokens
        if left < MIN_OUTPUT_TOKENS:
            raise BudgetExceeded("output tokens", usage.output_tokens, limits.output_tokens)
        return left

    def record_call(self, *, prompt_tokens: int, output_tokens: int = 0, seconds: float = 0.0) -> None:
        self.usage.llm_calls += 1
        self.usage.input_tokens += max(0, int(prompt_tokens))
        self.usage.output_tokens += max(0, int(output_tokens))
        self.usage.model_seconds += max(0.0, seconds)

    def record_output(self, output_tokens: int, seconds: float = 0.0) -> None:
        self.usage.output_tokens += max(0, int(output_tokens))
        self.usage.model_seconds += max(0.0, seconds)

    # ------------------------------------------------------------ tool calls
    def retry_refusal(self, tool: str) -> str | None:
        """A call to a tool whose last call failed is a retry; past the limit it is refused."""

        if tool in self.failed_tools and self.usage.retries >= self.limits.retries:
            return (f"Retry budget used up ({self.usage.retries} of {self.limits.retries}): {tool} failed before "
                    "and is not run again in this task. Answer with what is known.")
        return None

    def record_tool(self, tool: str, ok: bool, seconds: float) -> None:
        if tool in self.failed_tools:
            self.usage.retries += 1
        if ok:
            self.failed_tools.discard(tool)
        else:
            self.failed_tools.add(tool)
        self.usage.tool_calls += 1
        self.usage.tool_seconds += max(0.0, seconds)

    def step_advanced(self) -> None:
        self.step_started = self.clock()
