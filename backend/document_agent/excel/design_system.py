"""SOLOMON Studio visual system for generated Excel workbooks.

The design tokens are intentionally centralized so every workbook created by
SOLOMON uses the same visual language. Individual workbook specs can override
column widths and number formats without changing the global theme.
"""

from __future__ import annotations

from typing import Any


PALETTE: dict[str, str] = {
    "navy": "#14213D",
    "navy_light": "#243B5A",
    "teal": "#0F766E",
    "teal_light": "#DDF3EF",
    "gold": "#E9C46A",
    "canvas": "#F4F7FB",
    "white": "#FFFFFF",
    "text": "#243247",
    "muted": "#64748B",
    "border": "#D9E1EC",
    "input_fill": "#EAF2FF",
    "formula_fill": "#E8F5F2",
    "warning_fill": "#FFF4D6",
    "warning_text": "#8A5A00",
    "danger": "#B42318",
    "success": "#147D64",
    "row_alt": "#F7F9FC",
}

FONT_NAME = "Aptos"
TITLE_FONT_NAME = "Aptos Display"

NUMBER_FORMATS: dict[str, str] = {
    "text": "@",
    "currency": '#,##0.00;[Red](#,##0.00);–',
    "currency_0": '#,##0;[Red](#,##0);–',
    "number": '#,##0.00;[Red](#,##0.00);–',
    "number_0": '#,##0;[Red](#,##0);–',
    "percent": '0.0%;[Red](0.0%);–',
    "percent_2": '0.00%;[Red](0.00%);–',
    "integer": '#,##0;[Red](#,##0);–',
    "date": 'dd mmm yyyy',
    "month": 'mmm yyyy',
}


def build_formats(workbook: Any) -> dict[str, Any]:
    """Create reusable XlsxWriter formats for all common cell roles."""
    p = PALETTE
    formats: dict[str, Any] = {}

    formats["title"] = workbook.add_format({
        "font_name": TITLE_FONT_NAME,
        "font_size": 20,
        "bold": True,
        "font_color": p["white"],
        "bg_color": p["navy"],
        "align": "left",
        "valign": "vcenter",
        "indent": 1,
    })
    formats["subtitle"] = workbook.add_format({
        "font_name": FONT_NAME,
        "font_size": 10,
        "font_color": p["muted"],
        "bg_color": p["canvas"],
        "align": "left",
        "valign": "vcenter",
        "indent": 1,
        "text_wrap": True,
    })
    formats["section"] = workbook.add_format({
        "font_name": FONT_NAME,
        "font_size": 11,
        "bold": True,
        "font_color": p["white"],
        "bg_color": p["teal"],
        "align": "left",
        "valign": "vcenter",
        "indent": 1,
    })
    formats["table_header"] = workbook.add_format({
        "font_name": FONT_NAME,
        "font_size": 10,
        "bold": True,
        "font_color": p["white"],
        "bg_color": p["navy_light"],
        "border": 1,
        "border_color": p["navy_light"],
        "align": "center",
        "valign": "vcenter",
        "text_wrap": True,
    })
    formats["note"] = workbook.add_format({
        "font_name": FONT_NAME,
        "font_size": 9,
        "italic": True,
        "font_color": p["muted"],
        "text_wrap": True,
        "valign": "top",
    })
    formats["kpi_label"] = workbook.add_format({
        "font_name": FONT_NAME,
        "font_size": 9,
        "bold": True,
        "font_color": p["muted"],
        "bg_color": p["canvas"],
        "align": "center",
        "valign": "vcenter",
        "border": 1,
        "border_color": p["border"],
    })
    formats["kpi_value"] = workbook.add_format({
        "font_name": TITLE_FONT_NAME,
        "font_size": 18,
        "bold": True,
        "font_color": p["navy"],
        "bg_color": p["white"],
        "align": "center",
        "valign": "vcenter",
        "border": 1,
        "border_color": p["border"],
    })
    formats["warning"] = workbook.add_format({
        "font_name": FONT_NAME,
        "font_size": 9,
        "font_color": p["warning_text"],
        "bg_color": p["warning_fill"],
        "text_wrap": True,
        "valign": "top",
    })

    base_roles: dict[str, dict[str, Any]] = {
        "body": {"font_color": p["text"], "bg_color": p["white"]},
        "body_alt": {"font_color": p["text"], "bg_color": p["row_alt"]},
        "input": {"font_color": p["navy"], "bg_color": p["input_fill"]},
        "formula": {"font_color": p["teal"], "bg_color": p["formula_fill"]},
        "total": {"font_color": p["white"], "bg_color": p["navy"], "bold": True},
        "label": {"font_color": p["text"], "bg_color": p["canvas"], "bold": True},
    }

    for role, role_props in base_roles.items():
        for value_type, number_format in NUMBER_FORMATS.items():
            props = {
                "font_name": FONT_NAME,
                "font_size": 10,
                "valign": "vcenter",
                "border": 1,
                "border_color": p["border"],
                **role_props,
                "num_format": number_format,
            }
            if value_type == "text":
                props["text_wrap"] = True
            formats[f"{role}_{value_type}"] = workbook.add_format(props)

    return formats


def resolve_format(
    formats: dict[str, Any],
    column: dict[str, Any],
    cell: dict[str, Any] | None = None,
    alternate_row: bool = False,
    workbook: Any | None = None,
) -> Any:
    """Choose a format from a column definition and optional cell override."""
    cell = cell or {}
    explicit = cell.get("style")
    if explicit and explicit in formats:
        return formats[explicit]

    value_type = str(cell.get("type", column.get("type", "text"))).lower()
    role = str(cell.get("role", column.get("role", "body"))).lower()
    if role == "body" and alternate_row:
        role = "body_alt"

    format_key = f"{role}_{value_type}"
    if format_key not in formats:
        format_key = "body_text"

    custom_number_format = cell.get("number_format", column.get("number_format"))
    if custom_number_format and workbook is not None:
        base_roles: dict[str, dict[str, Any]] = {
            "body": {"font_color": PALETTE["text"], "bg_color": PALETTE["white"]},
            "body_alt": {"font_color": PALETTE["text"], "bg_color": PALETTE["row_alt"]},
            "input": {"font_color": PALETTE["navy"], "bg_color": PALETTE["input_fill"]},
            "formula": {"font_color": PALETTE["teal"], "bg_color": PALETTE["formula_fill"]},
            "total": {"font_color": PALETTE["white"], "bg_color": PALETTE["navy"], "bold": True},
            "label": {"font_color": PALETTE["text"], "bg_color": PALETTE["canvas"], "bold": True},
        }
        props = {
            "font_name": FONT_NAME,
            "font_size": 10,
            "valign": "vcenter",
            "border": 1,
            "border_color": PALETTE["border"],
            **base_roles.get(role, base_roles["body"]),
            "num_format": custom_number_format,
        }
        if value_type == "text":
            props["text_wrap"] = True
        return workbook.add_format(props)

    return formats[format_key]
