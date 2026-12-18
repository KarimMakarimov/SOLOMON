# SOLOMON — Target Architecture

> Status: proposal, 2026-12-17. Nothing in this document is implemented unless `CURRENT_ARCHITECTURE.md` says so.
> Guiding principle: SOLOMON performs tasks with verified tools under controlled autonomy; the local LLM is the only inference source.

## 1. Architectural principles

1. **Local-first intelligence.** All LLM inference runs locally through llama.cpp (`llama-server`, OpenAI-compatible API). Internet access is an information source only, never cloud inference.
2. **Everything the model does goes through a tool.** Tools are declared, validated, risk-classified, time-limited and audited.
3. **Policy outside the model.** The Security Manager decides what is allowed; prompts are not a security boundary.
4. **Verify, then claim.** Each step's result is checked (schema, postconditions) before the agent proceeds or reports success.
5. **Bounded execution.** Every run has budgets: rounds, tool calls, wall time, tokens.
6. **Small, replaceable modules** with explicit interfaces, Pydantic I/O models, typed errors, logs and tests.
7. **Resource awareness.** One model instance; inference concurrency 1 by default; context size set from benchmarks.

## 2. System overview

```
┌─────────────────────────── Flutter Desktop ────────────────────────────┐
│ Chat · Task activity · Approval dialogs · Documents · Settings · Logs  │
└───────────────────────────────┬────────────────────────────────────────┘
                                │ HTTP + SSE, local session token
┌───────────────────────────────▼────────────────────────────────────────┐
│ API / Application Layer (FastAPI routers, request models, auth)        │
└───────┬──────────────────────────────────────────────┬─────────────────┘
        │                                              │
┌───────▼──────────────── Agent Orchestrator ──────────▼─────────────────┐
│ Information Router · Planner · Execution Engine · State Manager        │
│ Budgets · Verification · Controlled retry · Event stream               │
└───────┬───────────────────────┬──────────────────────┬─────────────────┘
        │                       │                      │
┌───────▼──────┐   ┌────────────▼────────────┐   ┌─────▼──────────────────┐
│ LLM Gateway  │   │ Tool Registry/Executor  │◄──┤ Security Manager       │
│ (llama-server│   │ schema · risk · timeout │   │ permissions · sandbox  │
│  client)     │   │ audit · structured result│  │ approvals · secrets    │
└──────────────┘   └──┬──────┬──────┬──────┬─┘   │ network policy · audit │
                      │      │      │      │     └────────────────────────┘
              ┌───────▼┐ ┌───▼────┐ ┌▼──────┐ ┌▼───────────────┐
              │Document│ │ Excel  │ │Internet│ │Memory/Knowledge│
              │ Engine │ │ Engine │ │ Engine │ │ Engine         │
              └───┬────┘ └───┬────┘ └───┬────┘ └──────┬─────────┘
                  └──────────┴──────────┴─────────────┤
                          ┌───────────────────────────▼──┐
                          │ PostgreSQL (+pgvector, TBD)  │
                          │ Workspace filesystem         │
                          └──────────────────────────────┘

Runtime Manager — supervises PostgreSQL, llama-server, FastAPI, Flutter
Self-Improvement Engine — read-only analysis → proposal → branch → tests → user approval
```

## 3. Subsystems

Each subsystem lists: responsibility, interface (sketch), failure handling.

### 3.1 Flutter Desktop Interface
- **Responsibility:** user interaction only; no business logic.
- **Interface:** REST + SSE to the API; renders typed events (`task_started`, `plan`, `step_started`, `tool_start`, `tool_result`, `approval_required`, `token`, `task_completed`, `error`).
- **New features:** approval dialog (approve/deny with full action description), task timeline, settings and runtime status page.
- **Structure:** `lib/api/`, `lib/models/`, `lib/screens/`, `lib/widgets/`; single configured base URL.

### 3.2 API / Application Layer
- **Responsibility:** HTTP surface, request validation, authentication, mapping domain errors to HTTP/SSE.
- **Interface:** routers `chats`, `tasks`, `documents`, `files`, `approvals`, `system`.
- **Security:** loopback bind; per-launch session token issued by the Runtime Manager; `Origin` check; request size limits.
- **Errors:** typed error body `{code, message, retryable}`; codes such as `MODEL_UNAVAILABLE`, `CONTEXT_OVERFLOW`, `BUDGET_EXHAUSTED`, `APPROVAL_DENIED`, `TOOL_FAILED`.

### 3.3 Agent Orchestrator
- **Responsibility:** turn a user request into a verified result.
- **Components:**
  - *Information Router* — classifies the request: `local_llm`, `documents`, `internet`, `tools`, or a combination.
  - *Planner* — for multi-step tasks produces a plan (list of steps with intended tool and success criterion); simple requests skip planning.
  - *Execution Engine* — single agent core; streaming and non-streaming are adapters over one event generator.
  - *State Manager* — persists task, steps, tool calls, results.
  - *Budgets* — `max_rounds`, `max_tool_calls`, `max_wall_time_s`, `max_prompt_tokens`; exhaustion yields a typed partial result.
  - *Verification* — tool-declared postconditions + result schema validation.
  - *Controlled retry* — only for errors marked `retryable`, bounded count, never for high-risk tools.
- **Context Manager:** token budget split between system prompt, tool schemas, retrieved context and history; truncation/summarisation policy.

### 3.4 LLM Gateway (Local LLM Runtime client)
- **Responsibility:** the only component that talks to `llama-server`.
- **Interface:** `complete(messages, tools, sampling_profile) -> ModelTurn`, `stream(...)`, `count_tokens(text)`, `health()`, `model_info()`.
- **Policy:** concurrency semaphore (default 1); timeouts; sampling profiles (`tool_selection`, `answer`) chosen by evaluation.
- **Model choice:** GPT-OSS-20B MXFP4 (ADR-001, decided 2026-12-17; `docs/benchmarks/2026-12-17-model-selection.md`). GPU placement by llama.cpp `--fit on`. Re-evaluate with the Phase 9 evaluation set.

### 3.5 Tool Registry and Executor
```python
class ToolSpec(BaseModel):
    name: str
    description: str
    input_schema: dict          # JSON Schema, enforced
    output_schema: dict | None
    risk_level: Literal["low", "medium", "high"]
    permissions: set[str]       # e.g. {"fs.read:workspace", "net.http", "excel.write"}
    timeout_s: float
    idempotent: bool
    handler: Callable[[dict, ToolContext], Any]

class ToolResult(BaseModel):
    ok: bool
    tool: str
    call_id: str
    result: Any | None
    error: ToolError | None     # code, message, retryable
    duration_ms: int
```
- Executor pipeline: lookup → schema validation → Security Manager check (may return `approval_required`) → run with timeout in worker → output validation → audit record → `ToolResult`.
- Model-facing OpenAI schemas are generated from the registry.

### 3.6 Internet Intelligence Engine
`Information Router → Search Provider → Web Reader → Content Extractor → Source Validator → Research Engine → Citation Manager → Cache Manager`
- Replaceable `SearchProvider` interface (no provider chosen yet).
- Fetcher: HTTP(S) only, DNS resolution checked against private/loopback/link-local ranges on every redirect, size and time caps, no JavaScript execution, no downloaded code execution.
- Extracted text is untrusted data; citations carry URL, title, retrieval time, publication date if found.
- Cache in PostgreSQL with TTL.
- Risk: `medium` (network).

### 3.7 Document Engine
- Keep the current parser pipeline (PDF/DOCX/PPTX/XLSX → Markdown).
- Add: structured chunks with source references stored in DB, delete with approval, consistency checker, optional OCR later.
- Inputs only from `workspace/input` or uploads; outputs to managed storage.

### 3.8 Excel Engine
- Keep generation, recalculation and validation.
- Add: formula function allowlist, deny external references, configurable public base URL for downloads, recalculation run under timeout in the executor.

### 3.9 Memory and Knowledge Engine
Separate stores with separate retention rules:

| Store | Content | Write policy |
|---|---|---|
| Conversation memory | messages, including tool calls/results | automatic |
| Task memory | task runs, plans, steps, outcomes | automatic |
| User preferences | explicit preferences | only on user confirmation |
| Knowledge base | curated notes/facts with sources | on user confirmation |
| Document index | chunks + embeddings + source refs | on document ingestion |

Retrieval: hybrid keyword (PostgreSQL full-text) + vector search. **pgvector is not available in the current PostgreSQL 17 install**; evaluate installing `postgresql-17-pgvector` vs. an embedded alternative after Phase 2–5 (decision recorded in an ADR). Embedding model must run locally.

### 3.10 Security Manager
- **Permission Manager:** maps tool permissions to policy (`allow`, `ask`, `deny`) by risk level:

| Risk | Examples | Default policy |
|---|---|---|
| Low | read authorised files, calculations, search, create new files in `workspace/output` | allow |
| Medium | network requests, bulk processing, configuration changes, package installation | allow with audit, or ask (configurable) |
| High | delete/overwrite data, shell, secrets, source modification, publishing user data | **always ask**; cannot be configured to auto-allow |

- **Filesystem sandbox:** all tool file access via a `Workspace` service rooted at `workspace/` with `input/`, `output/`, `temporary/`; canonical-path checks, no symlink escape, overwrite = high risk.
- **Approval gates:** an approval request (who, what, target, risk, diff/preview) is persisted, streamed to the UI, and the task waits; denial or timeout aborts the step.
- **Secrets:** loaded only by the components that need them; never in prompts, tool results or logs (redaction filter).
- **Network policy:** default deny; only the Internet Engine may make outbound requests; SSRF guard.
- **Audit log:** append-only, structured; records every tool call, decision and approval.

### 3.11 Runtime Manager
- Supervises PostgreSQL (check, optionally start), llama-server, FastAPI, Flutter.
- Startup: validate config → check RAM/VRAM/disk/ports → PostgreSQL → llama-server → wait for `/v1/models` → verify loaded model identity → FastAPI → `/health` → Flutter.
- Graceful shutdown in reverse order; restart policy with back-off for crashes; diagnostics command (`solomon doctor`); rotating logs.
- Exposes status to the API (`/system/status`).

### 3.12 Self-Improvement Engine
1. Read-only code analysis (static analysis, tests, debt register).
2. Proposals with expected benefit and risk.
3. On approval of a proposal: prepare changes on a separate Git branch (`solomon/proposal-<id>`).
4. Produce a diff, run tests and security checks.
5. Present to the user; merge only on explicit approval. Never writes to `main`; never runs unattended.
Modifying source code is a **high-risk** action and always goes through the approval gate.

### 3.13 PostgreSQL and local storage
- Migrations under version control (baseline = current schema).
- Connection pool.
- Planned tables: `task_runs`, `task_steps`, `tool_calls`, `approvals`, `audit_events`, `document_chunks`, `preferences`, `knowledge_items`, `web_cache`.
- Filesystem: `storage/` (managed artefacts, addressed by UUID) and `workspace/` (user-visible input/output/temporary).

## 4. Configuration

One typed settings model (Pydantic Settings), one file (e.g., `config/solomon.toml`) plus `.env` for secrets, read by both Runtime Manager and backend. Environment variables use the `SOLOMON_` prefix.

Key settings: model path, llama-server host/port/ctx/ngl/threads, API host/port, public base URL, storage and workspace roots, budgets, risk policy, logging.

## 5. Proposed backend layout

```
backend/
  solomon/
    app/            # FastAPI app factory, routers, auth, error mapping
    config/         # settings
    agent/          # router, planner, engine, state, budgets, context manager
    llm/            # gateway
    tools/          # spec, registry, executor, builtin tools
    security/       # permissions, workspace sandbox, approvals, audit, secrets
    documents/      # current document_engine (moved later)
    excel/          # current document_agent/excel (moved later)
    internet/
    memory/
    storage/        # db pool, migrations, repositories
  tests/
    unit/ integration/ security/ eval/
```
Moves happen incrementally with import shims; no big-bang restructuring.

## 6. Key data flows

**Simple tool request:** UI → `POST /chats/{id}/messages/stream` → Orchestrator (router: tools) → LLM Gateway → tool call → Executor (validate, policy=allow, run, audit) → result → LLM → final answer → persist messages + tool calls → SSE events.

**High-risk action:** … Executor → Security Manager returns `ask` → approval persisted → SSE `approval_required` → user decision via `POST /approvals/{id}` → execute or abort → audit.

**Document + internet:** Router selects `documents` + `internet` → Document Engine retrieves chunks with sources → Internet Engine searches/fetches/validates → LLM synthesises with citations from both.

## 7. Open decisions (to be recorded as ADRs)

| ID | Decision | Input needed |
|---|---|---|
| ADR-001 | Canonical local model and llama-server parameters | **Decided 2026-12-17:** GPT-OSS-20B, `--fit on`, ctx 8192 |
| ADR-002 | Migration tool (Alembic vs. plain SQL files) | Team preference |
| ADR-003 | Vector store (pgvector vs. alternative) | Install feasibility, benchmark |
| ADR-004 | Search provider for Internet Engine | **Decided 2026-12-18:** Wikipedia API by default (no key); SearXNG self-hosted for the general web; no keyed or scraped engines (`INTERNET_ENGINE.md` §6.3) |
| ADR-005 | Medium-risk default policy (allow+audit vs. ask) | User preference |
