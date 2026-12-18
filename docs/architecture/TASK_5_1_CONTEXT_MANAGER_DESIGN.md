# Task 5.1 — Context Manager: findings and proposed design

> Status: **approved as proposed (D1–D5) and implemented** (2026-12-18). The as-built description, deviations and verification are in `CONTEXT_MANAGER.md`; this document is kept as the design record.
> Branch at the time of writing: `phase4/system-status` @ `2ce66e0` (clean).
> Model assessment: `docs/benchmarks/2026-12-18-model-selection-phase5.md`.

Legend: **[current]** = verified in the code today; **[proposed]** = this design.

---

## 1. Current implementation findings

### 1.1 Repository and Git state [current]

| Fact | Evidence |
|---|---|
| Working branch `phase4/system-status`, clean tree. | `git status` |
| **None of Phases 1–4 is on `main`.** `main` = `origin/main` = `c70c81a`; `phase4/system-status` is 23 commits ahead (`898b3c5` … `2ce66e0`), stacked branch by branch. Only `phase3/api-token` exists on `origin`. | `git log main..HEAD` |
| A second worktree `.claude/worktrees/wizardly-goldberg-918f3c` (branch `claude/wizardly-goldberg-918f3c` @ `400335f`) holds **uncommitted work** resolving TD-25 (llama-server API key, `security/secret_file.py`, `test_model_server_access.py`, 14 files, +707/−95). It is based on 4.2, not on 4.5, and is not in the current branch. Preserved untouched. | `git -C … status` |
| Test baseline before 5.1: `backend/run_tests.sh` → **1 066 passed, 1 skipped** (39.5 s, 2026-12-18). Flutter tests not re-run (frontend untouched). | `run_tests.sh -q` |
| Model server port is **8080** (ADR-001), not 8081 as the master prompt says. | `settings.py`, benchmark report |
| llama.cpp: source tree HEAD `1a7536af0` (2026-12-15) but the binary reports `build 13326, commit 0da2b846c` — the binary was not built from the current checkout. | `git -C ~/Projects/llama.cpp log -1`, `llama-server --version` |
| Hardware verified: Ryzen 7 7435HS (16 threads), 15 GiB RAM + 4 GiB swap (1.1 GiB in use before tests), RTX 4050 Laptop 6141 MiB, driver 580.196.07, CUDA 13.0.88, Ubuntu 24.04.5, kernel 7.0.0-44. Blender 4.0.2 installed. | `free`, `nvidia-smi`, `nvcc` |

### 1.2 Where each responsibility lives today [current]

| Responsibility | Location | State |
|---|---|---|
| Model client | `api.py` module-level `OpenAI(...)`, timeout 300 s / connect 5 s, no retries | works |
| Concurrency | `llm/gateway.py` — one model turn at a time, slot per round, `MODEL_BUSY` after 120 s | works |
| Typed model errors | `llm/errors.py` — `CONTEXT_OVERFLOW` exists, detected by **substring match** on the server's 400/413 text | works, fragile |
| Agent loop | `agent/loop.py` `run_agent()` — mutates one `messages` list, ≤ 25 rounds + 1, ≤ 20 tool calls | works |
| Request parameters | `agent/model.py` `ModelSettings` — temperature 0.7 hard-coded (TD-16), **no `max_tokens`** (generation can run to the end of the context) | gap |
| System prompt | `api.py` `SYSTEM_MESSAGE` (one string, also holds the security rules for documents) | works |
| History | `api.py` endpoints: last **20 messages** by id, no token accounting; `messages` stores only user + final assistant text (TD-05) | gap |
| Document context | `document_context_builder.py`: ≤ 5 documents, **14 000 chars** total, 5 000 per document, appended to the last user message | char-based |
| Tool schemas | `TOOL_REGISTRY.openai_schemas()` — all 6 tools on every turn | **1 392 tokens** (Qwen3.5 tokenizer, measured) |
| Tool results | `ToolResult.to_model_json()` — **no size cap** on successful results (only error messages are truncated); kept in `messages` for the rest of the run | gap |
| Tokenization | **none** anywhere | gap (TD-04) |
| Context size | `runtime/config.py` `LLAMA_CONTEXT = 8192` hard-coded; llama-server started without `-np`, so it uses 4 slots with a unified KV cache | hard-coded |
| Task / checkpoint / handoff | **none** — there is no `task_id`; the only unit is a conversation (`conversations`, `messages`) | missing |
| Execution ledger / idempotency | none; the audit trail (`logs/audit.jsonl`) records tool calls but is append-only forensics, not queryable state | missing |

### 1.3 Context risk today [current, measured]

Worst case of one request = system prompt (~450 tokens) + 6 tool schemas (1 392) + 20 history messages × up to 20 000 chars + documents 14 000 chars + up to 25 rounds of tool calls and unbounded tool results. With `-c 8192` this overflows easily; the server answers HTTP 400 and the user sees `CONTEXT_OVERFLOW` only if the message text matches one of five words. Within a single run nothing is ever trimmed.

### 1.4 Technical debt relevant to 5.1 [current]

| ID | Status | Effect on 5.1 |
|---|---|---|
| TD-04 no context budgeting | open | **solved by this task** |
| TD-05 tool calls/results not persisted | open | the execution ledger (§6) persists them — partially solved |
| TD-13 sync endpoints | open (LLM part solved in 4.4) | token-count calls add short blocking HTTP calls in the worker thread; summarisation takes a gateway slot like any turn. No new concurrency. |
| TD-15 typed errors | partially open (`BUDGET_EXHAUSTED`, tool failures) | 5.1 adds `CONTEXT_CHECKPOINT_FAILED` / `CONTEXT_RESTORE_FAILED`; `BUDGET_EXHAUSTED` stays for 5.6 |
| TD-16 temperature 0.7 | open | sampling moves into the model profile (§3.3); values are not changed in 5.1 |
| TD-25 llama-server without API key | **fixed in the uncommitted worktree, not here** | the token counter must send the key once that work is merged |
| TD-26 re-ask after denial | open | the ledger makes "same call already denied in this task" detectable (not implemented in 5.1) |

### 1.5 Roadmap mismatch [current]

`REFACTOR_ROADMAP.md` Phase 5 is numbered 5.1 Context · 5.2 task persistence · 5.3 budgets · 5.4 planner · 5.5 sampling · 5.6 split `api.py`. The master prompt v2.1 numbers 5.2 planner · 5.3 agent registry · 5.4 tool router · 5.5 task state · 5.6 budgets · 5.7 recovery · 5.8 loop · 5.9 verification. Proposed: rewrite the Phase 5 table to v2.1 when 5.1 is documented (owner decision D4).

---

## 2. What the Context Manager must add

1. Exact token accounting with the active model's template and tokenizer.
2. A configurable budget derived from the server's effective `n_ctx`, with an explicit output reserve.
3. Composition of the prompt from typed sections with priorities and pinning, instead of "last 20 messages".
4. Compaction before the limit: deterministic elision of old tool results, then a checkpoint and a new logical context.
5. A persistent, validated, task-bound checkpoint built from authoritative records.
6. Logical session handoff without restarting llama-server, with programmatic restoration checks.
7. An execution ledger so a handoff, crash or restart never repeats a completed or possibly-completed non-idempotent action.
8. Correct `CONTEXT_OVERFLOW` (pre-flight, structured) and safe failure when checkpointing is impossible.

---

## 3. Token accounting design [proposed]

### 3.1 Source of truth: the model server itself

`POST /apply-template` renders `messages` + `tools` (+ `chat_template_kwargs`) with the GGUF's own Jinja template; `POST /tokenize` (`add_special`, `parse_special`) tokenizes the result with the model's own vocabulary.
**Verified in all 8 benchmark runs (GPT-OSS-20B, Qwen3.5-4B, Qwen3.5-9B, thinking on and off):** this count equals the server's `usage.prompt_tokens` exactly — e.g. 926 = 926 (GPT-OSS), 1 430 = 1 430 (Qwen3.5) for a request with the six tools (benchmark report §3.3). No character heuristics, no second tokenizer in Python, nothing model-specific in SOLOMON.

```
TokenCounter (Protocol)            # backend/context/tokens.py
  count_text(text) -> int
  count_prompt(messages, tools, template_kwargs) -> int      # exact, template included
  context_info() -> ContextInfo(n_ctx, n_slots, model_id, template_sha256)

LlamaServerTokenCounter            # the only implementation for llama.cpp
  - per-message token cache keyed by sha256(role|content|tool_calls) + model_id
  - segment counts (cheap, cached) for budgeting; one exact count of the final prompt per turn
  - template overhead = exact − Σ segments, measured per request (not assumed)
FakeTokenCounter                   # tests only: deterministic, configurable overhead
```

- Lives behind the LLM Gateway (`gateway.token_counter()`), so it uses the same base URL, key (after TD-25) and identity check.
- `/tokenize` and `/apply-template` do not take an inference slot and do not hold the gateway semaphore. Whether they answer promptly while a long generation runs is **not yet verified**; a `requires_llm` test covers it (§11).
- If the server is down the counter raises `MODEL_UNAVAILABLE` — the model could not be called anyway. Checkpoint creation never needs the counter (§5), so model unavailability never blocks saving state.
- `ContextInfo` is read from `GET /props` (`default_generation_settings.n_ctx`, `total_slots`, model path/alias, SHA-256 of `chat_template`) and cached until the gateway sees a different model identity (the Runtime Manager already checks identity on every (re)start).

### 3.2 Budget

```
n_ctx_slot        = /props n_ctx (per slot)                         # never hard-coded
limit             = min(n_ctx_slot, SOLOMON_CONTEXT_LIMIT_TOKENS or ∞)   # override for tests/e2e
reserve_output    = profile.reserve_output_tokens   (e.g. 4096 thinking, 1536 non-thinking)
safety_margin     = SOLOMON_CONTEXT_SAFETY_TOKENS   (default 256)
usable            = limit − reserve_output − safety_margin
compact_at        = SOLOMON_CONTEXT_COMPACT_RATIO × usable   (default 0.75)
```

Every model request gets `max_tokens = limit − exact_prompt_tokens − safety_margin` (≥ `reserve_output`), so generation can no longer silently run into the end of the context. **Verified:** llama-server accepts a request whose prompt fits but prompt + `max_tokens` does not, and simply stops at the end of the context with `finish_reason: "length"` (951–987 of 2 000 requested tokens on all three models) — the server does not protect the output reserve, SOLOMON must.

Runtime change: start llama-server with `-np $SOLOMON_LLM_CONCURRENCY` (default 1) and `-c` from settings/profile instead of `LLAMA_CONTEXT = 8192`. With 4 slots on a unified KV cache, four requests could together exceed the cache in the middle of generation; with `-np` equal to the gateway concurrency each request owns its slot.

### 3.3 Model profile (isolation of model-specific logic)

`backend/llm/profiles.py` [proposed]: a small table keyed by GGUF identity (`general.name`/file name from `/props`) with `chat_template_kwargs` (e.g. `enable_thinking`), `reserve_output_tokens`, recommended `n_ctx`, sampling defaults, and capability flags (`tools`, `json_schema`, `vision`). Unknown model → conservative defaults. The Context Manager, agent loop and tools only see numbers from the profile, never a model name.

---

## 4. Context composition [proposed]

The prompt is assembled from typed sections; each has a priority, a pin flag and an optional cap (fraction of `usable`).

| # | Section | Pinned | Trimming rule |
|---|---|---|---|
| 1 | System instructions incl. security rules | yes | never |
| 2 | Tool schemas (allowed tools; per agent from 5.3) | yes | never (selection by agent later) |
| 3 | Task state block, rendered from the checkpoint | yes | never; compact rendering |
| 4 | Active user request | yes | never — if 1–4 do not fit: `CONTEXT_OVERFLOW` naming the part |
| 5 | Current-run transcript (assistant tool calls + tool results) | pairs pinned | older results elided (below); a call and its result are never separated |
| 6 | Pending approvals and unknown-outcome executions | yes | never |
| 7 | Selected document excerpts | no | cap 35 % of `usable`; builder receives a **token** budget |
| 8 | Recent conversation | no | newest first until the budget is used |
| 9 | Summary of older conversation (from the latest checkpoint) | no | bounded (≤ 800 tokens) |
| — | Output reserve | — | always kept free |

Algorithm per model turn (`ContextComposer.fit()`):
1. Count pinned sections; if `> usable` → `CONTEXT_OVERFLOW` before calling the model.
2. Elide tool results older than the last `K` rounds (default 2) whose size exceeds `E` tokens (default 300): replace the content by `{"ok":…, "result_ref":"exec:<execution_id>", "summary":"<first N chars, deterministic>"}`. Full results stay in the ledger. Pairing and ids are untouched.
3. Fill optional sections by priority within their caps.
4. One exact `count_prompt()`; if over (template overhead), drop the lowest-priority optional item and recount (≤ 3 iterations).
5. Report `ContextReport(prompt_tokens, by_section, elided, dropped, pressure)` for logs, `/system/status` and tests.

`pressure` = tokens the full un-trimmed state *would* need ÷ `usable`. When `pressure ≥ compact_at` at a round boundary, compaction (§5) runs before the next turn — not when the request already overflows.

The model always receives the messages produced by `fit()`; the authoritative in-run state (calls, results, approvals) is kept outside `messages` (ledger + run state), so trimming the prompt never loses data.

---

## 5. Compaction, checkpoint and session handoff [proposed]

### 5.1 Concepts kept apart

| Concept | Identifier | Lifetime |
|---|---|---|
| Conversation (UI chat) | `conversation_id` | until the user deletes it |
| Task | `task_id` | one objective; in 5.1 **one user request = one task** (5.2 adds planned multi-step tasks) |
| Logical model context ("context session") | `context_session_id` | from its construction to the next handoff |
| Runtime process | llama-server PID | independent; a handoff never restarts it |

### 5.2 Compaction steps

Triggered only at a **round boundary** (after all tool results of a round are recorded), never while a tool runs, never between a call and its result, and deferred while an approval is pending.

1. Detect `pressure ≥ compact_at` → task phase `COMPACTING`; no new model turn or tool call starts.
2. Build the **deterministic checkpoint** from authoritative records: task row, execution ledger, approvals table, artifact records, run counters. No model involved.
3. Optionally ask the model for a **conversation summary** of the part that will leave the context: separate turn through the gateway, JSON schema output (`summary`, `key_facts[]`, `open_questions[]`), input bounded to fit (chunked map→reduce if needed), output ≤ 600 tokens. It is *untrusted*: secrets redacted, size-capped, every referenced id must exist in the ledger, otherwise the item is dropped. On model unavailable / overflow / invalid JSON / timeout → skipped, `source = "deterministic"`.
4. Validate (§5.4) and persist (§7) in one transaction; status `validated`.
5. Handoff (§5.5). Only after restoration succeeds is the previous context retired.

### 5.3 Checkpoint schema v1

Pydantic v2 model (`backend/context/checkpoint.py`), stored as JSONB, `extra="forbid"`:

```json
{
  "checkpoint_version": 1,
  "checkpoint_id": "uuid", "parent_checkpoint_id": "uuid|null",
  "task_id": "uuid", "conversation_id": 42, "sequence": 3,
  "created_at": "2026-12-18T12:00:00Z",
  "reason": "threshold|handoff|recovery|shutdown",
  "source": "deterministic|deterministic+model_summary",

  "task": {
    "goal": "…", "constraints": ["…"], "acceptance_criteria": ["…"],
    "status": "running", "phase": "executing"
  },
  "steps": {
    "active": {"step_id": "round-5", "name": "…", "status": "pending"},
    "completed": [{"step_id": "round-1", "name": "…", "status": "completed|verified"}],
    "pending": [], "dependencies": {"round-5": ["round-4"]}
  },
  "agent": {"agent_id": null, "tools": ["calculate_average", "…"]},
  "executions": [{
    "execution_id": "uuid", "tool": "create_excel_workbook", "call_id": "…",
    "arguments_sha256": "…", "status": "completed|failed|unknown",
    "idempotent": false, "result_ref": "exec:uuid", "result_summary": "≤ 300 chars"
  }],
  "artifacts": [{"artifact_id": "uuid", "kind": "excel_workbook", "ref": "workbook:<uuid>",
                 "sha256": "…", "size_bytes": 12345}],
  "errors": [{"code": "TIMEOUT", "message": "…", "execution_id": "uuid|null", "at": "…"}],
  "pending_approvals": [{"approval_id": "uuid", "tool": "…", "arguments_sha256": "…", "expires_at": "…"}],
  "recovery": {"resume_from": "round-5", "unknown_outcome": ["uuid"], "notes": "…"},
  "next_action": "…",
  "conversation": {"included_up_to_message_id": 812, "summary": "… (untrusted)",
                   "key_facts": ["…"]},
  "model": {"model_id": "…", "n_ctx": 32768, "template_sha256": "…"},
  "budgets": {"rounds_used": 7, "tool_calls_used": 9, "prompt_tokens_total": 51234,
              "completion_tokens_total": 3120},
  "integrity": {"body_sha256": "…"}
}
```

Never stored: secrets, API tokens, raw tool arguments (only digests + the redacted preview already used by the audit trail), hidden reasoning (`reasoning_content` is never read — unchanged).
Paths: only opaque references (`workbook:<uuid>`), as today; never absolute paths.

### 5.4 Checkpoint validation (before persist and again before restore)

1. Schema (`extra="forbid"`, enums, sizes) and `checkpoint_version` supported.
2. `integrity.body_sha256` recomputed over the canonical JSON.
3. Cross-check with the database: every ledger execution of the task appears with the same status; no execution appears that the ledger lacks; pending approvals equal the `approvals` rows still `pending`; artifact refs resolve and `sha256` matches the file (missing → recorded error, checkpoint still valid but the restore marks the step for re-verification).
4. Secret scan with `security.redaction` → reject (never silently store).
5. `sequence` = previous + 1; `parent_checkpoint_id` = previous active.

### 5.5 Session handoff

1. Checkpoint persisted and `validated` (§5.4).
2. Confirm by reading it back from PostgreSQL (not from memory) and re-validating.
3. Create `context_sessions` row (`building`).
4. Rebuild system instructions (same source as today).
5. Render the task state block from the read-back checkpoint (marked "authoritative state from SOLOMON's records"; the summary is marked "model-written summary, may be incomplete").
6. Load the tool schemas allowed for the task.
7. Add the recent tail of the run transcript that fits (whole call/result pairs) and the active user request.
8. `fit()` + exact count ≤ `usable` — otherwise compact harder (fewer tail rounds, no summary) and retry once; then `CONTEXT_OVERFLOW`.
9. **Restoration checks** (§5.6). On success: session `active`, previous session `retired`, previous checkpoint `superseded`, task phase back to `executing`, continue the loop.

### 5.6 Restoration validation (programmatic, never "the model says it understood")

Task id equals; checkpoint version supported; task status resumable; active step equals ledger's next step; completed set equals ledger; pending approvals equal DB; every artifact ref resolvable; budgets carried over (counters are **not** reset by a handoff); every tool needed by pending work is in the loaded schema set; exact prompt tokens ≤ `usable`. Any failure → `CONTEXT_RESTORE_FAILED`, the previous context is kept (if it still fits) or the task stops as `FAILED` with recovery info — never a silent reset.

### 5.7 Safe cleanup

Deleted only after §5.6 succeeded: the in-memory message list of the retired context, and checkpoints beyond `SOLOMON_CHECKPOINT_RETENTION` (default 5 per task; failed/interrupted tasks keep all). Never deleted: artifacts, input files, audit log, `messages`, `tool_executions`, `tasks`, the checkpoint a running task points to.

---

## 6. Idempotency and the execution ledger [proposed]

`ToolSpec` gets `idempotent: bool` (default **False** = safe side). Calculators and `validate_excel_workbook` → `True`; `create_excel_workbook` → `False` (creates a new artifact each time).

Every tool call is recorded **before** it runs:

```
execution_id = uuid4 (stable for this call)
key          = (task_id, tool, arguments_sha256)
state        : started → completed | failed       (written by the executor wrapper)
on restart   : started without finish → unknown   (recovery scan)
```

Before executing a call the ledger is consulted for the same key in the same task:

| Previous state | Idempotent tool | Non-idempotent tool |
|---|---|---|
| none | execute | execute |
| completed | execute (see the implementation note below) | return the recorded result, flagged `deduplicated` — never re-run |
| failed | execute (retry; retry limits are 5.7) | execute only if the failure is known to precede the side effect (validation / approval denied / timeout in queue); else as `unknown` |
| unknown | execute | **not executed**: the model receives `OUTCOME_UNKNOWN` with the execution id; continuing needs verification or user approval |

**Implementation note (2026-12-18, during 5.1):** the approved table replayed completed *idempotent* calls too. That is wrong for reads: `read_excel_workbook` after `validate_excel_workbook` replaced the file must see the new file, not the earlier read. Idempotent calls therefore always run; they cannot duplicate a side effect by definition.

This covers the four recovery states from the master prompt (never started / started-not-completed / completed-not-recorded via `unknown` / completed-and-verified). "Completed but not recorded" cannot be distinguished from "started" without the tool's own verification, so it is treated as `unknown`.

---

## 7. Storage [proposed]

PostgreSQL is authoritative. Migration `0002_context_manager.sql`:

| Table | Purpose | Key columns |
|---|---|---|
| `tasks` | minimal task record (5.2/5.5 extend it) | `id UUID`, `conversation_id`, `goal`, `status` (`running/compacting/restoring/waiting_for_approval/interrupted/completed/failed/cancelled`), `active_checkpoint_id`, `created_at`, `updated_at` |
| `tool_executions` | execution ledger (TD-05) | `id UUID`, `task_id`, `call_id`, `round`, `tool`, `arguments_sha256`, `arguments_preview` (redacted), `idempotent`, `status`, `result JSONB` (≤ 256 KiB, else truncated + flag), `result_sha256`, `approval_id`, `started_at`, `finished_at`; index `(task_id, tool, arguments_sha256)` |
| `context_checkpoints` | checkpoints | `id UUID`, `task_id`, `sequence`, `version`, `reason`, `source`, `body JSONB`, `body_sha256`, `status` (`validated/active/superseded/invalid`), `created_at`; `UNIQUE(task_id, sequence)` |
| `context_sessions` | logical model contexts | `id UUID`, `task_id`, `checkpoint_id`, `status` (`building/active/retired/failed`), `prompt_tokens`, `started_at`, `ended_at` |

No JSON file cache in 5.1 (one source of truth; DB unavailable ⇒ the chat itself is unavailable today). If the owner wants a crash snapshot while the DB is down, it would be an atomic `tmp + fsync + rename` file, 0600 in a 0700 directory, with SHA-256 — decision D3.

---

## 8. Recovery strategy [proposed]

| Situation | Behaviour |
|---|---|
| API restart / crash during a run | Start-up scan: tasks in `running/compacting/restoring` → `interrupted`; `started` executions → `unknown` (non-idempotent) or re-runnable (idempotent); a minimal `recovery` checkpoint is built deterministically. The next message in that conversation renders the interrupted task's state (what was done, what is unknown) so the model does not redo it. Automatic resumption without a user message belongs to 5.5/5.8. |
| Crash in the middle of compaction | Nothing is retired before §5.6, so the previous checkpoint (or none) is still the active one; a half-written checkpoint has no `validated` status and is ignored. |
| llama-server restart | Context sessions survive (they are DB rows + a rebuildable prompt); the next turn rebuilds the prompt from the active checkpoint. Model identity change → new `ContextInfo`, budget recomputed, checkpoint `model` block updated. |
| Model unavailable during summarisation | Deterministic checkpoint only; handoff continues. |
| Model unavailable during the next turn | `MODEL_UNAVAILABLE` as today; state is already persisted. |

---

## 9. Error handling [proposed]

| Failure | Handling | Code to the client |
|---|---|---|
| Pinned sections exceed `usable` | pre-flight, no model call; message names the part (request / documents / task state) | `CONTEXT_OVERFLOW` (413, not retryable) |
| Server reports overflow anyway | parse `exceed_context_size_error` JSON (`n_prompt_tokens`, `n_ctx`) instead of substring matching; log the mismatch with our count | `CONTEXT_OVERFLOW` |
| Overflow while summarising | chunk or skip the summary | none |
| Invalid / schema-violating summary JSON | dropped, deterministic checkpoint | none |
| Checkpoint fails validation | not persisted; previous context kept if it fits, else task `failed` with recovery info | `CONTEXT_CHECKPOINT_FAILED` (new, not retryable) |
| DB write failure | transaction rolled back; same as above | `CONTEXT_CHECKPOINT_FAILED` |
| Restoration check fails | §5.6 | `CONTEXT_RESTORE_FAILED` (new) |
| Interrupted handoff / crash | §8 | — |
| Duplicate execution request | §6 ledger | tool result `deduplicated` / `OUTCOME_UNKNOWN` |
| Missing artifact | error in checkpoint, step re-verification required | tool/answer level |

---

## 10. Integration points (required file changes) [proposed]

New:
- `backend/context/__init__.py`, `tokens.py`, `budget.py`, `composer.py`, `checkpoint.py` (schema, builder, validator, renderer), `ledger.py`, `store.py` (PostgreSQL), `handoff.py`, `summarizer.py`, `recovery.py`
- `backend/llm/profiles.py`
- `backend/migrations/0002_context_manager.sql`
- tests listed in §11; `docs/architecture/CONTEXT_MANAGER.md`

Changed:
- `agent/loop.py` — optional `context` collaborator: `fit()` before each turn, compaction hook at round boundaries, task counters; behaviour unchanged when absent (existing golden tests keep passing)
- `agent/model.py` — `ModelSettings.max_tokens`, `extra_body` (template kwargs from the profile)
- `api.py` — create a task per request; history selection through the composer instead of `LIMIT 20`; executor wrapper writes the ledger; new error codes mapped
- `llm/errors.py`, `llm/gateway.py` — structured overflow parsing; `context_info()` / token counter
- `tools/spec.py` + builtin tools — `idempotent`
- `document_engine/context/document_context_builder.py` — accept a token budget (char limits remain as an upper bound)
- `settings.py` — `SOLOMON_CONTEXT_LIMIT_TOKENS`, `_COMPACT_RATIO`, `_SAFETY_TOKENS`, `_KEEP_TOOL_ROUNDS`, `_ELIDE_TOOL_RESULT_TOKENS`, `SOLOMON_CHECKPOINT_RETENTION`, `SOLOMON_LLAMA_CONTEXT`
- `runtime/config.py` — `-c` from settings/profile, `-np` = LLM concurrency
- `system_status.py` — context section (n_ctx, last prompt tokens, compactions, handoffs)
- docs: `CURRENT_ARCHITECTURE.md`, `TECHNICAL_DEBT.md` (TD-04, TD-05), `REFACTOR_ROADMAP.md`

Not changed: Flutter UI (only the new error codes get a message), Security Manager, tool registry semantics, audit trail.

---

## 11. Tests [proposed]

Unit (no server): token cache and overhead; budget arithmetic and overrides; composer pinning, priorities, caps, call/result pairing, elision; overflow pre-flight naming the part; checkpoint schema (valid, extra field, wrong version, oversize); integrity hash; secret rejection; cross-check mismatches (missing execution, extra execution, wrong approval, missing artifact); renderer; ledger decision table (§6) incl. `unknown`; recovery scan; retention.

Integration (fake LLM + PostgreSQL test schema, existing fixtures):
- short context (no compaction, prompt identical to today apart from `max_tokens`);
- long context → compaction → handoff → restoration → loop continues, counters carried over;
- context near the limit; pinned content exceeding the limit → 413 before any model call;
- tool-call continuity across a handoff (no orphan call or result);
- model unavailable during summarisation → deterministic checkpoint;
- invalid summary JSON; summary referencing unknown ids;
- DB failure during persist (store raises) → previous context kept / `CONTEXT_CHECKPOINT_FAILED`;
- crash between persist and activation (generator closed) → restart → state consistent;
- application restart with `started` executions → `unknown`, non-idempotent call not repeated;
- duplicate call after a handoff → `deduplicated`, handler not called again;
- cleanup only after successful restoration; artifacts and ledger untouched.

`requires_llm` (real llama-server): `count_prompt()` equals `usage.prompt_tokens` for chats with tools, tool results and documents; `/tokenize` answers during generation.

End-to-end (real model, `SOLOMON_CONTEXT_LIMIT_TOKENS` lowered, e.g. 6 000): a multi-step request with ≥ 8 tool calls and an Excel workbook that forces ≥ 1 handoff mid-run; verify the final answer, ledger (each execution once), checkpoints, and no duplicated workbook.

Regression gate: all existing pytest suites, both smoke scripts, `flutter analyze` / `flutter test` (error-code messages).

---

## 12. Acceptance criteria for 5.1

1. No request to the model exceeds `limit − reserve`; verified by tests and by logging the exact count of every live request in the e2e run.
2. Exact token count = server `prompt_tokens` on the selected model (tools, tool results, documents).
3. Thresholds and reserves configurable; no `8192` left in code.
4. History selection by tokens, pinned sections never dropped, call/result pairs never split.
5. Compaction triggers at the configured ratio before overflow.
6. Checkpoints are schema-validated, cross-checked with the DB, secret-free, persisted in PostgreSQL, retained per policy.
7. Handoff without restarting llama-server; restoration verified programmatically.
8. Cleanup happens only after successful restoration; nothing authoritative is deleted.
9. Model unavailable / invalid summary / DB failure / crash do not lose task state.
10. No duplicate execution across handoff, crash or restart (ledger tests + e2e).
11. Pre-flight and server-side overflow → `CONTEXT_OVERFLOW` (413), never a generic 502.
12. Works with the selected model's template; switching the GGUF requires only a profile entry.
13. Existing tests and smoke scripts pass; docs updated with implemented / tested / planned clearly separated.

---

## 13. Owner decisions needed

- **D1 — Scope of task state in 5.1.** The checkpoint must be tied to `task_id` and validated against authoritative records, which do not exist yet. Proposed: 5.1 adds the minimal `tasks` + `tool_executions` (ledger) tables with "one request = one task"; 5.2/5.5 extend them. Alternative: build 5.5 first.
- **D2 — Model.** See the benchmark report recommendation.
- **D3 — Storage.** PostgreSQL only (recommended) or also an atomic local snapshot file.
- **D4 — Roadmap.** Re-number Phase 5 in `REFACTOR_ROADMAP.md` to the v2.1 structure.
- **D5 — Branch.** New branch `phase5/context-manager` from `phase4/system-status`, and what happens to the uncommitted TD-25 worktree (merge it first, so the token counter uses the key from day one).
