"""Pure calculation tools. No side effects."""

from __future__ import annotations

import math
from typing import Any

from tools.spec import RiskLevel, ToolSpec


MAX_ABS_VALUE = 1_000_000_000_000
MAX_AVERAGE_VALUES = 100


def _require_exact_keys(arguments: dict[str, Any], expected: set[str]) -> None:
    actual = set(arguments)
    missing = expected - actual
    unexpected = actual - expected

    if missing:
        raise ValueError(f"Missing required argument(s): {', '.join(sorted(missing))}.")
    if unexpected:
        raise ValueError(f"Unexpected argument(s): {', '.join(sorted(unexpected))}.")


def _finite_number(value: Any, name: str) -> int | float:
    # bool is a subclass of int in Python, but is not a valid numeric argument here.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{name}' must be a number.")
    if not math.isfinite(value):
        raise ValueError(f"'{name}' must be a finite number.")
    if abs(value) > MAX_ABS_VALUE:
        raise ValueError(f"'{name}' is outside the supported range.")
    return value


def calculate_area(arguments: dict[str, Any]) -> dict[str, Any]:
    _require_exact_keys(arguments, {"width", "height"})
    width = _finite_number(arguments["width"], "width")
    height = _finite_number(arguments["height"], "height")

    if width < 0 or height < 0:
        raise ValueError("Width and height cannot be negative.")

    return {
        "area": width * height,
        "unit": "square units",
    }


def calculate_average(arguments: dict[str, Any]) -> dict[str, Any]:
    _require_exact_keys(arguments, {"values"})
    values = arguments["values"]

    if not isinstance(values, list) or not 1 <= len(values) <= MAX_AVERAGE_VALUES:
        raise ValueError("'values' must be a list containing 1 to 100 numbers.")

    numbers = [
        _finite_number(value, f"values[{index}]")
        for index, value in enumerate(values)
    ]
    average = math.fsum(numbers) / len(numbers)

    return {
        "average": average,
        "count": len(numbers),
    }


def celsius_to_fahrenheit(arguments: dict[str, Any]) -> dict[str, Any]:
    _require_exact_keys(arguments, {"celsius"})
    celsius = _finite_number(arguments["celsius"], "celsius")
    fahrenheit = (celsius * 9 / 5) + 32

    return {
        "celsius": celsius,
        "fahrenheit": round(fahrenheit, 6),
    }


CALCULATOR_TOOLS = [
    ToolSpec(
        name="calculate_area",
        description="Calculate the area of a rectangle.",
        input_schema={
            "type": "object",
            "properties": {
                "width": {"type": "number", "description": "Rectangle width."},
                "height": {"type": "number", "description": "Rectangle height."},
            },
            "required": ["width", "height"],
            "additionalProperties": False,
        },
        handler=calculate_area,
        risk_level=RiskLevel.LOW,
        idempotent=True,  # pure calculation
        capability="calculation",
        evidence_fields=frozenset({"area"}),
        permissions=frozenset(),
        timeout_s=5.0,
    ),
    ToolSpec(
        name="calculate_average",
        description="Calculate the arithmetic mean of a list of numbers.",
        input_schema={
            "type": "object",
            "properties": {
                "values": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 1,
                    "maxItems": MAX_AVERAGE_VALUES,
                }
            },
            "required": ["values"],
            "additionalProperties": False,
        },
        handler=calculate_average,
        risk_level=RiskLevel.LOW,
        idempotent=True,  # pure calculation
        capability="calculation",
        evidence_fields=frozenset({"average"}),
        permissions=frozenset(),
        timeout_s=5.0,
    ),
    ToolSpec(
        name="celsius_to_fahrenheit",
        description="Convert a temperature from Celsius to Fahrenheit.",
        input_schema={
            "type": "object",
            "properties": {
                "celsius": {"type": "number", "description": "Temperature in Celsius."}
            },
            "required": ["celsius"],
            "additionalProperties": False,
        },
        handler=celsius_to_fahrenheit,
        risk_level=RiskLevel.LOW,
        idempotent=True,  # pure calculation
        capability="calculation",
        evidence_fields=frozenset({"fahrenheit"}),
        permissions=frozenset(),
        timeout_s=5.0,
    ),
]
