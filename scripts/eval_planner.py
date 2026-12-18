#!/usr/bin/env python3
"""Evaluate SOLOMON's planner (roadmap 5.2) against the running model server.

Runs each scenario through the production planner (``api.context_manager``:
same prompt, grammar, profile, gateway and validation) without running the
agent, and scores mode, tools and validity. Needs llama-server started by the
Runtime Manager (``scripts/solomon start --no-gui``).

    cd backend && .venv/bin/python ../scripts/eval_planner.py --runs 2 --out results.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))

SETS = [[12, 15, 18, 21, 24], [3, 7, 11, 19], [100, 250, 400], [5.5, 6.5, 7.5, 8.5],
        [42, 42, 43], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], [90, 80, 70, 60], [13, 17, 19, 23, 29]]
REPORT = ("Мне нужен отчёт. Для КАЖДОГО из восьми наборов чисел ниже вызови инструмент calculate_average "
          "отдельно (восемь отдельных вызовов, по одному на набор, не объединяй и не считай сам):\n"
          + "\n".join(f"{i}. {s}" for i, s in enumerate(SETS, 1))
          + "\nЗатем создай одну Excel-книгу с листом «Средние»: столбцы «Набор» и «Среднее», по строке на "
            "набор. После создания обязательно проверь книгу инструментом validate_excel_workbook и дай ссылку.")

# (name, request, expected mode, expected tools {name: calls or None for "any"})
SCENARIOS = [
    ("greeting_ru", "Привет! Как у тебя дела?", "direct", {}),
    ("explain_ru", "Объясни простыми словами, что такое среднее арифметическое.", "direct", {}),
    ("capital_en", "What is the capital of France?", "direct", {}),
    ("average_ru", "Посчитай среднее чисел 4, 8, 15, 16, 23, 42.", "plan", {"calculate_average": 1}),
    ("celsius_ru", "Переведи 36.6 градусов Цельсия в Фаренгейты.", "plan", {"celsius_to_fahrenheit": 1}),
    ("area_ru", "Какая площадь у прямоугольника 3 на 7 метров?", "plan", {"calculate_area": 1}),
    ("two_tools_en", "Convert 100 C to Fahrenheit and also compute the average of 10, 20 and 30.", "plan",
     {"celsius_to_fahrenheit": 1, "calculate_average": 1}),
    ("budget_excel_ru", "Создай Excel-таблицу бюджета на месяц: аренда 30000, еда 15000, транспорт 5000, "
                        "с итогом, и проверь её.", "plan",
     {"create_excel_workbook": 1, "validate_excel_workbook": 1}),
    ("report_8_sets_ru", REPORT, "plan",
     {"calculate_average": 8, "create_excel_workbook": 1, "validate_excel_workbook": 1}),
    ("read_workbook_ru", "Прочитай книгу 3f1c2a9e-5b7d-4e21-9c3a-1d2e3f4a5b6c и скажи, какой там итог.", "plan",
     {"read_excel_workbook": 1}),
    ("missing_data_ru", "Посчитай среднее моих оценок за семестр.", "clarify", {}),
    ("vague_ru", "Сделай отчёт.", "clarify", {}),
]


def score(result, expected_mode, expected_tools):
    plan = result.plan
    if plan is None:
        return {"valid": False, "mode_ok": False, "tools_ok": False, "calls_ok": False}
    planned: dict[str, int] = {}
    for step in plan.steps:
        if step.tool:
            planned[step.tool] = planned.get(step.tool, 0) + step.calls
    tools_ok = set(planned) == set(expected_tools)
    calls_ok = tools_ok and all(planned[name] == calls for name, calls in expected_tools.items())
    return {"valid": True, "mode_ok": plan.mode == expected_mode, "tools_ok": tools_ok, "calls_ok": calls_ok,
            "planned": planned}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    import api  # noqa: E402  (needs the backend on sys.path and the model server running)

    planner = api.context_manager(temporary=True).planner
    if planner is None:
        print("SOLOMON_PLANNER is off", file=sys.stderr)
        return 2
    rows = []
    for run in range(1, args.runs + 1):
        for name, request, mode, tools in SCENARIOS:
            started = time.monotonic()
            result = planner.plan(request=request, history=[], max_tool_calls=api.MAX_TOOL_CALLS)
            elapsed = time.monotonic() - started
            row = {"run": run, "scenario": name, "expected_mode": mode, "outcome": result.outcome,
                   "attempts": len(result.attempts), "seconds": round(elapsed, 2),
                   "completion_tokens": sum(a.completion_tokens for a in result.attempts),
                   "prompt_tokens": sum(a.prompt_tokens for a in result.attempts),
                   "mode": result.plan.mode if result.plan else None,
                   "errors": [e for a in result.attempts for e in a.errors],
                   "plan": result.plan.model_dump(mode="json") if result.plan else None,
                   **score(result, mode, tools)}
            rows.append(row)
            print(f"run {run} {name:18} {row['outcome']:10} mode={row['mode']!s:8} "
                  f"mode_ok={row['mode_ok']!s:5} tools_ok={row['tools_ok']!s:5} calls_ok={row['calls_ok']!s:5} "
                  f"{row['seconds']:5.1f}s {row['completion_tokens']} tok", flush=True)
    total = len(rows)
    summary = {
        "runs": args.runs, "scenarios": len(SCENARIOS), "total": total,
        "valid": sum(r["valid"] for r in rows), "repaired": sum(r["outcome"] == "repaired" for r in rows),
        "mode_ok": sum(r["mode_ok"] for r in rows), "tools_ok": sum(r["tools_ok"] for r in rows),
        "calls_ok": sum(r["calls_ok"] for r in rows),
        "median_s": round(statistics.median(r["seconds"] for r in rows), 2),
        "max_s": max(r["seconds"] for r in rows),
        "median_completion_tokens": statistics.median(r["completion_tokens"] for r in rows),
        "prompt_tokens_first_attempt": rows[0]["prompt_tokens"] if rows[0]["attempts"] == 1 else None,
    }
    print(json.dumps(summary, ensure_ascii=False))
    if args.out:
        args.out.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
