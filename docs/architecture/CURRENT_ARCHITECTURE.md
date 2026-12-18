# SOLOMON — Current Architecture

> Status: audit snapshot, 2026-12-17 (commit `c971d21`, branch `main`).
> Updated 2026-12-17 for roadmap task 2.1 (unified tool registry, pytest, requirements) — see §3.4 and §3.7 —
> and for ADR-001 (canonical model GPT-OSS-20B) — see §1 and `docs/benchmarks/2026-12-17-model-selection.md` —
> and for task 2.2 (enforced tool time budgets) — see §3.4 — and task 2.6 (Excel correctness) — see §3.6.
> Source: read-only inspection of the repository, the running machine, PostgreSQL and service logs.
> This document describes what **exists**, not what is planned. See `TARGET_ARCHITECTURE.md` for the plan.

## Status legend

| Label | Meaning |
|---|---|
| **Tested** | Implemented and exercised by an automated test that passed during the audit. |
| **Implemented** | Code exists and is wired in; no automated test covers it. |
| **Partial** | Some of the described responsibility exists; important parts are missing. |
| **Not implemented** | No code exists. |

---

## 1. Environment (verified on the machine)

| Item | Value | Notes |
|---|---|---|
| CPU | AMD Ryzen 7 7435HS | |
| RAM / swap | 15 GiB / 4 GiB | |
| GPU | NVIDIA RTX 4050 Laptop, 6141 MiB VRAM | Driver 580.196.07 |
| CUDA | 13.0 | |
| OS | Ubuntu 24.04.5 LTS | |
| PostgreSQL | 17.12, system service, `127.0.0.1:5432` | Extension `vector` (pgvector) **not available** |
| llama.cpp | `~/Projects/llama.cpp`, commit `1a7536af0`, Release, `GGML_CUDA=ON`, `GGML_NATIVE=ON` | |
| Python | 3.12.3 in `backend/.venv` | Pinned in `backend/requirements.txt` (+ `requirements-dev.txt`) since task 2.1 |
| Flutter | 3.50.3 stable (snap) | |
| LibreOffice | `/usr/bin/soffice`, Python UNO bridge available | Required for Excel recalculation |

### Models on disk (`~/SOLOMON/models/`)

| File | Size | Used by code? |
|---|---|---|
| `Qwen3-8B-Q4_K_M.gguf` | 5.0 GB | No — used until 2026-12-17, kept for comparison |
| `Qwen3.5-9B-Q4_K_M.gguf` | 5.8 GB | No — assessed 2026-12-18 (does not fit 6 GB VRAM at 32K) |
| `Qwen3.5-4B-Q4_K_M.gguf` | 2.7 GB | **Yes** — working model since task 5.1 (owner decision D2, `docs/benchmarks/2026-12-18-model-selection-phase5.md`), `SOLOMON_MODEL_PATH` default, thinking off through its model profile |
| `gpt-oss-20b-MXFP4.gguf` | 12.1 GB | No — canonical model of ADR-001 until 5.1; kept as baseline (not to be deleted without an accepted alternative) |

### Model configuration (ADR-001, decided 2026-12-17; model changed in 5.1)

> **Since task 5.1 (2026-12-18):** the default model is Qwen3.5-4B Q4_K_M and llama-server runs with `--fit on -c <SOLOMON_LLAMA_CONTEXT × SOLOMON_LLM_CONCURRENCY> -np <SOLOMON_LLM_CONCURRENCY>` (default 32 768 tokens per slot, one slot); verified live: the whole model and a 32K context on the GPU. The table below is the state after ADR-001.

The audit found the code running Qwen3-8B (`-ngl 28`) while the blueprint specified GPT-OSS-20B. The owner confirmed GPT-OSS-20B as the target; after benchmarking, `launcher.py` now runs:

| Parameter | Blueprint | Now (`runtime/config.py`) |
|---|---|---|
| Model | GPT-OSS-20B MXFP4 | **GPT-OSS-20B MXFP4** |
| llama-server port | 8081 | 8080 (unchanged; see benchmark report) |
| Context size | 4096 | 8192 |
| GPU placement | none (CPU) | `--fit on`: 25/25 layers on GPU, MoE experts of 19 layers in RAM, ~1.1 GiB VRAM kept free |

### Measured performance (`docs/benchmarks/2026-12-17-model-selection.md`)

| Model / config | Prompt eval (2k tokens) | Generation | Tool tests | VRAM |
|---|---|---|---|---|
| GPT-OSS-20B `--fit on` (current) | 688 tok/s | 31 tok/s | 5/5 | 4.7 GiB |
| GPT-OSS-20B CPU only | 474 tok/s | 14–17 tok/s | 5/5 | 0.7 GiB |
| Qwen3-8B `-ngl 28` (previous) | 1166 tok/s | 19–21 tok/s | 5/5 | 4.9 GiB |

Cold load of GPT-OSS-20B: ~60 s; warm: ~10 s. Server RSS ~11.5 GiB (memory-mapped experts).

`llama-ngl24/28/32.log` and `llama-startup.log` (moved to `logs/old/` in task 4.3) are **failed** model loads from the obsolete path `~/JARVIS/models/` and contain no performance data.

---

## 2. Process topology

```
launcher.py → runtime/ Runtime Manager (foreground, Python stdlib only; hosts/ports/paths from backend/settings.py)
 ├── llama-server   127.0.0.1:8080   GPT-OSS-20B, --fit on, -c 8192  cwd ~/Projects/llama.cpp
 │                                   --api-key-file <per-start key> --cors-origins localhost --no-webui
 ├── uvicorn api:app 127.0.0.1:8001  FastAPI backend               cwd backend/
 └── solomon_app    Flutter Linux release bundle                    frontend/build/linux/x64/release/bundle

PostgreSQL 17 — system service, checked (not started) by the Runtime Manager
LibreOffice — spawned on demand by the Excel validator (headless, per call)
```

Runtime Manager (task 4.2, package `runtime/`, replaces the launcher logic; `launcher.py` is a thin entry point and the desktop entries are unchanged). `python3 launcher.py` (or `scripts/solomon`, task 4.3) starts everything and stops when the app closes; `start --no-gui` starts the model and the API (Ctrl-C to stop); `check` (alias `--check`) runs the checks only; `doctor [--json]` reports on every component. Exit codes: 0 normal stop, 1 a step or check failed, 2 invalid settings.

1. **Configuration:** settings load and validate (`backend/settings.py`); llama-server and the backend Python exist and are executable; the model file starts with the GGUF magic; `backend/.env` exists (warning if other users can read it); the app bundle exists (GUI mode).
2. **Resources** (owner decision: disk stops, RAM/VRAM warn): free disk under the storage root and the log directory ≥ 2 GiB; free VRAM ≥ 1 GiB (`nvidia-smi`; none → CPU-only warning); available RAM ≥ model size + 2 GiB − free VRAM.
3. **Ports:** model and API ports free.
4. **PostgreSQL** (owner decision: through the venv): `backend/.venv/bin/python -m migrations status` logs in with `backend/.env` as the API will; refused connection, wrong password and missing database get a specific hint. PostgreSQL is not started (system service, needs sudo).
5. **Model server key** (TD-25): a new random key (`secrets.token_urlsafe(32)`) is written to `SOLOMON_LLAMA_API_KEY_FILE` by `backend/security/secret_file.py` (loaded by path; the same 0600 file / 0700 directory rules as the API token, symlinked or shared directories refused); deleted at shutdown if it still holds this start's key.
6. **llama-server:** started in its own process group with `--api-key-file <key file> --cors-origins localhost --no-webui` (model parameters unchanged, ADR-001); `GET /health` until 200 (503 while loading; timeout 180 s). `/health` is the only path open without the key.
7. **Model identity** (owner decision): `GET /props` (with the key) `model_path` must be the configured `SOLOMON_MODEL_PATH` (symlinks resolved).
8. **Model access** (TD-25): `GET /v1/models` without the key must answer 401, and with the key plus a foreign `Origin` 403; anything else stops the start (an old llama.cpp build or a changed flag would leave the model open).
9. **FastAPI:** started; `GET /health` until 200 (API and database; timeout 60 s). The backend reads the key from the file (only its path is in the environment) and its OpenAI client sends it as `Authorization: Bearer`.
10. **Desktop app:** started; closing it shuts the stack down.

All checks of steps 1–4 run and are listed before the start stops, so one run shows every problem. A failure at any step stops with the step, message, hint, log path and the last 15 lines of the service's log; already started services are stopped. Shutdown (app closed, Ctrl-C, SIGTERM at logout, SIGHUP) runs in reverse order: SIGTERM to each process group, SIGKILL after 10 s; further signals are ignored while stopping. Children get the settings as `SOLOMON_*` variables, CUDA paths, and no `PYTHONPATH` (a sourced ROS 2 environment would break the venv).

Supervision (task 4.3, owner decision): after the start the manager watches llama-server and the API. A crashed service is restarted after 2, 4 and 8 s — at most 3 restarts within 10 minutes; the model's identity is checked again after each restart. When the budget is spent, a model server is left down (the API keeps serving documents and history; the user gets a critical desktop notification), and an API that cannot be kept up stops the whole stack (nothing works without it). Closing the app during a restart pause ends at once. Each crash, restart and give-up is in `logs/runtime.log` with the tail of the service's log. A restarted API writes a new token; the app reads it again after a 401 (task 3.6). The desktop app itself is not restarted.

State file (task 4.5, owner decision, `runtime/state.py`): the manager writes `runtime-status.json` next to the API token (`$XDG_RUNTIME_DIR/solomon/`, mode 0600, replaced atomically) on every change — mode, phase, and per service its state (`starting` / `running` / `crashed` / `restarting` / `down`), PID, since when, restarts and last exit code. It is removed at shutdown, but only by the manager that wrote it (a second `solomon start` that stops at its checks leaves the running one's file). Writing is best effort and never stops the manager. `GET /system/status` reads it; a file whose manager PID is gone is reported as stale.

Logs (task 4.3, owner decision): service output goes through the manager (pipe + pump thread) into size-rotated files, 10 MiB × 5 backups (`<name>.log.1` … `.5`), so files rotate during long sessions too; `logs/runtime.log` (the manager's own report; the desktop entry has no terminal, so a failed start also raises a desktop notification via `notify-send`) rotates the same way. The audit trail `logs/audit.jsonl` is separate and rotated (§3.4). Leftovers of earlier runs (Qwen and old backend logs, `*.pid`, the root `llama-*.log`) were moved to `logs/old/`.

`solomon doctor` (task 4.3) changes nothing and works whether SOLOMON runs or not. Sections: configuration and resources (the pre-start checks; with the model loaded, RAM/VRAM are only reported); services (model `/health` and identity, API `/health` with database and model, token file mode — ports held by SOLOMON itself are not errors, anything else on them is); database (login, schema version, pending migrations); data (audit hash chain via `python -m security.audit verify`, document storage via `python -m document_engine.document_storage`); logs (size of `logs/`, the last error line of each service log, the last incident in `runtime.log`, unknown files). Exit 1 if anything failed.


---

## 3. Backend (`backend/`)

### 3.1 Module map

| Path | Lines | Responsibility | Status |
|---|---|---|---|
| `api.py` | ~790 | FastAPI app, system prompt, chat endpoints and the two agent adapters (`generate_reply`, `stream_model_response`), Excel download endpoint; uses `agent/` and `tools/` | Implemented |
| `agent/` | ~430 | Agent core: `run_agent()` loop yielding typed events, blocking/streaming model turns (roadmap 2.3) | Tested |
| `llm/` | ~300 | LLM Gateway (task 4.4): model-turn slots (`LLMGateway`) and typed model errors (`LLMError`, `classify`, structured llama-server overflow); model profiles (`profiles.py`, 5.1: output reserve, `chat_template_kwargs`, temperature) | Tested |
| `orchestrator/` | ~1200 | Task 5.2: plan schema, validation, derived facts and progress (`plan.py`), the planning call (`planner.py`), the task representation for `GET /tasks/{id}` (`task_view.py`); task 5.3: agent definitions and registry (`agents.py`), Agent Router (`router.py`, see `AGENTS.md`); task 5.4: Tool Router (`tool_router.py`, see `TOOL_ROUTER.md`); task 5.5: task states and transitions (`state.py`, see `TASK_STATE.md`); task 5.6: execution budgets (`budget.py`, see `BUDGETS.md`); task 5.7: error recovery (`recovery.py`, see `ERROR_RECOVERY.md`); task 5.8: execution loop (see `EXECUTION_LOOP.md`); task 5.9: verification (`verification.py`, see `VERIFICATION.md`) | Tested |
| `context/` | ~2400 | Context Manager (task 5.1, `docs/architecture/CONTEXT_MANAGER.md`): exact token counts from llama-server, budget, prompt composition, execution ledger, checkpoints, logical handoff, recovery; PostgreSQL and in-memory stores | Tested |
| `settings.py` | ~225 | Runtime settings (hosts, ports, URLs, paths) from `SOLOMON_*` variables; stdlib only, also used by the Runtime Manager (`runtime/`) | Tested |
| `security/` | ~1600 | `Workspace` filesystem sandbox (3.2, not yet used by a tool), `PermissionManager` tool policy (3.3), `ApprovalGate` (3.4), audit trail and secret redaction (3.5), API access control (3.6), per-start secret files for the API token and the model server key (`secret_file.py`, stdlib only, TD-25) | Tested |
| `tools/` | ~560 | Unified tool system: `ToolSpec`, `ToolRegistry`, `ToolExecutor`, built-in tool declarations | Tested |
| `requirements.txt`, `requirements-dev.txt` | — | Pinned direct dependencies | — |
| `pytest.ini`, `run_tests.sh`, `tests/unit`, `tests/integration` | — | pytest suite (see §3.7) | — |
| `database.py` | ~120 | `get_connection()` (pooled while the API runs, else a direct connection), `connect_direct()`, `start()`/`stop()` for the lifespan; credentials from `.env` | Tested |
| `migrations/` | ~300 | Schema migrations (task 3.8): `0001_baseline.sql` + runner (`schema_migrations`, checksums, advisory lock, adoption of the pre-migration database); CLI `python -m migrations status\|apply` | Tested |
| `document_engine/` | ~1900 | Upload, parsing, Markdown normalisation, storage, context building | Implemented |
| `document_agent/excel/` | ~1460 | Workbook generation, design system, validation, model-facing tools | Tested |
| `tests/smoke_test.py` | 76 | Excel engine end-to-end (create → LibreOffice recalc → validate) | Passing |
| `tests/excel_tools_smoke_test.py` | 74 | Excel model-facing tools end-to-end | Passing |

Configuration (task 3.1): `backend/settings.py` is the single source of hosts, ports, URLs and paths for the backend and the launcher. It uses only the standard library because the desktop entry runs `launcher.py` with `/usr/bin/python3`; the launcher loads the module by file path. Values: environment → `backend/.env` (backend only, existing variables win) → defaults. The launcher passes its effective settings to the backend as `SOLOMON_*` variables, so both always agree. There is no config file yet (planned with the Runtime Manager, 4.2).

| Variable | Default |
|---|---|
| `SOLOMON_LLAMA_HOST`, `SOLOMON_LLAMA_PORT` | `127.0.0.1`, `8080` |
| `SOLOMON_LLAMA_DIR`, `SOLOMON_MODEL_PATH` | `~/Projects/llama.cpp`, `models/gpt-oss-20b-MXFP4.gguf` |
| `SOLOMON_LLAMA_API_KEY_FILE` | `$XDG_RUNTIME_DIR/solomon/llama-api-key`, else `~/.local/state/solomon/llama-api-key` (written per start by the Runtime Manager) |
| `SOLOMON_MODEL_BASE_URL` | `http://<llama host>:<llama port>/v1` |
| `SOLOMON_MODEL_NAME` | `local-model` |
| `SOLOMON_API_HOST`, `SOLOMON_API_PORT` | `127.0.0.1`, `8001` |
| `SOLOMON_PUBLIC_BASE_URL` | `http://<api host>:<api port>` (Excel download links) |
| `SOLOMON_STORAGE_ROOT` | `storage/` |
| `SOLOMON_DOCUMENT_STORAGE_ROOT` | `<storage root>/documents` |
| `SOLOMON_EXCEL_OUTPUT_ROOT` | `<storage root>/generated/excel` |
| `SOLOMON_WORKSPACE_ROOT` | `workspace/` (git-ignored; created on first use) |
| `SOLOMON_MEDIUM_RISK_POLICY` / `SOLOMON_HIGH_RISK_POLICY` | `ask` / `ask` (high: `ask` or `deny` only) |
| `SOLOMON_DENY_TOOLS`, `SOLOMON_ASK_TOOLS`, `SOLOMON_DENY_PERMISSIONS`, `SOLOMON_ASK_PERMISSIONS` | empty (comma-separated names) |
| `SOLOMON_APPROVAL_TIMEOUT_S` | `120` (5–3600) |
| `SOLOMON_AUDIT_MAX_BYTES` / `SOLOMON_AUDIT_BACKUPS` | `10485760` (10 MiB) / `10` |
| `SOLOMON_API_TOKEN_FILE` | `$XDG_RUNTIME_DIR/solomon/api-token`, else `~/.local/state/solomon/api-token` |
| `SOLOMON_MAX_DOCUMENT_BYTES` | 100 MiB |
| `SOLOMON_LOG_DIR` | `logs/` |
| `SOLOMON_DB_POOL_MIN_SIZE` / `SOLOMON_DB_POOL_MAX_SIZE` / `SOLOMON_DB_POOL_TIMEOUT_S` | `1` / `10` / `10` s |
| `SOLOMON_LLM_CONCURRENCY` / `SOLOMON_LLM_QUEUE_TIMEOUT_S` | `1` (1–8) / `120` s |
| `SOLOMON_LLAMA_CONTEXT` | `32768` tokens per slot (2048–262144); llama-server gets `-c` = this × concurrency, `-np` = concurrency |
| `SOLOMON_CONTEXT_LIMIT_TOKENS` | `0` = the model's context per slot; otherwise a lower cap (≥ 2048) |
| `SOLOMON_CONTEXT_RESERVE_TOKENS` / `SOLOMON_CONTEXT_SAFETY_TOKENS` | `0` = the model profile's output reserve / `256` |
| `SOLOMON_CONTEXT_COMPACT_PERCENT` | `75` (30–95) % of the usable budget |
| `SOLOMON_CONTEXT_KEEP_TOOL_ROUNDS` / `SOLOMON_CONTEXT_ELIDE_TOOL_TOKENS` | `2` / `300` |
| `SOLOMON_CHECKPOINT_RETENTION` | `5` checkpoints per finished task |
| `SOLOMON_CONTEXT_MODEL_SUMMARY` | `on` (an optional, validated model summary of the dropped conversation) |
| `SOLOMON_PLANNER` / `SOLOMON_PLANNER_MAX_STEPS` / `SOLOMON_PLANNER_TIMEOUT_S` | `on` / `8` (1–12) / `60` s (5.2) |
| `SOLOMON_MAX_TURN_OUTPUT_TOKENS` / `SOLOMON_TEMPERATURE` / `SOLOMON_TOP_P` / `SOLOMON_TOP_K` | `4096` (256–65536) tokens per agent turn / unset = model profile (Qwen3.5: 0.7, server defaults) (5.10) |
| `SOLOMON_BLENDER` / `SOLOMON_BLENDER_PATH` / `SOLOMON_BLENDER_OUTPUT_ROOT` / `SOLOMON_BLENDER_TIMEOUT_S` | `on` / `blender` on PATH / `<storage_root>/generated/blender` / `180` s (6.8, `APPLICATION_CONNECTORS.md`) |
| `SOLOMON_INTERNET` | `off`; `on` registers the web tools and the `researcher` agent (6.6, `INTERNET_ENGINE.md`) |
| `SOLOMON_SEARCH_PROVIDER` / `SOLOMON_SEARXNG_URL` / `SOLOMON_SEARCH_LANGUAGE` | `wikipedia` / empty / `en` (6.3) |
| `SOLOMON_WEB_PAGE_TTL_S` / `SOLOMON_WEB_SEARCH_TTL_S` | `3600` / `900` seconds in the PostgreSQL web cache (6.5) |
| `SOLOMON_TASK_MAX_STALLED_ROUNDS` | `3` (1–25) tool rounds in a row without new successful work before the model must answer without tools (5.8, `EXECUTION_LOOP.md`) |
| `SOLOMON_MODEL_RETRIES` | `3` (0–3) repeats of a model turn that failed before any output (5.7, `ERROR_RECOVERY.md`) |
| `SOLOMON_TASK_MAX_SECONDS` / `SOLOMON_STEP_MAX_SECONDS` / `SOLOMON_TASK_MAX_LLM_CALLS` / `SOLOMON_TASK_MAX_RETRIES` / `SOLOMON_TASK_MAX_INPUT_TOKENS` / `SOLOMON_TASK_MAX_OUTPUT_TOKENS` | `1800` s / `600` s / `40` / `3` / `1000000` / `60000` (5.6, `BUDGETS.md`) |

The `JARVIS_*` aliases accepted after 3.1 were removed in the naming migration (2026-12-17); only `SOLOMON_*` names are read. Invalid values stop start-up with an error naming the variable. Database credentials stay in `backend/.env` as `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` (read by `database.py`). llama-server flags (`--fit on`, ADR-001; `-c`/`-np` from the settings, 5.1; access flags, TD-25) are in `runtime/config.py` (`RuntimeConfig.llama_command`). The Flutter app still hard-codes `http://127.0.0.1:8001` (§5).

### 3.2 HTTP API

| Method & path | Purpose | Persists | Status |
|---|---|---|---|
| `GET /health` | API + DB check; `application: "SOLOMON"`, `model` (file name llama-server reports, without `.gguf`; `null` if the model server is down), tool names and model URL; the app shows `model` in its status badge | — | Implemented |
| `GET /system/status` | Health of every component (task 4.5, `system_status.py`): `{status, checked_at, components: [{id, title, state ∈ ok/warning/error/unknown, summary, details}]}` for API (uptime, version), model (llama-server `/health` ready/loading/down, loaded file vs `SOLOMON_MODEL_PATH`, context size and slots from `/props`, gateway queue; restart state from the Runtime Manager), database (schema version, pending migrations, pool), storage (documents by status, free disk: error < 2 GiB, warning < 10 GiB, start-up consistency check), resources (RAM, GPU memory via `nvidia-smi`, cached 10 s), security (audit file and record count, policy, pending approvals, token) and the Runtime Manager (state file). Probes are isolated and time-bounded (model 2 s, `nvidia-smi` 3 s); file names only, no paths or secrets. Overall status is the worst component (`unknown` alone counts as ok) | — | Implemented — System screen |
| `GET /tasks/{id}` | Task representation (5.2, `orchestrator/task_view.py`): request, objective, constraints, assumptions, acceptance criteria, status, planning outcome and plan version, steps with status from the ledger, current step, required capabilities and tools, risk, selected agent, budget and counters, tool results (redacted, bounded), artifacts, validation results; 404 for unknown ids; saved tasks and running temporary ones | — | Implemented |
| `GET /chats` | List conversations | — | Implemented |
| `POST /chats` | Create conversation | DB | Implemented |
| `PATCH /chats/{id}` | Rename | DB | Implemented |
| `DELETE /chats/{id}` | Delete conversation (cascade messages) | DB | Implemented |
| `GET /chats/{id}/messages` | Message history | — | Implemented |
| `POST /chats/{id}/messages` | Non-streaming agent reply | DB | Implemented |
| `POST /chats/{id}/messages/stream` | Streaming agent reply (SSE) | DB | Implemented — used by UI |
| `POST /temporary-chat` | Non-streaming, history supplied by client | — | Implemented |
| `POST /temporary-chat/stream` | Streaming, history supplied by client | — | Implemented — used by UI |
| `POST /tasks/{id}/cancel` | Cancel a task (5.5): a running one stops at its next model turn or tool call (`{"cancellation": "requested"}`), an interrupted one ends at once (`"cancelled"`); 409 for ended tasks, 404 unknown | DB | Implemented |
| `POST /tasks/{id}/resume/stream` | Continue an interrupted task of a saved chat under the same id (5.5), SSE like a chat message; the ledger keeps completed side effects from running again; 409 unless interrupted | DB | Implemented |
| `POST /approvals/{id}` | Approve or deny a pending tool call or HTTP action: body `{"decision": "approve"|"deny"}`; 404 unknown, 409 no longer waiting | DB | Implemented — used by UI |
| `POST /documents/upload` | Upload + process document | DB + disk | Implemented |
| `GET /documents` | List documents (paginated) | — | Implemented |
| `GET /documents/{id}` | Document metadata | — | Implemented |
| `GET /documents/{id}/markdown` | Processed Markdown | — | Implemented |
| `GET /documents/{id}/original` | Original file | — | Implemented |
| `DELETE /documents/{id}` | Two steps (task 3.9): without `approval_id` → 202 with a high-risk approval request (fields of the SSE `approval_required` event); with the approved `approval_id` → deletes the row and all files. 403 approval for another document, 404 unknown, 409 not approved/denied/expired/used | DB + disk | Implemented — used by UI |
| `GET /generated-files/excel/{workbook_id}` | Download generated workbook | — | Implemented |

Access control (task 3.6, `security/api_access.py`, pure ASGI middleware, streaming unaffected), in this order: (1) `Host` must be `127.0.0.1:<port>`, `localhost:<port>`, `[::1]:<port>` or the configured host, else 400 (DNS rebinding); (2) browser requests are refused with 403 — any `Origin` header, or `Sec-Fetch-Site` other than `none` (the desktop app sends neither; no CORS, so preflights fail too); (3) `Authorization: Bearer <token>` is required, else 401 — only `GET`/`HEAD /health` is open. The token is random per server start (`secrets.token_urlsafe(32)`), written at start-up (lifespan) atomically with mode 0600 into a 0700 directory (`SOLOMON_API_TOKEN_FILE`; symlinked or shared directories are refused) and deleted on shutdown if unchanged; compared in constant time. Rejections are audited (`api_request_rejected`, at most 20 per minute, the rest counted). Threat model: web pages and other OS users; processes of the same OS user can read the token file and are trusted (they can read `backend/.env` too). Before 3.6 a cross-site page could upload documents (multipart is a CORS "simple" request) and DNS rebinding could read every endpoint. No rate limiting. All handlers are synchronous (run in the Starlette thread pool).

### 3.3 Agent loop (`agent/`, adapters in `api.py`)

```
request → task row (tasks) for a saved chat, in-memory task for a temporary one (5.1)
        → load up to 200 DB messages (or client-supplied history, max 20)
        → optional document context (selected document_ids, max 5)
        → planner (5.2): one JSON-schema call → validated plan (or direct / clarify / unplanned fallback);
              clarify → the question is the answer, no agent run; plan → note after the request
        → Tool Router (5.4): each plan step on the preferred mechanism for its capability
        → Agent Router (5.3): agents and their tools for the task; the model sees only those tools,
              other registered tools are refused (Tool Router dispatch check); unsupported → UNSUPPORTED_TASK
        → agent.run_agent(..., context=TaskContext):
              each round: TaskContext.prepare_turn → composed prompt that fits the token budget + max_tokens
              chat.completions(tools=TOOLS, tool_choice="auto", profile temperature / chat_template_kwargs)
              no tool_calls → final answer
              tool_calls    → ledger: recorded side effect? replay : record "started" → execute → record result
              round end     → compaction check → checkpoint + logical handoff if needed (SSE context_compacted)
        → planned tool steps not done in the ledger → a fixed note is appended to the answer (5.2)
        → save (user, assistant final text) to DB; task completed / failed / cancelled
```

One loop since task 2.3. Status: **Tested** (golden integration tests on a scripted fake LLM, `tests/integration/test_agent_loop.py`; e2e with GPT-OSS-20B).

| Component | File | Responsibility |
|---|---|---|
| `run_agent()` | `agent/loop.py` | The loop: rounds, limits, transcript, tool execution; yields events, raises on failure (`EmptyModelResponse`, client errors) |
| Events | `agent/events.py` | `RoundStarted`, `ModelWaiting`, `TextDelta`, `ToolStarted`, `ToolFinished`, `RoundFinished`, `AgentFinished` |
| `ChatModel`, `BlockingTurn`, `StreamingTurn` | `agent/model.py` | One model turn with `stream=False` / `stream=True`; reassembles streamed tool-call fragments; `reasoning_content` is never read |
| `generate_reply()` | `api.py` | Non-streaming adapter: returns `AgentFinished.text`; any failure → HTTP 502 |
| `stream_model_response()` | `api.py` | SSE adapter: maps events to the SSE contract below, saves the exchange via `save_exchange` before `complete`/`done`, logs client disconnects (`GeneratorExit`), closes the model stream in every case |

Loop rules (identical for both endpoints):
- The final answer is all assistant text of every round, in order (text written next to tool calls is streamed live and kept).
- Text of the reserved last round is held back until it is known to be an answer; tool calls there are refused with the round-limit message, appended to the earlier text.
- An empty (whitespace-only) last round is an error (`MODEL_ERROR`), even after earlier text: SSE sends `error` after the tokens already shown, nothing is saved; the non-streaming endpoint returns 502.
- A tool call without an id gets `solomon_tool_<round index>_<call index>` once; it is used in the transcript, for `execute_tool_call(call_id=...)` and in SSE events.
- Before 2.3 the non-streaming loop differed on these four points; the streaming behaviour was kept, with the empty-answer check tightened (approved 2026-12-17).

- SSE event types (contract parsed by `frontend/lib/main.dart`): `{"token"}`, `agent_status` (`thinking` / `checking` / `complete`; added in 4.4: `waiting_for_model`), `tool_start`, `tool_result`, `error`, `{"done": true}`; added in 3.4: `approval_required` (`id`, `call_id`, `name`, `risk`, `reason`, `arguments` preview, `expires_in_s`, `round`) between `tool_start` and `tool_result`, and `approval_result` (`id`, `call_id`, `name`, `status` ∈ approved/denied/expired/cancelled).
- Only the final assistant text is persisted in `messages`; every tool call and its result is recorded in `tool_executions` (5.1, TD-05 partly).
- Token counting and context budgeting by the Context Manager (5.1); SSE `agent_status` `planning` and `plan` (mode, outcome, objective, steps, acceptance criteria, required tools, risk; 5.2) before round 1, `agent_status` `context_compacted` (`round`, `checkpoint_id`, `tokens_before`, `tokens_after`) after a handoff. `CONTEXT_OVERFLOW` comes from the pre-flight check or from llama-server's structured `exceed_context_size_error`; new codes `CONTEXT_CHECKPOINT_FAILED` / `CONTEXT_RESTORE_FAILED` (500).
- Model errors are typed (task 4.4, `llm/errors.py`): HTTP `{"detail": message, "error": {"code", "message", "retryable"}}` with the code's status, SSE `{"type": "error", "error": message, "code", "message", "retryable"}` (`error` kept for older clients). Codes: `MODEL_UNAVAILABLE` 503 (connection refused or broken mid-answer, llama-server 503 while loading; `Retry-After: 30`), `MODEL_BUSY` 503 (no slot within the queue timeout; `Retry-After: 10`), `MODEL_TIMEOUT` 504, `CONTEXT_OVERFLOW` 413 (llama-server 400 about the context size; not retryable), `MODEL_ERROR` 502 (other model replies, empty answer), `INTERNAL_ERROR` 500 (not retryable). Messages are fixed texts; the cause goes to the log only.
- LLM Gateway (task 4.4, owner decisions): one model turn at a time (`SOLOMON_LLM_CONCURRENCY`). The slot is held for one model turn, not for the whole answer, so approval waits and tool execution do not block another chat. A turn that finds no free slot sends `agent_status: waiting_for_model` and waits up to `SOLOMON_LLM_QUEUE_TIMEOUT_S`, then `MODEL_BUSY`. The slot is released on every path (answer, error, client disconnect). The OpenAI client connects with a 5 s timeout (model down is reported at once), reads up to 300 s and does not retry; `GET /health`'s model probe does not take a slot. Verified live with GPT-OSS-20B: two parallel chats ran one after the other (the second showed "waiting"); with llama-server killed and while it reloaded, both endpoints returned `MODEL_UNAVAILABLE` in ~0.03 s.

### 3.3a Workspace sandbox (`security/workspace.py`)

Task 3.2. Status: **Tested** (194 attack and behaviour cases in `tests/security/test_workspace.py`); **not yet used** — no tool reads or writes user files today. It is the only sanctioned way for future file tools.

- Root `SOLOMON_WORKSPACE_ROOT` (default `<root>/workspace`, mode 0700) with areas `input` (read-only for tools), `output` and `temporary` (new files only). Overwrite and delete are not offered: they are high-risk and wait for the approval gate (3.3/3.4).
- Untrusted relative paths are rejected before any disk access: absolute/home/drive paths, `.`/`..` and empty components, backslashes, control and Unicode format characters (bidi overrides, zero-width), components that NFKC-normalise to `.`/`..` or a slash, lone surrogates, names over 255 bytes, depth over 32, length over 1024.
- The filesystem is walked component by component from directory descriptors with `O_NOFOLLOW`: every symbolic link is refused, also one swapped in after a check. Reads take only regular files with one hard link, opened non-blocking (FIFOs cannot hang the agent), with a size cap. Writes use `O_EXCL`, mode 0600.
- Error messages name `<area>/<path>` only, never host paths; typed codes (`INVALID_PATH`, `SYMLINK`, `NOT_FOUND`, `ALREADY_EXISTS`, `READ_ONLY`, `TOO_LARGE`, `UNSAFE_FILE`, ...).
- Managed artefacts in `storage/` (documents, generated Excel) keep their own UUID-addressed path checks.

### 3.4 Tool system

Package `backend/tools/` (roadmap task 2.1). Status: **Tested**.

| Component | File | Responsibility |
|---|---|---|
| `ToolSpec` | `tools/spec.py` | Immutable declaration: name, description, JSON Schema (`input_schema`), handler, `risk_level` (`low`/`medium`/`high`), `permissions`, `timeout_s` |
| `ToolResult`, `ToolError`, `ToolErrorCode` | `tools/spec.py` | Structured outcome: `ok`, `tool`, `call_id`, `result`, `error{code, message}`, `duration_ms` |
| `ToolRegistry` | `tools/registry.py` | Ordered allowlist; rejects duplicates and invalid schemas at start-up; generates OpenAI tool declarations |
| `ToolExecutor` | `tools/executor.py` | Pipeline: lookup → argument parsing → JSON Schema validation → permission policy (`security/permissions.py`) → handler → output JSON check → audit record |
| `build_default_registry()` | `tools/__init__.py` | The application's tool set, in model-presentation order |
| Built-in declarations | `tools/builtin/calculators.py`, `tools/builtin/excel.py` | Calculator handlers + schemas; risk/permissions/timeouts for the Excel handlers that remain in `document_agent/excel/tools.py` |

| Tool | Risk | Permissions | Timeout | Side effects |
|---|---|---|---|---|
| `calculate_area` | low | — | 5 s | none |
| `calculate_average` | low | — | 5 s | none |
| `celsius_to_fahrenheit` | low | — | 5 s | none |
| `create_excel_workbook` | low | `storage.generated.write` | 60 s | writes a new `storage/generated/excel/<uuid>/` |
| `read_excel_workbook` | low | `storage.generated.read` | 30 s | reads a generated workbook by opaque ID |
| `validate_excel_workbook` | low | `storage.generated.read`, `storage.generated.write`, `process.spawn.libreoffice` | 180 s | spawns sandboxed LibreOffice, replaces the generated workbook with its verified recalculated copy |

Behaviour:

- `api.TOOLS` (sent to the model) is generated from the registry. Compared with the pre-2.1 declarations, the only change is `additionalProperties: false` on the three calculator schemas (stricter; handlers already rejected extra keys). Excel declarations are byte-identical.
- `api.execute_tool_call(tool_call, call_id=None)` remains the single entry point for the agent loop and returns the unchanged model payload `{"ok": true, "result": ...}` / `{"ok": false, "error": "..."}`. SSE `tool_result` events are unchanged.
- Arguments are validated by JSON Schema **and** by the handler's own checks (defence in depth). Schema errors return `INVALID_ARGUMENTS` with a bounded message naming the field.
- Permission policy (task 3.3, `security/permissions.py`): `PermissionManager` returns `allow` / `ask` / `deny` per call — the strictest of the risk level (`low` → allow; `medium` → `SOLOMON_MEDIUM_RISK_POLICY`, default **ask**; `high` → `SOLOMON_HIGH_RISK_POLICY`, `ask` or `deny`, never `allow`), per-tool rules (`SOLOMON_DENY_TOOLS`, `SOLOMON_ASK_TOOLS`) and per-permission rules (`SOLOMON_DENY_PERMISSIONS`, `SOLOMON_ASK_PERMISSIONS`). Rules can only tighten. `deny` is refused with `PERMISSION_DENIED`. The audit record carries `policy`, `policy_rule`, `approval_id`, `approval_status`.
- Approval gates (task 3.4, `security/approvals.py`): in the **streaming** chat an `ask` call is stored as a pending row in `approvals` (id UUID, tool, risk, rule, arguments preview ≤ 4000 chars and SHA-256, conversation, timestamps), announced via SSE `approval_required`, and the agent waits up to `SOLOMON_APPROVAL_TIMEOUT_S` for `POST /approvals/{id}`. The state moves exactly once from `pending` to `approved` / `denied` / `expired` / `cancelled` (conditional `UPDATE`). Only `approved` for the same tool **and** the same arguments (digest) runs the handler; otherwise the model gets `APPROVAL_DENIED` or `APPROVAL_TIMEOUT`. Approvals never override `deny`. The non-streaming endpoints do not wait: `ask` is refused with `APPROVAL_REQUIRED`. If the request cannot be stored the call is refused too. Waiting is in-process: pending rows left by a previous run are expired on first use and cannot be approved. Lifecycle events go to `solomon.audit` (no argument values).
- Known limits (TD-26): a client that disconnects during the wait is noticed only when the wait ends, so the request expires (tool does not run, model is not called again) instead of being cancelled at once, and the worker thread stays busy until then; after a denial GPT-OSS-20B sometimes repeats the same call, which asks the user again. All six current tools are low-risk and allowed by default; rules naming unknown tools/permissions are logged at start-up.
- Audit trail (task 3.5, `security/audit.py`, `security/redaction.py`): `audit.record(event, **fields)` redacts every field and writes one JSON record. While the API runs (FastAPI lifespan) records go to `<SOLOMON_LOG_DIR>/audit.jsonl` only — not to the general log: mode 0600, fsync per record, rotated at `SOLOMON_AUDIT_MAX_BYTES` keeping `SOLOMON_AUDIT_BACKUPS` files, hash-chained (`seq`, `prev`, `hash`) across rotations and restarts; `python -m security.audit verify` checks the chain (edits, deletions, insertions, reordering; not truncation of the newest records). Without the lifespan (tests, scripts) records go to logger `solomon.audit`. Events: `audit_started` (policy, tools, approval timeout), `tool_call` (call ID, tool, registered, risk, permissions, policy decision and rule, approval ID/status, argument keys, **redacted argument values** — strings ≤ 200 chars, ≤ 50 items, raw text if unparsable — ok, error code and redacted message, duration), `abandoned_tool_call_finished`, `approval_requested/decided/expired/cancelled`, `approval_decision_rejected` (403/404/409 with reason), `audit_stopped`. Records are capped at 8 KiB (bulky fields dropped). Redaction: sensitive key names (password, token, api_key, secret, authorization, cookie, …), private-key blocks, bearer/basic credentials, JWTs, common API-key formats (Anthropic/OpenAI `sk-`, GitHub, AWS, Slack, Google, Hugging Face, GitLab), URL passwords, `name=value` secrets, Luhn-valid card numbers; best effort. Writing never fails a request (errors go to `solomon.audit.errors`). General-log rejection warnings are redacted too.
- Unexpected handler exceptions return `"Tool execution failed."`; details go to the server log only.

- Time budgets (task 2.2): handlers run in a bounded worker pool (4 threads, `solomon-tool-*`). The caller waits at most `timeout_s`, queueing included, then gets `TIMEOUT` (`"Tool 'x' did not finish within N seconds."`). A call that has not started yet is cancelled and never runs. A running handler cannot be killed (Python threads): it is *abandoned*, keeps its worker until it returns, and its late completion is written to the audit log (`abandoned_tool_call_finished`). Tools that can hang must also enforce internal limits (Excel validation stops LibreOffice after 120 s; its executor budget is 180 s).

Not yet present: forced termination of running handlers (would need process isolation).

Verified end-to-end on 2026-12-17 with Qwen3-8B (`-ngl 28`, ctx 8192) and again after the switch with GPT-OSS-20B (`--fit on`, ctx 8192): `POST /temporary-chat` produced correct `calculate_average` (13.375) and `celsius_to_fahrenheit` (98.6 °F) calls in one round with audit records; `POST /temporary-chat/stream` emitted `tool_start` / `tool_result` for `calculate_area` (28.0).

**Adding a tool:** write a handler `def handler(arguments: dict) -> JSON-serialisable`, raise `ValueError` for invalid input; declare a `ToolSpec` with an object schema (`additionalProperties: false`), risk level, permissions and timeout; add it to `build_default_registry()`; add unit tests.

### 3.5 Document engine (`backend/document_engine/`)

```
POST /documents/upload
  → sanitize filename, extension allowlist (.pdf .docx .pptx .xlsx)
  → stream to storage/documents/.tmp (1 MiB chunks, size cap 100 MiB, SHA-256)
  → duplicate check by SHA-256 → return existing record
  → process_document():
        signature check (%PDF- / PK + required OOXML member)
        OOXML zip-bomb guard (≤10 000 entries, ≤500 MiB uncompressed)
        copy original → storage/documents/original/<uuid>_<safe_name>
        parser → ParsedDocument(pages[ParsedPage])
        build Markdown with <!-- source_page|slide|sheet: N --> markers
        write markdown/<uuid>.md, metadata/<uuid>.json, assets/<uuid>/
        (on a processing error every file written for it is removed, the copy of the original included)
  → INSERT documents row (on DB failure every file of the document is removed: original, Markdown, metadata, assets)
```

Deletion and consistency (task 3.9, `document_storage.py`, fixes TD-12):

- `DELETE /documents/{id}` needs the user's approval, enforced by the server (owner decision): the first call opens a *detached* approval request (`ApprovalGate.open(detached=True)`: no waiting stream, high risk, rule `action:delete_document`, timeout `SOLOMON_APPROVAL_TIMEOUT_S`); the app shows the same approval dialog and posts the decision; the second call `redeem()`s it — approved, same action and argument digest (document id and file name), within the timeout after the decision, once, in the same process. Then the row is locked (`FOR UPDATE`), the files move to `.trash/`, the row is deleted and committed, and the trash is emptied; a database failure moves the files back. Audited: `approval_*`, `approval_redeemed`, `document_delete_rejected`, `document_deleted` (files and bytes removed). The Documents screen has a delete button.
- Consistency check, report only (owner decision: command and start-up summary): `python -m document_engine.document_storage` prints orphan documents (files without a row, grouped by id with sizes), rows with missing files or unsafe paths, unknown entries, uploads in `.tmp` older than 1 h and `.trash` leftovers; exit code 1 if anything is found. At API start-up the counts are logged (warning if inconsistent) and stored in `audit_started.document_storage`; a failing check does not stop start-up.

| Parser | Library | Notes |
|---|---|---|
| PDF | `pymupdf` / `pymupdf4llm` `to_markdown` | Images extracted to PNG; OCR disabled; pages with < 20 chars flagged `needs_ocr` |
| DOCX | `python-docx` | Paragraphs, headings, tables, images |
| PPTX | `python-pptx` | Slides, shapes, tables, pictures |
| XLSX | `openpyxl` | Limits 2000 rows × 50 columns × 100 000 cells per sheet; formulas + cached values |

Context builder (`context/document_context_builder.py`): splits Markdown by source markers, scores sections by keyword frequency (EN + RU stop words), selects within a budget of 14 000 characters total / 5 000 per document, wraps the result in an "untrusted data" banner. No embeddings, no persistent index.

Structure comments are protected (task 3.10): `build_markdown` writes `<!--` / `-->` coming from document text, sheet or slide labels, warnings and the file name as `&lt;!--` / `--&gt;`, so a document cannot forge a `<!-- source_page: N -->` marker and make the context builder cite a page that does not exist. Upload errors (400) no longer show paths inside the storage root (parser libraries put them in their messages); they read `<file>` instead. Hidden sheets are processed and reach the model like visible ones; the upload only warns.

Status: **Implemented**, no automated tests. No delete endpoint. `processing_status` is always written as `completed` (processing is synchronous).

### 3.6 Excel engine (`backend/document_agent/excel/`)

- `excel_engine.py` — `create_workbook_from_spec()` via **xlsxwriter**; limits: 25 sheets, 100 columns, 50 000 rows/sheet, formula ≤ 8192 chars; text beginning with `=` is written as a string (not a formula); charts (column/bar/line/pie/...), validations, conditional formats, freeze panes, autofilter.
- `design_system.py` — "SOLOMON Studio" formatting styles (workbooks created before the rename keep "JARVIS Studio" in their manifest; the name is only a label).
- `formula_policy.py` (task 3.7) — allowlist of ~200 functions; network, file, system and indirect functions (`WEBSERVICE`, `FILTERXML`, `HYPERLINK`, `INDIRECT`, `INFO`, `CELL`, `DDE`, `RTD`, `CALL`, ...) and references outside the workbook (`[1]Sheet!A1`, tables, URLs, LibreOffice `'file:…'#` syntax) are rejected with a reason. Checked by the engine before writing (error names the cell), for chart titles and series names, by `validate_workbook` and before recalculation. The tool description states the rule.
- `validator.py` — refuses workbooks with disallowed formulas before starting LibreOffice; copies the workbook to a temp dir, starts a dedicated headless LibreOffice with a throw-away profile **in an empty network namespace** (`unshare --user --map-current-user --net`; if unavailable: runs with network, logged and audited, `network_isolated: false`), recalculates via UNO (`calculateAll()`, timeout 120 s), checks formula count unchanged, then replaces the original; inspects sheet names, formula count, error cells.
- `tools.py` — model-facing wrappers; output path chosen by the tool (UUID directory), never by the model; spec size ≤ 750 KB; download URL built from `SOLOMON_PUBLIC_BASE_URL` (default `http://127.0.0.1:8001`).

Correctness features (task 2.6, fixes TD-24):

- **Fixed layout, reported to the model:** row 1 title, row 2 subtitle, row 4 headers, data from row 5. `create_excel_workbook` returns `sheet_layouts` (`header_row`, `first_data_row`, `last_data_row`, `totals_row`, column letters) and stores them in `manifest.json`. The tool description states the layout.
- **Engine-generated totals:** sheet field `totals: {"label": "Total", "columns": {"<header or letter>": "sum|average|min|max|count"}}` appends a labelled row whose formulas cover exactly the data rows (cached values computed by the engine). It cannot be combined with a manual `row_role: "total"` row.
- **Formula semantics in validation** (`formula_checks.py`): aggregates (SUM, AVERAGE, MIN, MAX, ...) whose range starts in the title/header area, or which contain no numeric cells, **fail** validation. A column total written in another column, e.g. under the labels, produces a **warning**. Validation returns `formula_cells` (formula and value; recalculated by LibreOffice or marked as cached) so the model can check the numbers. Internal file paths are no longer returned to the model.
- **Input guards:** a cell object without `value`/`formula` is rejected instead of being written as raw JSON. A row that contains only a sheet setting (e.g. `"autofilter:true"`) is rejected. `null` in optional spec fields means "not provided" (previously `'NoneType' object is not iterable`).

Status: **Tested** (147 pytest tests incl. LibreOffice integration; both smoke tests pass). E2E with GPT-OSS-20B, budget scenario: after the fixes, 4 of 4 runs produced the correct total 1500 with no tool errors. Remaining model-quality issues are covered by checks rather than prevented: one run put the formula in the label column and got a placement warning. In another run the model wrote sheet settings as rows; that run happened before the guard was added.

### 3.7 Tests

| Suite | Command | Content |
|---|---|---|
| pytest (1441 passed + 4 skipped without the stack after 6.8, ~80 s, incl. 11 tests on real Blender (marker `requires_blender`; the suite runs with `SOLOMON_BLENDER=off` so host programs do not change the API's tools); `requires_llm` tests skip without a running model; the `requires_db` approvals test skips if the table is missing) | `backend/run_tests.sh` (`-m unit`, `-m "not requires_libreoffice"`, ...) | Calculator handlers, registry, executor pipeline/policy/audit/timeouts, Excel argument handling, Excel create→validate→read with real LibreOffice, legacy smoke script, agent core and both agent endpoints on a scripted fake LLM, settings (defaults, `SOLOMON_*`/`JARVIS_*` names, validation, launcher under the system Python), workspace sandbox attack suite, permission policy matrix and approval gate (`tests/security`, marker `security`), approval flow through the SSE endpoint and `POST /approvals/{id}`, secret redaction with fake secrets, audit file chain/rotation/tamper detection and the API writing every call and decision, API access control on every endpoint (token, `Host`, `Origin`, `Sec-Fetch-Site`) and the token file, model server access (TD-25: Runtime Manager key file, probes with the key, start stopped by an open server; backend client against a keyed server; the real llama-server binary in router mode — no model, no GPU — with the manager's flags: 401 without the key, 403 for a foreign `Origin`, a cross-site `no-cors` request, a `text/plain` POST and a rebinding `Host`, no CORS header on preflights; skipped if llama-server is not built), Context Manager (task 5.1: budget, profiles, composer, ledger decision table, checkpoint schema/tamper/secret/lineage checks, handoff and restoration failures, recovery, retention, the store contract against both stores — PostgreSQL in a temporary schema built by the migrations — and, with a running model, token counts equal to `usage.prompt_tokens` and the structured overflow), document engine (task 3.10: all four parsers, Markdown normalisation and processing on documents generated by `tests/document_fixtures.py`; signature checks, ZIP bombs incl. a member lying about its size, archive member and file names that try to leave the storage, upload limits and clean-up through `POST /documents/upload`, storage references outside the root; context builder selection, budgets, citations and errors) |
| Legacy scripts | `python -m tests.smoke_test`, `python -m tests.excel_tools_smoke_test` | Kept unchanged; still pass |

`run_tests.sh` unsets `PYTHONPATH` and disables pytest plugin auto-loading because the shell sources ROS 2 Jazzy (`~/.bashrc`), whose pytest plugins otherwise break collection inside the venv (TD-23).

Markers: `unit`, `integration`, `requires_libreoffice`, `requires_db`, `requires_llm`. LibreOffice tests are skipped automatically when LibreOffice/UNO is missing. Fake LLM (task 2.4): `tests/fakes/fake_llm.py` replaces `api.client` and replays scripted turns (text tokens, `reasoning_content`, tool calls split into fragments like llama-server, client errors, broken streams) with no network; it records every request. The document engine and the database-backed chat endpoints still have no automated tests (TD-20).

---

## 4. Database (PostgreSQL, verified live)

Database `solomon_db`, role `solomon_user` (renamed from `jarvis_db`/`jarvis_user` in task 3.8; owner decision). Schema managed by migrations (task 3.8, owner decision: numbered SQL files and an own runner instead of Alembic): `backend/migrations/NNNN_name.sql`, applied in order, each in its own transaction, recorded in `schema_migrations` (version, name, SHA-256, `adopted`, time). The API applies pending migrations at start-up before it opens the pool and issues the token (owner decision); a failure stops start-up and is audited (`database_start_failed`); `audit_started` records the result. A recorded file that was edited later, or a recorded version the code does not know, stops the run. The pre-migration database (created by the removed `init_*.py` scripts) is adopted only if its catalog equals `0001_baseline.sql` built in a rolled-back temporary schema; otherwise nothing is changed. Concurrent runs are serialised by an advisory lock. By hand: `python -m migrations status` / `apply` (from `backend/`).

| Table | Rows (audit) | Columns | Used by code |
|---|---|---|---|
| `conversations` | 17 | id, title, created_at, updated_at | Yes |
| `messages` | 58 | id, conversation_id (FK, cascade), role ∈ {system,user,assistant}, content, created_at | Yes |
| `memories` | 0 | id, category, content, importance 1–5, source_conversation_id, is_active, timestamps | **No** |
| `approvals` | (new in 3.4) | id UUID, call_id, tool, risk_level, policy_rule, arguments_preview, arguments_sha256, conversation_id (FK, set null), status ∈ {pending,approved,denied,expired,cancelled}, created_at, expires_at, decided_at | Yes |
| `tasks` | (new in 5.1) | id UUID, conversation_id (FK, set null), goal, status ∈ {running, compacting, restoring, waiting_for_approval, interrupted, completed, failed, cancelled}, active_checkpoint_id, rounds/tool calls/token counters, error_code, timestamps | Yes |
| `tool_executions` | (new in 5.1) | id UUID, task_id, call_id, round, tool, arguments digest + redacted preview, idempotent, status ∈ {started, completed, failed, unknown}, ok, result JSONB (≤ 256 KiB) + digest, approval_id, deduplicated_from, timestamps | Yes |
| `context_checkpoints` | (new in 5.1) | id UUID, task_id, sequence (unique per task), parent, reason, source, schema_version, body JSONB, body_sha256, status ∈ {validated, active, superseded, invalid}, validation errors, model/token facts | Yes |
| `task_plans` | (new in 5.2) | id UUID, task_id, version (unique per task), mode ∈ {direct, plan, clarify}, source ∈ {model, repaired}, status ∈ {active, rejected, superseded}, body JSONB + digest, derived JSONB (tools, capabilities, risk, budget), validation errors, planner time and tokens; `tasks` gained plan_mode, active_plan_id, planning_outcome, and in 5.3 (migration 0004) selected_agent and routing JSONB | Yes |
| `task_events` | (new in 5.5) | append-only (trigger) history per task: seq, kind, from/to status, redacted details; status ∈ the 15 task states (migration 0005) | Yes |
| `context_sessions` | (new in 5.1) | id UUID, task_id, checkpoint_id, status ∈ {building, active, retired, failed}, prompt tokens, timestamps | Yes |
| `documents` | 1 | document_id UUID, filename, file_type, sha256, size, page/unit count, parser_version, processing_status, JSONB metadata/storage/content_units/warnings, error_message, timestamps | Yes |

Observation: `storage/documents/` contains files for **2** document IDs while the table has **1** row — one orphaned set of files.

Connections: `psycopg_pool.ConnectionPool` while the API runs (task 3.8; 1–10 connections, checked before use, re-opened after a PostgreSQL restart, wait ≤ 10 s); scripts and tests without the lifespan open direct connections. Installed extensions: `plpgsql` only.

---

## 5. Frontend (`frontend/`, Flutter Linux desktop)

| File | Lines | Responsibility |
|---|---|---|
| `lib/main.dart` | 2425 | API client (`SolomonApi`, incl. `decideApproval`), models, entire chat UI: sidebar, persistent/temporary chats, SSE parsing, tool-activity feed (incl. `NEEDS APPROVAL` state), Markdown rendering, Excel download, health check |
| `lib/approval_dialog.dart` | 172 | `ApprovalRequest` (parses `approval_required`) and the approval dialog: tool, risk, reason, arguments, countdown; *Allow once* / *Deny*; closes itself on expiry or when the backend reports the request resolved |
| `lib/documents_api.dart` | 250 | Documents REST client |
| `lib/api_auth.dart` | 89 | `ApiAuth`: reads the API token file (same path rule as the backend), adds `Authorization: Bearer`, re-reads the file and retries once after a 401 (backend restarted) |
| `lib/documents_screen.dart` | 742 | Document library: upload, list, preview Markdown, download original |
| `lib/system_screen.dart` | ~300 | System screen (task 4.5): `SystemStatus` / `ComponentStatus` from `GET /system/status`, overall banner, one expandable card per component with its details; refreshes every 5 s while open |
| `test/widget_test.dart` | 39 | Smoke widget test (app starts, key labels present); model name from `/health` |
| `test/approval_dialog_test.dart` | 146 | Event parsing and dialog behaviour (allow, deny, barrier, countdown, external resolve) |
| `test/api_auth_test.dart` | 124 | Token path rule, reading, headers, retry after 401 |
| `test/documents_delete_test.dart` | 52 | Delete approval response parsing, reason text |

- Package `solomon_app`, binary `solomon_app`, application ID `com.example.solomon_app`, window title "SOLOMON".
- Backend URL `http://127.0.0.1:8001` hard-coded in two files.
- Greeting text "Hello, Karim." is hard-coded.
- Only the Linux platform is configured.
- `flutter analyze`: 1 info-level issue (pre-existing). `flutter test`: 36/36 passing.
- System status (task 4.5, owner decision): sidebar entry **System** opens the System screen; the header badge is refreshed from `GET /health` every 15 s (orange when the model is unavailable; reloads the chats when the API comes back) and opens the System screen on click.
- Typed errors (task 4.4, `lib/model_error.dart`): SSE `error` events and HTTP error bodies become `ModelError` (code, message, retryable); the snackbar shows the message, and for retryable errors a **Retry** button that sends the restored message again.
- Every API call except `/health` goes through `ApiAuth.instance.send` (task 3.6).

Status: **Implemented**; UI logic is not unit-tested beyond the start-up widget test and the approval dialog; the wiring of approval events in `main.dart` is checked by `flutter analyze` only, not by a GUI run.

---

## 6. Security posture (as implemented)

| Area | Present | Missing |
|---|---|---|
| Tool execution | Registry allowlist; no shell/eval/filesystem tools; JSON Schema + handler validation; declared risk/permissions; permission policy (medium/high ask, deny rules); approval gates in the streaming chat (exact-arguments match, single decision, timeout); enforced time budgets; hash-chained audit trail with redacted values | Killing hung handlers |
| Filesystem | Storage paths resolved and checked against root; generated files addressed by UUID; upload filename sanitised | Central workspace sandbox (`workspace/input|output|temporary`) |
| Uploads | Extension allowlist, signature check, size cap, zip-bomb limits, SHA-256 | MIME sniffing beyond signature, quarantine, delete |
| Prompt injection | System prompt + banner marking documents as untrusted | Structural separation, output checks |
| SQL | All queries parameterised (psycopg `%s`) | — |
| Secrets | `.env` git-ignored; not logged; not sent to the model | Secret manager, rotation |
| API access | Loopback bind; per-start bearer token; `Host` allowlist; browser requests (`Origin`, `Sec-Fetch-Site`) refused; rejections audited | Rate limits; protection from processes of the same OS user |
| Model server access | Loopback bind; per-start key from a 0600 file (not on the command line); `--cors-origins localhost` (foreign `Origin`, cross-site `Sec-Fetch-Site` and non-loopback `Host` get 403); built-in web chat off; checked at every start | Protection from processes of the same OS user; rejections are only in `llama-server.log`, not audited |
| Network | No internet tools exist | SSRF guard (needed before Phase 6) |

---

## 7. Capability summary

| Capability | Status |
|---|---|
| Local LLM chat via llama.cpp | Implemented |
| Tool calling (6 tools) | Implemented; Excel tools tested |
| Streaming UI with tool activity | Implemented |
| Persistent conversations | Implemented (final text only) |
| Document upload & Markdown conversion | Implemented |
| Document-grounded answers (keyword retrieval) | Implemented |
| Excel create / read / validate with real recalculation | Tested |
| Process launcher | Implemented — Runtime Manager (`runtime/`, task 4.2) |
| Unified tool registry with risk/permissions | Tested (tasks 2.1–2.2) |
| Security manager / approval gates | Not implemented |
| Runtime manager (health, restart, resources) | Implemented — checks, ordered start, health waits, model identity, reverse shutdown (4.2); restart policy, rotated logs, `solomon doctor` (4.3); status endpoint pending (4.5) |
| Context Manager (token budget, checkpoints, handoff, ledger, recovery) | Tested (task 5.1) |
| Planner (structured, validated plans; task representation) | Tested (task 5.2) |
| Multi-step orchestrator | Partial (single ReAct-style loop with budgets, guided by the plan) |
| Information router / internet research | Not implemented |
| Memory & knowledge base / vector search | Not implemented (`memories` table unused) |
| Self-improvement workflow | Not implemented |
| Evaluation suite | Not implemented |

## 8. Legacy `JARVIS` naming

Migrated on 2026-12-17 (branch `chore/rename-solomon`): environment variables (aliases removed), logger names, FastAPI title, `/health` `application`, system prompt, Excel design-system name, launcher messages, Flutter package/binary/application ID/classes/window title, tests and the desktop entry. Remaining on purpose:

- historical text: commit messages, benchmark reports, log files, Excel manifests created before the rename, and mentions of the old path `~/JARVIS/` in this document.
