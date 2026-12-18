"""Summarise solomon_eval results into Markdown tables (stdout)."""
import json
import sys
from pathlib import Path

R = Path(sys.argv[1])
runs = {p.stem: json.loads(p.read_text()) for p in sorted(R.glob("*.json"))}

CATS = ["tool_selection", "multi_step_tools", "intent", "structured_output", "planning", "context",
        "instruction_following", "code", "recovery", "language_ru", "language_en", "security"]

print("| Run | Load s | n_ctx | TTFT short s | TTFT 6k s | Prompt tok/s (6k) | Gen tok/s | Peak RSS MiB | VRAM by model MiB | Min MemAvailable MiB | Swap growth MiB | GPU % busy | CPU % busy |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
for name, d in runs.items():
    c = d.get("context") or {}
    s, l, r = c.get("ttft_short", {}), c.get("ttft_long_6k", {}), d["resources"]
    print(f"| {name} | {d.get('load_s')} | {d['props']['n_ctx']} | {s.get('ttft_s')} | {l.get('ttft_s')} | {l.get('prompt_tps')} | "
          f"{s.get('gen_tps')} | {r['peak_server_rss_mib']} | {r['vram_by_model_mib']} | {r['min_mem_available_mib']} | "
          f"{r['swap_growth_mib']} | {r['gpu_util_mean_busy_pct']} | {r['cpu_util_mean_busy_pct']} |")

print()
print("| Run | Total | " + " | ".join(CATS) + " | Scenario wall s | Answers cut at max_tokens |")
print("|---|---|" + "---|" * len(CATS) + "---|---|")
for name, d in runs.items():
    q = d.get("quality", [])
    cut = sum(1 for x in q if x.get("finish") == "length")
    summ = d.get("quality_summary", {})
    print(f"| {name} | **{d.get('quality_total')}** | " + " | ".join(summ.get(k, "–") for k in CATS) +
          f" | {d.get('quality_wall_s')} | {cut} |")

print()
cases = []
for d in runs.values():
    for x in d.get("quality", []):
        if x["case"] not in cases:
            cases.append(x["case"])
print("| Case | " + " | ".join(runs) + " |")
print("|---|" + "---|" * len(runs))
for case in cases:
    row = []
    for d in runs.values():
        hit = next((x for x in d.get("quality", []) if x["case"] == case), None)
        if hit is None:
            row.append("–")
        else:
            mark = "✅" if hit["passed"] else ("✂️" if hit.get("finish") == "length" else "❌")
            extra = f" {hit['score']}" if hit.get("score") else ""
            row.append(mark + extra)
    print(f"| {case} | " + " | ".join(row) + " |")

print()
print("| Run | apply-template tokens | server prompt_tokens | tool schema tokens | chars/token RU | chars/token EN | overflow HTTP | near-limit prompt tokens |")
print("|---|---|---|---|---|---|---|---|")
for name, d in runs.items():
    c = d.get("context") or {}
    t = c.get("token_accounting", {})
    print(f"| {name} | {t.get('apply_template_tokens')} | {t.get('server_prompt_tokens')} | {t.get('tool_schema_tokens')} | "
          f"{t.get('chars_per_token_ru')} | {t.get('chars_per_token_en')} | {c.get('overflow', {}).get('http_status')} | "
          f"{c.get('near_limit', {}).get('prompt_tokens')} |")
