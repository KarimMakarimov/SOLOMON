"""Semantic checks for formulas in generated workbooks.

Structural validation (errors such as #REF!) does not catch formulas that
calculate the wrong thing. These checks find the most common model mistake:
an aggregate (SUM, AVERAGE, ...) over cells that are not the data, such as
title/header rows or empty cells. They also report every formula's value so
the model can compare it with what it expects.
"""

from __future__ import annotations

from typing import Any

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import Token
from openpyxl.utils.cell import get_column_letter, range_boundaries


AGGREGATE_FUNCTIONS = frozenset({
    "SUM", "AVERAGE", "AVERAGEA", "MIN", "MAX", "COUNT", "PRODUCT",
    "SUMPRODUCT", "MEDIAN", "SUBTOTAL", "AGGREGATE",
})
MAX_REPORTED_FORMULAS = 50
MAX_ISSUES = 50
MAX_CELLS_PER_RANGE = 100_000


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _split_reference(reference: str, current_sheet: str) -> tuple[str, str]:
    if "!" not in reference:
        return current_sheet, reference
    sheet, address = reference.rsplit("!", 1)
    if sheet.startswith("'") and sheet.endswith("'"):
        sheet = sheet[1:-1].replace("''", "'")
    return sheet, address


def aggregate_ranges(formula: str, current_sheet: str) -> list[tuple[str, str, str]]:
    """Return (function, sheet, address) for ranges used inside aggregates."""

    try:
        tokens = Tokenizer(formula).items
    except Exception:  # unparsable formulas are reported by LibreOffice instead
        return []

    stack: list[str] = []
    found = []
    for token in tokens:
        if token.subtype == Token.OPEN:
            name = token.value[:-1].upper() if token.type == Token.FUNC else ""
            stack.append(name.split(".")[-1])  # _xlfn.SUM -> SUM
        elif token.subtype == Token.CLOSE:
            if stack:
                stack.pop()
        elif token.type == Token.OPERAND and token.subtype == Token.RANGE:
            enclosing = next((name for name in reversed(stack) if name in AGGREGATE_FUNCTIONS), None)
            if enclosing:
                sheet, address = _split_reference(token.value, current_sheet)
                found.append((enclosing, sheet, address.replace("$", "")))
    return found


def analyse_formulas(
    formula_workbook: Any,
    values_workbook: Any,
    layouts: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Report formula values and detect aggregates over the wrong cells.

    ``layouts`` maps sheet names to the layout returned by the Excel engine
    (1-based ``header_row``, ``first_data_row``, ``last_data_row``).
    """

    layouts = layouts or {}
    formula_cells: list[dict[str, Any]] = []
    issues: list[str] = []
    warnings: list[str] = []
    total_formulas = 0

    for worksheet in formula_workbook.worksheets:
        values_sheet = values_workbook[worksheet.title]
        layout = layouts.get(worksheet.title)

        for row in worksheet.iter_rows():
            for cell in row:
                formula = cell.value
                if not (isinstance(formula, str) and formula.startswith("=")):
                    continue
                total_formulas += 1
                location = f"{worksheet.title}!{cell.coordinate}"
                value = values_sheet[cell.coordinate].value
                if len(formula_cells) < MAX_REPORTED_FORMULAS:
                    formula_cells.append({
                        "cell": location,
                        "formula": formula,
                        "value": _json_value(value),
                    })

                cell_issues = _check_cell(
                    formula, worksheet.title, formula_workbook, values_workbook, layout, layouts
                )
                for reason in cell_issues:
                    if len(issues) < MAX_ISSUES:
                        issues.append(f"{location} {formula}: {reason}")
                for reason in _placement_warnings(formula, worksheet.title, cell.row, cell.column):
                    if len(warnings) < MAX_ISSUES:
                        warnings.append(f"{location} {formula}: {reason}")

    return {
        "formula_cells": formula_cells,
        "formula_cells_truncated": total_formulas > len(formula_cells),
        "issues": issues,
        "warnings": warnings,
    }


def _placement_warnings(formula: str, sheet_name: str, row: int, column: int) -> list[str]:
    """Flag a column total written under a different column (e.g. the label column)."""

    reasons = []
    for function, target_sheet, address in aggregate_ranges(formula, sheet_name):
        if target_sheet != sheet_name or function not in {"SUM", "AVERAGE", "MIN", "MAX"}:
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(address)
        except ValueError:
            continue
        if None in (min_col, min_row, max_col, max_row) or min_col != max_col:
            continue
        if column != min_col and 0 < row - max_row <= 2:
            reasons.append(
                f"{function} of column {get_column_letter(min_col)} is written in column "
                f"{get_column_letter(column)}; a total normally sits under the column it "
                "summarises, with a text label in the first column."
            )
    return reasons


def _check_cell(
    formula: str,
    sheet_name: str,
    formula_workbook: Any,
    values_workbook: Any,
    layout: dict[str, Any] | None,
    layouts: dict[str, dict[str, Any]],
) -> list[str]:
    reasons: list[str] = []
    for function, target_sheet, address in aggregate_ranges(formula, sheet_name):
        if target_sheet not in formula_workbook.sheetnames:
            continue  # external or misspelt sheets surface as #REF! during recalculation
        try:
            min_col, min_row, max_col, max_row = range_boundaries(address)
        except ValueError:
            continue  # named ranges and other non-A1 operands
        if None in (min_col, min_row, max_col, max_row):
            continue  # whole-column/row references are not inspected

        target_layout = layouts.get(target_sheet) if target_sheet != sheet_name else layout
        if target_layout and target_layout.get("first_data_row"):
            first_data = target_layout["first_data_row"]
            if min_row < first_data:
                reasons.append(
                    f"{function} range {address} starts at row {min_row}, which is part of the "
                    f"title/header area; data rows are {first_data}-{target_layout['last_data_row']}."
                )
                continue

        if (max_row - min_row + 1) * (max_col - min_col + 1) > MAX_CELLS_PER_RANGE:
            continue
        values_sheet = values_workbook[target_sheet]
        has_number = any(
            _is_number(values_sheet.cell(row=r, column=c).value)
            for r in range(min_row, max_row + 1)
            for c in range(min_col, max_col + 1)
        )
        if not has_number and function != "COUNT":
            reasons.append(f"{function} range {address} contains no numeric values.")
    return reasons
