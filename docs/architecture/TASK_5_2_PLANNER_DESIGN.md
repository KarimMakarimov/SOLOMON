# Task 5.2 — Task representation and Planner: design

> Status: **decided autonomously on the recommended options** (owner instruction 2026-12-18: continue through the master prompt without stopping for approval; commit and tag each verified task). Branch `phase5/context-manager`, base `v0.5.1-context-manager`.

## 1. Findings [current]

- One request = one task (`tasks`, 5.1). The task has a goal (the request) and counters; constraints, acceptance criteria, plan, capabilities, risk and agent do not exist. The checkpoint's `task.constraints` / `acceptance_criteria` are always empty and its "steps" are ledger rounds.
- The agent loop is a single ReAct loop: the model decides each round. Live 5.1 runs with Qwen3.5-4B showed the failure modes a plan should reduce: the model computed results itself instead of calling the requested tool (2 of 14 runs), repeated work after a handoff, and skipped validation.
- Tools have a risk level, permissions and (5.1) an idempotency flag, but no capability.
- The LLM Gateway serialises model turns; the summarizer shows the pattern for an extra, bounded, JSON-schema-constrained model call.
- The Flutter client ignores unknown SSE event types.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| P1 | **One planning call per request**, JSON-schema constrained (llama-server grammar), temperature 0.2, ≤ 700 output tokens, 60 s timeout, through the LLM Gateway. At most **one repair call** when the plan fails validation. | "Avoid excessive model calls": one call, bounded; a 4B model on the GPU answers a plan in seconds. |
| P2 | The planner chooses a **mode**: `direct` (answer without tools), `plan` (structured steps), `clarify` (critical information missing). | Covers "identify ambiguity / missing information" without forcing a plan on chit-chat. |
| P3 | `clarify` is accepted only with named missing information and a question, and **never twice in a row** in one conversation; otherwise the planner must proceed with stated assumptions. | The assessment found asking-instead-of-doing to be the worst autonomy failure. |
| P4 | Plans are **validated deterministically** before execution: schema (unknown fields rejected), 1–8 steps, unique ids, dependencies only on earlier steps (acyclic by construction), tools exist and are not denied by the permission policy, total planned tool calls within the request's tool-call budget, acceptance criteria present, text redacted and bounded. An invalid plan is never executed. | The model's plan is untrusted input, like its checkpoint summaries. |
| P5 | **The planner never blocks the request.** Planner off, unavailable, too long, timed out or invalid after the repair → the request runs unplanned (today's behaviour) and the reason is recorded. | A planning failure must not make SOLOMON less useful than before. |
| P6 | Derived fields are computed by code, not by the model: required tools (from steps), required capabilities (from a new `ToolSpec.capability` plus `answer`), risk (highest tool risk), selected agent (`general` until 5.3), budget (current limits). | Facts SOLOMON knows must not depend on model output. |
| P7 | **Plan progress is derived from the execution ledger** (a step with tool T and `calls` n is done after n successful executions of T, assigned in plan order); steps without a tool are done when the task completes. | Conversation text is not authoritative task state. |
| P8 | The plan is shown to the executing model as a **static note after the user's request** (`[SOLOMON plan, not written by the user]`). It does not change between rounds, so llama-server's prompt cache keeps working; after a handoff it is re-rendered with step status. | 5.1 live runs: the 4B model follows notes next to the request much better than system text; a per-round change would re-evaluate the whole prompt. |
| P9 | Storage: new table `task_plans` (versioned, digest, validation errors, planner timings and tokens) and new `tasks` columns (objective, constraints, acceptance criteria, capabilities, tools, risk, agent, active plan, planning outcome). Migration `0003`. | Authoritative, inspectable; 5.5 adds per-step records. |
| P10 | Checkpoint schema **v2**: adds a `plan` reference (id, digest, step status) checked against the plan row and recomputed from the ledger; v1 is still read. `task.constraints` / `acceptance_criteria` are filled from the plan. | Handoff must not lose the plan. |
| P11 | API: SSE `agent_status` `planning`, then `plan` (mode, objective, steps, acceptance criteria) before round 1; `GET /tasks/{id}` returns the full task representation. Settings: `SOLOMON_PLANNER` (on/off, default on), `SOLOMON_PLANNER_MAX_STEPS` (8), `SOLOMON_PLANNER_TIMEOUT_S` (60). | Observable; switchable for comparison and for weak models. |
| P12 | No hidden reasoning is requested or stored: the plan has an objective, assumptions, steps and criteria, no free "thoughts" field. | Master prompt rule. |

## 3. Plan schema (model output)

```json
{
  "mode": "direct | plan | clarify",
  "objective": "required outcome, ≤ 300 chars",
  "assumptions": ["≤ 5"],
  "constraints": ["≤ 8, from the request"],
  "missing_information": ["clarify only, ≤ 3"],
  "question": "clarify only",
  "steps": [{"id": "s1", "title": "…", "tool": "calculate_average | null", "calls": 1,
             "depends_on": [], "done_when": "…"}],
  "acceptance_criteria": ["≤ 6, checkable"]
}
```

## 4. Not in 5.2

Replanning during execution and step-level verification (5.8, 5.9), agent selection (5.3), tool subsets per step (5.4), per-step state records and resumption (5.5, 5.7).

## 5. Acceptance

1. Valid plans are persisted with the task and shown to the model; invalid plans never execute; every planner failure falls back to the unplanned run with a recorded reason.
2. `clarify` asks one question and never twice in a row.
3. Plan progress after a handoff matches the ledger; checkpoint v2 validates, v1 still reads.
4. `GET /tasks/{id}` returns every field of the master prompt's task list (some derived, some empty until later tasks).
5. Evaluation with the live model: plan validity, mode accuracy, tool choice, latency; the 5.1 e2e task with the planner on, compared with the 5.1 runs without it.
6. Full test suite passes.

## 6. As built (2026-12-18)

Implemented as designed, with these changes found by the evaluation (`docs/benchmarks/2026-12-18-planner-evaluation.md`):

- **Mode derived by code** (P2 changed): the model writes no `mode`; a step with a tool makes a `plan`, a question with missing information and no tool steps makes `clarify`, everything else is `direct`. With the mode as the first field the model chose "direct" for every single calculation.
- **Repeated steps merged** (P4 extended): consecutive steps of the same tool with the same dependencies become one step with `calls` = the sum; the grammar allows 20 raw steps, the limit (8) is checked after merging.
- **Two more validation rules**: a tool the request names literally must be in the plan; a step whose tool needs an `…_id` argument must get it from the request, the recent conversation or an earlier step whose tool `produces` it (new `ToolSpec.produces`).
- No per-step `done_when` in the grammar (kept optional in the schema); output limit 1 600 tokens.
- **Completion note** (new): when the answer is given while planned tool steps are not done in the ledger, a fixed note in the request's language names them. Continuing automatically is task 5.8.
- **Broken tool-call arguments** (found live): the composer replaces arguments that are not a JSON object, because llama-server cannot render a transcript with them (500 on every later request).
- After a handoff the plan note shows step status; the "not called yet" lines are dropped when a plan exists; execution references are 8 hex digits.
- Storage: `task_plans` plus three `tasks` columns (`plan_mode`, `active_plan_id`, `planning_outcome`); derived facts live in `task_plans.derived` instead of more task columns.
- Flutter shows the plan as the message's status line ("Plan (4 steps): … → …").
