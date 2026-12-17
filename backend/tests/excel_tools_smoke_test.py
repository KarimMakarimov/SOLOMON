"""End-to-end smoke test for the model-facing Excel tool handlers."""

from __future__ import annotations

import shutil

from document_agent.excel.tools import (
    EXCEL_TOOL_FUNCTIONS,
    _tool_create_excel_workbook,
    resolve_excel_workbook,
)


def main() -> None:
    spec = {
        "title": "SOLOMON Excel Agent Test",
        "subject": "Excel tool integration smoke test",
        "sheets": [
            {
                "name": "Financials",
                "title": "Financial Summary",
                "subtitle": "Automated test workbook",
                "columns": [
                    {"header": "Metric", "width": 24, "role": "label"},
                    {"header": "Amount (RM)", "width": 18, "type": "currency", "role": "input"},
                ],
                "rows": [
                    ["Revenue", 5000],
                    ["Costs", 900],
                    [
                        {"value": "Net income", "row_role": "total"},
                        {"formula": "=B5-B6", "cached_value": 4100},
                    ],
                ],
            }
        ],
    }

    created = _tool_create_excel_workbook({"file_name": "Excel Agent Test.xlsx", "spec": spec})
    workbook_id = created["workbook_id"]
    resolved = resolve_excel_workbook(workbook_id)
    assert resolved is not None

    try:
        validated = EXCEL_TOOL_FUNCTIONS["validate_excel_workbook"]({
            "workbook_id": workbook_id,
            "expected_sheets": ["Financials"],
            "minimum_formula_count": 1,
            "recalculate": True,
        })
        assert validated["status"] == "passed", validated
        assert validated["formula_count"] == 1, validated
        assert validated["recalculation"]["status"] == "recalculated", validated

        read = EXCEL_TOOL_FUNCTIONS["read_excel_workbook"]({"workbook_id": workbook_id})
        assert read["sheet_count"] == 1, read
        assert read["sheets"][0]["name"] == "Financials", read
        assert read["sheets"][0]["preview_rows"], read

        print({
            "status": "passed",
            "created": created["file_name"],
            "available_tools": sorted(EXCEL_TOOL_FUNCTIONS),
            "validation": validated["status"],
            "formula_count": validated["formula_count"],
            "recalculation": validated["recalculation"]["status"],
            "read_preview_rows": len(read["sheets"][0]["preview_rows"]),
        })
    finally:
        shutil.rmtree(resolved[0].parent, ignore_errors=True)


if __name__ == "__main__":
    main()
