"""Execution budgets (roadmap 5.6)."""

from __future__ import annotations

import pytest

from orchestrator.budget import BudgetExceeded, BudgetLimits, BudgetTracker

pytestmark = pytest.mark.unit


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def tracker(**limits):
    clock = Clock()
    return BudgetTracker(BudgetLimits(**limits), clock=clock), clock


def test_each_hard_budget_stops_before_the_next_model_turn():
    budget, clock = tracker(task_seconds=60, step_seconds=30, llm_calls=2, input_tokens=1000, output_tokens=500)
    assert budget.check_turn(100) == 500
    budget.record_call(prompt_tokens=100, output_tokens=0)
    clock.now += 31
    with pytest.raises(BudgetExceeded, match="step duration"):
        budget.check_turn(10)
    budget.step_advanced()
    assert budget.check_turn(10) == 500
    clock.now += 40
    with pytest.raises(BudgetExceeded, match=r"duration \(seconds\) budget is used up \(71 of 60\)"):
        budget.check_turn(10)


@pytest.mark.parametrize("prepare, match", [
    (lambda b: [b.record_call(prompt_tokens=1) for _ in range(2)], "model calls budget is used up .2 of 2."),
    (lambda b: b.record_call(prompt_tokens=950), "input tokens budget is used up .1050 of 1000."),
    (lambda b: b.record_output(450), "output tokens budget"),
])
def test_call_and_token_budgets(prepare, match):
    budget, _ = tracker(llm_calls=2, input_tokens=1000, output_tokens=500)
    prepare(budget)
    with pytest.raises(BudgetExceeded, match=match):
        budget.check_turn(100)


def test_output_left_caps_the_turn():
    budget, _ = tracker(output_tokens=500)
    budget.record_output(300)
    assert budget.check_turn(10) == 200


def test_retries_are_calls_to_a_tool_whose_last_call_failed():
    budget, _ = tracker(retries=1)
    budget.record_tool("a", ok=False, seconds=0.1)
    assert budget.retry_refusal("a") is None  # first retry allowed
    budget.record_tool("a", ok=False, seconds=0.1)
    assert budget.usage.retries == 1
    assert "Retry budget used up (1 of 1): a failed before" in budget.retry_refusal("a")
    assert budget.retry_refusal("b") is None  # other tools are unaffected
    budget.record_tool("b", ok=True, seconds=0.2)
    assert budget.usage.tool_calls == 3 and round(budget.usage.tool_seconds, 1) == 0.4


def test_a_success_clears_the_failure():
    budget, _ = tracker(retries=0)
    budget.record_tool("a", ok=False, seconds=0)
    assert budget.retry_refusal("a")
    budget.failed_tools.discard("a")
    budget.record_tool("a", ok=True, seconds=0)
    assert budget.retry_refusal("a") is None


def test_snapshot_round_trips_for_a_resumed_task():
    budget, clock = tracker()
    budget.record_call(prompt_tokens=10, output_tokens=5, seconds=1.5)
    budget.record_tool("a", ok=True, seconds=0.25)
    clock.now += 12
    stored = budget.snapshot()
    assert stored["usage"]["seconds"] == 12.0 and stored["limits"]["llm_calls"] == 40

    again = BudgetTracker.restore(BudgetLimits(), stored, clock=clock)
    clock.now += 3
    assert again.usage.llm_calls == 1 and again.usage.output_tokens == 5 and again.seconds() == 15.0
    assert BudgetTracker.restore(BudgetLimits(), None).usage.llm_calls == 0


def test_limits_follow_the_settings():
    class Settings:
        task_max_seconds, step_max_seconds, planner_max_steps = 120, 60, 5
        task_max_llm_calls, task_max_retries = 9, 1
        task_max_input_tokens, task_max_output_tokens = 50_000, 4000

    limits = BudgetLimits.from_settings(Settings(), tool_calls=7)
    assert (limits.task_seconds, limits.step_seconds, limits.max_steps, limits.llm_calls, limits.tool_calls,
            limits.retries, limits.input_tokens, limits.output_tokens) == (120, 60, 5, 9, 7, 1, 50_000, 4000)
