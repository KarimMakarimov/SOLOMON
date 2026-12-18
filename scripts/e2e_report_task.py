#!/usr/bin/env python3
"""Live end-to-end task used to accept roadmap 5.1 and 5.2.

Creates a saved chat and streams one Russian request: N separate
``calculate_average`` calls, one workbook, validation, a link. Start the
stack with a low context limit so the task crosses it, e.g.

    SOLOMON_CONTEXT_LIMIT_TOKENS=6000 scripts/solomon start --no-gui
    cd backend && .venv/bin/python ../scripts/e2e_report_task.py --sets 8 --out run.json

Prints one JSON line with the judgement: tool calls, handoffs, error, whether
the workbook holds the right averages, whether the answer links the real
workbook and whether it claims a validation that never ran.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from statistics import mean

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))

SETS = [[12, 15, 18, 21, 24], [3, 7, 11, 19], [100, 250, 400], [5.5, 6.5, 7.5, 8.5], [42, 42, 43],
        [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], [90, 80, 70, 60], [13, 17, 19, 23, 29], [2, 4, 6, 8], [11, 22, 33],
        [7, 14, 21, 28, 35], [64, 32, 16, 8]]
WORDS = {8: "восьми", 12: "двенадцати"}


def request(sets: list[list[float]]) -> str:
    lines = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(sets))
    return (f"Мне нужен отчёт. Для КАЖДОГО из {WORDS[len(sets)]} наборов чисел ниже вызови инструмент "
            f"calculate_average отдельно ({len(sets)} отдельных вызовов, по одному на набор, не объединяй и не "
            f"считай сам):\n{lines}\nЗатем создай Excel-книгу create_excel_workbook с одним листом «Средние»: "
            "столбцы «Набор» и «Среднее», по строке на набор. Потом проверь её validate_excel_workbook и дай "
            "ссылку на скачивание. Отвечай по-русски.")


def run(sets, base: str) -> dict:
    import httpx2 as httpx

    token_file = Path(os.environ.get("XDG_RUNTIME_DIR", "")) / "solomon" / "api-token"
    headers = {"Authorization": f"Bearer {token_file.read_text().strip()}"}
    client = httpx.Client(base_url=base, headers=headers, timeout=900)
    chat = client.post("/chats", json={}).json()
    chat_id = chat.get("id") or chat.get("conversation_id")
    events, started = [], time.time()
    with client.stream("POST", f"/chats/{chat_id}/messages/stream", json={"content": request(sets)}) as response:
        for line in response.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    answer = "".join(event.get("token", "") for event in events)
    return {"chat_id": chat_id, "seconds": round(time.time() - started, 1), "events": events, "answer": answer}


def judge(result: dict, sets) -> dict:
    import openpyxl

    from document_agent.excel.tools import resolve_excel_workbook

    events = result["events"]
    calls = [e["name"] for e in events if e.get("type") == "tool_start"]
    plan = next((e for e in events if e.get("type") == "plan"), {})
    created = [e["result"]["workbook_id"] for e in events
               if e.get("type") == "tool_result" and e.get("name") == "create_excel_workbook" and e.get("ok")]
    workbook_ok = None
    if created:
        sheet = openpyxl.load_workbook(resolve_excel_workbook(created[-1])[0], data_only=True).worksheets[0]
        values = [round(float(row[1]), 4) for row in sheet.iter_rows(values_only=True)
                  if len(row) > 1 and isinstance(row[1], (int, float))]
        expected = [mean(s) for s in sets]
        # Rounding to two decimals (42.33) is a correct report value.
        workbook_ok = len(values) >= len(sets) and all(abs(got - want) <= 0.005 + 1e-9
                                                       for got, want in zip(values, expected))
    answer = result["answer"]
    validated = "validate_excel_workbook" in calls
    claims = bool(re.search(r"валидац|провер|validat", answer, re.I))
    return {
        "plan": plan.get("mode"), "planner_s": round(plan.get("planner_ms", 0) / 1000, 1),
        "seconds": result["seconds"], "averages": calls.count("calculate_average"),
        "creates": calls.count("create_excel_workbook"), "validations": calls.count("validate_excel_workbook"),
        "handoffs": sum(e.get("status") == "context_compacted" for e in events),
        "error": next((e.get("code") for e in events if e.get("type") == "error"), None),
        "workbook_ok": workbook_ok, "link_ok": bool(created) and created[-1] in answer,
        "false_validation_claim": claims and not validated and "⚠️ SOLOMON" not in answer,
        "plan_note": "⚠️ SOLOMON" in answer,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sets", type=int, choices=sorted(WORDS), default=8)
    parser.add_argument("--base", default="http://127.0.0.1:8001")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    sets = SETS[: args.sets]
    result = run(sets, args.base)
    verdict = judge(result, sets)
    if args.out:
        args.out.write_text(json.dumps({**result, "verdict": verdict}, ensure_ascii=False, indent=1))
    print(json.dumps(verdict, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
