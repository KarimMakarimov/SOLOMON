# Execution budgets (roadmap 5.6)

Code: `backend/orchestrator/budget.py`; counted and enforced in `context/manager.py` (`TaskContext.prepare_turn`, `turn_output`, `execute`, `_routed_execute`, `plan_request`); limits in `settings.py`; usage stored in `tasks.budget` (migration 0006).

## 1. Budgets

| Budget | Setting (default) | Counted | When used up |
|---|---|---|---|
| Total duration | `SOLOMON_TASK_MAX_SECONDS` (1800) | wall time of every run of the task, resumed runs included | the task stops before its next model turn |
| Step duration | `SOLOMON_STEP_MAX_SECONDS` (600) | since the last planned step was completed (or the run began) | as above |
| Steps | `SOLOMON_PLANNER_MAX_STEPS` (8) | planned steps | the planner refuses longer plans (5.2) |
| Model calls | `SOLOMON_TASK_MAX_LLM_CALLS` (40) | planning attempts and agent turns | as above |
| Tool calls | `MAX_TOOL_CALLS` (20) | executed calls | the loop answers further calls with an error (unchanged) |
| Retries | `SOLOMON_TASK_MAX_RETRIES` (3) | calls to a tool whose previous call failed | that call is refused without running (`BUDGET_EXCEEDED` tool result, recorded); the model can still answer |
| Input tokens | `SOLOMON_TASK_MAX_INPUT_TOKENS` (1 000 000) | each prompt, counted by llama-server before it is sent | the task stops before the turn |
| Output tokens | `SOLOMON_TASK_MAX_OUTPUT_TOKENS` (60 000) | planning usage; each turn's text and tool-call arguments, tokenized | each turn's `max_tokens` is capped by what is left; under 64 left, the task stops |
| Resources | — | model seconds, tool seconds | recorded only |

A task that hits a hard budget ends `failed` with `BUDGET_EXCEEDED` (HTTP 422; SSE `error`, not retryable). The message names the budget, for example "the task's model calls budget is used up (3 of 3)". It is recorded as a `budget_exceeded` event, completed steps and their results are kept, and missing planned steps get `step_failed` events. Error recovery (5.7) decides later whether a task can end with a partial answer instead.

## 2. Storage and visibility

- `tasks.budget = {"limits": {...}, "usage": {...}}`, written after every round and at the end, and `tasks.completion_tokens_total` (now filled).
- A resumed task (5.5) restores its usage and keeps counting. Duration accumulates across runs.
- `GET /tasks/{id}` → `budget.limits` and `budget.usage` next to the earlier counters.

## 3. Scheduling and concurrency

Nothing runs in parallel. Every model call (planning, turns, summaries) goes through the LLM Gateway's single slot, and the tool calls of one round run one after another. Measured: the tools of the 8-set report take 4.3 s together, against 50 s of model time. Running them in parallel would complicate approvals and the ledger for little gain, so it was not done. Cancellation (5.5) and these stops release the model slot and close the stream (`finally` in the loop).

## 4. Verified

- Tests:
  - `tests/unit/test_budget.py`: every hard budget, the output cap, retries, a resumed snapshot, settings.
  - `tests/integration/test_budget_api.py`: the model-call stop with its event and the kept execution; the output cap on every request; a failing tool refused past the retry budget and not run.
  - Full suite: 1273 passed, 4 skipped (no stack).
- Live, Qwen3.5-4B:
  - **5 model calls allowed.** The 8-set report finished `completed`: planning plus 4 turns, 13 870 input tokens, 1 885 output tokens, 50.4 s of model time, 4.3 s of tool time, 57.4 s in total.
  - **3 model calls allowed.** The same task stopped after planning and two turns with "the task's model calls budget is used up (3 of 3)". It ended `failed` with `BUDGET_EXCEEDED`, the two completed averages were kept, and the missing steps got `step_failed` events.

## 5. Limits

- Durations are checked between model turns and tool calls, not inside them. A turn is bounded by its `max_tokens`, a tool call by its own timeout.
- Output tokens are counted by tokenizing what the model wrote, which needs llama-server. Without it, the count falls back to characters ÷ 3.
- Model calls by the optional conversation summarizer (5.1) are not counted yet.
