"""Unified tool system: declarations, registry and executor.

Every tool the agent can call is a ``ToolSpec`` registered in a
``ToolRegistry`` and executed only through ``ToolExecutor``.
"""

from .executor import Evaluation, ToolExecutor
from .registry import ToolRegistry
from .spec import RiskLevel, ToolError, ToolErrorCode, ToolResult, ToolSpec


def build_default_registry() -> ToolRegistry:
    """Return the registry of tools enabled in the application.

    Order matters: it is the order in which tools are presented to the model.
    """

    from .builtin.calculators import CALCULATOR_TOOLS
    from .builtin.excel import EXCEL_TOOL_SPECS

    return ToolRegistry([*CALCULATOR_TOOLS, *EXCEL_TOOL_SPECS])


__all__ = [
    "Evaluation",
    "RiskLevel",
    "ToolError",
    "ToolErrorCode",
    "ToolExecutor",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "build_default_registry",
]
