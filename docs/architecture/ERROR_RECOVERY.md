# Error recovery (roadmap 5.7)

Code: `backend/orchestrator/recovery.py` (failure classes and policies); applied in `context/manager.py` (`TaskContext.model_retry`, `wait`, `_routed_execute`, `round_finished`, `finish`), `agent/loop.py` (the model-turn retry) and `api.py` (`_end_state`). Tools report unavailable applications with `tools.spec.ToolUnavailable`.

## 1. Policies

Every error code (model or tool) maps to one failure class, and each class has one fixed policy. `recovery.table()` lists them. No other code decides on a retry by itself.

| Failure | From | Retry | Limit · waits | Idempotent only | Approval | Task recovery | Compensation |
|---|---|---|---|---|---|---|---|
| model unavailable | `MODEL_UNAVAILABLE`, `MODEL_BUSY`, `MODEL_TIMEOUT` | automatic, only while nothing of the turn has reached the user | 3 · 5, 10, 20 s | — (a model turn has no side effects) | none | resume (ends `interrupted`) | none needed |
| context overflow | `CONTEXT_OVERFLOW` | none | — | — | none | continue (compaction 5.1 prevents it) | none needed |
| invalid arguments | `INVALID_ARGUMENTS`, `INVALID_REQUEST`, `UNKNOWN_TOOL` | by the model (corrected call) | retry budget (5.6) | — | as the tool's policy | continue | none needed |
| permission denied | `PERMISSION_DENIED`, `APPROVAL_*`, `UNSUPPORTED_TASK` | none | — | — | the user decides | continue | none needed |
| tool failure | `TOOL_ERROR`, `TIMEOUT`, `INVALID_OUTPUT`, the ledger's `OUTCOME_UNKNOWN` | by the model | retry budget | yes; an unknown outcome is never repeated | as the tool's policy | continue | the ledger records the outcome |
| application unavailable | `APPLICATION_UNAVAILABLE` | automatic | 2 · 1, 3 s | **yes** | as the tool's policy | continue | non-idempotent calls are reported, not repeated |
| network failure | `NETWORK_ERROR` (also a handler's `ConnectionError`) | automatic | 2 · 1, 3 s | **yes** | as the tool's policy | continue | as above |
| budget exhausted | `BUDGET_EXCEEDED` | none | — | — | the user (raise the limit) | resume (ends `interrupted`) | completed steps kept |
| verification failure | verifier (5.9) | none | — | — | the user decides what to redo | none (ends `partially_completed`) | the failed checks are reported with their evidence |
| missing information | the planner's question | none: ask once | — | — | the user | continue | none needed |
| state failure | `CONTEXT_CHECKPOINT_FAILED`, `CONTEXT_RESTORE_FAILED` | none | — | — | none | none | the ledger keeps completed steps |
| cancelled / internal | `TASK_CANCELLED`, `INTERNAL_ERROR`, `MODEL_ERROR` | none | — | — | none | none | completed steps kept |

`MODEL_ERROR` (any other answer of the model server, for example HTTP 400) is not repeated: the same request could fail the same way again.

## 2. Mechanisms

- **Model turns.** The loop repeats a failed turn, together with counting its prompt (which also needs llama-server), but only while none of the turn's text has been streamed. Each repeat yields SSE `agent_status` `retrying_model` ("The model is not available (MODEL_UNAVAILABLE); trying again in 5 s", with `attempt`) and a `retry` task event. The total duration budget bounds the waits, and a cancellation stops them. `SOLOMON_MODEL_RETRIES` (0–3, default 3) can lower the count.
- **Compaction check.** If counting fails between rounds, the compaction decision waits until after the next turn (a `retry` event with `what: compaction_check`, `postponed: true`).
- **Tool calls.** For an idempotent tool whose application or network is unavailable, `_routed_execute` repeats the call after 1 s and then 3 s. Each repeat is a `retry` event and counts against the retry budget. A non-idempotent call is never repeated automatically: the model gets the error.
- **Corrections by the model.** A call to a tool whose previous call failed counts as a retry. Past `SOLOMON_TASK_MAX_RETRIES` the call is refused without running (5.6), which ends correction loops.
- **Repeats of side effects.** The execution ledger (5.1) answers an identical completed non-idempotent call from its record and refuses one whose outcome is unknown. That holds for resumed tasks too (5.5).
- **Resumable stops.** A task stopped by an unavailable model (after its retries) or by a used-up budget ends `interrupted` with a recovery checkpoint and a `failure` event (class, `task_recovery`, action). `POST /tasks/{id}/resume/stream` continues it, and resumed budgets count on from where they were, so raising the limit is enough. Other stops end `failed` or `cancelled`.
- Every tool-call event carries its failure class.

## 3. Verified

- Tests:
  - `tests/unit/test_recovery.py`: every class has a complete, bounded policy; every code is classified; non-idempotent operations are never repeated automatically; which stops are resumable.
  - `tests/integration/test_recovery_api.py`:
    - two failed turns followed by success;
    - retries exhausted, so the task is `interrupted`, then resumed without repeating its call;
    - a budget stop resumed after raising the limit;
    - an idempotent call repeated once;
    - a non-idempotent call not repeated;
    - a counting failure between rounds.
  - `test_tool_executor.py`: typed unavailable and network failures.
  - Full suite: 1298 passed, 1 skipped.
- Live, Qwen3.5-4B, 8-set report task. `llama-server` was killed with `SIGKILL` after the third average, and the Runtime Manager restarted it in about 4 s. The compaction check was postponed, the next turn waited 5 s (`retrying_model` attempt 1), and the task went on and finished `completed` in 59 s: 8 averages, 1 workbook, 1 validation, all 10 calls `ok`. Before this fix, the same test ended the task with `MODEL_UNAVAILABLE` 0.2 s after the kill. The workbook's contents were not checked in this run.

## 4. Limits

- A turn that had already streamed text when the model failed is not repeated. The user would see the text twice. The task ends `interrupted` and can be resumed.
- No tool in SOLOMON reports `APPLICATION_UNAVAILABLE` yet. The Excel tools work on files. The mechanism is ready for the application, browser and GUI tools of Phase 6+.
- Rollback is not available for any tool today. The ledger, approvals and never repeating unknown outcomes limit the harm instead.
