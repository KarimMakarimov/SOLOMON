"""Excel correctness: layouts, engine totals and formula semantics (roadmap 2.6, TD-24)."""

import json

import pytest
from openpyxl import load_workbook

from document_agent.excel.excel_engine import create_workbook_from_spec
from document_agent.excel.formula_checks import aggregate_ranges
from document_agent.excel.tools import load_workbook_layouts
from document_agent.excel.validator import validate_workbook
from tools import ToolErrorCode


pytestmark = pytest.mark.unit

COLUMNS = [{"header": "Item"}, {"header": "Cost", "type": "currency"}]
DATA = [["Motors", 500], ["Sensors", 300], ["Controllers", 700]]


def _sheet(**extra):
    return {"name": "Costs", "columns": COLUMNS, "rows": [list(r) for r in DATA], **extra}


def _create(executor, sheet, name="Budget"):
    result = executor.execute("create_excel_workbook", {"file_name": name, "spec": {"sheets": [sheet]}})
    assert result.ok, result.error
    return result.result


def _validate(executor, workbook_id):
    result = executor.execute(
        "validate_excel_workbook", {"workbook_id": workbook_id, "recalculate": False}
    )
    assert result.ok, result.error
    return result.result


# ----------------------------------------------------------- regression


def test_regression_sum_over_header_rows_fails_validation(executor, excel_output_root):
    """Exact mistake seen with GPT-OSS-20B on 2026-12-17: =SUM(B2:B4) in A8."""

    sheet = _sheet()
    sheet["rows"].append([{"formula": "=SUM(B2:B4)", "cached_value": 0}])
    created = _create(executor, sheet)

    validated = _validate(executor, created["workbook_id"])

    assert validated["status"] == "failed"
    assert any("title/header area" in e and "data rows are 5-8" in e for e in validated["errors"])
    assert validated["formula_cells"] == [{"cell": "Costs!A8", "formula": "=SUM(B2:B4)", "value": 0}]


def test_non_numeric_range_fails_without_layout(tmp_path):
    path = tmp_path / "book.xlsx"
    sheet = _sheet()
    sheet["rows"].append(["Total", {"formula": "=SUM(A5:A7)", "cached_value": 0}])
    create_workbook_from_spec({"sheets": [sheet]}, path)

    result = validate_workbook(path, recalculate=False, layouts=None)

    assert result["status"] == "failed"
    assert any("contains no numeric values" in e for e in result["errors"])


def test_correct_manual_formula_passes(executor, excel_output_root):
    sheet = _sheet()
    sheet["rows"].append([{"value": "Total", "row_role": "total"}, {"formula": "=SUM(B5:B7)", "cached_value": 1500}])
    created = _create(executor, sheet)

    validated = _validate(executor, created["workbook_id"])

    assert validated["status"] == "passed", validated["errors"]
    assert validated["formula_cells"] == [{"cell": "Costs!B8", "formula": "=SUM(B5:B7)", "value": 1500}]
    assert validated["formula_values_source"].startswith("cached")
    assert "path" not in validated


def test_non_aggregate_formulas_are_not_flagged(tmp_path):
    path = tmp_path / "book.xlsx"
    sheet = _sheet()
    sheet["rows"].append(["Difference", {"formula": "=B5-B6", "cached_value": 200}])
    create_workbook_from_spec({"sheets": [sheet]}, path)
    assert validate_workbook(path)["status"] == "passed"


def test_cross_sheet_aggregate_into_header_area(tmp_path):
    path = tmp_path / "book.xlsx"
    summary = {
        "name": "Summary",
        "columns": [{"header": "Metric"}, {"header": "Value"}],
        "rows": [["Total cost", {"formula": "=SUM(Costs!B1:B7)", "cached_value": 0}]],
    }
    created = create_workbook_from_spec({"sheets": [_sheet(), summary]}, path)
    layouts = {layout["sheet"]: layout for layout in created["sheet_layouts"]}

    result = validate_workbook(path, layouts=layouts)

    assert result["status"] == "failed"
    assert any("Summary!B5" in e and "data rows are 5-7" in e for e in result["errors"])


# ------------------------------------------------------------- layouts


def test_create_returns_and_stores_layout(executor, excel_output_root):
    created = _create(executor, _sheet())

    assert created["sheet_layouts"] == [{
        "sheet": "Costs",
        "title_row": 1,
        "subtitle_row": 2,
        "header_row": 4,
        "first_data_row": 5,
        "last_data_row": 7,
        "totals_row": None,
        "columns": [{"letter": "A", "header": "Item"}, {"letter": "B", "header": "Cost"}],
    }]
    assert "data starts at row 5" in created["layout_note"]
    assert load_workbook_layouts(created["workbook_id"])["Costs"]["first_data_row"] == 5


def test_layout_matches_written_cells(tmp_path):
    path = tmp_path / "book.xlsx"
    layout = create_workbook_from_spec({"sheets": [_sheet()]}, path)["sheet_layouts"][0]
    ws = load_workbook(path)["Costs"]
    assert ws.cell(layout["header_row"], 2).value == "Cost"
    assert ws.cell(layout["first_data_row"], 1).value == "Motors"
    assert ws.cell(layout["last_data_row"], 1).value == "Controllers"


def test_old_manifest_without_layouts_still_validates(executor, excel_output_root):
    created = _create(executor, _sheet())
    manifest_path = excel_output_root / created["workbook_id"] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    del manifest["sheet_layouts"]
    manifest_path.write_text(json.dumps(manifest))

    assert load_workbook_layouts(created["workbook_id"]) is None
    assert _validate(executor, created["workbook_id"])["status"] == "passed"


# --------------------------------------------------------------- totals


def test_engine_totals_row_is_correct(executor, excel_output_root):
    created = _create(executor, _sheet(totals={"label": "Total", "columns": {"Cost": "sum"}}))
    layout = created["sheet_layouts"][0]
    assert layout["totals_row"] == 8
    assert layout["last_data_row"] == 7

    validated = _validate(executor, created["workbook_id"])
    assert validated["status"] == "passed", validated["errors"]
    assert validated["formula_cells"] == [{"cell": "Costs!B8", "formula": "=SUM(B5:B7)", "value": 1500}]

    path = excel_output_root / created["workbook_id"] / "workbook.xlsx"
    assert load_workbook(path)["Costs"]["A8"].value == "Total"


@pytest.mark.parametrize(
    ("function", "formula", "cached"),
    [("average", "=AVERAGE(B5:B7)", 500), ("min", "=MIN(B5:B7)", 300), ("max", "=MAX(B5:B7)", 700), ("count", "=COUNT(B5:B7)", 3)],
)
def test_engine_totals_functions(tmp_path, function, formula, cached):
    path = tmp_path / "book.xlsx"
    create_workbook_from_spec({"sheets": [_sheet(totals={"columns": {"B": function}})]}, path)
    formulas = load_workbook(path)["Costs"]
    values = load_workbook(path, data_only=True)["Costs"]
    assert formulas["B8"].value == formula
    assert values["B8"].value == cached
    assert formulas["A8"].value == "Total"  # default label


@pytest.mark.parametrize(
    ("totals", "message"),
    [
        ({"columns": {"Price": "sum"}}, "does not match any header"),
        ({"columns": {"Cost": "median"}}, "unsupported totals function"),
        ({"columns": {}}, "must map column headers"),
        ("sum", "must be an object"),
    ],
)
def test_invalid_totals_rejected(executor, excel_output_root, totals, message):
    result = executor.execute(
        "create_excel_workbook",
        {"file_name": "x", "spec": {"sheets": [_sheet(totals=totals)]}},
    )
    assert result.error.code == ToolErrorCode.TOOL_ERROR
    assert message in result.error.message
    assert list(excel_output_root.iterdir()) == []


def test_totals_and_manual_total_row_conflict(executor, excel_output_root):
    sheet = _sheet(totals={"columns": {"Cost": "sum"}})
    sheet["rows"].append([{"value": "Total", "row_role": "total"}, 1500])
    result = executor.execute("create_excel_workbook", {"file_name": "x", "spec": {"sheets": [sheet]}})
    assert "not both" in result.error.message


def test_totals_need_data_rows(tmp_path):
    with pytest.raises(ValueError, match="at least one data row"):
        create_workbook_from_spec(
            {"sheets": [{"name": "Empty", "columns": COLUMNS, "rows": [], "totals": {"columns": {"Cost": "sum"}}}]},
            tmp_path / "book.xlsx",
        )


# --------------------------------------------------------------- parser


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=SUM(B5:B7)", [("SUM", "Costs", "B5:B7")]),
        ("=SUM($B$5:$B$7)*2", [("SUM", "Costs", "B5:B7")]),
        ("=ROUND(AVERAGE(C5:C9),2)", [("AVERAGE", "Costs", "C5:C9")]),
        ("=SUM('My Sheet'!D5:D6)", [("SUM", "My Sheet", "D5:D6")]),
        ("=_xlfn.SUM(B5:B6)", [("SUM", "Costs", "B5:B6")]),
        ("=B5-B6", []),
        ("=IF(B5>0,B5,0)", []),
    ],
)
def test_aggregate_ranges(formula, expected):
    assert aggregate_ranges(formula, "Costs") == expected


# ------------------------------------------- findings from the 2026-12-17 e2e rerun


def test_cell_object_without_value_or_formula_is_rejected(executor, excel_output_root):
    """GPT-OSS once sent {"header": "Total", "row_role": "total"}; it was written as raw JSON."""

    sheet = _sheet()
    sheet["rows"].append([{"header": "Total", "row_role": "total"}, {"formula": "=SUM(B5:B7)", "cached_value": 1500}])
    result = executor.execute("create_excel_workbook", {"file_name": "x", "spec": {"sheets": [sheet]}})

    assert result.error.code == ToolErrorCode.TOOL_ERROR
    assert "needs a 'value' or 'formula' key (got keys: header, row_role)" in result.error.message
    assert list(excel_output_root.iterdir()) == []


def test_total_in_label_column_is_warned(executor, excel_output_root):
    """GPT-OSS once wrote =SUM(B5:B7) in A8, with no label."""

    sheet = _sheet()
    sheet["rows"].append([{"formula": "=SUM(B5:B7)", "cached_value": 1500}])
    validated = _validate(executor, _create(executor, sheet)["workbook_id"])

    assert validated["status"] == "passed"  # the number is right ...
    assert any(  # ... but the model is told the placement looks wrong
        w.startswith("Formula placement: Costs!A8") and "written in column A" in w
        for w in validated["warnings"]
    )


def test_total_under_its_column_has_no_placement_warning(executor, excel_output_root):
    created = _create(executor, _sheet(totals={"columns": {"Cost": "sum"}}))
    assert not any("placement" in w for w in _validate(executor, created["workbook_id"])["warnings"])


def test_null_optional_fields_mean_not_provided(executor, excel_output_root):
    """GPT-OSS sends null for optional fields; this used to fail with
    "'NoneType' object is not iterable" and caused blind retries."""

    sheet = _sheet(
        title=None, subtitle=None, charts=None, validations=None,
        conditional_formats=None, freeze_rows=None, freeze_cols=None,
        autofilter=None, totals=None,
    )
    spec = {"title": None, "subject": None, "author": None, "sheets": [sheet]}
    result = executor.execute("create_excel_workbook", {"file_name": "Nulls", "spec": spec})

    assert result.ok, result.error
    path = excel_output_root / result.result["workbook_id"] / "workbook.xlsx"
    book = load_workbook(path)
    assert book["Costs"]["A1"].value == "Costs"  # default title, not "None"
    assert book.properties.title != "None"


@pytest.mark.parametrize("junk", ["autofilter:true", 'totals:{"label":"Total"}', "charts:[]", ' "freeze_rows": 1'])
def test_sheet_settings_written_as_rows_are_rejected(executor, excel_output_root, junk):
    """GPT-OSS once appended rows such as 'autofilter:true' and 'charts:[]'."""

    sheet = _sheet()
    sheet["rows"].append([junk])
    result = executor.execute("create_excel_workbook", {"file_name": "x", "spec": {"sheets": [sheet]}})
    assert result.error.code == ToolErrorCode.TOOL_ERROR
    assert "looks like a sheet setting" in result.error.message


@pytest.mark.parametrize("label", ["Title: Manager", "Notes: see appendix", "rows of seats"])
def test_ordinary_text_rows_are_allowed(executor, excel_output_root, label):
    sheet = _sheet()
    sheet["rows"].append([label, 1])
    assert executor.execute("create_excel_workbook", {"file_name": "x", "spec": {"sheets": [sheet]}}).ok
