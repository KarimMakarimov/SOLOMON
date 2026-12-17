
"""Create polished .xlsx workbooks from structured, model-friendly specs."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any
import re

import xlsxwriter
from xlsxwriter.utility import xl_col_to_name

from .design_system import build_formats, resolve_format
from .formula_policy import FormulaPolicyError, check_formula

MAX_SHEETS = 25
MAX_COLUMNS = 100
MAX_ROWS_PER_SHEET = 50_000
_FORBIDDEN_SHEET_CHARS = re.compile(r"[\\/*?:\[\]]")

# Fixed sheet layout produced by _add_sheet (Excel 1-based row numbers).
TITLE_ROW = 1
SUBTITLE_ROW = 2
HEADER_ROW = 4
FIRST_DATA_ROW = 5

# Sheet fields that a model sometimes writes as text rows ("autofilter:true").
_SHEET_FIELD_AS_ROW = re.compile(
    r'^\s*"?(autofilter|freeze_rows|freeze_cols|freeze_first_column|totals|validations|'
    r'conditional_formats|charts|row_role|columns|rows|body_row_height)"?\s*:',
)

TOTAL_FUNCTIONS = {
    "sum": "SUM",
    "average": "AVERAGE",
    "min": "MIN",
    "max": "MAX",
    "count": "COUNT",
}


def _validate_sheet_name(name: str) -> None:
    if not name or len(name) > 31 or _FORBIDDEN_SHEET_CHARS.search(name):
        raise ValueError(
            f"Invalid Excel sheet name {name!r}. Use 1–31 characters and avoid \\ / * ? : [ ]."
        )


def _safe_write_cell(
    worksheet: Any,
    row_index: int,
    col_index: int,
    value: Any,
    cell_format: Any,
    cell_spec: dict[str, Any] | None = None,
    workbook: Any | None = None,
) -> None:
    """Write data safely; formulas must be explicitly represented as objects."""
    cell_spec = cell_spec or {}

    if isinstance(value, dict):
        if "formula" not in value and "value" not in value:
            # Writing str(dict) would put raw JSON into the sheet.
            keys = ", ".join(sorted(str(key) for key in value)) or "none"
            raise ValueError(
                f"Cell object at row {row_index + 1}, column {col_index + 1} needs a "
                f"'value' or 'formula' key (got keys: {keys})."
            )
        cell_spec = {**cell_spec, **value}
        value = cell_spec.get("value")

    formula = cell_spec.get("formula")

    if formula is not None:
        if not isinstance(formula, str) or not formula.strip():
            raise ValueError(
                f"Invalid formula at row {row_index + 1}, column {col_index + 1}."
            )

        formula = formula.strip()

        # Automatically add '=' if the model omitted it.
        if not formula.startswith("="):
            formula = "=" + formula

        if len(formula) > 8192:
            raise ValueError("Excel formula exceeds the 8,192-character limit.")

        # Functions and references are allowlisted (roadmap 3.7, TD-10).
        check_formula(
            formula,
            f"{worksheet.get_name()}!{xl_col_to_name(col_index)}{row_index + 1}",
        )

        cached_value = cell_spec.get("cached_value", 0)
        worksheet.write_formula(
            row_index,
            col_index,
            formula,
            cell_format,
            cached_value,
        )
        return

    if value is None:
        worksheet.write_blank(row_index, col_index, None, cell_format)
    elif isinstance(value, bool):
        worksheet.write_boolean(row_index, col_index, value, cell_format)
    elif isinstance(value, (int, float)):
        worksheet.write_number(row_index, col_index, value, cell_format)
    elif isinstance(value, (datetime, date)):
        worksheet.write_datetime(row_index, col_index, value, cell_format)
    elif isinstance(value, str):
        # Prevent untrusted text beginning with '=' from becoming a formula.
        worksheet.write_string(row_index, col_index, value, cell_format)
    else:
        worksheet.write_string(
            row_index,
            col_index,
            str(value),
            cell_format,
        )


def _normalize_chart_type(requested_type: str) -> tuple[str, str | None]:
    """Convert common chart names into XlsxWriter chart types and subtypes."""

    chart_type = str(requested_type).lower().strip()
    chart_type = chart_type.replace("-", "_").replace(" ", "_")

    aliases = {
        "column": ("column", None),
        "clustered_column": ("column", None),
        "column_clustered": ("column", None),
        "stacked_column": ("column", "stacked"),
        "column_stacked": ("column", "stacked"),
        "percent_stacked_column": ("column", "percent_stacked"),
        "100_stacked_column": ("column", "percent_stacked"),

        "bar": ("bar", None),
        "clustered_bar": ("bar", None),
        "bar_clustered": ("bar", None),
        "stacked_bar": ("bar", "stacked"),
        "bar_stacked": ("bar", "stacked"),
        "percent_stacked_bar": ("bar", "percent_stacked"),
        "100_stacked_bar": ("bar", "percent_stacked"),

        "line": ("line", None),
        "pie": ("pie", None),
        "area": ("area", None),
    }

    if chart_type not in aliases:
        supported = ", ".join(sorted(aliases))
        raise ValueError(
            f"Unsupported chart type: {chart_type}. "
            f"Supported types: {supported}"
        )

    return aliases[chart_type]


def _plain_chart_text(value: Any, what: str) -> str:
    """Chart titles and series names are text; xlsxwriter would treat '=...' as a formula."""

    text = str(value)
    if text.lstrip().startswith("="):
        raise FormulaPolicyError(
            f"Chart {what} {text[:100]!r} must be plain text; formulas are not allowed there."
        )
    return text


def _write_chart(
    workbook: Any,
    worksheet: Any,
    chart_spec: dict[str, Any],
    sheet_name: str,
) -> None:
    requested_type = chart_spec.get("type", "column")
    chart_type, chart_subtype = _normalize_chart_type(requested_type)

    chart_options = {"type": chart_type}

    if chart_subtype is not None:
        chart_options["subtype"] = chart_subtype

    chart = workbook.add_chart(chart_options)

    chart.set_title({
        "name": _plain_chart_text(chart_spec.get("title", "Chart"), "title")
    })

    chart.set_style(10)
    chart.set_legend({"position": "bottom"})

    categories = chart_spec.get("categories", {})

    if categories:
        category_range = [
            sheet_name,
            int(categories.get("first_row", 4)),
            int(categories["column"]),
            int(categories.get("last_row", 4)),
            int(categories["column"]),
        ]
    else:
        category_range = None

    series_list = chart_spec.get("series", [])

    if not isinstance(series_list, list):
        raise ValueError("Chart 'series' must be a list.")

    for series in series_list:
        if not isinstance(series, dict):
            raise ValueError("Every chart series must be an object.")

        first_row = int(
            series.get("first_row", categories.get("first_row", 4))
        )

        last_row = int(
            series.get("last_row", categories.get("last_row", first_row))
        )

        column = int(series["column"])

        if first_row < 0 or last_row < first_row or column < 0:
            raise ValueError("Invalid chart series cell range.")

        series_options: dict[str, Any] = {
            "name": _plain_chart_text(
                series.get("name", f"Series {column + 1}"), "series name"
            ),
            "values": [
                sheet_name,
                first_row,
                column,
                last_row,
                column,
            ],
        }

        if category_range:
            series_options["categories"] = category_range

        chart.add_series(series_options)

    if chart_type != "pie":
        chart.set_y_axis({
            "major_gridlines": {
                "visible": True,
                "line": {"color": "#E5EAF1"},
            }
        })

        chart.set_x_axis({"label_position": "low"})

    chart.set_size({
        "width": int(chart_spec.get("width", 640)),
        "height": int(chart_spec.get("height", 360)),
    })

    worksheet.insert_chart(
        str(chart_spec.get("position", "H4")),
        chart,
        {"x_offset": 8, "y_offset": 4},
    )


def _add_sheet(
    workbook: Any,
    formats: dict[str, Any],
    sheet_spec: dict[str, Any],
) -> dict[str, Any]:
    """Write one sheet and return its layout (Excel 1-based rows)."""

    # Models often send null for optional fields; null means "not provided".
    sheet_spec = _drop_nulls(sheet_spec)
    name = str(sheet_spec.get("name", "Sheet"))
    _validate_sheet_name(name)

    columns = sheet_spec.get("columns", [])
    rows = sheet_spec.get("rows", [])

    if not isinstance(columns, list) or not columns:
        raise ValueError(
            f"Sheet {name!r} must define a non-empty 'columns' list."
        )

    if len(columns) > MAX_COLUMNS:
        raise ValueError(
            f"Sheet {name!r} exceeds the {MAX_COLUMNS}-column limit."
        )

    if not isinstance(rows, list) or len(rows) > MAX_ROWS_PER_SHEET:
        raise ValueError(
            f"Sheet {name!r} has invalid rows or exceeds "
            f"{MAX_ROWS_PER_SHEET} rows."
        )

    # Normalize scalar rows into single-cell rows.
    # This makes the engine tolerant of imperfect model output.
    rows = [
        row_values if isinstance(row_values, list) else [row_values]
        for row_values in rows
    ]

    for row_number, row_values in enumerate(rows, start=1):
        filled = [cell for cell in row_values if cell not in (None, "")]
        if (
            len(filled) == 1
            and isinstance(filled[0], str)
            and _SHEET_FIELD_AS_ROW.match(filled[0])
        ):
            raise ValueError(
                f"Row {row_number} in sheet {name!r} looks like a sheet setting "
                f"({filled[0][:60]!r}); set it as a field of the sheet object, not as a row."
            )

    # Determine the widest row in the sheet.
    widest_row = max(
        (len(row_values) for row_values in rows),
        default=0,
    )

    if widest_row > MAX_COLUMNS:
        raise ValueError(
            f"Sheet {name!r} contains a row exceeding "
            f"the {MAX_COLUMNS}-column limit."
        )

    # Work on a copy so the original spec is not modified.
    columns = list(columns)

    # Automatically add default columns when a row is wider
    # than the declared column definitions.
    while len(columns) < widest_row:
        column_number = len(columns) + 1
        columns.append({
            "header": f"Additional {column_number}",
            "width": 16,
        })

    worksheet = workbook.add_worksheet(name)

    worksheet.hide_gridlines(2)
    worksheet.set_zoom(90)
    worksheet.set_tab_color("#0F766E")
    worksheet.set_landscape()
    worksheet.fit_to_pages(1, 0)
    worksheet.set_margins(0.3, 0.3, 0.55, 0.55)
    worksheet.set_header("&LSOLOMON Studio&CConfidential&RPage &P of &N")
    worksheet.set_footer("&LGenerated by SOLOMON&R&D")

    last_col = len(columns) - 1

    title = str(sheet_spec.get("title", name))
    subtitle = str(
        sheet_spec.get("subtitle", "Generated by SOLOMON Studio")
    )

    worksheet.merge_range(
        0, 0, 0, last_col, title, formats["title"]
    )

    worksheet.set_row(0, 34)

    worksheet.merge_range(
        1, 0, 1, last_col, subtitle, formats["subtitle"]
    )

    worksheet.set_row(1, 23)
    worksheet.set_row(2, 8)

    header_row = 3

    for col_index, column in enumerate(columns):
        if not isinstance(column, dict) or "header" not in column:
            raise ValueError(
                f"Every column in sheet {name!r} must be "
                "an object with a 'header'."
            )

        width = float(column.get("width", 16))
        width = min(max(width, 10), 48)

        worksheet.set_column(col_index, col_index, width)

        worksheet.write_string(
            header_row,
            col_index,
            str(column["header"]),
            formats["table_header"],
        )

    worksheet.set_row(header_row, 32)

    for row_offset, row_values in enumerate(rows):
        if not isinstance(row_values, list):
            raise ValueError(
                f"Row {row_offset + 1} in sheet {name!r} must be a list."
            )

        row_index = header_row + 1 + row_offset

        row_role = "body"

        if row_values and isinstance(row_values[0], dict):
            row_role = str(
                row_values[0].get("row_role", "body")
            )

        worksheet.set_row(
            row_index,
            float(sheet_spec.get("body_row_height", 21)),
        )

        for col_index in range(len(columns)):
            column = columns[col_index]

            value = (
                row_values[col_index]
                if col_index < len(row_values)
                else None
            )

            cell_spec = value if isinstance(value, dict) else {}

            if row_role == "total" and "role" not in cell_spec:
                cell_spec = {**cell_spec, "role": "total"}

            cell_format = resolve_format(
                formats,
                column,
                cell_spec,
                alternate_row=(
                    row_offset % 2 == 1 and row_role == "body"
                ),
                workbook=workbook,
            )

            _safe_write_cell(
                worksheet,
                row_index,
                col_index,
                value,
                cell_format,
                cell_spec,
                workbook,
            )

    last_data_row = header_row + len(rows)

    totals_row_number = _write_totals_row(
        worksheet,
        workbook,
        formats,
        sheet_spec,
        columns,
        rows,
        header_row,
        name,
    )

    if sheet_spec.get("autofilter", True) and rows:
        worksheet.autofilter(
            header_row,
            0,
            last_data_row,
            last_col,
        )

    freeze_rows = int(
        sheet_spec.get("freeze_rows", header_row + 1)
    )

    freeze_cols = int(sheet_spec.get("freeze_cols", 0))

    worksheet.freeze_panes(freeze_rows, freeze_cols)

    for validation in sheet_spec.get("validations", []):
        col = int(validation["column"])

        first_row = int(
            validation.get("first_row", header_row + 1)
        )

        last_row = int(
            validation.get(
                "last_row",
                max(last_data_row, first_row),
            )
        )

        source = validation.get("source")

        if not isinstance(source, list) or not source:
            raise ValueError(
                "Dropdown validation 'source' must be a non-empty list."
            )

        worksheet.data_validation(
            first_row,
            col,
            last_row,
            col,
            {
                "validate": "list",
                "source": [str(item) for item in source],
                "input_title": str(
                    validation.get("input_title", "Select a value")
                ),
                "input_message": str(
                    validation.get(
                        "input_message",
                        "Choose an option from the list.",
                    )
                ),
                "error_title": "Invalid entry",
                "error_message": (
                    "Please select a value from the dropdown list."
                ),
            },
        )

    for rule in sheet_spec.get("conditional_formats", []):
        first_row = int(
            rule.get("first_row", header_row + 1)
        )

        last_row = int(
            rule.get(
                "last_row",
                max(last_data_row, first_row),
            )
        )

        col = int(rule["column"])
        kind = str(rule.get("type", "3_color_scale"))

        if kind == "3_color_scale":
            worksheet.conditional_format(
                first_row,
                col,
                last_row,
                col,
                {
                    "type": "3_color_scale",
                    "min_color": "#FCE8E6",
                    "mid_color": "#FFF4D6",
                    "max_color": "#DDF3EF",
                },
            )

        elif kind == "data_bar":
            worksheet.conditional_format(
                first_row,
                col,
                last_row,
                col,
                {
                    "type": "data_bar",
                    "bar_color": "#0F766E",
                    "bar_solid": True,
                },
            )

    for chart_spec in sheet_spec.get("charts", []):
        _write_chart(
            workbook,
            worksheet,
            chart_spec,
            name,
        )

    if sheet_spec.get("freeze_first_column", False):
        worksheet.freeze_panes(freeze_rows, 1)

    return {
        "sheet": name,
        "title_row": TITLE_ROW,
        "subtitle_row": SUBTITLE_ROW,
        "header_row": header_row + 1,
        "first_data_row": header_row + 2 if rows else None,
        "last_data_row": last_data_row + 1 if rows else None,
        "totals_row": totals_row_number,
        "columns": [
            {"letter": xl_col_to_name(index), "header": str(column["header"])}
            for index, column in enumerate(columns)
        ],
    }


def _drop_nulls(spec: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in spec.items() if value is not None}


def _numeric_constant(value: Any) -> float | None:
    """Return a plain number written by the spec, or None for anything else."""

    if isinstance(value, dict):
        if "formula" in value:
            return None
        value = value.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _write_totals_row(
    worksheet: Any,
    workbook: Any,
    formats: dict[str, Any],
    sheet_spec: dict[str, Any],
    columns: list[dict[str, Any]],
    rows: list[list[Any]],
    header_row: int,
    sheet_name: str,
) -> int | None:
    """Append an engine-generated totals row; return its 1-based row number.

    Spec: ``"totals": {"label": "Total", "columns": {"Cost": "sum"}}``.
    Columns are referenced by header text or column letter. The engine
    writes formulas over exactly the data rows, so the ranges are always
    correct regardless of the title/header layout.
    """

    totals = sheet_spec.get("totals")
    if totals is None:
        return None
    if not isinstance(totals, dict):
        raise ValueError(f"Sheet {sheet_name!r}: 'totals' must be an object.")
    if not rows:
        raise ValueError(f"Sheet {sheet_name!r}: 'totals' needs at least one data row.")
    if any(
        row and isinstance(row[0], dict) and row[0].get("row_role") == "total"
        for row in rows
    ):
        raise ValueError(
            f"Sheet {sheet_name!r}: use either 'totals' or a manual row_role='total' row, not both."
        )

    requested = totals.get("columns")
    if not isinstance(requested, dict) or not requested:
        raise ValueError(
            f"Sheet {sheet_name!r}: 'totals.columns' must map column headers to "
            f"one of {sorted(TOTAL_FUNCTIONS)}."
        )

    by_header = {str(column["header"]): index for index, column in enumerate(columns)}
    by_letter = {xl_col_to_name(index): index for index in range(len(columns))}

    aggregates: dict[int, str] = {}
    for key, function in requested.items():
        index = by_header.get(str(key), by_letter.get(str(key).upper()))
        if index is None:
            raise ValueError(
                f"Sheet {sheet_name!r}: totals column {key!r} does not match any header "
                f"({', '.join(by_header)})."
            )
        function_name = TOTAL_FUNCTIONS.get(str(function).lower())
        if function_name is None:
            raise ValueError(
                f"Sheet {sheet_name!r}: unsupported totals function {function!r}; "
                f"use one of {sorted(TOTAL_FUNCTIONS)}."
            )
        aggregates[index] = function_name

    first_row = header_row + 2  # 1-based first data row
    last_row = header_row + 1 + len(rows)  # 1-based last data row
    row_index = header_row + 1 + len(rows)  # 0-based totals row
    worksheet.set_row(row_index, float(sheet_spec.get("body_row_height", 21)))

    label = str(totals.get("label", "Total"))
    for col_index, column in enumerate(columns):
        cell_format = resolve_format(
            formats, column, {"role": "total"}, alternate_row=False, workbook=workbook
        )
        function_name = aggregates.get(col_index)

        if function_name is None:
            text = label if col_index == 0 else None
            if text is None:
                worksheet.write_blank(row_index, col_index, None, cell_format)
            else:
                worksheet.write_string(row_index, col_index, text, cell_format)
            continue

        letter = xl_col_to_name(col_index)
        numbers = [
            number
            for row in rows
            if col_index < len(row)
            for number in [_numeric_constant(row[col_index])]
            if number is not None
        ]
        cached: float | int = 0
        if numbers:
            if function_name == "SUM":
                cached = sum(numbers)
            elif function_name == "AVERAGE":
                cached = sum(numbers) / len(numbers)
            elif function_name == "MIN":
                cached = min(numbers)
            elif function_name == "MAX":
                cached = max(numbers)
        if function_name == "COUNT":
            cached = len(numbers)

        worksheet.write_formula(
            row_index,
            col_index,
            f"={function_name}({letter}{first_row}:{letter}{last_row})",
            cell_format,
            cached,
        )

    return row_index + 1


def create_workbook_from_spec(
    spec: dict[str, Any],
    output_path: str | Path,
) -> dict[str, Any]:
    """Create a formatted Excel workbook from a validated JSON-like spec.

    Minimal example::

        spec = {
            "title": "Operating Plan",
            "sheets": [{
                "name": "Inputs",
                "columns": [
                    {"header": "Parameter", "width": 28, "role": "label"},
                    {"header": "Value", "width": 18, "type": "currency", "role": "input"},
                ],
                "rows": [
                    ["Monthly revenue", 12500],
                    ["Monthly costs", 8400],
                ],
            }],
        }
    """

    if not isinstance(spec, dict):
        raise TypeError("Workbook spec must be a dictionary.")
    spec = _drop_nulls(spec)

    sheets = spec.get("sheets")

    if not isinstance(sheets, list) or not sheets:
        raise ValueError(
            "Workbook spec must contain at least one sheet."
        )

    if len(sheets) > MAX_SHEETS:
        raise ValueError(
            f"Workbook exceeds the {MAX_SHEETS}-sheet limit."
        )

    target = Path(output_path).expanduser().resolve()

    if target.suffix.lower() != ".xlsx":
        raise ValueError("Output filename must end with .xlsx.")

    target.parent.mkdir(parents=True, exist_ok=True)

    workbook = xlsxwriter.Workbook(
        str(target),
        {
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "strings_to_numbers": False,
        },
    )

    workbook.set_properties({
        "title": str(spec.get("title", "SOLOMON Workbook")),
        "subject": str(spec.get("subject", "Generated by SOLOMON")),
        "author": str(spec.get("author", "SOLOMON")),
        "company": "SOLOMON Studio",
        "comments": "Created with the SOLOMON Excel Engine.",
    })

    workbook.set_calc_mode("auto")

    formats = build_formats(workbook)

    layouts = []
    try:
        for sheet_spec in sheets:
            if not isinstance(sheet_spec, dict):
                raise ValueError("Every sheet must be an object.")
            layouts.append(_add_sheet(workbook, formats, sheet_spec))
    finally:
        workbook.close()

    return {
        "status": "created",
        "path": str(target),
        "filename": target.name,
        "size_bytes": target.stat().st_size,
        "sheet_names": [
            str(sheet["name"]) for sheet in sheets
        ],
        "design_system": "SOLOMON Studio",
        "sheet_layouts": layouts,
    }
