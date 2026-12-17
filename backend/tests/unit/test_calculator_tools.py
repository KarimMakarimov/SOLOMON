import math

import pytest

from tools.builtin.calculators import (
    calculate_area,
    calculate_average,
    celsius_to_fahrenheit,
)


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------- handlers


class TestCalculateArea:
    def test_valid(self):
        assert calculate_area({"width": 3, "height": 4.5}) == {
            "area": 13.5,
            "unit": "square units",
        }

    def test_zero_is_allowed(self):
        assert calculate_area({"width": 0, "height": 7})["area"] == 0

    def test_upper_boundary(self):
        assert calculate_area({"width": 1e12, "height": 1})["area"] == 1e12

    @pytest.mark.parametrize("width", [-1, -0.0001])
    def test_negative_rejected(self, width):
        with pytest.raises(ValueError, match="cannot be negative"):
            calculate_area({"width": width, "height": 2})

    @pytest.mark.parametrize("value", [True, "3", None, [1], math.nan, math.inf])
    def test_non_numeric_or_non_finite_rejected(self, value):
        with pytest.raises(ValueError):
            calculate_area({"width": value, "height": 2})

    def test_out_of_range_rejected(self):
        with pytest.raises(ValueError, match="outside the supported range"):
            calculate_area({"width": 1e12 + 1, "height": 1})

    def test_missing_and_unexpected_keys(self):
        with pytest.raises(ValueError, match="Missing required argument"):
            calculate_area({"width": 1})
        with pytest.raises(ValueError, match="Unexpected argument"):
            calculate_area({"width": 1, "height": 1, "depth": 1})


class TestCalculateAverage:
    def test_valid(self):
        assert calculate_average({"values": [1, 2, 3, 4]}) == {"average": 2.5, "count": 4}

    def test_precision_uses_fsum(self):
        assert calculate_average({"values": [0.1] * 10})["average"] == pytest.approx(0.1, abs=0)

    def test_single_value(self):
        assert calculate_average({"values": [7]}) == {"average": 7, "count": 1}

    def test_hundred_values_allowed(self):
        assert calculate_average({"values": [1] * 100})["count"] == 100

    @pytest.mark.parametrize("values", [[], [1] * 101, "1,2,3", None])
    def test_bad_list_rejected(self, values):
        with pytest.raises(ValueError, match="1 to 100 numbers"):
            calculate_average({"values": values})

    def test_bad_element_reports_index(self):
        with pytest.raises(ValueError, match=r"values\[1\]"):
            calculate_average({"values": [1, True, 3]})


class TestCelsiusToFahrenheit:
    @pytest.mark.parametrize(
        ("celsius", "fahrenheit"),
        [(0, 32), (100, 212), (-40, -40), (36.6, 97.88)],
    )
    def test_conversion(self, celsius, fahrenheit):
        assert celsius_to_fahrenheit({"celsius": celsius})["fahrenheit"] == pytest.approx(fahrenheit)

    def test_non_numeric_rejected(self):
        with pytest.raises(ValueError, match="must be a number"):
            celsius_to_fahrenheit({"celsius": "hot"})


# ------------------------------------------------------- through executor


def test_executor_success_payload(executor):
    result = executor.execute("calculate_average", '{"values": [2, 4]}', call_id="c1")
    assert result.ok
    assert result.call_id == "c1"
    assert result.to_model_payload() == {"ok": True, "result": {"average": 3.0, "count": 2}}


def test_schema_rejects_before_handler(executor):
    result = executor.execute("calculate_area", {"width": 1})
    assert not result.ok
    assert result.error.code.value == "INVALID_ARGUMENTS"
    assert "height" in result.error.message


def test_schema_rejects_extra_properties(executor):
    result = executor.execute("celsius_to_fahrenheit", {"celsius": 1, "kelvin": 2})
    assert not result.ok
    assert result.error.code.value == "INVALID_ARGUMENTS"


def test_schema_rejects_boolean_as_number(executor):
    result = executor.execute("celsius_to_fahrenheit", {"celsius": True})
    assert not result.ok
    assert result.error.code.value == "INVALID_ARGUMENTS"


def test_handler_validation_still_applies(executor):
    # JSON allows NaN in Python's parser; the schema accepts it as a number,
    # the handler must still reject it.
    result = executor.execute("celsius_to_fahrenheit", '{"celsius": NaN}')
    assert not result.ok
    assert result.error.code.value == "TOOL_ERROR"
    assert "finite" in result.error.message
