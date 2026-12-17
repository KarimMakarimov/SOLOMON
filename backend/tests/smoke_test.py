"""Quick end-to-end test for the first SOLOMON Excel Engine milestone."""

from pathlib import Path
import json
import tempfile

from openpyxl import load_workbook

from document_agent.excel import create_workbook_from_spec, validate_workbook


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="solomon_excel_test_") as temp_dir:
        output = Path(temp_dir) / "solomon_studio_smoke_test.xlsx"
        spec = {
            "title": "SOLOMON Studio — Robotics Company Plan",
            "subject": "Excel Engine smoke test",
            "sheets": [
                {
                    "name": "Inputs",
                    "title": "Operating Assumptions",
                    "subtitle": "Blue cells are editable inputs. Teal cells are calculated values.",
                    "columns": [
                        {"header": "Parameter", "width": 30, "role": "label"},
                        {"header": "Value", "width": 18, "type": "currency", "role": "input"},
                        {"header": "Notes", "width": 42, "type": "text"},
                    ],
                    "rows": [
                        ["Monthly revenue", 12500, "Illustrative test assumption"],
                        ["Monthly operating costs", 8400, "Illustrative test assumption"],
                        ["Monthly operating profit", {"formula": "=B5-B6", "cached_value": 1, "type": "currency", "role": "formula"}, "Calculated automatically"],
                    ],
                },
                {
                    "name": "Revenue",
                    "title": "Monthly Revenue",
                    "subtitle": "Illustrative 6-month revenue trend.",
                    "columns": [
                        {"header": "Month", "width": 18, "type": "text", "role": "label"},
                        {"header": "Revenue (RM)", "width": 20, "type": "currency", "role": "input"},
                    ],
                    "rows": [
                        ["January", 8500], ["February", 9200], ["March", 10100],
                        ["April", 11000], ["May", 11700], ["June", 12500],
                    ],
                    "charts": [{
                        "type": "line",
                        "title": "Revenue Trend",
                        "categories": {"column": 0, "first_row": 4, "last_row": 9},
                        "series": [{"name": "Revenue", "column": 1, "first_row": 4, "last_row": 9}],
                        "position": "D4",
                    }],
                },
            ],
        }
        created = create_workbook_from_spec(spec, output)
        checked = validate_workbook(output, expected_sheets=["Inputs", "Revenue"], minimum_formula_count=1, recalculate=True)
        calculated_book = load_workbook(output, data_only=True, read_only=True)
        calculated_profit = calculated_book["Inputs"]["B7"].value
        calculated_book.close()
        if calculated_profit != 4100:
            raise AssertionError(
                f"LibreOffice did not recalculate the formula: expected 4100, got {calculated_profit!r}"
            )

        print(json.dumps({
            "created": created,
            "validation": checked,
            "recalculated_formula_result": calculated_profit,
        }, indent=2, ensure_ascii=False))
        if checked["status"] != "passed":
            raise SystemExit(1)


if __name__ == "__main__":
    main()
