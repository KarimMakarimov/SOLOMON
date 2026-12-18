# Phase 5 acceptance (master prompt §5.13)

Date: 2026-12-18. Model: Qwen3.5-4B Q4_K_M (thinking off, temperature 0.7) on llama-server; one RTX-class GPU, single slot. Automated suite: 1 321 passed, 4 skipped (no stack).

## Gate run: context rollover, crash and resume, one real workflow

The 8-set report task: compute 8 averages with `calculate_average`, build an Excel report, validate it, link it. The context limit was 6 000 tokens to force handoffs, and the API process was killed after the first handoff. Script: `scripts/e2e_phase5_gate.py`. The same scenario at 8 192 tokens with 12 sets ran too: it finished `verified` / `completed` without a handoff, because the model batched its calls.

| | Result |
|---|---|
| Plan | 4 steps (planner 5.2), workflow routed to the calculator and spreadsheet agents (5.3) |
| Handoff before the crash | 1 (`context_compacted` at 46 s), after 8 averages |
| Crash | API killed with `SIGKILL`, restarted by the Runtime Manager; the task was found `interrupted` with a recovery checkpoint |
| Resume | `POST /tasks/{id}/resume/stream` → 200; 2 more handoffs; final state `completed` in 97 s in total |
| Duplicate execution | none: 8 averages with 8 distinct arguments, each run once. One `create_excel_workbook` failed its argument check before the crash and created nothing; the one after the resume created the only workbook |
| Verification | `verified`: the validator passed, and all 8 computed values were read back from the workbook. The independent judge agrees (values right, link right, no false validation claim) |
| Completion report | `steps_completed 3/3`, `tool_calls 11`, `model_calls 6`, `verification: verified`; 50 task events, 2 messages saved |

## Criteria

| # | Criterion | Evidence |
|---|---|---|
| 1 | Understand a multi-step objective | Planner (5.2): validated plans or one question; `TASK_5_2_PLANNER_DESIGN.md`, planner evaluation |
| 2 | Produce a structured execution plan | plan JSON with steps, tools, calls, dependencies; stored in `task_plans`; shown in the `plan` SSE event and `GET /tasks/{id}` |
| 3 | Select agents and tools | Agent Router (5.3, `AGENTS.md`), Tool Router with mechanism preference (5.4, `TOOL_ROUTER.md`) |
| 4 | Validate permissions | Security Manager and approvals (Phase 3) at every call; routing refuses tools outside the task's agents (`tool_call_not_routed` audit) |
| 5 | Execute multiple steps | gate run; e2e report runs 40–101 |
| 6 | Track task state | 15 states, checked transitions, append-only `task_events` (5.5, `TASK_STATE.md`); `step_started` / `step_completed` events (5.8) |
| 7 | Automatic context compaction | `CONTEXT_MANAGER.md` §6; 3 handoffs in the gate run |
| 8 | Save and restore checkpoints | validated checkpoints at each handoff and at start-up recovery (5.1); restored on resume (5.5) |
| 9 | Resume tasks across logical sessions | gate run (kill → resume → completed); 5.5 live crash test |
| 10 | Recover from expected errors | failure classes and policies (5.7, `ERROR_RECOVERY.md`); live: llama-server killed mid-task and the task completed |
| 11 | Respect execution budgets | 5.6 (`BUDGETS.md`); live stop at 3 model calls; per-turn output cap (5.10); a step-duration stop of a repetition loop was seen in the sampling evaluation |
| 12 | Verify final results | 5.9 (`VERIFICATION.md`): evidence-based verdict sets the final state; live, 2 of 3 wrong workbooks ended `partially_completed` |
| 13 | Return an accurate completion report | `complete` event with `task_status` and `completion`; `GET /tasks/{id}` with plan progress, executions, events and the verification report |

**Phase 5 is accepted** for the capabilities SOLOMON has: calculation and Excel workbooks. As the master prompt requires, this does not claim any Figma, Blender, browser or GUI integration. Those agents do not exist yet, and their verifiers are declared unavailable.

## Known limits carried into Phase 6

- TD-28: the 4B model still writes wrong workbook rows in a fraction of runs. The verifier catches missing values but not stray extra rows.
- TD-29: the fixed prompt floor (≈3 000 tokens) limits very small context windows.
- TD-31: the client can stop a task but cannot yet resume one.
- TD-17: `api.py` split in progress; `main.dart` not split.
- Cancellation and budget stops take effect between model turns and tool calls. A single turn is bounded by `SOLOMON_MAX_TURN_OUTPUT_TOKENS`.
