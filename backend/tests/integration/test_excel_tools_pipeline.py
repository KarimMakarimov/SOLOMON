"""Excel tools end-to-end through the registry/executor, with real LibreOffice."""

import pytest

from conftest import libreoffice_available


pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_libreoffice,
    pytest.mark.skipif(not libreoffice_available(), reason="LibreOffice/UNO not available"),
]

SPEC = {
    "title": "Integration Test",
    "sheets": [
        {
            "name": "Financials",
            "title": "Financial Summary",
            "columns": [
                {"header": "Metric", "width": 24, "role": "label"},
                {"header": "Amount", "width": 18, "type": "currency", "role": "input"},
            ],
            "rows": [
                ["Revenue", 5000],
                ["Costs", 900],
                [
                    {"value": "Net income", "row_role": "total"},
                    {"formula": "=B5-B6", "cached_value": 0},
                ],
            ],
        }
    ],
}


def test_create_validate_read(executor, excel_output_root):
    created = executor.execute("create_excel_workbook", {"file_name": "Pipeline.xlsx", "spec": SPEC})
    assert created.ok, created.error
    workbook_id = created.result["workbook_id"]
    assert (excel_output_root / workbook_id / "workbook.xlsx").is_file()

    validated = executor.execute(
        "validate_excel_workbook",
        {"workbook_id": workbook_id, "expected_sheets": ["Financials"], "minimum_formula_count": 1},
    )
    assert validated.ok, validated.error
    assert validated.result["status"] == "passed", validated.result
    assert validated.result["recalculation"]["status"] == "recalculated"

    read = executor.execute("read_excel_workbook", {"workbook_id": workbook_id})
    assert read.ok, read.error
    cells = [cell for row in read.result["sheets"][0]["preview_rows"] for cell in row]
    formulas = [cell for cell in cells if isinstance(cell, dict) and "formula" in cell]
    assert formulas == [{"formula": "=B5-B6", "cached_value": 4100}]


def test_validate_missing_expected_sheet_fails(executor, excel_output_root):
    created = executor.execute("create_excel_workbook", {"file_name": "Sheets", "spec": SPEC})
    assert created.ok, created.error
    validated = executor.execute(
        "validate_excel_workbook",
        {"workbook_id": created.result["workbook_id"], "expected_sheets": ["Missing"], "recalculate": False},
    )
    assert validated.ok  # the tool ran; the workbook check itself failed
    assert validated.result["status"] != "passed"


def test_legacy_smoke_test_script():
    from tests.smoke_test import main

    main()
