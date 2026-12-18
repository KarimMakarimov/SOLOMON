# Context Manager (task 5.1)

> Status: **implemented and tested** (2026-12-18, branch `phase5/context-manager`).
> Design and owner decisions: `TASK_5_1_CONTEXT_MANAGER_DESIGN.md` (D1–D5 approved as proposed).
> Model: `docs/benchmarks/2026-12-18-model-selection-phase5.md`.
> Legend: **[implemented]** is in the code and covered by tests; **[verified live]** was also run against the real model; **[planned]** is not built yet.

The Context Manager keeps every model request inside the model's context and lets one task outgrow the context. It counts tokens exactly, composes the prompt by priority, records every tool call before it runs, writes a validated checkpoint when the context fills up, and continues the task in a new logical context. llama-server is not restarted. PostgreSQL is authoritative; the model only ever sees state derived from SOLOMON's own records.

## 1. Modules

| Module | Responsibility |
|---|---|
| `backend/llm/profiles.py` | Model profile per GGUF family: output reserve, `chat_template_kwargs` (Qwen3.5: thinking off), temperature. Changing the model needs only a profile entry. |
| `context/tokens.py` | `LlamaServerTokenCounter`: `/props` (n_ctx per slot, slots, model, template), `/apply-template` + `/tokenize`; typed errors. |
| `context/budget.py` | `ContextBudget`: limit, usable, compaction threshold, `max_tokens` per turn. |
| `context/composer.py` | Prompt composition by priority; elision of old tool rounds; pre-flight overflow. |
| `context/ledger.py` | Execution ledger: argument digest, records before and after a handler, replay decisions. |
| `context/checkpoint.py` | Checkpoint schema v1 (pydantic, `extra="forbid"`), deterministic builder, validation, rendering for the model. |
| `context/summarizer.py` | Optional model summary of the dropped conversation, sanitised, never trusted as evidence. |
| `context/store.py` | `ContextStore` contract; `PostgresContextStore` (saved chats) and `InMemoryContextStore` (temporary chats, tests). |
| `context/manager.py` | `ContextManager` (per API process) and `TaskContext` (per request): the `RunContext` the agent loop calls. |
| `migrations/0002_context_manager.sql` | `tasks`, `tool_executions`, `context_checkpoints`, `context_sessions`. |

The agent loop (`agent/loop.py`) knows only the `RunContext` protocol: `prepare_turn`, `turn_finished`, `recorded_result`, `execute`, `round_finished`. Without a context the loop behaves as before 5.1.

## 2. Token accounting [implemented, verified live]

- The request is rendered by llama-server with the GGUF's own chat template (`POST /apply-template` with `messages`, `tools` and the profile's `chat_template_kwargs`) and tokenized (`POST /tokenize`, `add_special`, `parse_special`). No character estimates.
- Live check (`tests/integration/test_context_live.py`, `requires_llm`): the count equals `usage.prompt_tokens` of the following completion; `/tokenize` answers while another request is generating.
- `n_ctx` per slot comes from `/props` (`default_generation_settings.n_ctx`) and is re-read when the model file changes. Nothing is hard-coded: the old `-c 8192` is gone; llama-server is started with `-c SOLOMON_LLAMA_CONTEXT × SOLOMON_LLM_CONCURRENCY -np SOLOMON_LLM_CONCURRENCY` (default 32 768 × 1).
- Single texts (tool results, history items) are counted with `/tokenize` and cached (LRU, 4096 entries).
- Counter failures: llama-server unreachable or 503 → `MODEL_UNAVAILABLE`; other replies → `MODEL_ERROR`. A failed count never falls back to an estimate.

## 3. Budget [implemented]

```
limit       = min(n_ctx per slot, SOLOMON_CONTEXT_LIMIT_TOKENS or ∞)
usable      = limit − output reserve (profile: 2 048 Qwen3.5, 4 096 GPT-OSS; or SOLOMON_CONTEXT_RESERVE_TOKENS) − safety (256)
compact_at  = usable × SOLOMON_CONTEXT_COMPACT_PERCENT (75 %)
max_tokens  = max(reserve, limit − prompt − safety)          sent with every turn
```

A budget with less than 1 024 usable tokens is a configuration error. `SOLOMON_CONTEXT_LIMIT_TOKENS` lowers the limit for tests and for desktops that need a smaller KV cache.

## 4. Composition [implemented]

Order of priority (pinned parts first):

1. system prompt, with the task state block after a handoff;
2. tool schemas (all six tools: 1 392 tokens with Qwen3.5);
3. the user's request, plus the progress note after a handoff;
4. the current task's transcript, in whole rounds (an assistant message with tool calls and all of its results). Rounds older than `SOLOMON_CONTEXT_KEEP_TOOL_ROUNDS` (2) have results longer than `SOLOMON_CONTEXT_ELIDE_TOOL_TOKENS` (300) replaced by a reference `{"result_ref": "exec:<id>", "summary": …}` and long call arguments by `{"_elided": …}`;
5. selected documents, capped at 35 % of the usable budget;
6. earlier conversation history, newest first, as much as fits (the API offers up to 200 messages).

If the pinned parts alone exceed `usable`, the request is refused before the model is called: `CONTEXT_OVERFLOW` (413). A server-side overflow is read from llama-server's structured `exceed_context_size_error` (`n_prompt_tokens`, `n_ctx`) and is also `CONTEXT_OVERFLOW`.

## 5. Execution ledger and idempotency [implemented]

Every tool call of a task gets a `tool_executions` row **before** its handler runs (`started`), then `completed` / `failed`. The key is (task, tool, SHA-256 of canonical arguments). Results are stored up to 256 KiB (redacted preview of the arguments, digest of the result).

| Earlier record of the same call in this task | Read-only tool (`idempotent=True`) | Tool with side effects |
|---|---|---|
| none | run | run |
| completed | run again (a read must see current state) | **not run**: the recorded result is returned with a note, a replay row points to the original (`deduplicated_from`) |
| failed before the handler (unknown tool, invalid arguments, permission, approval denied/expired) | run | run |
| failed in the handler, timed out, or still `started` (crash) | run | **not run**: `OUTCOME_UNKNOWN`, the model is told to check the result instead of repeating the action |

Deviation from the design (documented there): the design had "completed → replay" for every tool; reads are re-run because a stale read would be wrong.

Idempotent today: the three calculators, `read_excel_workbook`, `validate_excel_workbook`. `create_excel_workbook` is not.

## 6. Compaction, checkpoint and handoff [implemented, verified live]

**Trigger** (checked after each round, never inside one): pinned tokens ≥ `compact_at`, and compacting would free real room (the transcript grew by `max(256, usable/8)` since the last handoff, or the next round could overflow), and more than `keep_tool_rounds` rounds are in the current context (unless near the limit).

**Steps** (`TaskContext._compact_and_handoff`):

1. task → `compacting`;
2. build the checkpoint **deterministically** from the task row, the ledger and resolved artifacts (sequence = last + 1, parent = active checkpoint);
3. optional model summary of the dropped conversation history (only `sections.history`, not tool evidence), sanitised: redaction, length caps, unknown identifiers removed;
4. validate (§7), insert as `validated`, read it back from the store and validate the stored body again;
5. open a new `context_sessions` row (`building`), task → `restoring`;
6. rebuild the context: system + task state, tools, request + progress note, the newest transcript rounds that fit (tries 2/1/0 rounds and 40/10 listed calls until it is below the threshold);
7. restoration checks: task id, completed steps equal the ledger's rounds, budgets carried over, the tools offered are a subset of the registry, every tool result has its call, the result fits, the state block is present;
8. only then: checkpoint → `active` (previous → `superseded`), new session `active`, old session `retired`, task → `running`, old checkpoints pruned to `SOLOMON_CHECKPOINT_RETENTION` (the active one is always kept); the loop continues with the new messages and SSE gets `agent_status` `context_compacted` (`round`, `checkpoint_id`, `tokens_before`, `tokens_after`).

If the rebuilt context would not be smaller, the handoff is skipped and the checkpoint stays as the recovery point. If any step fails: new session `failed`, checkpoint `invalid`, and the task keeps its current context if that still fits, otherwise it ends with `CONTEXT_CHECKPOINT_FAILED` / `CONTEXT_RESTORE_FAILED` / `CONTEXT_OVERFLOW`. Nothing authoritative is deleted.

**What the model sees after a handoff.** The system message gets a block `TASK STATE (authoritative, from SOLOMON's records)`: task id, artifacts with their download links, tools named in the request that were not called yet, the rule "only the calls listed happened; never invent a result or a link", the next step, and the optional summary under a header that marks it as unverified. The list of calls made, with short arguments and results, follows the user's request as a `[SOLOMON progress note, not written by the user]`. Live runs showed that the 4B model followed a list placed next to the request much better than the same list in the system message.

## 7. Checkpoint validation [implemented]

A checkpoint is untrusted until all of these pass:

- schema v1 (unknown fields rejected) and a supported version;
- `body_sha256` over the canonical stored body (tampering is detected);
- task and conversation match the task row;
- the executions equal the ledger (ids, tools, status, result digests), approvals match their records;
- artifacts exist and match their size/digest (a missing one is a warning that the model sees as `MISSING`);
- no secrets (redaction scan after SOLOMON's own UUIDs, digests and timestamps are removed; see TD-27);
- lineage: sequence higher than every earlier one, not used before, parent = the active checkpoint.

No hidden reasoning is stored: `reasoning_content` is never read, and the summary is generated from the visible conversation only.

## 8. Recovery and clean-up [implemented, verified live]

- At API start-up, tasks still `running` / `compacting` / `restoring` / `waiting_for_approval` become `interrupted`; `started` executions become `unknown`; open sessions become `failed`; each interrupted task gets a `recovery` checkpoint (recorded in the audit `audit_started` event).
- The next request in that conversation receives the interrupted task's state once (what was done, which outcomes are unknown); the old task is then closed as `failed` / `INTERRUPTED`. Automatic resumption of the interrupted task is planned for 5.7.
- Temporary chats use the in-memory store and forget the task when it ends.
- Clean-up removes only superseded checkpoints beyond the retention count of finished tasks. Tasks, executions, active checkpoints, artifacts and audit records are never deleted.

## 9. Verification

### Automated (actual output, 2026-12-18)

`backend/run_tests.sh -q`: **1159 passed, 1 skipped in 52.30 s**. Context-specific: ~46 unit tests (`tests/unit/test_context_manager.py`), the store contract against both stores including PostgreSQL in a temporary schema (`tests/integration/test_context_store.py`), the agent-loop golden tests with a long streamed task that is compacted and continues (`tests/integration/test_agent_loop.py`), migration tests against the live database at version 2. With the model running, `tests/integration/test_context_live.py`: 3 passed (count equals `usage.prompt_tokens`; structured overflow; tokenize during generation).

### Live end-to-end (Qwen3.5-4B Q4_K_M, thinking off, temperature 0.7)

Request (Russian): call `calculate_average` separately for each of 8 (or 12) number sets, create one workbook with a sheet "Средние", validate it, give the link. The context limit was lowered so that the task crosses it.

| Runs | Limit / sets | Code state | Result |
|---|---|---|---|
| 1 | 6 000 / 8 | first version | Handoff worked (3 637 → 3 429 tokens), but the answer claimed a validation that never ran and gave an invented link. Fixed: summary only of dropped history, links in the state, "not called yet" list, "only listed calls happened". |
| 2 | 6 000 / 8 | + fixes | Compaction every round and the model restarted the task each time until the 25-round limit. Fixed: compaction only when it frees room; progress note next to the request. |
| 3–6 | 6 000 / 8 | + fixes | Run 3: no tool call at all, two averages wrong (model). Runs 4–6: all calls, correct workbooks, 1–2 handoffs; run 6 answered two wrong numbers although the workbook was right. Fixed: arguments shown next to each result. |
| 7–8 | 6 000 / 8 | + arguments | Run 7: after a handoff the model repeated `calculate_average` calls until the tool-call cap, then said honestly that validation could not run. Run 8: after validation it created a second, larger workbook; the rebuilt context did not fit, checkpoint marked `invalid`, task ended with `CONTEXT_OVERFLOW` (correct behaviour, TD-29). Fixed: call list moved into the progress note. |
| 9–11 | 6 000 / 8 | final | 3/3 crossed the limit (1–2 handoffs each), all tools called, validation passed, real links. Workbook values correct in 9 and 11; in 10 the model filled the workbook with invented rows on its first `create` call, before any handoff. |
| 12–14 | 8 192 / 12 | final | 12: correct (1 handoff). 13: no `calculate_average` calls, two values wrong, no handoff (model). 14: two handoffs; after the first the model created a second workbook with an extra wrong row, and the answer gave set 1 as 16.5 although the tool and the workbook had 18.0. |
| crash | 8 192 / 12 | final | API killed (`kill -9`) in round 5. The Runtime Manager restarted it in 2 s; the task became `interrupted`, a `recovery` checkpoint was written, the session `failed`. A follow-up message got a correct account of what had been done (12 averages, workbook, validation, the real link), checked against the ledger; the old task was then `failed` / `INTERRUPTED`. |

Database after runs 4–14 and the crash run (16 tasks): 0 identical side-effect calls executed twice in one task, 0 replays needed, 0 open sessions, at most one active checkpoint per task (3 tasks never reached the threshold and have none); 1 checkpoint `invalid` and 2 sessions `failed` from run 8 (the failed rebuild and the task's own session), 1 session `failed` from the crash run.

**What this shows.** The mechanism works on the real model: exact counts, handoffs without restarting llama-server, no duplicate side effects, overflow reported correctly, recovery after a crash. **What it does not show.** The 4B model's own reliability: in the final 6 runs, 3 had a correct workbook and a correct answer; the failures were invented rows, a skipped tool and a misquoted number (TD-28). Two of the three failures happened without any handoff. Checking the answer against tool evidence is task 5.9.

## 10. Limits and planned work

- Model reliability (TD-28): step verification against tool evidence (5.9), sampling by evaluation (5.10), follow-up model benchmark (download approval needed).
- Fixed prompt floor with small limits (TD-29): tool router (5.4).
- Redaction of UUID digit groups (TD-27).
- Deduplication across tasks (the same side effect requested again in a new message) is not done; a new request is a new task.
- The document context builder still selects by characters; the composer caps it by tokens.
- The Flutter client shows a handoff only as a status line.
- Interrupted tasks are reported, not resumed automatically (5.7).
