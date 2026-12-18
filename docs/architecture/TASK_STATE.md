# Task State Manager (roadmap 5.5)

Code: `backend/orchestrator/state.py` (states, transitions); `context/store.py` (`transition_task`, `append_task_event`, `task_events`, both stores); `context/manager.py` (`TaskContext._transition`, verification on finish, cancellation, `ContextManager.resume_task` / `cancel_task`); `api.py` (endpoints). Migration 0005.

## 1. States

The master prompt's states, in the project's lower-case convention, plus `interrupted`:

```
created → planning → ready → running ⇄ waiting_for_tool
                       │        ⇅            ↑
                       │  waiting_for_approval
                       │      running → compacting → restoring → running
                       │      running → verifying → completed | partially_completed
planning → completed (the plan is a question to the user)
any active state → failed | cancelled | interrupted (found unfinished at start-up)
interrupted → recovering → running …   (resume)
interrupted → failed (superseded by a new request) | cancelled
```

- **Terminal:** `completed`, `partially_completed`, `failed`, `cancelled`; nothing leaves them.
- **Active:** every state a process works in; a restart marks them `interrupted`.
- The full table is `TRANSITIONS`. A move outside it, or from a status other than the one the caller expected, raises `InvalidTransition` and changes nothing.

## 2. How a change is recorded

`store.transition_task(task_id, to, expected=…, kind=…, details=…, **fields)` runs one database transaction:
1. lock the task row (`SELECT … FOR UPDATE`);
2. check the move;
3. update `status` and any counters;
4. append a `task_events` row (`seq`, `kind`, `from_status`, `to_status`, `details`).

`update_task` refuses `status`. The only way to change it is a recorded transition.

`task_events` is append-only: a trigger refuses `UPDATE`, and rows go only with their task (`ON DELETE CASCADE`). Details are short facts (ids, tool names, counts, outcomes), redacted and bounded to 2 000 characters each; tool output and prompts are not stored there.

| Event kind | When |
|---|---|
| `created` | task recorded |
| `state` | every transition; tool calls are `running → waiting_for_tool → running` with call id, tool, plan step, execution id, ok and error code |
| `routed` | the Agent Router's decision |
| `step_completed` | the ledger first shows a planned step done |
| `step_failed` | the task ended without a planned step |
| `verification` | on finishing: missing planned steps, last result of each `validate_*` tool, outcome |
| `approval_resolved` | the user's decision on a waiting call |
| `cancel_requested`, `cancelled`, `resumed`, `superseded` | see below |

## 3. Requirements → mechanism

| Requirement | How |
|---|---|
| Persist state | `tasks.status` (PostgreSQL for saved chats; temporary chats keep nothing) |
| Record transitions | `task_events`, written in the same transaction as the status |
| Completed / failed steps | `step_completed` / `step_failed` events; step status itself is always derived from the execution ledger |
| Tool calls | `tool_executions` (5.1 ledger) plus the `waiting_for_tool` events |
| Verification results | `verification` event; the run ends `partially_completed` when a planned tool step is missing or the last validation failed (the full verifier is 5.9) |
| Recover after restarts | start-up marks active tasks `interrupted`, with a recovery checkpoint (5.1) and an event |
| Prevent duplicate execution | a resumed task keeps its id, so the ledger answers already completed non-idempotent calls from its records and never repeats a call whose outcome is unknown |
| Cancellation | `POST /tasks/{id}/cancel` |
| Resumption | `POST /tasks/{id}/resume/stream` |
| Auditable history | `task_events` in `GET /tasks/{id}` (`events`, newest 300, and `events_total`) |
| Conversation not authoritative | resuming builds the context from the checkpoint, plan, routing and ledger only; no chat history |

## 4. API

- `POST /tasks/{id}/cancel`:
  - **Running in this process:** returns `{"cancellation": "requested"}`. The task stops at its next model turn or tool call (a model turn in progress is not interrupted) with SSE `error` `TASK_CANCELLED` (HTTP status 409 for the non-streaming path). Completed steps are kept.
  - **Interrupted or left over:** ends at once with `{"cancellation": "cancelled"}`.
  - **Responses:** 409 for an ended task, 404 for an unknown one.
- `POST /tasks/{id}/resume/stream` (saved chats only): continues an `interrupted` task under the same id and streams like a chat message (first event `agent_status` `resuming`). It saves the original request and the answer to the chat. Returns 409 unless the task is interrupted and 404 if it is unknown.
- Closing a chat stream still cancels its task.
- The SSE `plan` event carries `task_id` (so a client can cancel); the `complete` status carries `task_id` and the final `task_status`.

## 5. Verified

- Tests:
  - the transition contract on both stores (order, refusals, terminal states, redaction);
  - the full history of a planned run, partially completed, a question ends from planning;
  - cancelling a running task between two tool calls; cancelling interrupted and unknown tasks;
  - a resumed task does not repeat a non-idempotent call;
  - a state-machine coverage test.
  - Full suite: 1263 passed, 1 skipped with the stack running.
- Live, Qwen3.5-4B, default context limit:
  - **Crash and resume:** the 8-set report task. The API process was killed with `SIGKILL` after three averages. The Runtime Manager restarted it, and start-up marked the task `interrupted`. `POST /tasks/{id}/resume/stream` finished in 30 s with status `completed`. The ledger shows the 8 averages each run once, one workbook and one validation. The workbook values are right, the link is real, and the chat holds the request and the answer.
  - **Cancel:** another run was cancelled after two averages. The stream ended with `TASK_CANCELLED` right after the call in progress. The task is `cancelled` with 2 tool calls and `step_failed` events, nothing was saved to the chat, and a second cancel returned 409.

## 6. Limits

- Cancellation takes effect between model turns and tool calls. A call waiting for approval runs until the approval is decided or times out, then stops.
- Cancelling and resuming work in one API process (one SOLOMON instance). A second instance would not see the first one's running tasks.
- The Flutter client has no cancel or resume controls yet (TD-31). It stops a task by closing the stream.
- Budgets across a resumed task's runs are counters only; limits come with 5.6.
