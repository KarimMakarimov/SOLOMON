import pytest
from jsonschema.exceptions import SchemaError

from tools import RiskLevel, ToolRegistry, ToolSpec


pytestmark = pytest.mark.unit

EXPECTED_TOOLS = [
    "calculate_area",
    "calculate_average",
    "celsius_to_fahrenheit",
    "create_excel_workbook",
    "read_excel_workbook",
    "validate_excel_workbook",
]


def _spec(**overrides):
    values = {
        "name": "echo",
        "description": "Echo the input.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": lambda arguments: arguments,
        "risk_level": RiskLevel.LOW,
    }
    values.update(overrides)
    return ToolSpec(**values)


def test_default_registry_contents_and_order(registry):
    assert registry.names() == EXPECTED_TOOLS


def test_every_tool_declares_policy(registry):
    for spec in registry.specs():
        assert isinstance(spec.risk_level, RiskLevel)
        assert isinstance(spec.permissions, frozenset)
        assert spec.timeout_s > 0
        assert spec.input_schema["type"] == "object"
        assert spec.input_schema.get("additionalProperties") is False, spec.name


def test_openai_schema_shape(registry):
    schemas = registry.openai_schemas()
    assert [item["function"]["name"] for item in schemas] == EXPECTED_TOOLS
    for item in schemas:
        assert item["type"] == "function"
        assert set(item["function"]) == {"name", "description", "parameters"}


def test_api_exposes_registry_schemas():
    import api

    assert api.TOOLS == api.TOOL_REGISTRY.openai_schemas()
    assert api.TOOL_REGISTRY.names() == EXPECTED_TOOLS


def test_duplicate_registration_rejected():
    registry = ToolRegistry([_spec()])
    with pytest.raises(ValueError, match="already registered"):
        registry.register(_spec())


def test_invalid_schema_rejected():
    with pytest.raises(SchemaError):
        ToolRegistry([_spec(input_schema={"type": "object", "properties": {"x": {"type": "nonsense"}}})])


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "bad name"},
        {"name": ""},
        {"description": " "},
        {"input_schema": {"type": "array"}},
        {"handler": "not callable"},
        {"risk_level": "low"},
        {"timeout_s": 0},
    ],
)
def test_invalid_spec_rejected(overrides):
    with pytest.raises(ValueError):
        _spec(**overrides)


def test_only_tool_specs_can_be_registered():
    with pytest.raises(TypeError):
        ToolRegistry().register({"name": "x"})
