
"""Create polished .xlsx workbooks from structured, model-friendly specs."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any
import re

import xlsxwriter

from .design_system import build_formats, resolve_format

MAX_SHEETS = 25
MAX_COLUMNS = 100
MAX_ROWS_PER_SHEET = 50_000
_FORBIDDEN_SHEET_CHARS = re.compile(r"[\\/*?:\[\]]")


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

    if isinstance(value, dict) and ("formula" in value or "value" in value):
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
        "name": str(chart_spec.get("title", "Chart"))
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
            "name": str(series.get("name", f"Series {column + 1}")),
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
) -> None:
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
    worksheet.set_header("&LJARVIS Studio&CConfidential&RPage &P of &N")
    worksheet.set_footer("&LGenerated by JARVIS&R&D")

    last_col = len(columns) - 1

    title = str(sheet_spec.get("title", name))
    subtitle = str(
        sheet_spec.get("subtitle", "Generated by JARVIS Studio")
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
        "title": str(spec.get("title", "JARVIS Workbook")),
        "subject": str(spec.get("subject", "Generated by JARVIS")),
        "author": str(spec.get("author", "JARVIS")),
        "company": "JARVIS Studio",
        "comments": "Created with the JARVIS Excel Engine.",
    })

    workbook.set_calc_mode("auto")

    formats = build_formats(workbook)

    try:
        for sheet_spec in sheets:
            _add_sheet(workbook, formats, sheet_spec)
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
        "design_system": "JARVIS Studio",
    }
