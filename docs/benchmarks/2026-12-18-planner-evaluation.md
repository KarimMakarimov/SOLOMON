# Planner evaluation — task 5.2 (2026-12-18)

Model: Qwen3.5-4B Q4_K_M, thinking off, llama.cpp b13326, RTX 4050 Laptop (6 GB), the whole model on the GPU. Planner call: JSON-schema grammar, temperature 0.2, through the LLM Gateway. Script: `scripts/eval_planner.py` (the production planner from `api.context_manager`, no agent run). Raw results: `docs/benchmarks/results/2026-12-18-planner/`.

## 1. Scenarios

12 requests, mostly Russian: 3 without tools (greeting, explanation, general knowledge), 4 single calculations, 1 with two tools, 2 workbook tasks (budget sheet; the 8-set report of the 5.1 acceptance test), reading a workbook by id, and 2 where information is missing ("average of my grades", "make a report"). Scored: a valid plan, the expected mode, the expected set of tools, and the expected number of calls per tool.

## 2. Iterations (each changed only the planner, every number is measured)

| Run | Change | Valid | Mode / tools / calls right | Median / max time |
|---|---|---|---|---|
| 1 | first version (mode first in the schema, 700 output tokens) | 22/24 | 14/24 | 2.1 s / 13.4 s |
| 2 | clearer mode rules, repeated steps merged by code, 1 200 tokens | 23/24 | 19 / 18 / 18 of 24 | 3.3 s / 22.7 s |
| 3 | **mode derived by code**, no `mode` field, steps right after the objective | 24/24 | 18 / 18 / 18 of 24 | 3.9 s / 16.9 s |
| 4 | placeholder items dropped; tools named in the request must be planned; a step that needs an id nothing provides is refused | 22/24 | 18 / 20 / 20 of 24 | 4.0 s / 33.1 s |
| 5 | the grammar allows 20 raw steps (merged to ≤ 8 by code) | 22/24 | 20 / 20 / 20 of 24 | 4.1 s / 22.4 s |
| final | no per-step `done_when` in the grammar, 1 600 tokens; 3 rounds | **36/36** | **33 / 33 / 33 of 36** | **2.9 s / 17.7 s** |

What the iterations found:
- With `mode` as the first field, the model chose "direct" for 4 of 4 single calculations before it considered any step: it decided "I can do this myself". Writing the steps first and deriving the mode by code fixed all of them.
- The model writes one step per item ("average of set 1", "… set 2"). With the grammar's step limit at 8, the eight averages filled the plan and there was no room for the workbook steps; merging consecutive steps of the same tool in code and allowing 20 raw steps fixed it.
- Per-step `done_when` texts cost about 30 tokens a step and cut the 8-set plan off at 1 200 tokens.
- For "average of my grades" the model planned `read_excel_workbook` without any workbook; the id check turns this into a repair, after which the model asks.

Final misses: "Сделай отчёт" ("make a report") was planned 3/3 times as an empty workbook instead of a question. The planner prompt allows plans with stated assumptions, and the model's assumptions said so. Tracked in TD-28.

Cost: about 640 prompt tokens per planning call; median 145 output tokens; the 8-set report plan takes 8–18 s (400–950 tokens), short requests 1.5–4 s.

## 3. End-to-end with the planner (same task as the 5.1 acceptance)

`scripts/e2e_report_task.py`: one saved chat, a Russian request for 8 (or 12) separate `calculate_average` calls, one workbook, validation, a link. The context limit is lowered so the task crosses it. Same model and sampling as 5.1.

| Runs | Limit / sets | Code | Result |
|---|---|---|---|
| 9–11, 12–14 | 6 000 / 8, 8 192 / 12 | 5.1, no planner | 3/6 fully right (all calls, right workbook, real link); one run made no average call at all; two workbooks with invented or extra rows |
| 30–32, 36–38 | 6 000 / 8, 8 192 / 12 | 5.2, planner on | **4/6 fully right**; every run made all 8 or 12 average calls; one workbook with invented rows (run 38); one run ended with `CONTEXT_OVERFLOW` after validating twice at the 6 000 limit (run 32) |

The runs in between (21–29, 33–35) found three faults, all fixed before runs 30–38:
1. The plan note (≈ 300 tokens) pushed the context after a handoff over a 6 000 limit. Fixed: the "not called yet" lines are dropped when the plan shows step status, argument summaries are capped at 80 characters, and execution references use 8 hex digits instead of a UUID (the progress note went from 1 218 to about 1 000 tokens).
2. In run 28 the answer claimed a validation that never ran. Fixed: a deterministic note names planned steps the ledger does not show as done.
3. In run 34 the model was cut off inside a tool call's JSON. The broken call then made llama-server answer 500 on every following request, so the task failed with `MODEL_ERROR` (confirmed live). Fixed: the composer replaces arguments that are not a JSON object before counting and sending.

Six runs per configuration are a small sample. The planner clearly fixed "the tool was never called". Wrong workbook content remains, because the model writes the workbook spec itself; that is the job of verification against tool evidence (5.9).

## 4. With the Agent Router (task 5.3)

The same task, routed as the workflow `calculator+spreadsheet`. The judge now accepts values rounded to two decimals (42.33): a correct report value that the earlier exact comparison counted as wrong. All runs were judged again with the same rule (`results/2026-12-18-planner/e2e_verdicts.json`).

| Code | Runs | Fully right | Notes |
|---|---|---|---|
| 5.1, no planner | 9–14 | 3/6 | one run without any average call; wrong rows in two workbooks |
| 5.2, planner | 30–32, 36–38 | 4/6 | one `CONTEXT_OVERFLOW` at 6 000; one workbook with wrong rows |
| 5.3, planner + router | 40–45 | 4/6 | no overflow; all average calls in every run; two workbooks with wrong rows (raw input numbers in run 42, run 43), 3 runs created a workbook twice |

Planner time in these runs was 9.6–22 s (the system was short of RAM: 3 GiB free). Short requests, measured live: a greeting went to `general` with no tools, 2.3 s in total including planning; one average went to `calculator` with 3 tools, 7.1 s.
