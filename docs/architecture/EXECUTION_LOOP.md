# Execution loop (roadmap 5.8)

The master prompt's lifecycle, and where each stage runs:

| Stage | Where |
|---|---|
| Understand → Plan | `TaskContext.plan_request` (Planner 5.2): validated plan or one question |
| Select Agent | `TaskContext.route` (Agent Router 5.3) |
| Select Tool | `TaskContext.plan_request` → `ToolRouter.refine` (5.4); `check_call` at dispatch |
| Authorize | Security Manager + approvals (Phase 3), in `run_agent` |
| Execute | `TaskContext.execute` → execution ledger (5.1) → `_routed_execute` → executor |
| Observe | the tool result goes back to the model; the ledger and events record it |
| Verify | `TaskContext.finish` → `verifying` (5.5; the full verifier is 5.9) |
| Continue / Recover | `run_agent` rounds; error recovery (5.7); compaction (5.1) |
| Complete | final state and `completion` information in the SSE `complete` event |

`agent/loop.py` stays one loop, and the orchestration lives in the hooks `TaskContext` gives it. That way the earlier phases' contracts still hold for temporary chats and the plain loop.

## Requirements

| Requirement | How |
|---|---|
| Track the current step | `step_started` event at a plan step's first call; `TaskContext.current_step`; per-step status from the ledger in `GET /tasks/{id}` |
| Update task state | every stage is a recorded transition (5.5) |
| Inspect tool results | the ledger records `ok`, error code and failure class; a failed `validate_*` lowers the result to `partially_completed` |
| Observe external application state | through the tools' own checks (`validate_excel_workbook` reads the saved file); GUI and browser observation come with Phase 6+ |
| Trigger compaction | `round_finished` (5.1) |
| Resume through checkpoints | `POST /tasks/{id}/resume/stream` (5.5) |
| Respect budgets | 5.6, checked before every turn |
| Stop on approval requirements | the loop waits for the decision (`waiting_for_approval`) and never runs the call without it |
| Stop when the objective is completed | the model's answer ends the loop; verification decides between `completed` and `partially_completed` |
| Accurate completion information | `complete` event: `task_status` plus `completion` = `steps_completed`, `steps_total`, `current_step`, `tool_calls`, `model_calls`, `stopped_without_progress` |
| No asking the model again and again without progress | see below |

## Progress rule

A tool round makes progress when at least one call in it does new successful work: `ok`, and not an identical call answered from the ledger. Rounds that are entirely failed, refused or replayed calls are *stalled*. After `SOLOMON_TASK_MAX_STALLED_ROUNDS` (default 3) stalled rounds in a row:
- a `no_progress` event is recorded;
- a note is added to the request ("the last tool calls made no progress … answer now … say plainly what is not done");
- the next turn is sent with `tool_choice: "none"`;
- if the model still asks for tools, the loop ends with a plain stop message.

A correction that succeeds resets the count, and the retry budget (5.6) limits corrections as well.

## Verified

- Tests:
  - `tests/integration/test_execution_loop_api.py`:
    - three failed rounds lead to an answer without tools;
    - a model that keeps calling tools gets the stop message;
    - corrected calls count as progress, with one `step_started`;
    - the completion information.
  - The round-limit tests still cover `MAX_AGENT_ROUNDS`, with the stall limit widened.
  - Full suite: 1298 passed, 4 skipped.
- Live, Qwen3.5-4B:
  - **Stall stop.** With `SOLOMON_TASK_MAX_STALLED_ROUNDS=1`, validating a workbook id that does not exist failed. The next turn went with `tool_choice: "none"`, which llama-server accepts. The model answered that the id was invalid, and the task ended `partially_completed` with `stopped_without_progress: true`, in 9.1 s.
  - **Normal runs.** With the defaults, two 8-set report runs ended `completed`: 10 tool calls each, 3 of 3 planned tool steps, 4 and 11 agent rounds. In the second run the model made one call per round. The second workbook was right. The first had wrong rows, the known model error TD-28.

## Limits

- Progress is judged per round from the ledger. A model that makes new successful calls which do not serve the goal, such as creating a workbook again with other rows, is not stopped by this rule. Verification (5.9) and the tool-call budget catch that.
