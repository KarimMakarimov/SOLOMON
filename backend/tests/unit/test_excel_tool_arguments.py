"""Excel tool argument handling that does not need LibreOffice."""

import uuid

import pytest

from tools import ToolErrorCode


pytestmark = pytest.mark.unit

SIMPLE_SPEC = {
    "title": "Unit Test",
    "sheets": [
        {
            "name": "Data",
            "columns": [{"header": "Item"}, {"header": "Value", "type": "number"}],
            "rows": [["A", 1], ["B", 2]],
        }
    ],
}


def test_create_requires_spec(executor, excel_output_root):
    result = executor.execute("create_excel_workbook", {"file_name": "x.xlsx"})
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert list(excel_output_root.iterdir()) == []


def test_create_rejects_non_object_spec(executor, excel_output_root):
    result = executor.execute("create_excel_workbook", {"file_name": "x", "spec": []})
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS


def test_create_rejects_extra_arguments(executor, excel_output_root):
    result = executor.execute(
        "create_excel_workbook",
        {"file_name": "x", "spec": SIMPLE_SPEC, "path": "/etc/passwd"},
    )
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS
    assert list(excel_output_root.iterdir()) == []


def test_create_ignores_directories_in_file_name(executor, excel_output_root):
    result = executor.execute(
        "create_excel_workbook",
        {"file_name": "../../etc/evil name.xlsx", "spec": SIMPLE_SPEC},
    )
    assert result.ok, result.error
    assert result.result["file_name"] == "evil name.xlsx"
    created = list(excel_output_root.iterdir())
    assert len(created) == 1
    assert (created[0] / "workbook.xlsx").is_file()


def test_create_invalid_spec_leaves_no_files(executor, excel_output_root):
    result = executor.execute(
        "create_excel_workbook",
        {"file_name": "x", "spec": {"sheets": [{"name": "bad/name", "columns": [], "rows": []}]}},
    )
    assert not result.ok
    assert list(excel_output_root.iterdir()) == []


@pytest.mark.parametrize("workbook_id", ["../../etc", "not-a-uuid", ""])
def test_read_rejects_invalid_ids(executor, excel_output_root, workbook_id):
    result = executor.execute("read_excel_workbook", {"workbook_id": workbook_id})
    assert result.error.code == ToolErrorCode.TOOL_ERROR
    assert "Invalid workbook_id" in result.error.message


def test_read_unknown_workbook(executor, excel_output_root):
    result = executor.execute("read_excel_workbook", {"workbook_id": str(uuid.uuid4())})
    assert result.error.code == ToolErrorCode.TOOL_ERROR
    assert "not found" in result.error.message


def test_create_then_read_preview(executor, excel_output_root):
    created = executor.execute("create_excel_workbook", {"file_name": "Preview", "spec": SIMPLE_SPEC})
    assert created.ok, created.error
    read = executor.execute(
        "read_excel_workbook",
        {"workbook_id": created.result["workbook_id"], "include_formulas": False},
    )
    assert read.ok, read.error
    assert read.result["sheet_count"] == 1
    assert read.result["sheets"][0]["name"] == "Data"


@pytest.mark.parametrize(
    "arguments",
    [
        {"workbook_id": "x", "minimum_formula_count": -1},
        {"workbook_id": "x", "minimum_formula_count": True},
        {"workbook_id": "x", "recalculate": "yes"},
        {"workbook_id": "x", "expected_sheets": ["a"] * 26},
        {"workbook_id": "x", "unknown": 1},
    ],
)
def test_validate_rejects_bad_arguments_by_schema(executor, arguments):
    result = executor.execute("validate_excel_workbook", arguments)
    assert result.error.code == ToolErrorCode.INVALID_ARGUMENTS
