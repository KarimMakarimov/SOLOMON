# Sampling evaluation (roadmap 5.10, TD-16)

Model: Qwen3.5-4B Q4_K_M, thinking off, llama-server, single slot. Raw results: `results/2026-12-18-sampling/results.json`; script: `results/2026-12-18-sampling/evaluate.py`. Each profile ran on a fresh stack, selected with `SOLOMON_TEMPERATURE` / `SOLOMON_TOP_P` / `SOLOMON_TOP_K`.

## Measured

- Probes: 2 greetings (no tool expected) and 2 single averages (one `calculate_average`, answer 5).
- Report: the 8-set report task ×4, judged by the independent e2e judge, which compares the workbook's values with the expected means, and by SOLOMON's verifier (5.9).

| Profile | Probes right | Reports right (judge) | Verified | Mean s | Mean workbooks created | Notes |
|---|---|---|---|---|---|---|
| temperature 0.7 (llama-server top_p 0.95, top_k 40) | 4/4 | **3/4** | 3/4 | 60.8 | 2.25 | the miss: 4 workbooks, verifier rejected it |
| temperature 0.2 | 4/4 | 1/4 | 3/4 | 251.8 | 1.75 | one turn fell into a repetition loop: 26 818 tokens, 806 s, stopped by the step-duration budget; two wrong workbooks passed the verifier (stray rows, see VERIFICATION.md limits) |
| temperature 0.7, top_p 0.8, top_k 20 | 4/4 | 1/4 | 1/4 | 65.2 | 1.5 | 3 wrong workbooks, all rejected by the verifier |

Tool selection, the TD-16 question, was right in every probe and every report run for all three profiles: all 8 averages were called each time, and no tool was used for a greeting. The profiles differed in the quality of the rows the model wrote into the workbook and in stability.

## Decision

- **Sampling stays at temperature 0.7 with llama-server's defaults.** It is the best measured profile. Lower temperature did not improve tool discipline and caused a repetition loop. The narrower top_p/top_k wrote worse workbooks. With 4 runs per profile this is a direction, not a precise rate.
- **New: a per-turn output cap,** `SOLOMON_MAX_TURN_OUTPUT_TOKENS` (default 4096). The 0.2 loop showed that a single turn could otherwise write until the context was full (about 27 000 tokens, 13 minutes), because budgets are checked only between turns. A whole report task writes about 1 900 tokens in total. Two 12-set report runs with the cap had no cut-off turn (0 `length` finishes).
- Evaluation overrides remain available: `SOLOMON_TEMPERATURE`, `SOLOMON_TOP_P`, `SOLOMON_TOP_K`. The start-up log shows the sampling in use.
- Separate sampling for tool selection and for the final answer, the original TD-16 idea, was not pursued. Tool selection made no mistakes in any of the 36 measured requests. What fails is the workbook content inside a tool call, and the final answer cannot be told apart from it at request time.
