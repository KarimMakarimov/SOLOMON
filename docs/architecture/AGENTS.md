# Agent Registry and Agent Router (roadmap 5.3)

Code: `backend/orchestrator/agents.py`, `backend/orchestrator/router.py`; applied in `context/manager.py` (`TaskContext.route`, `_routed_execute`) and `api.py` (`_route_or_reject`, `AGENT_REGISTRY`).

## 1. What an agent is

An agent is a declared role. It is data, not a separate program: every agent runs in the shared agent loop on the shared primary model through the LLM Gateway, one model turn at a time. There are no separate model instances (master prompt).

| Field | Meaning |
|---|---|
| `id`, `name`, `description` | `^[a-z][a-z0-9_]{1,31}$`; shown in `GET /tasks/{id}` |
| `task_types` | e.g. `calculation`, `spreadsheet_creation`, `conversation` |
| `capabilities` | `calculation`, `spreadsheet` (covers `spreadsheet.create` etc.), `answer` |
| `allowed_tools` | an explicit list; the only tools this agent may be given |
| `input_schema`, `output_schema` | JSON Schema (draft 2020-12) of the task input (request, steps, documents) and the result (answer, artifacts) |
| `context` | may read documents, sees history, `min_context_tokens` |
| `permissions` | `max_risk` ceiling; approval always follows the tool policy and can never be lowered |
| `risk_level` | at least the risk of every allowed tool |
| `resources` | `model="primary"`, `max_parallel=1`, optional tool-call cap |
| `verification` | named procedures from `VERIFICATION_PROCEDURES`; run by the verification stage (5.9) |

Built-in agents:

| Agent | Tools | Prompt with its tools* | `min_context_tokens` |
|---|---|---|---|
| `general` | none | 292 | 1 024 |
| `calculator` | `calculate_average`, `calculate_area`, `celsius_to_fahrenheit` | 743 | 1 536 |
| `spreadsheet` | `create_excel_workbook`, `read_excel_workbook`, `validate_excel_workbook` | 1 428 | 2 560 |
| (all six tools, as before 5.3) | | 1 682 | |

\* System prompt, a one-word request and the tool schemas, counted by llama-server for Qwen3.5-4B. `min_context_tokens` leaves room for the request, the plan note and the task state after a handoff.

## 2. The registry

`AgentRegistry(definitions, tool_specs)` is built once at API start-up; any problem stops the API. It refuses:
- duplicate or malformed ids, missing names, task types or capabilities;
- tools that are not registered, listed twice, or whose capability the agent does not declare;
- tools above the agent's `max_risk` or above its `risk_level`;
- unknown or missing verification procedures;
- a model other than the shared primary model, or `max_parallel` other than 1;
- invalid or non-object input and output schemas;
- a registry with no tool-less agent that can answer.

A registered tool that no agent was granted is logged and is never offered to any task: being registered gives no access.

## 3. The router

`route(mode, plan, registry, denied, usable_tokens)` makes no model call:

| Planner outcome | Routing |
|---|---|
| `direct`, `clarify` | `general`, no tools; the model request carries no `tools` field |
| `unplanned` (planner off or failed) | every agent with tools, the union of their tools (the old behaviour, minus tools granted to no agent) |
| `plan`, one agent covers every tool step | that agent alone (`single`); ties go to the agent with fewer tools |
| `plan`, otherwise | `workflow`: steps in order; the current agent keeps the next step when it can; a switch goes to the agent covering the longest run of following steps; steps without a tool stay with the agent before them |
| a step's tool is denied, no agent may use it, or the model's usable budget is below an agent's `min_context_tokens` | `rejected` with the reason → `UNSUPPORTED_TASK` (HTTP 422, SSE `error`), before any model turn |

Coordination is sequential: one loop, one gateway slot and one execution ledger. Agents hand results to each other only through recorded tool results. Denied tools are still offered when no step needs them: permission checking stays with the Security Manager at execution (tool selection is separate from permission checking).

## 4. Enforcement

- The model is shown only the routed tools (`TaskContext.sections.tools`), which also shortens the prompt.
- `TaskContext._routed_execute` refuses a registered tool outside the routing before it reaches the executor. The refusal is a `PERMISSION_DENIED` tool result, recorded in the execution ledger and audited as `tool_call_not_routed`. Unknown tool names still go to the executor (`UNKNOWN_TOOL`, audited as before).
- The checkpoint's `agent` block names `selected_agent`. Restoring refuses a checkpoint whose agent differs from the task's, or that lists tools the task's agents were not given.

## 5. Records

- Migration 0004: `tasks.selected_agent` (the agent, or a workflow's agents joined with `+`) and `tasks.routing` JSONB (`outcome`, `agents`, `assignments`, `tools`, `tool_agents`, `reason`).
- `GET /tasks/{id}`: `selected_agent`, `agents`, `routing`, the agent of each step, and the agent of each tool result.
- SSE `plan` event: `agents`, `routing`.

## 6. Verified

- 31 new tests: registry refusals, the routing table, workflow order, rejection, refusal plus audit, no `tools` for direct answers, checkpoint agent checks, the planner-off path.
- Full suite: 1238 passed and 1 skipped with the stack running.
- Live, Qwen3.5-4B:
  - "Привет! Как дела?" → `general`, no tools, 2.3 s in total.
  - One average → `calculator`, 3 tools, 7.1 s.
  - `GET /tasks/{id}` → 401 without the token, 200 with it, 404 for an unknown id.
- E2e report task: 6 runs, 4/6 fully right (same as 5.2), no context overflow at 6 000 tokens.
  - Every run made all of its average calls and was routed as the workflow `calculator+spreadsheet`.
  - The two misses are wrong workbook rows written by the model (TD-28).

## 7. Limits

- Agents have no instructions of their own yet. One system prompt serves all of them, which keeps the llama-server prompt cache, and the plan already names the steps.
- In a workflow, the model is offered all the selected agents' tools at once, not only the current step's tools. Per-step restriction needs the execution loop (5.8).
- Verification procedures are declared but carried out in 5.9.
