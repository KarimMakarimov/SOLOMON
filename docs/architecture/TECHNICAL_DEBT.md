# SOLOMON — Technical Debt Register

> Status: audit snapshot, 2026-12-17 (commit `c971d21`).
> Each item states what was **verified** and what is **suspected** and still needs a test.

## Severity scale

| Severity | Meaning |
|---|---|
| **S1 — High** | Blocks roadmap phases, can cause wrong results, data loss or a security exposure. |
| **S2 — Medium** | Causes fragility, poor diagnosability or makes change expensive. |
| **S3 — Low** | Hygiene and consistency; fix opportunistically. |

## Summary

| ID | Title | Severity | Area | Roadmap phase |
|---|---|---|---|---|
| TD-01 | No unified tool registry / executor — **resolved in 2.1** | S1 | Tools | 2 |
| TD-02 | Tool execution has no timeouts, risk levels, permissions or audit log — **resolved in 2.1–3.5** (killing hung handlers remains, see 2.2 note) | S1 | Tools / Security | 2–3 |
| TD-03 | Duplicated agent loops — **resolved in 2.3** | S1 | Agent | 2, 5 |
| TD-04 | No context-window budgeting — **resolved in 5.1** | S1 | Agent / LLM | ✅ 5 |
| TD-05 | Tool calls and results are not persisted — **ledger in 5.1** (`tool_executions`); reloaded chats still show only final text | S2 | Agent / DB | 5.5, 7 |
| TD-06 | No dependency manifest and no test framework — **resolved in 2.1** (no CI yet) | S1 | Build / QA | 2 |
| TD-07 | Model configuration diverges from documentation — **resolved** (ADR-001) | S1 | Runtime | 4 |
| TD-08 | Configuration scattered and hard-coded — **backend and launcher resolved in 3.1** (Flutter base URL pending) | S2 | Config | 2–4 |
| TD-09 | HTTP API has no authentication / CSRF protection — **resolved in 3.6** | S2 (suspected S1) | Security | 3 |
| TD-10 | LLM-authored formulas recalculated without function allowlist | S2 (suspected) | Excel / Security | ✅ resolved in 3.7 |
| TD-11 | No database migrations; unused `memories` table | S2 | DB | ✅ migrations in 3.8; `memories` still unused |
| TD-12 | Orphaned document files; no delete path | S2 | Documents | ✅ resolved in 3.9 |
| TD-13 | Blocking handlers and no LLM concurrency limit — **LLM limit resolved in 4.4** | S2 | API / Runtime | sync handlers open (5) |
| TD-14 | Launcher is not a runtime manager | S2 | Runtime | ✅ resolved in 4.2 + 4.3 |
| TD-15 | Generic error surfacing — **model errors typed in 4.4** | S2 | API / UX | tool/budget codes (5) |
| TD-16 | ~~Tool-calling temperature 0.7~~ closed by evaluation (5.10) | — | Agent | done |
| TD-17 | Monolithic `api.py` and `main.dart` | S2 | Architecture | 2, 5 |
| TD-18 | Obsolete scripts and backup files — **tracked scripts removed in 2.5** (ignored backups pending owner decision) | S3 | Hygiene | 2 |
| TD-19 | Legacy JARVIS naming | S3 | Naming | ✅ resolved (DB renamed in 3.8) |
| TD-20 | Document engine has no automated tests | S2 | QA | ✅ resolved in 3.10 |
| TD-21 | Logs: no rotation, no structure, mixed locations — **audit part resolved in 3.5, rotation and locations in 4.3** | S3 | Observability | structured app logs open |
| TD-22 | Source-marker spoofing in document Markdown — **mitigated in 3.10** | S3 | Documents / Security | 7 |
| TD-23 | ROS 2 `PYTHONPATH` leaks into SOLOMON Python processes | S2 | Runtime | ✅ resolved in 4.2 |
| TD-24 | Excel tools let semantically wrong formulas pass validation — **resolved in 2.6** | S1 | Excel / Agent | 2–5 |
| TD-25 | llama-server runs without API key and with permissive CORS — **resolved** (per-start key from the Runtime Manager) | S2 | Security / Runtime | ✅ 4 |
| TD-26 | Approval wait does not notice client disconnects; model may re-ask after a denial | S3 | Agent / UX | 3–4 |
| TD-27 | Card-number redaction matches hyphen-joined digit groups of UUIDs | S3 | Security / Observability | 5 |
| TD-28 | Qwen3.5-4B sometimes answers without calling the requested tools | S2 | Agent / Model | 5.9, 5.10 |
| TD-29 | Fixed prompt floor (system + all tool schemas) is large for small context limits | S3 | Agent / LLM | 5.4 |
| TD-30 | Planning adds 2–18 s per request (long plans of the 4B model) | S3 | Agent / UX | 5.6, 5.10 |
| TD-31 | Flutter has no controls to cancel a running task or resume an interrupted one | S3 | Frontend | Phase 5 UI |
| TD-32 | General-web search needs a SearXNG instance; Wikipedia alone misses news, prices, timetables | S3 | Internet | 6.3 |
| TD-33 | Flutter has no internet switch and shows web approvals like any other tool | S3 | Frontend | 6.6 |
| TD-34 | Blender scenes are at blocking-out level: primitives, flat materials, no presets, modifiers or assets | S3 | Connectors | 6.8 |

---

## Details

### TD-01 — No unified tool registry / executor (S1)
- **Where:** `backend/api.py:112-295`; `backend/document_agent/excel/tools.py:253-335`.
- **Verified:** registry is two mutable module-level structures; Excel tools are attached via `TOOLS.extend(...)` at import time. The JSON Schema sent to the model is not used to validate arguments; each tool has hand-written checks.
- **Impact:** every new tool repeats validation code; schema and validator can drift; no single place to enforce policy.
- **Fix:** `backend/tools/` package with `ToolSpec` (name, description, JSON Schema, risk, permissions, timeout, handler), `ToolRegistry`, `ToolExecutor` returning `ToolResult`. Behaviour-preserving migration of the 6 tools.

> **Resolution (task 2.1, 2026-12-17):** `backend/tools/` — `ToolSpec`, `ToolRegistry`, `ToolExecutor`; JSON Schema enforced; all 6 tools migrated; see `CURRENT_ARCHITECTURE.md` §3.4.

### TD-02 — No timeouts, risk levels, permissions or audit log for tools (S1)
- **Where:** `execute_tool_call()` in `backend/api.py:241`.
- **Verified:** `validate_excel_workbook` can block a worker thread for up to 120 s (LibreOffice) plus parsing; there is no executor-level timeout or cancellation. Tool executions are logged only as `Tool executed: <name>`.
- **Impact:** impossible to introduce medium/high-risk tools safely; no forensic trail.
- **Fix:** part of Phase 2 (`risk_level`, `permissions`, `timeout_s`, audit record per call) and Phase 3 (Permission Manager, approval gates).

> **Status after task 2.1:** risk levels, permissions and declared timeouts exist; high risk is refused; audit records go to logger `solomon.audit` (keys only). Remaining: approval gates (3.4), persistent audit store (3.5).
>
> **Status after task 3.3:** `security.PermissionManager` decides allow/ask/deny from risk level and tighten-only tool/permission rules (settings `SOLOMON_*_RISK_POLICY`, `SOLOMON_{DENY,ASK}_{TOOLS,PERMISSIONS}`); medium risk now asks by default (owner decision); high risk can never be auto-allowed; decisions are audited.
>
> **Status after task 3.4:** `ask` calls in the streaming chat wait for the user's decision (`approvals` table, SSE `approval_required`, `POST /approvals/{id}`, Flutter dialog); approval is bound to the exact arguments. Remaining: persistent audit store (3.5), endpoint authentication (3.6), see TD-26.
>
> **Status after task 3.5:** append-only, hash-chained, rotated audit trail `logs/audit.jsonl` with redacted argument values (owner decision) for every tool call, policy decision and approval event; `python -m security.audit verify`.
>
> **Status after task 2.2:** time budgets enforced via a bounded worker pool; queued calls past their budget are cancelled; running handlers that overrun are abandoned (cannot be killed) and their late completion is audited.

### TD-03 — Duplicated agent loops (S1)
- **Where:** `generate_reply()` `api.py:409-485` and `stream_model_response()` `api.py:593-787`.
- **Verified:** same algorithm implemented twice with differences (e.g., tool-call ID fallback, limit handling, save logic).
- **Impact:** fixes applied to one path are missed in the other; the non-streaming path is not used by the UI and is untested.
- **Fix:** one agent core that emits events; streaming and non-streaming endpoints become adapters.

> **Resolution (task 2.3, 2026-12-17):** `backend/agent/` holds the single loop (`run_agent()` yielding typed events); `generate_reply()` and `stream_model_response()` are adapters. Four divergences (text in tool rounds, whitespace-only answers, empty last round after earlier text, missing tool-call ids) were unified as approved by the owner. Golden tests on a fake LLM (task 2.4) cover both endpoints.

### TD-04 — No context-window budgeting (S1)
- **Where:** `api.py` history loading (`LIMIT 20`), `MessageRequest.content` max 20 000 chars, document context up to 14 000 chars, plus 6 tool schemas; llama-server `-c 8192`.
- **Verified (by arithmetic):** worst case far exceeds 8192 tokens.
- **Suspected:** overflow surfaces as a generic 502 / SSE `error`.
- **Fix:** token estimation (llama-server `/tokenize` or heuristic), budget allocation (system + tools + documents + history), history truncation/summarisation, explicit user-facing error.

> **Resolution (2026-12-18, task 5.1):** `backend/context/`. Counts are exact: llama-server renders the request with the GGUF's own template (`/apply-template`, tools and `chat_template_kwargs` included) and tokenizes it (`/tokenize`); in the model assessment and in a `requires_llm` test the count equals the server's `usage.prompt_tokens`. Budget = `min(n_ctx per slot, SOLOMON_CONTEXT_LIMIT_TOKENS)` − output reserve (model profile) − 256; every turn sends `max_tokens`. The composer keeps system, tools, request and whole call/result pairs, shortens older tool results to ledger references, caps documents at 35 % and keeps the newest history that fits (the history query now offers 200 messages instead of a fixed 20). A pinned part that does not fit is refused before the model is called; a server overflow is read from llama-server's structured `exceed_context_size_error`; both are `CONTEXT_OVERFLOW` (413). Long tasks are compacted into checkpoints and handed off (see `CONTEXT_MANAGER.md`).

### TD-05 — Tool calls and results not persisted (S2)
- **Where:** `save_exchange()` `api.py:488`; `messages.role` CHECK excludes `tool`.
- **Verified:** only user text and final assistant text are stored.
- **Impact:** after reloading a conversation the model loses `workbook_id`s and evidence; tool activity cannot be audited or replayed.
- **Fix:** `task_runs` / `tool_calls` tables (Phase 5/7); keep `messages` for display.

> **Status after 5.1 (2026-12-18):** every tool call of a saved chat is recorded in `tool_executions` before it runs (redacted argument preview, digest, result ≤ 256 KiB, outcome) under a `tasks` row; temporary chats keep theirs in memory only. Remaining: the reloaded conversation shown to the model still contains only user and final assistant text (5.5 adds steps and artifacts as records the next request can see).

### TD-06 — No dependency manifest and no test framework (S1)
- **Verified:** no `requirements.txt`, `pyproject.toml`, lock file, pytest, or CI. Tests are executable scripts run with `python -m tests.<name>`.
- **Impact:** environment cannot be reproduced; regressions are not detected.
- **Fix:** pinned `backend/requirements.txt` from the current venv; pytest with markers (`unit`, `integration`, `requires_libreoffice`, `requires_db`, `requires_llm`).

> **Resolution (task 2.1):** `backend/requirements.txt`, `requirements-dev.txt`, `pytest.ini`, `run_tests.sh`, 95 tests (108 after 2.2, 147 after 2.6, 211 after 2.3/2.4 with the fake LLM, 241 after 3.1, 435 after 3.2, 498 after 3.3). Remaining: CI.

### TD-07 — Model configuration diverges from documentation (S1)
- **Verified:** code runs Qwen3-8B Q4_K_M on 8080, ctx 8192, `-ngl 28`; the blueprint specifies GPT-OSS-20B, 8081, ctx 4096, CPU-only. `gpt-oss-20b-MXFP4.gguf` (12.1 GB) is on disk with no run logs.
- **Impact:** decisions are based on wrong assumptions; GPT-OSS-20B on 15 GiB RAM + 6 GiB VRAM is untested and memory-tight.
- **Fix:** user decision on canonical model; reproducible benchmark script (load time, RSS, VRAM, prompt/gen tok/s, tool-call accuracy) before any change.

> **Resolution (2026-12-17):** owner chose GPT-OSS-20B; benchmarked with `scripts/benchmark_llm.py`; `launcher.py` switched to `--fit on`, ctx 8192. Report: `docs/benchmarks/2026-12-17-model-selection.md`.

### TD-08 — Configuration scattered and hard-coded (S2)
- **Verified:** ports/URLs/paths hard-coded in `launcher.py`, `api.py` (default model URL), `excel/tools.py` (`http://127.0.0.1:8001` in three places), `frontend/lib/main.dart`, `frontend/lib/documents_api.dart`. Storage roots computed independently in three modules.
- **Fix:** single typed settings object (Pydantic Settings) + one config file used by launcher and backend; frontend gets base URL from one constant / build-time define.

> **Resolution (task 3.1, 2026-12-17):** `backend/settings.py` (stdlib-only frozen dataclass, owner decision: no new dependency, no config file yet) is the single source for hosts, ports, URLs and paths. `api.py`, `documents_router.py`, `document_context_builder.py`, `excel/tools.py` and `launcher.py` read it; the launcher exports its effective values to the backend. `SOLOMON_*` names with the four existing `JARVIS_*` names as deprecated aliases (warning logged). Remaining: Flutter base URL (`main.dart`, `documents_api.dart`), config file with the Runtime Manager (4.2).

### TD-09 — HTTP API has no authentication / CSRF protection (S2, suspected S1)
- **Verified:** no auth, no CORS configuration; bind address `127.0.0.1`.
- **Suspected (needs test):** a web page open in the user's browser may be able to send cross-origin "simple" requests (e.g., `multipart/form-data` to `POST /documents/upload`). Any local process can call every endpoint, including `DELETE /chats/{id}`.
- **Fix:** per-session local token generated by the runtime manager and passed to the Flutter app; reject requests without it; strict `Origin` check.

> **Resolution (task 3.6, 2026-12-17):** exposure verified first: JSON endpoints refused `text/plain` bodies (422), but a cross-site `multipart/form-data` upload reached the handler (only the format check stopped a `.txt`; PDF/DOCX/PPTX/XLSX would have been stored), `DELETE`/`PATCH` were blocked by the missing CORS preflight, and any `Host` was accepted (DNS rebinding could read all data). Now `security/api_access.py`: `Host` allowlist (400), `Origin` or `Sec-Fetch-Site` ≠ `none` refused (403), per-start bearer token from a 0600 file (401), only `/health` open; the backend issues the token itself (owner decision, no launcher change) and Flutter reads it (`lib/api_auth.dart`). Verified in a real browser: a page on another origin got 403 for upload, `fetch`, `no-cors` fetch (caught by `Sec-Fetch-Site`) and a form POST.

### TD-10 — Formulas recalculated without function allowlist (S2, suspected)
- **Where:** `excel_engine.py` (`_safe_write_cell`), `validator.py` (`recalculate_with_libreoffice`).
- **Verified:** any formula string produced by the model is written and then recalculated by LibreOffice.
- **Suspected (needs test):** functions such as `WEBSERVICE`, `FILTERXML`, external references or `HYPERLINK` could trigger network or file access during headless recalculation.
- **Fix:** formula function allowlist in the engine; deny external references; run LibreOffice with network disabled if feasible.

> **Resolution (task 3.7, 2026-12-17):** probe first, against a local HTTP server that logs requests. LibreOffice 24.2 headless recalculation made **no** request for `WEBSERVICE`, `_xlfn.WEBSERVICE`, `FILTERXML(WEBSERVICE())`, `[url]Sheet!A1`, `'http://…'#$Sheet1.A1`, `'file://…'#…` or `DDE` (results `#NAME?`/`#N/A`/`#VALUE!`), not even with link updates forced on in the profile. `INFO("osversion")` was evaluated. The protection belongs to LibreOffice and its version, and the formula stays in the file the user opens in Excel, so two layers were added. (1) `document_agent/excel/formula_policy.py`: explicit allowlist of ~200 functions (math, statistics, logical, value information, text, date, lookup in this workbook, financial; owner decision: allowlist, not a denylist). Unknown functions are rejected. `WEBSERVICE`, `FILTERXML`, `ENCODEURL`, `IMAGE`, `STOCKHISTORY`, `RTD`, `DDE`, `CALL`, `REGISTER.ID`, `HYPERLINK`, `INDIRECT`, `INFO` and `CELL` are rejected with a reason (owner decision: the borderline `HYPERLINK`, `INDIRECT`, `INFO`/`CELL` stay denied). Also rejected: external, table and URL/UNC references, and anything the openpyxl tokenizer cannot parse (LibreOffice-only syntax). It is enforced in the engine before writing (error names the cell), for chart titles and series names (xlsxwriter treats `=…` there as a formula), in `validate_workbook` (`Formula not allowed: …`), and in `recalculate_with_libreoffice`, which refuses before starting LibreOffice. (2) LibreOffice runs under `unshare --user --map-current-user --net`, in an empty network namespace with the same uid, so the UNO pipe still matches. Without user namespaces it runs as before and the run is logged and audited (`excel_recalc_without_network_isolation`; owner decision). Results report `network_isolated`.

### TD-11 — No migrations; unused `memories` table (S2)
- **Verified:** schema created by two ad-hoc scripts; `memories` has 0 rows and no code references.
- **Fix:** adopt a migration tool (e.g., Alembic with raw SQL, or numbered SQL files with a version table); baseline migration = current live schema.

> **Resolution (task 3.8, 2026-12-17):** numbered SQL files and an own runner (`backend/migrations/`, owner decision: no Alembic). `0001_baseline.sql` equals the live schema (verified: the live dump matched the three init scripts; a test builds the baseline in a temporary schema and compares the catalog with `public`). The live database was adopted without changes; the `init_*.py` scripts are removed. Migrations run at API start-up (owner decision). A `psycopg_pool` connection pool replaced one connection per call (owner decision). The database and role were renamed to `solomon_db`/`solomon_user` (TD-19). `memories` is still unused and kept in the baseline; dropping it would be its own migration.

### TD-12 — Orphaned document files; no delete path (S2)
- **Verified:** 2 document directories on disk vs 1 DB row. There is no `DELETE /documents/{id}`.
- **Impact:** storage leaks; no user control over data.
- **Fix:** consistency checker (report-only first), delete endpoint behind approval (high risk), transactional write order.

> **Resolution (task 3.9, 2026-12-17):** `document_engine/document_storage.py`. The check (command + start-up summary, report only) found 1 orphan: a second upload of `Profile.pdf` (`74dc60f9…`, 4 entries, 123 583 bytes) without a row; the other document has its row. (The earlier "0 rows" came from PostgreSQL statistics, not a count.) The orphan's files were deleted by hand with owner approval; the check is now consistent. Causes fixed: a processing error kept the copied original, and a failed insert kept the metadata JSON (and empty layout); now every file of the document is removed in both cases. `DELETE /documents/{id}` requires a server-enforced approval (detached approval request, owner decision) and removes the row and all files with a trash step so a database failure restores the files.

### TD-13 — Blocking handlers and no LLM concurrency limit (S2)
- **Verified:** all endpoints are sync; OpenAI client timeout 300 s; no semaphore around model calls.
- **Impact:** parallel requests compete for one GPU/CPU model and the thread pool; long Excel validation blocks a worker.
- **Fix:** async model client with a concurrency limit of 1 (configurable), tool execution in bounded worker pool with timeouts.

> **Progress (task 4.4, 2026-12-17):** `llm/` LLM Gateway — one model turn at a time (`SOLOMON_LLM_CONCURRENCY`), slot held per turn, wait up to `SOLOMON_LLM_QUEUE_TIMEOUT_S` (120 s) then `MODEL_BUSY`; tool execution already runs in a bounded pool (2.2). Verified live: two parallel chats were serialised. Open: endpoints stay synchronous (owner decision for 4.4: threads plus a semaphore); a waiting request holds a FastAPI worker thread.

### TD-14 — Launcher is not a runtime manager (S2)
- **Verified:** no PostgreSQL check before start, no RAM/VRAM check, no restart policy, no model-identity verification, logs appended forever.
- **Fix:** Phase 4.

> **Progress (task 4.2, 2026-12-17):** `runtime/` Runtime Manager — configuration and file checks, disk (stop below 2 GiB) and RAM/VRAM (warning) checks, PostgreSQL login through the venv before anything starts, model identity from `/props`, ordered start with health waits, reverse shutdown also on SIGTERM/SIGHUP, diagnostics with log tails in `logs/runtime.log` and a desktop notification. Remaining for 4.3: restart policy, log rotation, `solomon doctor`.

> **Resolved (task 4.3, 2026-12-17):** restart policy (3 restarts in 10 minutes, 2/4/8 s back-off; model left down, API failure stops the stack), size-rotated service and manager logs, `solomon doctor`. Verified live: killed llama-server came back in 5 s with its identity checked again; a killed API came back in 2 s.

### TD-15 — Generic error surfacing (S2)
- **Verified:** all model/agent failures map to "Local model or agent execution failed." / "Model generation or agent execution failed."
- **Fix:** typed error categories (model unavailable, context overflow, tool failure, budget exhausted) in API responses and SSE.

> **Progress (task 4.4, 2026-12-17):** model errors are typed in HTTP and SSE — `MODEL_UNAVAILABLE`, `MODEL_BUSY`, `MODEL_TIMEOUT`, `CONTEXT_OVERFLOW`, `MODEL_ERROR`, `INTERNAL_ERROR` with `{code, message, retryable}`; the app shows a message per code and Retry for retryable ones. Open: `BUDGET_EXHAUSTED` (the round limit still ends with a normal answer) and tool failures, which reach the model as tool results, not the user.

### TD-16 — Tool-calling temperature 0.7 (S3) — closed 2026-12-18
- **Closed by evaluation (5.10):** tool selection was right in all 36 measured requests at 0.7, 0.2 and 0.7/top_p 0.8/top_k 20; 0.7 wrote the most correct workbooks and stays (`docs/benchmarks/2026-12-18-sampling-evaluation.md`). Added a per-turn output cap after a repetition loop at 0.2.
- **Verified:** `api.py:355`, `api.py:545`.
- **Fix:** separate sampling profiles for tool selection and final answer; decide by evaluation, not assumption.

### TD-17 — Monolithic `api.py` (1137 lines) and `main.dart` (2275 lines) (S2)
- **Fix:** backend split into `app/` (routers), `agent/`, `tools/`, `llm/`, `storage/`; frontend split into `api/`, `models/`, `screens/`, `widgets/`. Done incrementally, never as a big-bang rewrite.
- **First increment (2026-12-18, 5.11):** `backend/app/schemas.py`, `app/sse.py`, `app/routes/chats.py`, `app/routes/files.py`; `api.py` is now 1 074 lines (was 1 371), with the same 22 OpenAPI operations (`tests/integration/test_app_routes.py`). **Next:** the remaining routes read module globals of `api` that the tests replace (`client`, `SETTINGS`, `CONTEXT_STORE`, `save_exchange`); moving them needs a small runtime object that both the routes and the tests use. `main.dart` (≈2 580 lines) is untouched.

### TD-18 — Obsolete scripts and backup files (S3)
- **Verified:** tracked: `backend/main.py` (legacy CLI), `backend/install_excel_tools.py` (one-shot patcher, would now exit), `backend/test_chart.py`. Untracked/ignored: 9 `api.py.*` backups, 4 `main.dart.*` backups, `main.py.save`, root-level `llama-*.log`, `test-result.txt`, `logs/*.pid`.
- **Fix:** remove tracked obsolete files in a dedicated commit after approval; user decides on deleting ignored backups (they are recoverable only from disk).

> **Resolution (task 2.5, 2026-12-17):** `backend/main.py`, `backend/install_excel_tools.py` and `backend/test_chart.py` removed with owner approval (still in git history); nothing imported them. Ignored backups and logs on disk are untouched and await a separate owner decision.

### TD-19 — Legacy JARVIS naming (S3)
- **Verified:** ~100 occurrences in 20 tracked files (see `CURRENT_ARCHITECTURE.md` §8).
- **Fix:** staged migration with backward-compatible environment variable aliases (see `REFACTOR_ROADMAP.md`).

> **Resolution (2026-12-17, branch `chore/rename-solomon`):** all code, tests, docs, the Flutter package/binary and the desktop entry use SOLOMON; the `JARVIS_*` variable aliases are removed. The PostgreSQL database and role were renamed to `solomon_db`/`solomon_user` in task 3.8.

### TD-20 — Document engine has no automated tests (S2)
- **Fix:** fixture documents (small PDF/DOCX/PPTX/XLSX generated in tests), parser unit tests, path-escape and zip-bomb tests, context-builder tests.

> **Resolution (task 3.10, 2026-12-17):** `tests/document_fixtures.py` generates the four formats (no binary samples in the repository); `tests/unit/test_document_parsers.py` (32), `tests/security/test_document_inputs.py` (31), `tests/unit/test_document_context.py` (25). Two defects found and fixed: (1) text in a document, a sheet name or a file name could forge `<!-- source_page: N -->` markers, so the context builder cited pages that do not exist — `build_markdown` now neutralises `<!--` / `-->`; (2) a 400 on upload showed the absolute storage path from PyMuPDF's message — paths inside the storage root are now replaced with `<file>`. Confirmed sound: the ZIP guard (a member that understates its size is cut at that size and fails its CRC), archive member names never become paths, uploads leave no temporary files. Not changed: hidden sheets reach the model (warning only).

### TD-21 — Logs: no rotation, no structure, mixed locations (S3)
- **Verified:** `logs/` plus root-level `*.log`; plain-text logging; append-only files.
- **Fix:** structured JSON logs, rotation, separate audit log with redaction.

> **Status after task 3.5:** the audit log is separate, structured, redacted and rotated. Application logs (`logs/*.log`, root `*.log`) are still plain text without rotation.

> **Status after task 4.3:** service and manager logs rotate by size (10 MiB × 5) during the run; old files moved to `logs/old/`; nothing is written to the repository root any more. Open: application logs are still plain text (structured JSON logging).

### TD-22 — Source-marker spoofing in document Markdown (S3)
- **Where:** `SOURCE_MARKER` regex in `document_context_builder.py`.
- **Suspected:** a document containing the literal text `<!-- source_page: 99 -->` could produce misleading citations.
- **Fix:** store section boundaries as structured data (content units / chunks in DB) instead of parsing markers from Markdown — naturally solved in Phase 7.

> **Mitigation (task 3.10, 2026-12-17):** confirmed by a test (a PDF line or an Excel sheet name forged `source_page` sections) and fixed in `build_markdown`, which writes `<!--` / `-->` from document text, labels and file names as entities. Documents processed before 3.10 keep their Markdown until re-uploaded. Structured references remain the Phase 7 fix.

### TD-23 — ROS 2 `PYTHONPATH` leaks into SOLOMON Python processes (S2)
- **Verified:** `~/.bashrc` sources `/opt/ros/jazzy/setup.bash`, exporting `PYTHONPATH` with ROS site-packages. Inside the backend venv, pytest auto-loaded the ROS `launch_testing` plugin and failed (`No module named 'lark'`).
- **Impact:** any SOLOMON process started from a terminal (launcher, uvicorn, tests) imports from a foreign package tree; behaviour can differ from a desktop launch.
- **Mitigation in place:** `backend/run_tests.sh` unsets `PYTHONPATH` and disables plugin auto-loading.
- **Fix:** Runtime Manager starts all Python services with a clean, explicit environment (Phase 4.2).

> **Resolution (task 4.2, 2026-12-17):** `runtime/config.py` `child_environment()` drops `PYTHONPATH` for every child (llama-server, the API, the app, the backend tools run by checks and `doctor`); tested. Tests keep using `run_tests.sh`.

### TD-24 — Excel tools let semantically wrong formulas pass validation (S1)
- **Verified (2026-12-17, GPT-OSS-20B e2e):** asked for a budget with a SUM total, the model wrote `=SUM(B2:B4)` in A8. Data rows were 5–7 because the engine adds title, subtitle and header rows above the data. The total was 0 and there was no label. `validate_excel_workbook` returned success because it checks only integrity, formula count and error cells. The model then told the user the workbook was validated.
- **Impact:** violates "never claim success without verifying the result"; users can receive wrong numbers.
- **Fix options:** document the row layout in the tool description and return it from `create_excel_workbook`; support column-relative totals (e.g. a `total` row role that generates the formula); return computed values of formula cells from validation so the model can check them; evaluation scenarios for Excel correctness.

> **Resolution (task 2.6, 2026-12-17):** layouts returned and documented to the model; engine `totals`; validation fails aggregates over header rows or non-numeric cells, warns on misplaced totals and returns formula values; malformed cells, sheet settings written as rows and `null` fields handled. Regression tests reproduce the original `=SUM(B2:B4)` case. Remaining: the model rarely uses `totals` and sometimes places a total under the label column (warned, not blocked). Track in the Phase 9 evaluation set.

### TD-25 — llama-server runs without API key and with permissive CORS (S2)
- **Verified:** llama-server logs `no API key is set and CORS allows all origins`. It binds to 127.0.0.1.
- **Suspected:** any web page in the user's browser could send requests to the local model (resource use, prompt access). Needs a test.
- **Fix:** start llama-server with an API key generated per launch by the Runtime Manager (backend passes it in the OpenAI client); restrict CORS.

> **Resolution (2026-12-17):** exposure verified first on the same llama.cpp build (`1a7536af0`) without the new flags: `GET /v1/models` with `Origin: http://evil.example` answered 200 with `Access-Control-Allow-Origin: http://evil.example`, so any page could read responses and run completions; a rebinding `Host` was accepted too. Now (owner decisions: key in a file, built-in web chat off) the Runtime Manager writes a per-start key with `backend/security/secret_file.py` (shared with the API token: 0600 file, 0700 directory) to `SOLOMON_LLAMA_API_KEY_FILE` and starts llama-server with `--api-key-file`, `--cors-origins localhost` and `--no-webui` — the key never appears on the command line (visible to all users in `ps`) or in the environment; only the path is passed. `/health` stays open for the health wait; `/props` (model identity) is read with the key. A new start step checks the running server: 401 without the key and 403 for a foreign `Origin`, else the start stops. The backend's OpenAI client (`api.client`, used by `loaded_model()` and the agent loop) reads the key from the file; `scripts/benchmark_llm.py` gives its own private server a per-run key and the same flags. Model parameters are unchanged. Verified live with GPT-OSS-20B: 401 without the key for `/v1/models`, `/v1/chat/completions` and `/props`; 403 for a cross-origin `fetch`, a `text/plain` "simple" POST and a rebinding `Host`; preflights get no CORS header; `/` is 404; the key is not in `ps`; `/health` of the API reports the model and a streamed temporary chat answered; the key file is gone after shutdown. Remaining: other processes of the same OS user can read the key (same threat model as the API token, TD-09); llama-server's rejections are logged in `llama-server.log` only, not in the audit trail.
>
> **Merged onto 4.3–4.5 (2026-12-18, branch `phase5/context-manager`):** the work above was written on top of 4.2. Merging it found two callers from 4.3/4.5 that read `/props` without the key and would have broken silently: `solomon doctor` (model identity → 401) and `GET /system/status` (System screen without the loaded file and context size). Both now send the key; a refused key is reported as an error. Tests added for both.

### TD-26 — Approval wait does not notice client disconnects; model may re-ask after a denial (S3)
- **Verified (e2e 2026-12-17, GPT-OSS-20B):** the SSE generator blocks in a worker thread while waiting; a client that disconnects is noticed only when the wait ends, so the request becomes `expired` after `SOLOMON_APPROVAL_TIMEOUT_S` instead of `cancelled`, and the thread stays busy until then (the tool does not run and the model is not called again). After a denial the model once repeated the identical call, so the user was asked twice in one reply.
- **Impact:** a busy thread per abandoned approval (bounded by the timeout); repeated dialogs.
- **Fix options:** async streaming with disconnect polling during the wait; within one run, refuse an identical call (same tool and argument digest) that the user already denied without asking again, and/or phrase the denial so the model does not retry.

### TD-27 — Card-number redaction matches hyphen-joined digit groups of UUIDs (S3)
- **Verified (2026-12-18, 5.1 tests):** `security.redaction.redact_text("45390156-0000-0000-0000-000000000000")` returns `45390156-0000-0000-[REDACTED]`: the card pattern allows `-` between digits and about one random UUID in ten has a Luhn-valid digit run.
- **Impact:** audit records and ledger previews can lose part of a workbook id; the checkpoint secret scan rejected valid checkpoints (fixed in 5.1 by removing SOLOMON's own identifiers before the scan).
- **Fix:** do not treat a match inside a UUID or a hex digest as a card number in `redaction.py` (security-sensitive: needs its own tests).

### TD-28 — Qwen3.5-4B sometimes answers without calling the requested tools (S2)
- **Verified (2026-12-18, 5.1 live runs, temperature 0.7, thinking off):** in 2 of 14 runs of the e2e request the model computed eight or twelve averages itself on the first turn (two values wrong) instead of calling `calculate_average`; once it built a workbook from invented rows. In none of these cases was a context handoff involved. The assessment had already scored the 4B model lower on tool discipline than GPT-OSS-20B and Qwen3.5-9B.
- **Fix:** step verification against tool evidence (5.9), sampling profile by evaluation (5.10, TD-16); re-assess Qwen3.5-4B Q8_0 or a VRAM-fitting Qwen3.5-9B quant (needs a download approval).
- **Blender (6.8, 2026-12-18):** the model filled every field with bad values (sun 10 000, a camera on the objects, objects 1 m apart), sometimes ignores `arrange` and `on_ground`, and the planner adds an export step for "show the picture". SOLOMON now refuses the absurd values, frames and lights the scene itself, and warns about overlaps; the planner's extra steps still end as `partially_completed`.
- **Web research (6.6, 2026-12-18):** the model cited nothing in about half of the live research answers, once linked python.org without reading it, and answered from memory after a denied approval. The `answer_source` / `answer_numbers` checks and SOLOMON's own source list catch and label these; they cannot make the model right.
- **After 5.2 (planner on, 6 runs):** every run made all requested `calculate_average` calls (before: one run made none), 4/6 fully right (before 3/6). Remaining: the model still writes wrong workbook rows from correct tool results (1/6), creates a workbook twice, and plans a vague request ("make a report") instead of asking (3/3 in the planner evaluation). Answers that skip a planned step now get a deterministic note.
- **After 5.9 (4 live runs):** the model still writes wrong workbooks in 3 of 4 runs (missing averages, an empty average column, a stray row), but the verifier now reads each workbook back and ends 2 of the 3 `partially_completed` with the missing values named. Stray extra rows are still not detected.

### TD-29 — Fixed prompt floor is large for small context limits (S3)
- **Verified (2026-12-18):** with Qwen3.5 the six tool schemas cost 1 392 tokens; with the system prompt, the request and the task state the context after a handoff is ≈ 3 000 tokens. With `SOLOMON_CONTEXT_LIMIT_TOKENS=6000` (usable 3 696) a large `create_excel_workbook` call can no longer fit and the task stops with `CONTEXT_OVERFLOW` (correct, but early). The default (32 768) leaves ample room.
- **Fix:** send only the tools a step needs (tool router, 5.4).
- **5.4:** per-step tool sets were considered and deferred to the execution loop (5.8): without explicit step transitions, a plan that miscounts calls would hide tools the model still needs.
- **5.3:** the Agent Router sends only the selected agents' tools: no tools for direct answers (292 instead of 1 682 prompt tokens), 3 tools for a calculation (743). Workflows that need both agents still carry all six; per-step restriction comes with the execution loop (5.8). No `CONTEXT_OVERFLOW` in 3 runs at the 6 000 limit.
- **5.2:** the plan note adds about 300 tokens; to keep a 6 000-token limit workable the post-handoff state was trimmed (no duplicate "not called yet" lines, 80-character argument summaries, 8-digit execution references). One of six planned runs at that limit still ended with `CONTEXT_OVERFLOW`.

### TD-34 — Blender design level (S3)
- **Verified (2026-12-18):** live scenes are correct and verified, but they look like layout drafts: primitives with flat colours, a default sun and an automatic camera. SOLOMON cannot judge how a render looks.
- **Fix, in order of benefit:**
  1. lighting and material presets the model picks by name (`studio`, `sunset`; `glass`, `wood`, `gold`);
  2. modifiers (bevel, subdivision, array);
  3. a library of ready objects (an asset download needs approval);
  4. a visual check of the render by a vision model (6.9);
  5. a larger model for spatial reasoning (needs a download approval).

### TD-32 — Only Wikipedia without a SearXNG instance (S3)
- **Verified (2026-12-18):** the `searxng` provider is implemented and tested with a fake instance, but no instance runs on this machine. Installing one (a container or a Python package) is a download that needs the user's approval.
- **Fix:** with approval, install SearXNG locally with JSON output, set `SOLOMON_SEARCH_PROVIDER=searxng` and `SOLOMON_SEARXNG_URL`, and repeat the live questions.

### TD-33 — No internet controls in the client (S3)
- **Verified (2026-12-18):** the internet is turned on only by `SOLOMON_INTERNET=on`. The approval card shows the tool name and its arguments (query or URL) like any other tool.
- **Fix:** an internet switch in the settings, and an approval card that shows the host the query goes to.

### TD-31 — No cancel / resume controls in the client (S3)
- **Verified (2026-12-18):** the API has `POST /tasks/{id}/cancel` and `POST /tasks/{id}/resume/stream` (5.5), and the SSE `plan` event carries `task_id`. The Flutter client only closes the stream, which cancels the task, and offers no way to resume an interrupted one.
- **Fix:** a Stop button that calls cancel, and an "interrupted task" banner with Resume (needs a small "interrupted tasks of this chat" endpoint).
- **Partly fixed (2026-12-18):** while a planned task runs, the input row shows a Stop button that calls `POST /tasks/{id}/cancel` (the id comes from the `plan` event); the stream then ends with `TASK_CANCELLED` and the message returns to the input. Flutter analyze clean, 36 Flutter tests passed; not yet tried by hand in the desktop app. Open: Resume, and Stop for unplanned runs (no `plan` event, so no early task id).

### TD-30 — Planning adds 2–18 s per request (S3)
- **Verified (2026-12-18, `docs/benchmarks/2026-12-18-planner-evaluation.md`):** the planning call takes 1.5–4 s for short requests and 8–18 s for the 8-set report (400–950 output tokens at ~54 tokens/s); it holds the model slot, so it adds to every request.
- **Fix options:** skip planning for requests that a cheap rule shows need no tools (measure first), a shorter plan format, or plan only after the first model turn asks for tools; reconsider with the sampling profile work (5.10). `SOLOMON_PLANNER=off` restores the old behaviour.

---

## Strengths to preserve

- Tool allowlist with no shell/eval/filesystem tools.
- Opaque UUID addressing of generated files; model never supplies paths.
- Path-escape checks on all storage reads.
- Upload streaming with size cap, signature checks and zip-bomb limits.
- Parameterised SQL everywhere.
- Real formula recalculation and validation before claiming Excel success.
- Explicit "untrusted document" framing in prompts.
- Agent budgets (25 rounds / 20 tool calls).
