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


BUDGET_ROWS = [["Motors", 500], ["Sensors", 300], ["Controllers", 700]]
BUDGET_COLUMNS = [{"header": "Item"}, {"header": "Cost", "type": "currency"}]


def test_engine_totals_recalculate_correctly(executor, excel_output_root):
    spec = {"sheets": [{
        "name": "Costs",
        "columns": BUDGET_COLUMNS,
        "rows": BUDGET_ROWS,
        "totals": {"label": "Total", "columns": {"Cost": "sum"}},
    }]}
    created = executor.execute("create_excel_workbook", {"file_name": "Budget", "spec": spec})
    assert created.ok, created.error

    validated = executor.execute("validate_excel_workbook", {"workbook_id": created.result["workbook_id"]})
    assert validated.ok, validated.error
    assert validated.result["status"] == "passed", validated.result["errors"]
    assert validated.result["formula_values_source"] == "recalculated by LibreOffice"
    assert validated.result["formula_cells"] == [
        {"cell": "Costs!B8", "formula": "=SUM(B5:B7)", "value": 1500}
    ]


def test_wrong_total_fails_after_recalculation(executor, excel_output_root):
    """TD-24 regression with real recalculation: the model's =SUM(B2:B4)."""

    spec = {"sheets": [{
        "name": "Costs",
        "columns": BUDGET_COLUMNS,
        "rows": BUDGET_ROWS + [[{"formula": "=SUM(B2:B4)", "cached_value": 1500}]],
    }]}
    created = executor.execute("create_excel_workbook", {"file_name": "Budget", "spec": spec})
    validated = executor.execute("validate_excel_workbook", {"workbook_id": created.result["workbook_id"]})

    assert validated.result["status"] == "failed"
    # The model's optimistic cached value is replaced by the real result.
    assert validated.result["formula_cells"][0]["value"] == 0
    assert any("title/header area" in error for error in validated.result["errors"])
