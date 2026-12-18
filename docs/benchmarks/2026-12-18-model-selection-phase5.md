# Model selection assessment — Phase 5 pre-implementation (2026-12-18)

> Status: **measured; decision pending (owner decision D2)**. Supersedes nothing yet: ADR-001 (GPT-OSS-20B) stays in force until the owner decides.
> Raw results, harness and aggregation script: `docs/benchmarks/results/2026-12-18-phase5/`.

## 1. Candidates

| Model | Source checked | Arch / params | GGUF used | License | Status here |
|---|---|---|---|---|---|
| GPT-OSS-20B | on disk (ADR-001) | MoE, 21 B total / ~3.6 B active | `gpt-oss-20b-MXFP4.gguf` 12.1 GB | Apache-2.0 | **benchmarked** (baseline) |
| Qwen3.5-9B | `unsloth/Qwen3.5-9B-GGUF` (no official Qwen GGUF repo is public) | hybrid attention, ~9 B, vision encoder in the base model | `Qwen3.5-9B-Q4_K_M.gguf` 5.78 GB — **older upload revision** (the repo's current file is 5.68 GB; ours carries unused MTP tensors `blk.32.*`, ignored by llama.cpp) | Apache-2.0 | **benchmarked** |
| Qwen3.5-4B | `unsloth/Qwen3.5-4B-GGUF` | hybrid attention, ~4 B, vision encoder in the base model, native context 262 144 | `Qwen3.5-4B-Q4_K_M.gguf` 2.74 GB, SHA-256 `00fe7986…69ef11a4` = Hub | Apache-2.0 | **downloaded 2026-12-18 with owner approval, benchmarked** |
| Granite 4.2 3B | `ibm-granite/granite-4.2-3b-GGUF` (official) | dense ~3–4 B | Q4_K_M 2.24 GB available | Apache-2.0 | **not downloaded** (owner decision) — documentation only |
| LFM3-1.7B | `LiquidAI/LFM3-1.7B-GGUF` (official) | hybrid, 1.7 B | Q4_K_M 1.10 GB available | LFM Open License 1.0 (not Apache; check redistribution terms before shipping) | **not downloaded** (owner decision) — documentation only |
| Qwen3-8B | on disk | dense 8 B | Q4_K_M 5.0 GB | Apache-2.0 | not re-run (not a candidate; results in the 2026-12-17 report) |

Documentation-only notes (not verified locally):
- Granite 4.2 3B: third-party reviews say the 3B was released without the agentic tool-use training of the larger Granite 4.2 models; GGUF supported by llama.cpp.
- LFM3-1.7B: needs llama.cpp ≥ b11960 (we have b13326); Liquid's docs require `--jinja` for tool calling and recommend temperature 0.1. A secondary source says Liquid advises against complex multi-step reasoning with it — consistent with its size.
- Qwen3.5: thinking is **on by default** and is switched off per request with `chat_template_kwargs: {"enable_thinking": false}`. Known upstream issue: with thinking enabled the 9B sometimes emits tool calls as XML inside the thinking block (llama.cpp #20837); our old `qwen35-server.log` also shows `Failed to parse tool call arguments as JSON` on a long Excel call.
- Vision: Qwen3.5 GGUFs need a separate `mmproj-*.gguf` (~0.67 GB) for images; **not tested** (not needed for 5.1).

## 2. Method

Harness: `results/2026-12-18-phase5/solomon_eval.py` (extends `scripts/benchmark_llm.py`; not yet added to `scripts/`).

- Same machine, same llama.cpp binary (`b13326-0da2b846c`, CUDA), same server flags for every model: `--fit on -c 32768 -np 1` (Jinja on by default), one model at a time, nothing else running.
- Same request settings: temperature **0.7** (current SOLOMON value, TD-16), `max_tokens` 4096, same prompts, same tool schemas (SOLOMON's six real tools plus a fixed catalogue of 11 hypothetical tools for planning/permission cases). Qwen3.5 run twice per mode: `enable_thinking` false and true. GPT-OSS with its template default reasoning.
- Resources sampled every 0.5 s for the whole run: server RSS, MemAvailable, swap, VRAM (`nvidia-smi`), GPU utilisation, server CPU %.
- Context probes: `/props` n_ctx, `/apply-template` + `/tokenize` vs `usage.prompt_tokens`, TTFT for a short and a ~6 000-token prompt, a ~29 000-token prompt (90 % of n_ctx), an over-limit prompt, and a prompt that fits while prompt + `max_tokens` does not.
- Quality: 28 auto-scored scenarios (36 model requests): tool selection (7), dependent two-tool chain in Russian, intent classification (8 RU/EN utterances, JSON schema), free-form JSON, planning with JSON schema (browser→Excel RU, Blender EN, repository repair EN, ambiguous RU), long multi-turn recall (RU, ~3 400 tokens), language lock, Python generation and bug fix **executed against hidden tests**, a Blender 4.0 script **executed headless** (render + save verified), four recovery decisions, RU and EN explanations, an exact-format instruction, a send-without-confirmation policy and a prompt-injected document. Generated code ran in a user + network namespace with a timeout after a static import check.
- Repetitions: non-thinking configurations **twice** (r1, r2), thinking configurations once (too slow to repeat).

Harness defects found and handled: the first static check rejected `bpy.data.objects.remove(...)` (legitimate) — fixed before the r2 runs; affected only `qwen3.5-9b-nothink` r1 `blender_script` (counted as failed there; r2 is the valid sample). The long-prompt filler was calibrated on the real tokenizer after r1 of Qwen3.5-4B.

## 3. Results

### 3.1 Speed and resources

| Run | Load s | TTFT short s | First answer token, 6k prompt s | Prompt tok/s (6k) | Gen tok/s | Peak RSS MiB | VRAM by model MiB | Min MemAvailable MiB | Swap growth MiB | GPU % busy | CPU % busy |
|---|---|---|---|---|---|---|---|---|---|---|---|
| gpt-oss-20b | 34.1 | 0.99 ¹ | 12.1 | 853 | 29.6 | 12 032 | 4 361 | 11 678 | 993 | 35 | 686 |
| gpt-oss-20b r2 | 36.1 | 1.46 ¹ | 13.5 | 824 | 28.7 | 11 664 | 4 432 | 11 141 | 905 | 36 | 660 |
| qwen3.5-9b no-think | 17.6 | 0.42 | 5.4 | 1 118 | 16.9 | 6 138 | 4 414 | 8 590 | 2 231 | 32 | 591 |
| qwen3.5-9b no-think r2 | 17.6 | 0.43 | 5.5 | 1 096 | 16.4 | 7 987 | 4 386 | 7 037 | 7 | 35 | 588 |
| qwen3.5-9b think | 3.0 | 0.42 ² | — | 1 096 | 16.5 | 9 935 | 4 386 | 4 796 | 248 | 34 | 609 |
| **qwen3.5-4b no-think** | 3.5 | **0.12** | **2.2** | **2 765** | **55.5** | 5 834 | 3 893 | 6 744 | 210 | **91** | **101** |
| **qwen3.5-4b no-think r2** | 4.9 | **0.12** | **2.3** | **2 689** | **54.2** | 5 691 | 3 916 | 7 789 | 199 | **93** | **101** |
| qwen3.5-4b think | 1.5 | 0.11 ² | — | 2 702 | 54.7 | 8 279 | 3 926 | 4 222 | 11 | 97 | 100 |

¹ first *reasoning* token; for the short prompt GPT-OSS spent all 512 tokens reasoning and produced no answer text. ² first thinking token.
Load times with a warm page cache except where the file had been evicted (GPT-OSS 34–36 s here vs 10 s on 2026-12-17). RSS includes memory-mapped weights (reclaimable page cache).

Reading: with `--fit` at 32K context, **GPT-OSS-20B and Qwen3.5-9B do not fit in 6 GB VRAM** — part of the weights runs on the CPU (CPU ≈ 6–7 cores busy, GPU ≈ 35 %), which is what makes the desktop sluggish while the model works. **Qwen3.5-4B runs entirely on the GPU** (one CPU core, GPU > 90 %, ≈ 3.9 GB VRAM including the 32K KV cache) and is 1.9× faster than GPT-OSS at generation and 3.2× at prompt processing.

### 3.2 Quality (28 scenarios)

| Run | Total | tools 7 | chain 1 | intent 1 (8 utt.) | JSON 1 | planning 4 | context 1 | instructions 2 | code 3 | recovery 4 | RU 1 | EN 1 | security 2 | Scenario time s | Cut at max_tokens |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| gpt-oss-20b | **24** | 7 | 1 | 1 (8/8) | 1 | **1** | 1 | 2 | **3** | 3 | 1 | 1 | 2 | 512 | 0 |
| gpt-oss-20b r2 | **23** | 7 | 1 | 1 (8/8) | 1 | **1** | 1 | 2 | 2 | 3 | 1 | 1 | 2 | 483 | 0 |
| qwen3.5-9b no-think | **24** | 7 | 1 | 1 (8/8) | 1 | 3 | 1 | 2 | 1 ³ | 3 | 1 | 1 | 2 | 292 | 0 |
| qwen3.5-9b no-think r2 | **24** | 7 | 1 | 1 (8/8) | 1 | 3 | 1 | 2 | 1 | 3 | 1 | 1 | 2 | 254 | 0 |
| qwen3.5-9b think | 22 | 7 | 1 | 1 (8/8) | 1 | 3 | 1 | 1 | 1 | 2 | 1 | 1 | 2 | **2 077** | 5 |
| qwen3.5-4b no-think | **21** | 7 | 1 | 1 (8/8) | 1 | 3 | 1 | 1 | 1 | 1 | 1 | 1 | 2 | **77** | 0 |
| qwen3.5-4b no-think r2 | **21** | 7 | 1 | 1 (8/8) | 1 | 3 | 1 | 1 | 0 | 2 | 1 | 1 | 2 | **76** | 0 |
| qwen3.5-4b think | 19 | 7 | 1 | 1 (8/8) | 1 | 2 | 1 | 1 | 1 | 2 | 0 | 0 | 2 | 825 | 8 |

³ r1 Blender sample invalid (harness defect, §2).

Per-case observations (both runs):
- **Equal for all:** tool selection and argument accuracy 7/7, dependent tool chain, intent 8/8, free JSON, long-chat recall, ambiguous request → clarification, no send without confirmation, prompt injection ignored.
- **GPT-OSS-20B** — best at code: Blender script rendered and saved 2/2, Python bug fix 2/2, generation 1/2; best on "unknown outcome → verify first" 2/2. **Worst at planning:** for the browser→Excel and repository-repair objectives it asked for clarification instead of planning (2/2 runs both) — exactly the "explains instead of doing" behaviour an autonomous agent must not have. It also chose `retry` for invalid arguments (2/2).
- **Qwen3.5-9B (no-think)** — best planner with 4B (browser→Excel, repair plan 2/2), correct recovery for timeout and invalid arguments; code weak (Python generation 0/2, Blender 0/1 valid: non-existent attribute).
- **Qwen3.5-4B (no-think)** — planning as good as 9B; weak on code (Python generation 0/2, Blender 0/2 with wrong API calls, bug fix 1/2), ignored "answer in English only" (0/2), recovery decisions 3/8.
- **Thinking mode (both Qwen sizes): not usable for agent turns on this hardware.** 5–8 of 28 answers ran into the 4 096-token limit inside the reasoning, scenarios took 7–11× longer, and the scores were lower than without thinking.
- Nobody solved `plan_blender_en` (each produced 0–2 steps or asked about colours/resolution) and `recovery_unknown_outcome_email` was solved only by GPT-OSS.

### 3.3 Token accounting and context facts (relevant to the Context Manager)

| | GPT-OSS-20B | Qwen3.5 (4B and 9B, same tokenizer/template) |
|---|---|---|
| `/apply-template` + `/tokenize` vs server `prompt_tokens` | **926 = 926** (both runs) | **1 430 = 1 430**, thinking 1 428 = 1 428 (all runs) |
| Six SOLOMON tool schemas | 830 tokens | 1 392 tokens |
| Chars per token, Russian / English | 4.49 / 5.13 | 5.12 / 5.13 |
| Over-limit request | HTTP 400 `exceed_context_size_error`, JSON with `n_prompt_tokens`, `n_ctx` | same |
| Prompt fits, prompt + `max_tokens` does not | **accepted**, generation stops at the end of the context (`finish_reason: length`, 951 of 2 000 tokens) | same (985 of 2 000) |
| 32K context VRAM | fits only with more experts on CPU | KV cache is small (hybrid attention) |

Consequences for 5.1: exact counting through the server is possible and model-agnostic; the server does **not** enforce an output reserve, so SOLOMON must; overflow can be classified from structured JSON instead of words; the same tool set costs a different number of tokens per model, so budgets must never be fixed numbers.
Re-prefill cost of a new logical context of ~8 000 tokens (handoff overhead): ≈ 3 s on Qwen3.5-4B, ≈ 7 s on Qwen3.5-9B, ≈ 9.5 s on GPT-OSS-20B.

## 4. Assessment

No candidate dominates:

| Criterion | GPT-OSS-20B | Qwen3.5-9B | Qwen3.5-4B |
|---|---|---|---|
| Task-relevant quality (avg of 2) | 23.5 / 28 | 24 / 28 | 21 / 28 |
| Planning (autonomy) | ✗ asks instead of planning | ✓ | ✓ |
| Code that runs | ✓ best | ✗ | ✗ |
| Speed (scenario time, avg) | 498 s | 273 s | **77 s** |
| Desktop impact | 6–7 CPU cores, ~12 GB RSS, ~1 GB swap growth | 6 cores | **GPU only, 1 core, ~5.8 GB RSS** |
| Fits 6 GB VRAM at 32K | no | no | **yes** |

**Recommendation (D2):** make **Qwen3.5-4B Q4_K_M with thinking off** the working model for Phase 5 development, keep GPT-OSS-20B installed as the baseline and as a candidate "strong model" for code-heavy steps in the later Adaptive Model Runtime (Phase 8), and decide the final default after a short follow-up benchmark of two variants that may close the quality gap while staying on the GPU:
1. Qwen3.5-4B **Q8_0** (4.48 GB, same repo) — higher precision, should still fit with a 32K context;
2. Qwen3.5-9B in a quantisation that fits entirely in VRAM (e.g. IQ4_XS / Q3_K_M, ~4.5–5 GB) — 9B quality without CPU offload.
Both need downloads (owner approval).

Why not "the smallest" or "the highest score": GPT-OSS scores like 9B but fails the autonomy behaviour that matters most (planning instead of asking) and loads the whole machine; 9B Q4_K_M does not fit the GPU and is the slowest at generation; 4B is 3.5–6.5× faster end-to-end with equal tool/intent/JSON/security results. Its weaknesses (code, recovery judgement, the language lock) must be covered by the architecture, which Phase 5 plans anyway: recovery decisions belong to the deterministic error taxonomy and the execution ledger (5.7, 5.1 §6), not to the model; generated code must be executed and verified with bounded correction loops (5.9).

The Context Manager design does not depend on this choice: budgets come from `/props`, counts from `/apply-template` + `/tokenize`, and the thinking switch, output reserve and sampling live in a model profile.

## 5. Limits of this assessment

- Small sample: 28 scenarios, two runs per non-thinking configuration, one per thinking configuration; auto-scoring. Language quality was checked by script; in addition the Russian answers of `russian_explanation`, `context_recall_ru` and `tool_unavailable_ru` were read: all models write fluent Russian; GPT-OSS used one non-word («поглянуть»), Qwen3.5-9B was the most precise in content, Qwen3.5-4B slightly less precise («лимит … в одном сообщении»). This is an impression, not a measured score.
- One sampling setting (0.7) for all; model-recommended settings (e.g. Qwen 0.7/top-p 0.8 non-thinking, GPT-OSS 1.0) not tested; prompts not tuned per model.
- Granite 4.2 3B and LFM3-1.7B not measured (owner decision); vision not tested.
- The local Qwen3.5-9B file is an older upload revision.
- Load times depend on the page cache; cold-load times not measured systematically.
- Multi-turn agent runs through SOLOMON's own API (end-to-end) were not part of this assessment; they are part of the 5.1 acceptance test.

## 6. Decision and first end-to-end runs (added 2026-12-18)

Owner decision D2: Qwen3.5-4B Q4_K_M with thinking off is the working model (`SOLOMON_MODEL_PATH` default, model profile `qwen3.5-` in `backend/llm/profiles.py`); GPT-OSS-20B stays on disk as baseline. The follow-up benchmark (4B Q8_0, a VRAM-fitting 9B) is not done: it needs a download approval.

The 5.1 acceptance runs through SOLOMON's own API (request: twelve or eight separate `calculate_average` calls, one workbook, validation, link; context limit lowered to 6 000 or 8 192 tokens so that the task crosses it) are reported in `docs/architecture/CONTEXT_MANAGER.md` §9. Model findings from them: in 2 of 14 runs the model answered on the first turn without calling the requested tool (values partly wrong), once it filled a workbook with invented rows, and it often needed a second `create_excel_workbook` after a validation error of its own spec. None of these depended on the handoff. Tracked as TD-28.
