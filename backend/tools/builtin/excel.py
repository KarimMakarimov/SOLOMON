"""Registry declarations for the Excel engine tools.

The handlers and model-facing schemas stay in ``document_agent.excel.tools``;
this module only adds risk classification, permissions and time budgets.
"""

from __future__ import annotations

from document_agent.excel.tools import EXCEL_TOOL_FUNCTIONS, EXCEL_TOOLS
from tools.spec import Mechanism, RiskLevel, ToolSpec


# Risk rationale:
# - All three tools address files only through opaque workbook IDs inside the
#   SOLOMON-managed directory storage/generated/excel; the model never supplies
#   a path, and no user-owned file is read, overwritten or deleted.
# - create: writes a NEW workbook into managed output storage -> LOW.
# - read: reads a generated workbook -> LOW.
# - validate: starts a sandboxed headless LibreOffice process (throw-away
#   profile, 120 s internal timeout) and replaces the generated workbook with
#   its verified recalculated copy -> LOW for user data; the process spawn is
#   declared as a permission so later policy can restrict it.
_EXCEL_POLICY: dict[str, dict] = {
    "create_excel_workbook": {
        "idempotent": False,  # every call creates a new workbook
        "risk_level": RiskLevel.LOW,
        "permissions": frozenset({"storage.generated.write"}),
        "capability": "spreadsheet.create",
        "produces": frozenset({"workbook_id"}),
        "mechanism": Mechanism.NATIVE,  # openpyxl, in process
        "timeout_s": 60.0,
    },
    "read_excel_workbook": {
        "idempotent": True,  # read only
        "risk_level": RiskLevel.LOW,
        "permissions": frozenset({"storage.generated.read"}),
        "capability": "spreadsheet.read",
        "mechanism": Mechanism.NATIVE,  # openpyxl, in process
        "timeout_s": 30.0,
    },
    "validate_excel_workbook": {
        "idempotent": True,  # recalculating again gives the same verified copy
        "risk_level": RiskLevel.LOW,
        "permissions": frozenset({
            "storage.generated.read",
            "storage.generated.write",
            "process.spawn.libreoffice",
        }),
        "capability": "spreadsheet.validate",
        "mechanism": Mechanism.CLI,  # headless LibreOffice as a separate process
        "timeout_s": 180.0,
    },
}


def _build_excel_specs() -> list[ToolSpec]:
    specs = []
    for declaration in EXCEL_TOOLS:
        function = declaration["function"]
        name = function["name"]
        policy = _EXCEL_POLICY[name]
        specs.append(
            ToolSpec(
                name=name,
                description=function["description"],
                input_schema=function["parameters"],
                handler=EXCEL_TOOL_FUNCTIONS[name],
                **policy,
            )
        )

    declared = {spec.name for spec in specs}
    if declared != set(EXCEL_TOOL_FUNCTIONS) or declared != set(_EXCEL_POLICY):
        raise RuntimeError("Excel tool declarations, handlers and policies are out of sync.")
    return specs


EXCEL_TOOL_SPECS = _build_excel_specs()
