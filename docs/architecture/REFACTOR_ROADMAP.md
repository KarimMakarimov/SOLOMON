# SOLOMON — Refactor Roadmap

> Status: proposal, 2026-12-17. Phases follow the master engineering plan in order.
> Each task is small, isolated, behaviour-preserving unless stated, and has explicit acceptance criteria.
> References: `CURRENT_ARCHITECTURE.md`, `TECHNICAL_DEBT.md` (TD-xx), `TARGET_ARCHITECTURE.md`.

## Working rules

- One logical change per branch/commit series; no unrelated subsystems in one change.
- Every task: investigate → design → implement → test → security review → document → commit (with user authorisation) → acceptance.
- Never change LLM configuration without a recorded benchmark.
- Never commit, push, delete user data or rename globally without explicit approval.
- Regression gate for every task: existing smoke tests + all pytest tests pass; `flutter analyze` / `flutter test` pass when the frontend is touched.

---

## Phase 0 — Repository baseline ✅ (done 2026-12-17)

- Git state recorded (clean `main`, `c971d21`).
- Baseline tests: `tests/smoke_test.py` ✅, `tests/excel_tools_smoke_test.py` ✅, `flutter analyze` (1 info) ✅, `flutter test` 1/1 ✅.
- Live DB schema and environment recorded in `CURRENT_ARCHITECTURE.md`.

## Phase 1 — Architecture audit ✅ (this document set)

ADR-001 — canonical model: **decided 2026-12-17**, GPT-OSS-20B (benchmark done early, see 4.1).

---

## Phase 2 — Tool system

| Task | Description | Acceptance criteria | Debt |
|---|---|---|---|
| **2.1** ✅ | **Test & dependency foundation + tool registry extraction.** *(Done 2026-12-17, branch `phase2/tool-registry`: 95 pytest tests pass, legacy smoke tests pass, `/health` unchanged, e2e tool calls verified with Qwen3-8B.)* Pin `backend/requirements.txt` from the current venv; add pytest (dev requirements) with markers `unit`, `integration`, `requires_libreoffice`, `requires_db`, `requires_llm`. Create `backend/tools/` with `ToolSpec`, `ToolRegistry`, `ToolExecutor`, `ToolResult`; move the 3 calculator tools and wrap the 3 Excel tools; enforce JSON Schema validation (keeping current hand-written checks); per-tool `risk_level`, `permissions`, `timeout_s`; audit log entry per call. `api.py` uses the registry. | All 6 tools pass unit tests (valid, invalid, boundary inputs); existing smoke tests pass; `/health` lists the same 6 tools; OpenAI tool schemas sent to the model are unchanged or only stricter; manual end-to-end `calculate_average` via UI works. | TD-01, TD-02 (partial), TD-06 |
| 2.2 ✅ | *(Done 2026-12-17: bounded pool of 4 workers, `TIMEOUT` error, queued calls cancelled, abandoned runs audited; 13 new tests; e2e re-checked with GPT-OSS-20B. Running handlers cannot be force-stopped — needs process isolation, deferred.)* Executor timeouts and cancellation: run handlers in a bounded worker pool; timeout returns a typed `TIMEOUT` error. | Test with a deliberately slow fake tool; worker is released. | TD-02 |
| 2.3 ✅ | *(Done 2026-12-17, branch `phase2/agent-loop`: `backend/agent/` core with typed events; both endpoints are adapters; identical final text checked on six fake-LLM transcripts; SSE contract unchanged; four loop divergences unified with owner approval; e2e two-tool request verified on both temporary endpoints with GPT-OSS-20B.)* Unify the agent loop: one event-producing core, streaming and non-streaming adapters. | Both endpoints produce identical final text on a recorded fake-LLM transcript; SSE event contract unchanged for the UI. | TD-03 |
| 2.4 ✅ | *(Done 2026-12-17: `tests/fakes/fake_llm.py`; 38 golden integration tests pinned on the pre-refactor code (both endpoints), 16 more for the behaviour unified in 2.3, plus 10 core unit tests.)* Fake LLM test double (scripted tool calls) for deterministic integration tests. | Agent loop integration tests run without llama-server. | TD-06 |
| 2.5 ✅ | *(Done 2026-12-17 with owner approval, branch `phase2/obsolete-scripts`: the three scripts removed; no references; 211 tests and both smoke scripts pass. Ignored backups on disk untouched.)* Remove obsolete tracked scripts (`main.py`, `install_excel_tools.py`, `test_chart.py`) — **requires approval**. | Nothing imports them; tests pass. | TD-18 |
| 2.6 ✅ | *(Done 2026-12-17: 39 new tests; e2e budget scenario 4/4 correct totals with GPT-OSS-20B.)* Excel correctness (TD-24): expose the row layout to the model, generate totals from a row role, return computed formula values from validation; add a regression test for the SUM-offset case. | The e2e budget scenario produces a correct, labelled total; validation output lets the model detect a wrong total. |

## Phase 3 — Security foundation

| Task | Description | Acceptance criteria | Debt |
|---|---|---|---|
| 3.1 ✅ | *(Done 2026-12-17: `backend/settings.py`, stdlib only (owner decision: no pydantic-settings, no config file yet); backend, Excel tools and launcher use it; 30 new tests incl. the launcher under `/usr/bin/python3`; e2e two-tool request on both temporary endpoints. Flutter base URL still hard-coded.)* Settings module (`SOLOMON_*` with `JARVIS_*` aliases); remove hard-coded URLs/ports/paths from backend and Excel tools. | One source of truth; deprecated alias logs a warning; tests for both names. | TD-08 |
| 3.2 ✅ | *(Done 2026-12-17: `backend/security/workspace.py`; descriptor-based walk with `O_NOFOLLOW` (no symlinks at all, no TOCTOU), new-file-only writes, read-only `input`; 194 cases in `tests/security/test_workspace.py` incl. `..`, absolute, symlink, hard link, FIFO, Unicode. Not yet used by a tool.)* `Workspace` sandbox service (`workspace/input|output|temporary`), canonical paths, symlink-escape prevention. | Path-traversal test suite (`..`, absolute, symlink, unicode) all rejected. | — |
| 3.3 ✅ | *(Done 2026-12-17: `backend/security/permissions.py` used by `ToolExecutor`; owner decisions: medium risk defaults to `ask`, tighten-only per-tool/per-permission rules; `ask` → `APPROVAL_REQUIRED`, `deny` → new `PERMISSION_DENIED` until 3.4; 63 new tests incl. the full policy matrix and an import-order regression test; e2e: default policy and a denied tool with GPT-OSS-20B.)* Permission Manager + risk policy (low allow / medium configurable / high ask). | Policy matrix unit-tested; high risk cannot be configured to auto-allow. | TD-02 |
| 3.4 ✅ | *(Done 2026-12-17: `backend/security/approvals.py` + table `approvals` (`init_approvals_db.py`); owner decisions: PostgreSQL storage, 120 s timeout, non-streaming endpoints refuse `ask`, requests with `Origin` rejected until 3.6; approval bound to tool + argument digest; new codes `APPROVAL_DENIED`/`APPROVAL_TIMEOUT`; Flutter `approval_dialog.dart`; 55 new pytest tests + 10 Flutter tests; e2e approve/deny/timeout/disconnect with GPT-OSS-20B; open points in TD-26.)* Approval gates: persisted approval requests, SSE `approval_required`, `POST /approvals/{id}`, Flutter dialog. | Integration test: high-risk fake tool blocks until approved; denial aborts; timeout aborts. | — |
| 3.5 ✅ | *(Done 2026-12-17: `backend/security/audit.py` + `redaction.py`; owner decisions: JSONL file `logs/audit.jsonl` (hash chain, 0600, fsync), redacted argument values instead of keys only, rotation 10 MiB × 10; written only while the API runs, never from tests; 102 new tests incl. fake-secret redaction and tamper detection; e2e with GPT-OSS-20B: approval flow, rejected decisions and tool calls recorded, chain verified, no audit lines in the general log.)* Structured audit log with secret redaction. | Every tool call/decision appears; redaction test with fake secrets. | TD-21 |
| 3.6 ✅ | *(Done 2026-12-17: exposure verified first (cross-site multipart upload reached the handler; DNS rebinding possible). `backend/security/api_access.py` + `frontend/lib/api_auth.dart`; owner decisions: token issued by the backend per start into `$XDG_RUNTIME_DIR/solomon/api-token`, `Host` check against DNS rebinding; also refuses `Sec-Fetch-Site` ≠ `none`; 108 new pytest tests + 10 Flutter tests; e2e with GPT-OSS-20B and a real browser page on another origin.)* API session token + `Origin` check. | Requests without token rejected; cross-origin upload test rejected (first verify current exposure, TD-09). | TD-09 |
| 3.7 ✅ | *(Done 2026-12-17: probe showed LibreOffice 24.2 makes no request for WEBSERVICE/external refs, even with link updates forced on; added `formula_policy.py` allowlist (owner decisions: explicit allowlist; HYPERLINK, INDIRECT, INFO/CELL denied) enforced in engine, chart text, validation and before recalculation; LibreOffice recalculates in an empty network namespace when available, else logged and audited; 63 new tests.)* Excel formula function allowlist; deny external references. First write a test proving or disproving `WEBSERVICE` network access. | Forbidden functions rejected with clear error; existing smoke tests pass. | TD-10 |
| 3.8 ✅ | *(Done 2026-12-17: `backend/migrations/` (owner decision: SQL files + own runner, no Alembic), baseline equals the live schema and adopted the live DB; applied at API start-up (owner decision); `psycopg_pool` (owner decision); database/role renamed to `solomon_db`/`solomon_user` by the owner; `init_*.py` removed.)* DB migrations baseline (current live schema) + connection pool; rename database `jarvis_db` and its role to SOLOMON names (owner decision, naming migration). | Fresh DB created from migrations equals live schema; `backend/.env` uses the new names. | TD-11, TD-19 |
| 3.9 ✅ | *(Done 2026-12-17: `document_engine/document_storage.py`: report-only check (command + start-up summary; owner decision), found and (with owner approval) removed 1 orphan; upload clean-up removes every file on failure (owner decision); `DELETE /documents/{id}` in two steps with a server-enforced detached approval (owner decision); Flutter delete button.)* Document storage consistency checker (report-only) and `DELETE /documents/{id}` behind approval. | Orphan from audit reported; delete requires approval and removes DB row + files. | TD-12 |
| 3.10 ✅ | *(Done 2026-12-17: 88 tests on generated PDF/DOCX/PPTX/XLSX — parsers, Markdown, processing, signatures, ZIP bombs, path escape, upload limits, context builder; fixed forged source markers and storage paths in upload errors.)* Document engine tests (parsers, upload limits, zip-bomb, path escape). | Coverage of all four formats with generated fixtures. | TD-20 |

## Phase 4 — Runtime manager

| Task | Description | Acceptance criteria | Debt |
|---|---|---|---|
| 4.1 ✅ | *(Done 2026-12-17 ahead of schedule: `scripts/benchmark_llm.py`, report `docs/benchmarks/2026-12-17-model-selection.md`, launcher switched to GPT-OSS-20B.)* **Model benchmark script** (load time, RSS, VRAM, swap, prompt/gen tok/s, tool-call success on a fixed prompt set) for Qwen3-8B, Qwen3.5-9B, GPT-OSS-20B at several `-ngl`/ctx values. Results recorded; ADR-001 decided with the user. | Reproducible report in `docs/benchmarks/`. | TD-07 |
| 4.2 ✅ | *(Done 2026-12-17: package `runtime/`, `launcher.py` is its entry point (`--no-gui`, `--check`); PostgreSQL checked through the venv, disk stops / RAM-VRAM warn, model identity from `/props` (owner decisions); verified live: normal start and SIGTERM shutdown, busy port, crashing model server.)* Runtime Manager replacing `launcher.py` logic: config validation, resource checks, PostgreSQL check, model identity check, ordered start, health waits, graceful reverse shutdown. | Startup sequence from the master plan; failure of any step stops cleanly with a diagnostic. | TD-14 |
| 4.3 ✅ | *(Done 2026-12-17: restart up to 3 times in 10 minutes with 2/4/8 s back-off (model left down, API failure stops all), logs rotated 10 MiB × 5 through the manager, `solomon doctor` / `scripts/solomon` (owner decisions); verified live by killing llama-server and the API.)* Restart policy with back-off; log rotation; `solomon doctor` diagnostics. | Killing llama-server triggers bounded restart; diagnostics report all components. | TD-14, TD-21 |
| 4.4 ✅ | *(Done 2026-12-17: `llm/` gateway — one model turn at a time, slot per turn, queue up to 120 s then `MODEL_BUSY`; typed `{code, message, retryable}` errors in HTTP and SSE; Flutter message per code with Retry (owner decisions); verified live with two parallel chats and a killed llama-server.)* LLM Gateway with concurrency limit and typed errors. | Parallel requests serialised; model-down returns `MODEL_UNAVAILABLE`. | TD-13, TD-15 |
| 4.5 ✅ | *(Done 2026-12-17: `GET /system/status` with seven components (API, model, database, storage, resources, security, Runtime Manager) read partly from the manager's state file; System screen refreshed every 5 s and a live header badge (owner decisions); verified live, including a killed llama-server shown as restarting and back.)* `/system/status` endpoint + Flutter status view. | UI shows component health. | — |

## Phase 5 — Agent orchestrator

Numbered as in master prompt v2.1 (owner decision D4, 2026-12-18). The former items "sampling profiles" and "split `api.py` / `main.dart`" are kept as 5.10 and 5.11.

| Task | Description | Acceptance criteria | Debt |
|---|---|---|---|
| 5.1 ✅ | *(Done 2026-12-18: package `backend/context/` — exact token counts from llama-server `/apply-template` + `/tokenize` (equal to `usage.prompt_tokens`, verified live), budget `min(n_ctx, SOLOMON_CONTEXT_LIMIT_TOKENS) − output reserve − safety`, explicit `max_tokens` per turn, prioritised composition with ledger references for old tool results, compaction at round boundaries into validated PostgreSQL checkpoints (schema v1), logical handoff without restarting llama-server and with programmatic restoration checks, execution ledger (`tool_executions`) that never repeats a completed or unknown side effect, start-up recovery of interrupted tasks; working model Qwen3.5-4B Q4_K_M with thinking off, `-c 32768 -np <LLM concurrency>` (owner decisions D1–D5); verified live with tasks crossing a 6 000 and an 8 192 token limit and a killed API.)* Context Manager. | No request exceeds the context; overflow returns `CONTEXT_OVERFLOW`; a task crosses the context boundary without losing or repeating work. | TD-04, TD-05 |
| 5.2 ✅ | *(Done 2026-12-18: package `backend/orchestrator/` — one JSON-schema-constrained planning call per request through the LLM Gateway, at most one repair; deterministic validation (known and allowed tools, dependencies, step and call limits, tools named in the request, ids a step needs); mode, required tools and capabilities, risk and agent derived by code; plan progress from the execution ledger; `task_plans` (migration 0003), checkpoint schema v2 with the plan, `GET /tasks/{id}` with the full task representation, SSE `plan`, completion note for planned steps that did not run; any planner failure runs the request unplanned (decided on the recommended options, owner instruction); evaluation 33/36 scenarios right, e2e 4/6 vs 3/6 without the planner.)* Task representation and Planner. | Structured, validated plans; eval scenarios; a handoff keeps the plan. | — |
| 5.3 ✅ | *(Done 2026-12-18, `docs/architecture/AGENTS.md`: agent definitions with all master-prompt fields, a registry checked against the tool registry at start-up (explicit tool grants, capability and risk ceilings, shared primary model only), a deterministic router — direct → `general` without tools, one covering agent, or a sequential workflow in step order; unsupported tasks rejected with `UNSUPPORTED_TASK` — and enforcement: the model sees only routed tools, other registered tools are refused, recorded and audited; `tasks.selected_agent` / `routing` (migration 0004), checkpoint agent check.)* Agent registry and router. | Each agent sees only its tools; tests per agent. | — |
| 5.4 ✅ | *(Done 2026-12-18, `docs/architecture/TOOL_ROUTER.md`: `ToolSpec.mechanism` in the master prompt's order (native, application API, SDK, scripting, CLI, browser, GUI; UI automation never low risk); the Tool Router selects the preferred mechanism per capability, moves plan steps to it with recorded decisions, and checks every call against the task's agents before the executor's validation → authorization → handler pipeline; mechanism in the audit record and `GET /tasks/{id}`. Schemas only for the routed agents' tools came with 5.3; per-step restriction moves to 5.8.)* Tool router. | Fewer schema tokens per turn; routing tests. | — |
| 5.5 ✅ | *(Done 2026-12-18, `docs/architecture/TASK_STATE.md`: the master prompt's 14 states plus `interrupted`, a checked transition table, every status change with an append-only `task_events` row in one transaction (migration 0005); step completed/failed, tool-call and verification events; `partially_completed` when a planned step is missing; cancellation (`POST /tasks/{id}/cancel`) and resumption of interrupted tasks under the same id (`POST /tasks/{id}/resume/stream`) without repeated side effects — verified live by killing the API mid-task.)* Task state manager. | Steps survive restarts; resume without duplicates. | TD-05 (rest) |
| 5.6 ✅ | *(Done 2026-12-18, `docs/architecture/BUDGETS.md`: per-task budgets for duration, step duration, steps, model calls, tool calls, retries, input and output tokens, plus model and tool seconds; `SOLOMON_TASK_*` settings; checked before every model turn, output capped per turn, retries refused before running; `BUDGET_EXCEEDED` with the budget named, a `budget_exceeded` event, completed steps kept; usage in `tasks.budget` (migration 0006), carried across resumed runs; no new concurrency.)* Budgets. | Budget exhaustion tests. | TD-15 |
| 5.7 ✅ | *(Done 2026-12-18, `docs/architecture/ERROR_RECOVERY.md`: failure classes with a fixed policy each (retry, limit, waits, idempotent-only, approval, task recovery, compensation); bounded automatic retry of model turns before any output (5/10/20 s) and of idempotent tool calls whose application or network is unavailable; non-idempotent calls never repeated; model corrections bounded by the retry budget; an unavailable model or a used-up budget leaves the task `interrupted` and resumable; verified live by killing llama-server mid-task.)* Recovery and retry. | Interrupted task resumes without duplicate side effects. | TD-26 |
| 5.8 ✅ | *(Done 2026-12-18, `docs/architecture/EXECUTION_LOOP.md`: the lifecycle Understand → Plan → Select Agent → Select Tool → Authorize → Execute → Observe → Verify → Continue/Recover → Complete mapped onto the `TaskContext` hooks of the one agent loop; `step_started` events and the current step; a progress rule — after `SOLOMON_TASK_MAX_STALLED_ROUNDS` tool rounds without new successful work the model must answer with `tool_choice: none`; completion information in the `complete` event.)* Orchestrator loop. | End-to-end multi-step tasks; golden tests. | — |
| 5.9 ✅ | *(Done 2026-12-18, `docs/architecture/VERIFICATION.md`: verdicts `verified` / `partially_verified` / `verification_failed` / `verification_unavailable` from ledger evidence; plan-step evidence, the validator's own result (SOLOMON validates itself when the model did not), computed values read back from the workbook, foreign references and unbacked validation claims in the answer; the final state follows the verdict; live, 2 of 3 wrong workbooks now end `partially_completed`.)* Verification. | Claims without evidence are rejected in tests. | — |
| 5.10 ✅ | *(Done 2026-12-18, `docs/benchmarks/2026-12-18-sampling-evaluation.md`: three profiles × (4 probes + 4 report runs) on Qwen3.5-4B; tool selection right in all 36 requests; temperature 0.7 with llama-server defaults wrote the most correct workbooks (3/4 vs 1/4, 1/4) and stays; 0.2 caused a 27k-token repetition loop, hence a new per-turn output cap `SOLOMON_MAX_TURN_OUTPUT_TOKENS` = 4096; `SOLOMON_TEMPERATURE`/`TOP_P`/`TOP_K` overrides for evaluation.)* Sampling profiles. | Measured tool-call accuracy recorded. | TD-16 |
| 5.11 ◐ | *(First increment 2026-12-18: `backend/app/` — `schemas.py` (request bodies), `sse.py` (SSE contract and agent-event serialization), `routes/chats.py` (chat CRUD and message history), `routes/files.py` (workbook download); `api.py` 1 371 → 1 074 lines, same 22 OpenAPI operations, 1 321 tests passed, live runs unchanged. Open: the streaming/task routes, which need a runtime container first because tests replace `api` module globals; `main.dart`.)* Split `api.py` into routers/modules; split `main.dart` into api/models/screens/widgets. | No behaviour change; tests pass. | TD-17 |
| 5.12 ✅ | *(2026-12-18, `docs/architecture/PHASE5_ACCEPTANCE.md`: gate run — handoff, API killed, resumed, 3 handoffs, no duplicate execution, `verified`; all 13 criteria with evidence.)* Phase 5 acceptance gate. | Real multi-step workflow with context rollover. | — |

## Phase 6 — Internet intelligence engine

| Task | Description | Acceptance criteria |
|---|---|---|
| 6.1 | Information Router (local / documents / internet / tools) with eval set. | Routing accuracy measured on labelled prompts. |
| 6.2 ✅ | *(Done 2026-12-18, `INTERNET_ENGINE.md` §6.2: `internet/safe_fetch.py`, stdlib only; public unicast only incl. IPv6-embedded IPv4, IP pinning against rebinding, redirects re-checked and no https→http, 5/20 s, 2 MB decoded, text types only, audited; 51 security tests; live checks.)* Safe fetcher. | Security test suite passes. |
| 6.3 ✅ | *(2026-12-18, `INTERNET_ENGINE.md` §6.3: `wikipedia` (official API, default) and `searxng` (user-hosted) providers, `SOLOMON_SEARCH_PROVIDER`; ADR-004 recorded.)* `SearchProvider` interface + first provider (ADR-004). | Provider swappable via config. |
| 6.4 ✅ | *(2026-12-18, §6.4: publication / update / event dates kept apart, boilerplate and hidden text removed, domain kind, age, injection signals, numeric contradiction flags; HTML fixture tests.)* Content extractor, source validator (date, domain), contradiction flagging. | Unit tests on saved HTML fixtures. |
| 6.5 ✅ | *(2026-12-18, §6.5: cite lines, SOLOMON's source list when the model cites none, `answer_source` / `answer_numbers` verification, PostgreSQL cache (migration 0007) with the original retrieval time.)* Citation manager + cache. | Answers include verifiable citations; cache hit tests. |
| 6.6 ✅ | *(2026-12-18, §6.6: `research_web`, `web_search`, `read_web_page` (medium risk, approval per call), `researcher` agent, `SOLOMON_INTERNET` off by default; 6 live question types.)* Research tools for the agents (`web_search`, `read_web_page`) and a research agent; internet off by default (`SOLOMON_INTERNET`). | Live current-information tasks with traceable sources. |
| 6.7 | Browser agent: DOM/accessibility-first, approvals for consequential actions, credentials isolated. | Secure browser workflow tests. |
| 6.8 ✅ | *(2026-12-18, `APPLICATION_CONNECTORS.md`: connector framework with identity, operations and schemas, auth, mechanism, failure handling, verification; Blender connector through a fixed worker (no model-written code); every version kept; reopen-and-compare validation, image checks, layout warnings; automatic framing, `on_ground`, `arrange`; live create → modify → export workflows verified.)* Application connector framework + Blender connector (Python API). | A real Blender workflow executed and verified. |
| 6.9 | Computer interaction and perception layers (restricted by default; vision model evaluated for 6 GB VRAM). | Measured memory and accuracy. |
| 6.10 | Phase 6 acceptance gate. | Master prompt §6.5. |

## Phase 7 — Memory & knowledge engine

| Task | Description | Acceptance criteria |
|---|---|---|
| 7.1 | ADR-003: vector store evaluation (pgvector install on PG17 vs alternative); local embedding model benchmark. | Decision recorded with numbers. |
| 7.2 | Document chunking with structured source references in DB. | Citations no longer depend on Markdown markers (TD-22). |
| 7.3 | Hybrid retrieval (full-text + vector). | Retrieval eval (recall@k) beats current keyword scorer. |
| 7.4 | Preferences and knowledge base with user-confirmed writes; replace unused `memories` table via migration. | No silent memory writes. |

## Phase 8 — Self-improvement engine

| Task | Description | Acceptance criteria |
|---|---|---|
| 8.1 | Read-only analysis tool (static analysis, test results, debt register). | Produces proposals without writing files. |
| 8.2 | Proposal → branch → patch → tests → presentation workflow; source modification is high risk and approval-gated. | Never touches `main`; never runs without approval. |

## Phase 9 — Evaluation & release

- 30–50 evaluation scenarios (tools, documents, Excel, internet, multi-step, refusals/approvals).
- Unit, integration, regression, security tests; performance benchmarks.
- Installation guide, user guide, demo, GitHub release.

---

## JARVIS → SOLOMON naming migration plan

*(Done 2026-12-17 in one change set, branch `chore/rename-solomon`, steps 1–5; owner decisions: remove the `JARVIS_*` aliases now, rename the database in 3.8, rename the desktop entry, show the loaded model in the UI badge.)* Steps:

1. **Environment variables:** introduce `SOLOMON_*`; keep `JARVIS_*` as deprecated aliases with a warning; remove aliases one release later. *(Done in 3.1; aliases removed in the naming migration.)*
2. **Backend identifiers:** logger names, FastAPI title, `/health` `application` field, system prompt, launcher messages. `/health` field change is announced as API change.
3. **Excel design system name:** new manifests use "SOLOMON Studio"; reader accepts old manifests unchanged (existing files in `storage/generated/excel` stay valid).
4. **Flutter:** class names and UI text first; then package name `jarvis_app` → `solomon_app`, binary name and `APPLICATION_ID` (affects build output path and launcher `GUI_APP`; requires rebuild and launcher update in the same change).
5. **Tests and docs** updated in the same change as each step.

Not renamed: historical commit messages; user data on disk. The PostgreSQL database and role were renamed in task 3.8.

---

## First engineering task (completed)

**Phase 2.1 — test & dependency foundation + unified tool registry/executor (behaviour-preserving).**

- **Why first:** every later phase (security, orchestrator, internet engine) depends on a policy-enforcing tool layer, and nothing can be refactored safely without a test framework.
- **Main risk:** strict JSON Schema validation may reject argument shapes the model currently sends (notably the free-form Excel `spec`). Mitigation: schemas first mirror current behaviour; tighten later with tests.
- **Verification:** pytest suite green, both smoke tests green, `/health` tool list unchanged, manual UI tool call succeeds.
- **Result:** done; the end-to-end check was made through the HTTP API (`/temporary-chat` and `/temporary-chat/stream`), not by clicking in the Flutter UI.
- **Next:** task 2.3 (single agent loop), then 2.4–2.6. *(Phase 2 complete: 2.1–2.6 done.)*
