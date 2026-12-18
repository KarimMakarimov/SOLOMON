# Tool Router (roadmap 5.4)

Code: `backend/orchestrator/tool_router.py`; `Mechanism` in `backend/tools/spec.py`; applied in `context/manager.py` (`plan_request`, `_routed_execute`).

## 1. Mechanisms

Every `ToolSpec` declares how it acts (`mechanism`). The values follow the master prompt's order of preference:

| Rank | Mechanism | Meaning | Built-in tools |
|---|---|---|---|
| 1 | `native` | SOLOMON's own in-process code or a file-format library (an existing registered tool) | calculators; `create_excel_workbook`, `read_excel_workbook` (openpyxl) |
| 2 | `application_api` | an application's official API | — |
| 3 | `sdk` | an application's official SDK | — |
| 4 | `scripting` | an application's scripting interface (macros, UNO, AppleScript) | — |
| 5 | `cli` | a command-line program run as a separate process | `validate_excel_workbook` (headless LibreOffice) |
| 6 | `browser` | a web page through its DOM or accessibility tree | — |
| 7 | `gui` | mouse and keyboard automation | — |

`browser` and `gui` tools may never be classified as low risk: driving a browser or a desktop application can reach anything the user can. `ToolSpec` refuses such a declaration.

## 2. Selection (separate from permission checking)

- `select(capability, allowed, denied)` returns the tool for a kind of work, ranked by mechanism, then risk, then name. Less preferred alternatives are listed.
- After the planner's plan is validated, `refine(plan)` moves each tool step to the preferred tool with exactly the same capability; the step's arguments and the plan's validation still hold. Each decision is stored in `task_plans.derived.tool_selection` and shown by `GET /tasks/{id}`. With today's built-in tools no capability has two tools, so every decision is "preferred mechanism"; the move is tested with synthetic GUI and CLI tools.
- The router does not decide what is allowed. It only avoids choosing a tool that the policy denies outright, so a plan is never moved onto a tool that cannot run.

## 3. Dispatch — the fixed path of every call

```
model tool call
 → Tool Router: is the tool one of the task's agents' tools (5.3)?   no → PERMISSION_DENIED, ledger, audit tool_call_not_routed
 → execution ledger: record before running; repeat-safety (5.1)
 → Tool Executor: look up → parse → schema validation → security policy (deny / ask → approval) → handler → output check
 → audit tool_call (now with "mechanism") → ledger result
```

Unknown tool names pass the router and get `UNKNOWN_TOOL` from the executor, as before. The order inside the executor (validation, then authorization, then the handler) is checked by `test_every_call_is_validated_then_authorized_before_its_handler_runs`.

## 4. Verified

- New tests:
  - `tests/unit/test_tool_router.py`: the order, the built-in declarations, the UI risk rule, ranking, refinement, the dispatch check.
  - The pipeline-order test.
  - An API test: a planned GUI tool is moved to the native tool, and the decision appears in `GET /tasks/{id}`.
- Full suite: 1243 passed, 4 skipped (no stack).
- Live, Qwen3.5-4B, default context limit, the 8-set report task: right workbook and a real link.
  - `GET /tasks/{id}` lists every tool result with its agent and mechanism (`calculate_average` calculator/native, `create_excel_workbook` spreadsheet/native, `validate_excel_workbook` spreadsheet/cli).
  - The audit file records the mechanism of every call.
  - The model created the workbook four times (TD-28).

## 5. Limits

- Only `native` and `cli` tools exist. The other mechanisms are declared and ranked, but there are no application API, SDK, scripting, browser or GUI tools yet: those come with Phase 6+ integrations.
- Tools are chosen per task (the routed agents' tools), not per step. Offering only the current step's tools needs explicit step transitions from the execution loop (5.8); otherwise a plan that over- or under-counts calls would lock the model out of the tools it needs (TD-29).
