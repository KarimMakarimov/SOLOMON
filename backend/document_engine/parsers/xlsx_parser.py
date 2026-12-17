from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from document_engine.models import ParsedDocument, ParsedPage


DEFAULT_MAX_ROWS = 2000
DEFAULT_MAX_COLUMNS = 50
DEFAULT_MAX_CELLS = 100_000


def _format_value(value: Any) -> str:
    """Convert an Excel cell value into readable Markdown text."""

    if value is None:
        return ""

    if isinstance(value, (datetime, date, time)):
        return value.isoformat()

    if isinstance(value, timedelta):
        return str(value)

    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"

    if isinstance(value, float):
        return format(value, ".15g")

    text = str(value)

    return (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", "\n")
        .replace("\n", "<br>")
    )


def _cell_markdown(
    formula_cell: Any,
    value_cell: Any,
) -> str:
    """Preserve formulas and include cached values when available."""

    value = formula_cell.value

    if formula_cell.data_type == "f":
        formula = _format_value(value)

        cached_value = value_cell.value

        if cached_value is not None:
            return (
                f"`{formula}`"
                f" → {_format_value(cached_value)}"
            )

        return f"`{formula}`"

    text = _format_value(value)

    if formula_cell.hyperlink and text:
        target = formula_cell.hyperlink.target

        if target:
            return f"[{text}]({target})"

    return text


def _sheet_to_markdown(
    formula_sheet: Any,
    value_sheet: Any,
    max_rows: int,
    max_columns: int,
    max_cells: int,
) -> tuple[str, dict, list[str]]:
    """Convert one worksheet to a Markdown table."""

    warnings = []

    actual_max_row = formula_sheet.max_row or 0
    actual_max_column = formula_sheet.max_column or 0

    row_limit = min(actual_max_row, max_rows)
    column_limit = min(actual_max_column, max_columns)

    if row_limit * column_limit > max_cells:
        row_limit = max(1, max_cells // max(1, column_limit))

    truncated = (
        actual_max_row > row_limit
        or actual_max_column > column_limit
    )

    if truncated:
        warnings.append(
            f"Sheet '{formula_sheet.title}' was truncated. "
            f"Processed at most {row_limit} rows and "
            f"{column_limit} columns."
        )

    headers = [
        "Row",
        *[
            get_column_letter(column)
            for column in range(1, column_limit + 1)
        ],
    ]

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]

    formula_count = 0
    nonempty_rows = 0

    for row_number in range(1, row_limit + 1):
        cells = []

        for column_number in range(1, column_limit + 1):
            formula_cell = formula_sheet.cell(
                row=row_number,
                column=column_number,
            )

            value_cell = value_sheet.cell(
                row=row_number,
                column=column_number,
            )

            if formula_cell.data_type == "f":
                formula_count += 1

            cells.append(
                _cell_markdown(formula_cell, value_cell)
            )

        # Skip completely empty rows but retain original row numbers.
        if not any(cells):
            continue

        nonempty_rows += 1

        lines.append(
            "| " + " | ".join(
                [str(row_number), *cells]
            ) + " |"
        )

    if nonempty_rows == 0:
        lines.append(
            "| 1 | _No populated cells found._ |"
        )

    merged_ranges = [
        str(merged_range)
        for merged_range in formula_sheet.merged_cells.ranges
    ]

    tables = [
        {
            "name": table.name,
            "reference": table.ref,
        }
        for table in formula_sheet.tables.values()
    ]

    metadata = {
        "sheet_name": formula_sheet.title,
        "state": formula_sheet.sheet_state,
        "max_row": actual_max_row,
        "max_column": actual_max_column,
        "processed_rows": row_limit,
        "processed_columns": column_limit,
        "nonempty_rows": nonempty_rows,
        "formula_count": formula_count,
        "merged_ranges": merged_ranges,
        "tables": tables,
        "truncated": truncated,
    }

    return "\n".join(lines), metadata, warnings


def parse_xlsx(
    xlsx_path: str | Path,
    assets_dir: str | Path,
    max_rows: int = DEFAULT_MAX_ROWS,
    max_columns: int = DEFAULT_MAX_COLUMNS,
    max_cells: int = DEFAULT_MAX_CELLS,
) -> ParsedDocument:
    """Extract an XLSX workbook into sheet-level Markdown."""

    source = Path(xlsx_path)

    if not source.exists() or not source.is_file():
        raise FileNotFoundError("XLSX file not found.")

    if source.suffix.lower() != ".xlsx":
        raise ValueError("Only XLSX files are supported.")

    if source.stat().st_size == 0:
        raise ValueError("The XLSX file is empty.")

    if min(max_rows, max_columns, max_cells) <= 0:
        raise ValueError("Processing limits must be positive.")

    # XLSX is an OOXML ZIP package.
    try:
        with ZipFile(source) as archive:
            names = set(archive.namelist())

            if "xl/workbook.xml" not in names:
                raise ValueError(
                    "The file is not a valid XLSX workbook."
                )

    except BadZipFile as exc:
        raise ValueError(
            "The XLSX file is not a valid ZIP package."
        ) from exc

    assets = Path(assets_dir)
    assets.mkdir(parents=True, exist_ok=True)

    try:
        formula_workbook = load_workbook(
            source,
            data_only=False,
            read_only=False,
            keep_links=False,
        )

        value_workbook = load_workbook(
            source,
            data_only=True,
            read_only=False,
            keep_links=False,
        )

    except Exception as exc:
        raise ValueError(
            f"Unable to open XLSX workbook: {exc}"
        ) from exc

    warnings = []
    parsed_sheets = []
    total_formulas = 0
    total_tables = 0
    total_images = 0
    total_charts = 0

    try:
        for formula_sheet in formula_workbook.worksheets:
            value_sheet = value_workbook[formula_sheet.title]

            markdown, sheet_metadata, sheet_warnings = (
                _sheet_to_markdown(
                    formula_sheet=formula_sheet,
                    value_sheet=value_sheet,
                    max_rows=max_rows,
                    max_columns=max_columns,
                    max_cells=max_cells,
                )
            )

            warnings.extend(sheet_warnings)

            if formula_sheet.sheet_state != "visible":
                warnings.append(
                    f"Sheet '{formula_sheet.title}' is "
                    f"{formula_sheet.sheet_state}."
                )

            image_count = len(
                getattr(formula_sheet, "_images", [])
            )

            chart_count = len(
                getattr(formula_sheet, "_charts", [])
            )

            if image_count:
                warnings.append(
                    f"Sheet '{formula_sheet.title}' contains "
                    f"{image_count} image(s). Their contents "
                    "were not extracted."
                )

            if chart_count:
                warnings.append(
                    f"Sheet '{formula_sheet.title}' contains "
                    f"{chart_count} chart(s). Their data "
                    "was not extracted."
                )

            sheet_metadata["image_count"] = image_count
            sheet_metadata["chart_count"] = chart_count

            total_formulas += sheet_metadata["formula_count"]
            total_tables += len(sheet_metadata["tables"])
            total_images += image_count
            total_charts += chart_count

            parsed_sheets.append(
                ParsedPage(
                    page_number=None,
                    markdown=markdown,
                    text_char_count=len(markdown),
                    metadata=sheet_metadata,
                    source_type="sheet",
                    source_label=formula_sheet.title,
                )
            )

        properties = formula_workbook.properties

        metadata = {
            "title": properties.title,
            "creator": properties.creator,
            "subject": properties.subject,
            "description": properties.description,
            "sheet_count": len(formula_workbook.worksheets),
            "formula_count": total_formulas,
            "table_count": total_tables,
            "image_count": total_images,
            "chart_count": total_charts,
            "sheet_names": formula_workbook.sheetnames,
        }

        return ParsedDocument(
            page_count=0,
            metadata=metadata,
            pages=parsed_sheets,
            warnings=warnings,
            parser_version="openpyxl 3.1.5",
            source_format="xlsx",
        )

    finally:
        formula_workbook.close()
        value_workbook.close()
