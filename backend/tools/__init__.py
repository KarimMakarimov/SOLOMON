"""Unified tool system: declarations, registry and executor.

Every tool the agent can call is a ``ToolSpec`` registered in a
``ToolRegistry`` and executed only through ``ToolExecutor``.
"""

from .executor import Evaluation, ToolExecutor
from .registry import ToolRegistry
from .spec import RiskLevel, ToolError, ToolErrorCode, ToolResult, ToolSpec


def build_default_registry(internet_engine=None, connector_specs=()) -> ToolRegistry:
    """Return the registry of tools enabled in the application.

    Order matters: it is the order in which tools are presented to the model.
    Web tools are registered only with an ``internet_engine`` (``SOLOMON_INTERNET=on``);
    ``connector_specs`` are the operations of available application connectors (6.8).
    """

    from .builtin.calculators import CALCULATOR_TOOLS
    from .builtin.excel import EXCEL_TOOL_SPECS

    web = []
    if internet_engine is not None:
        from .builtin.web import web_tools

        web = web_tools(internet_engine)
    return ToolRegistry([*CALCULATOR_TOOLS, *EXCEL_TOOL_SPECS, *web, *connector_specs])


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
