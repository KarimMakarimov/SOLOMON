"""Safe, allowlisted Excel tools exposed to the SOLOMON model agent."""

from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from settings import get_settings

from .excel_engine import create_workbook_from_spec
from .validator import validate_workbook


# Generated files never use model-supplied paths. Both values come from
# settings.py (SOLOMON_EXCEL_OUTPUT_ROOT, SOLOMON_PUBLIC_BASE_URL).
EXCEL_OUTPUT_ROOT = get_settings().excel_output_root
DOWNLOAD_BASE_URL = f"{get_settings().public_base_url}/generated-files/excel"
MAX_SPEC_BYTES = 750_000
MAX_PREVIEW_ROWS = 20
MAX_PREVIEW_COLUMNS = 12
MAX_PREVIEW_SHEETS = 10

_SAFE_FILENAME_CHARS = re.compile(r"[^\w .-]+", flags=re.UNICODE)


def _require_keys(
    arguments: dict[str, Any],
    required: set[str],
    optional: set[str] | None = None,
) -> None:
    optional = optional or set()
    actual = set(arguments)
    missing = required - actual
    unexpected = actual - required - optional
    if missing:
        raise ValueError(f"Missing required argument(s): {', '.join(sorted(missing))}.")
    if unexpected:
        raise ValueError(f"Unexpected argument(s): {', '.join(sorted(unexpected))}.")


def _safe_filename(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("'file_name' must be a non-empty string.")
    if len(value) > 100:
        raise ValueError("'file_name' must be 100 characters or fewer.")

    # Strip any supplied directory and extension; paths are never accepted.
    stem = Path(value.strip()).name
    if stem.lower().endswith(".xlsx"):
        stem = stem[:-5]
    stem = _SAFE_FILENAME_CHARS.sub("", stem).strip(" ._-_")
    if not stem:
        stem = "SOLOMON_Workbook"
    return f"{stem[:72]}.xlsx"


def resolve_excel_workbook(workbook_id: str) -> tuple[Path, str] | None:
    """Resolve a generated workbook by opaque ID, never by arbitrary path."""
    try:
        canonical_id = str(uuid.UUID(str(workbook_id)))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid workbook_id.") from None

    workbook_dir = (EXCEL_OUTPUT_ROOT / canonical_id).resolve()
    root = EXCEL_OUTPUT_ROOT.resolve()
    if workbook_dir.parent != root:
        raise ValueError("Invalid workbook location.")

    workbook_path = workbook_dir / "workbook.xlsx"
    manifest_path = workbook_dir / "manifest.json"
    if not workbook_path.is_file() or not manifest_path.is_file():
        return None

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        download_name = manifest["file_name"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None

    if not isinstance(download_name, str) or not download_name.endswith(".xlsx"):
        return None
    return workbook_path, download_name


def load_workbook_layouts(workbook_id: str) -> dict[str, dict[str, Any]] | None:
    """Return the sheet layouts stored at creation, keyed by sheet name.

    Workbooks created before layouts were recorded return None.
    """
    resolved = resolve_excel_workbook(workbook_id)
    if resolved is None:
        return None
    manifest_path = resolved[0].parent / "manifest.json"
    try:
        layouts = json.loads(manifest_path.read_text(encoding="utf-8")).get("sheet_layouts")
    except (OSError, json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(layouts, list):
        return None
    return {
        layout["sheet"]: layout
        for layout in layouts
        if isinstance(layout, dict) and isinstance(layout.get("sheet"), str)
    }


def _tool_create_excel_workbook(arguments: dict[str, Any]) -> dict[str, Any]:
    _require_keys(arguments, {"file_name", "spec"})
    file_name = _safe_filename(arguments["file_name"])
    spec = arguments["spec"]
    if not isinstance(spec, dict):
        raise ValueError("'spec' must be a JSON object.")

    try:
        encoded_spec = json.dumps(spec, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Workbook spec is not valid JSON data: {exc}") from exc
    if len(encoded_spec) > MAX_SPEC_BYTES:
        raise ValueError(f"Workbook spec exceeds the {MAX_SPEC_BYTES}-byte limit.")

    workbook_id = str(uuid.uuid4())
    workbook_dir = EXCEL_OUTPUT_ROOT / workbook_id
    workbook_dir.mkdir(parents=True, exist_ok=False)
    workbook_path = workbook_dir / "workbook.xlsx"

    try:
        creation = create_workbook_from_spec(spec, workbook_path)
        manifest = {
            "workbook_id": workbook_id,
            "file_name": file_name,
            "design_system": "SOLOMON Studio",
            "sheet_layouts": creation.get("sheet_layouts", []),
        }
        (workbook_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(workbook_dir, ignore_errors=True)
        raise

    return {
        "workbook_id": workbook_id,
        "file_name": file_name,
        "sheet_names": creation.get("sheet_names", []),
        "size_bytes": creation.get("size_bytes"),
        "design_system": creation.get("design_system", "SOLOMON Studio"),
        "storage": "SOLOMON generated Excel library",
        "download_url": f"{DOWNLOAD_BASE_URL}/{workbook_id}",
        "sheet_layouts": creation.get("sheet_layouts", []),
        "layout_note": (
            "Row numbers are Excel rows (1-based). Row 1 is the title, row 2 the subtitle, "
            "row 4 the column headers; data starts at row 5. Formulas must reference "
            "first_data_row..last_data_row from sheet_layouts."
        ),
        "next_step": (
            "Call validate_excel_workbook with this workbook_id, then check that every value "
            "in formula_cells is what you expect before presenting the file as complete."
        ),
    }


def _tool_validate_excel_workbook(arguments: dict[str, Any]) -> dict[str, Any]:
    _require_keys(
        arguments,
        {"workbook_id"},
        {"expected_sheets", "minimum_formula_count", "recalculate"},
    )
    resolved = resolve_excel_workbook(arguments["workbook_id"])
    if resolved is None:
        raise ValueError("Generated workbook was not found. Create it first or check workbook_id.")

    expected_sheets = arguments.get("expected_sheets")
    if expected_sheets is not None:
        if (
            not isinstance(expected_sheets, list)
            or len(expected_sheets) > 25
            or any(not isinstance(name, str) or len(name) > 31 for name in expected_sheets)
        ):
            raise ValueError("'expected_sheets' must be a list of up to 25 valid sheet names.")

    minimum_formula_count = arguments.get("minimum_formula_count", 0)
    if (
        isinstance(minimum_formula_count, bool)
        or not isinstance(minimum_formula_count, int)
        or not 0 <= minimum_formula_count <= 250_000
    ):
        raise ValueError("'minimum_formula_count' must be an integer from 0 to 250000.")

    recalculate = arguments.get("recalculate", True)
    if not isinstance(recalculate, bool):
        raise ValueError("'recalculate' must be true or false.")

    workbook_path, file_name = resolved
    result = validate_workbook(
        workbook_path,
        expected_sheets=expected_sheets,
        minimum_formula_count=minimum_formula_count,
        recalculate=recalculate,
        layouts=load_workbook_layouts(arguments["workbook_id"]),
    )
    # Internal filesystem paths are not useful to the model.
    result.pop("path", None)
    if isinstance(result.get("recalculation"), dict):
        result["recalculation"].pop("path", None)
    result["file_name"] = file_name
    result["workbook_id"] = str(uuid.UUID(str(arguments["workbook_id"])))
    result["download_url"] = f"{DOWNLOAD_BASE_URL}/{result['workbook_id']}"
    return result


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _tool_read_excel_workbook(arguments: dict[str, Any]) -> dict[str, Any]:
    _require_keys(arguments, {"workbook_id"}, {"include_formulas"})
    include_formulas = arguments.get("include_formulas", True)
    if not isinstance(include_formulas, bool):
        raise ValueError("'include_formulas' must be true or false.")

    resolved = resolve_excel_workbook(arguments["workbook_id"])
    if resolved is None:
        raise ValueError("Generated workbook was not found. Create it first or check workbook_id.")
    workbook_path, file_name = resolved

    formulas_book = load_workbook(workbook_path, data_only=False, read_only=True)
    values_book = load_workbook(workbook_path, data_only=True, read_only=True)
    try:
        sheets: list[dict[str, Any]] = []
        for worksheet in formulas_book.worksheets[:MAX_PREVIEW_SHEETS]:
            value_sheet = values_book[worksheet.title]
            preview_rows: list[list[Any]] = []
            row_limit = min(worksheet.max_row or 0, MAX_PREVIEW_ROWS)
            col_limit = min(worksheet.max_column or 0, MAX_PREVIEW_COLUMNS)
            for row_index in range(1, row_limit + 1):
                row_values: list[Any] = []
                has_content = False
                for col_index in range(1, col_limit + 1):
                    cell = worksheet.cell(row_index, col_index)
                    value = cell.value
                    if isinstance(value, str) and value.startswith("=") and include_formulas:
                        cached = value_sheet.cell(row_index, col_index).value
                        cell_value: Any = {
                            "formula": value,
                            "cached_value": _json_safe(cached),
                        }
                    else:
                        if isinstance(value, str) and value.startswith("="):
                            value = value_sheet.cell(row_index, col_index).value
                        cell_value = _json_safe(value)
                    row_values.append(cell_value)
                    has_content = has_content or cell_value is not None
                if has_content:
                    preview_rows.append(row_values)

            sheets.append({
                "name": worksheet.title,
                "max_row": worksheet.max_row,
                "max_column": worksheet.max_column,
                "preview_rows": preview_rows,
                "preview_limit": {
                    "rows": MAX_PREVIEW_ROWS,
                    "columns": MAX_PREVIEW_COLUMNS,
                },
            })
    finally:
        formulas_book.close()
        values_book.close()

    return {
        "workbook_id": str(uuid.UUID(str(arguments["workbook_id"]))),
        "file_name": file_name,
        "sheet_count": len(sheets),
        "sheets": sheets,
        "note": "Preview is limited to the first 20 rows and 12 columns per sheet. The full workbook is unchanged.",
        "download_url": f"{DOWNLOAD_BASE_URL}/{arguments['workbook_id']}",
    }


EXCEL_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_excel_workbook",
            "description": (
                "Create a professionally formatted Excel workbook using SOLOMON Studio. "
                "Design the workbook as a polished business deliverable: use meaningful sheet names, "
                "clear titles and subtitles, readable column widths, appropriate number formats, "
                "input/formula/total cell roles, filters, frozen headers, useful charts, and a summary "
                "sheet when appropriate. The spec must contain a 'sheets' array. Each sheet needs "
                "name, columns (objects with header and optional width/type/role), and rows (arrays "
                "of cell values). Represent formulas explicitly as {\"formula\": \"=...\", "
                "\"cached_value\": 0}. Use row_role='total' on the first cell object for total rows. "
                "Never invent missing business data; use clearly labelled assumptions where needed. "
                "LAYOUT: every sheet has the title in row 1, the subtitle in row 2 and column headers "
                "in row 4; the first data row is row 5. For totals, prefer the sheet field "
                "totals={\"label\": \"Total\", \"columns\": {\"<header>\": \"sum\"}} "
                "(sum, average, min, max, count): the tool then writes correct formulas itself. "
                "If you write formulas by hand, reference rows using sheet_layouts from the result. "
                "FORMULAS may use common math, statistics, logical, text, date, lookup (VLOOKUP, "
                "INDEX/MATCH, XLOOKUP) and financial functions and refer only to cells in this "
                "workbook; functions that reach the network, files or the system (WEBSERVICE, "
                "HYPERLINK, INDIRECT, INFO, CELL, ...) and references to other workbooks are "
                "rejected. Chart titles and series names are plain text. "
                "The tool chooses the storage path; do not supply a path. After creation, validate the workbook."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_name": {
                        "type": "string",
                        "description": "User-facing .xlsx filename, without any directory path.",
                    },
                    "spec": {
                        "type": "object",
                        "description": (
                            "Workbook specification. Top-level fields: title, subject, author, and sheets. "
                            "Each sheet: name, title, subtitle, columns, rows, autofilter, freeze_rows, "
                            "freeze_cols, totals, validations, conditional_formats, and charts. Each column: "
                            "header, width, type (e.g. currency, percentage, date, number), role "
                            "(e.g. label, input, formula, total). Rows are arrays of scalar values or "
                            "cell objects such as {\"formula\": \"=SUM(B5:B10)\", \"cached_value\": 0}."
                        ),
                    },
                },
                "required": ["file_name", "spec"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_excel_workbook",
            "description": "Read a compact preview of a previously generated SOLOMON Excel workbook, including formulas and cached values. Use it to inspect the book before or after validation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "workbook_id": {"type": "string", "description": "Opaque ID returned by create_excel_workbook."},
                    "include_formulas": {"type": "boolean", "description": "Include formula text and cached values; defaults to true."},
                },
                "required": ["workbook_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "validate_excel_workbook",
            "description": "Validate a previously generated Excel workbook. Recalculate formulas through LibreOffice Calc by default, then inspect workbook integrity, sheet names, formula count, calculated error cells, and formula semantics (aggregates over header rows or non-numeric cells fail). Returns formula_cells with each formula's calculated value: check them against the expected numbers. Run this before claiming the workbook is complete; if status is not 'passed', fix the workbook or tell the user what is wrong.",
            "parameters": {
                "type": "object",
                "properties": {
                    "workbook_id": {"type": "string", "description": "Opaque ID returned by create_excel_workbook."},
                    "expected_sheets": {"type": "array", "items": {"type": "string"}, "maxItems": 25},
                    "minimum_formula_count": {"type": "integer", "minimum": 0, "maximum": 250000},
                    "recalculate": {"type": "boolean", "description": "Defaults to true and explicitly recalculates formulas with LibreOffice."},
                },
                "required": ["workbook_id"],
                "additionalProperties": False,
            },
        },
    },
]


EXCEL_TOOL_FUNCTIONS = {
    "create_excel_workbook": _tool_create_excel_workbook,
    "read_excel_workbook": _tool_read_excel_workbook,
    "validate_excel_workbook": _tool_validate_excel_workbook,
}
