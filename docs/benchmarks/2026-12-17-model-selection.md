# Model selection benchmark — 2026-12-17 (ADR-001)

## Decision

**GPT-OSS-20B MXFP4 is the canonical SOLOMON model**, served by llama-server with llama.cpp's automatic memory fitting:

```
llama-server -m models/gpt-oss-20b-MXFP4.gguf --fit on -c 8192 --host 127.0.0.1 --port 8080
```

- Decision owner: project owner (GPT-OSS-20B is the documented target model).
- Applied in `launcher.py`. The previous configuration (Qwen3-8B Q4_K_M, `-ngl 28`) was benchmarked alongside for comparison.
- Port stays **8080** (the blueprint mentions 8081; changing it would touch launcher, API defaults and docs with no benefit). Context stays **8192** (the blueprint's 4096 was a CPU-only setting).

## Method

Script: `scripts/benchmark_llm.py` (reproducible; raw results in `results/*.json`).

For each configuration the script starts llama-server on a private port, waits for `/health`, then:

1. **Speed:** one short prompt (~80 tokens) and one long prompt (~2000 tokens), 512 max new tokens, temperature 0.7 (the SOLOMON API default). Prompt and generation rates come from llama-server `timings`.
2. **Tool calling:** five single-turn cases with SOLOMON's real tool declarations (`build_default_registry().openai_schemas()`): average, area, Celsius→Fahrenheit (Russian prompt), a question that needs no tool, Excel workbook creation. Pass = correct tool (or no tool) and exact arguments where specified.
3. **Memory:** server RSS, available RAM, swap and VRAM after the tests.

Machine: Ryzen 7 7435HS, 15 GiB RAM + 4 GiB swap, RTX 4050 Laptop 6 GiB, Ubuntu 24.04, llama.cpp `1a7536af0` (CUDA). Default llama-server settings otherwise (4 slots, unified KV cache, flash attention auto).

## Results

| Configuration | Status | Load* | Prompt tok/s (2k prompt) | Generation tok/s | Tool tests | VRAM used | Server RSS |
|---|---|---|---|---|---|---|---|
| **GPT-OSS-20B, `--fit on`** (chosen) | ok | 10 s | **688** | **31.0** | **5/5** | 4709 MiB | 11.5 GiB |
| GPT-OSS-20B, `-ngl 99 --n-cpu-moe 24` (all experts in RAM) | ok | 3 s | 527 | 26.5–27.2 | 5/5 | 2159 MiB | 11.4 GiB |
| GPT-OSS-20B, `-ngl 99 --n-cpu-moe 14` | **failed** — CUDA out of memory while allocating KV cache | — | — | — | — | — | — |
| GPT-OSS-20B, `-ngl 0` (CPU only, blueprint baseline) | ok | 2 s | 474 | 14.4–17.0 | 5/5 | 736 MiB | 12.1 GiB |
| Qwen3-8B Q4_K_M, `-ngl 28` (previous) | ok | 15 s | 1166 | 18.8–20.8 | 5/5 | 4906 MiB | 2.4 GiB |

\* Load time with the model already in the page cache. The first cold load of GPT-OSS-20B took **60 s** (12 GB read from disk); the launcher waits up to 180 s.

`--fit on` placed all 25 layers on the GPU and kept the MoE expert weights of 19 layers in system RAM, leaving ~1.1 GiB VRAM free (llama.cpp fit target 1024 MiB). Because it measures free VRAM at start-up it adapts if the desktop uses more GPU memory; a fixed `--n-cpu-moe` value would not.

### Tool-call latency (single turn, wall time)

| Case | GPT-OSS-20B `--fit on` | Qwen3-8B `-ngl 28` |
|---|---|---|
| average | 3.1 s (43 tokens) | 10.8 s (201 tokens) |
| area | 1.6 s (39 tokens) | 5.7 s (113 tokens) |
| temperature (RU) | 2.3 s (61 tokens) | 6.5 s (133 tokens) |
| no tool needed | 1.5 s (38 tokens) | 7.5 s (150 tokens) |
| Excel creation | 11.7 s (353 tokens) | 30.6 s (617 tokens) |

GPT-OSS-20B generates faster **and** uses fewer tokens (shorter reasoning) on these tasks. Its reasoning is returned by llama-server as `reasoning_content`, which the SOLOMON API does not forward — verified: no reasoning text in streamed tokens.

## End-to-end verification after the switch

With the exact `launcher.py` command and the FastAPI backend:

| Request | Result |
|---|---|
| `/temporary-chat`: average of 12, 7.5, 30, 4 and 37 °C → °F | correct (13.375; 98.6 °F); 2 tool calls in 2 rounds; 20 s |
| `/temporary-chat`: PID controller explanation in Russian, no tools | correct, fluent Russian, no tool call |
| `/temporary-chat/stream`: area 3.5 × 8 | `tool_start`/`tool_result` events, answer 28.0, no reasoning leak |
| `/temporary-chat`: create + validate an Excel budget with a SUM total | tools ran and validation passed, **but the workbook was wrong** — see below |

**Finding (TD-24):** the model wrote `=SUM(B2:B4)` in cell A8. The engine puts the title, subtitle and header above the data, so the data rows were 5–7 and the total was 0. There was also no "Total" label. `validate_excel_workbook` reported success because it only checks integrity and error cells, not whether the formulas are semantically correct. The model then told the user the workbook was validated. This is a tool-design gap (row offsets are not explained to the model and validation does not return computed values), not specific to GPT-OSS; Qwen3-8B was not tested on this scenario. **Fixed in roadmap task 2.6**; see `CURRENT_ARCHITECTURE.md` §3.6.

## Risks and limits

- **Memory pressure:** GPT-OSS-20B keeps ~7 GB of expert weights memory-mapped in RAM (RSS 11.5 GiB incl. page cache). Available memory stayed ~12 GiB because mapped pages are reclaimable, and swap use rose by up to ~1.6 GiB during the first cold load. Running other heavy applications at the same time may slow generation.
- **Prompt processing** is ~40 % slower than Qwen3-8B (688 vs 1166 tok/s); long document contexts take longer to start answering.
- **Small sample:** speed is from 2 prompts, tool accuracy from 5 single-turn cases. The Phase 9 evaluation set must re-check the choice.
- **Sampling:** SOLOMON uses temperature 0.7; the GPT-OSS model card recommends 1.0. Not changed (TD-16 decides by evaluation).
- **llama-server warns** that no API key is set and CORS allows all origins (TD-25).

## Reproduce

```bash
env -u PYTHONPATH backend/.venv/bin/python -B scripts/benchmark_llm.py \
    --name gpt-oss-20b-fit-auto --model models/gpt-oss-20b-MXFP4.gguf \
    --out /tmp/solomon-bench -- -c 8192
```
