"""Safely register the JARVIS Excel tools in the existing api.py."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path


API_PATH = Path(__file__).resolve().parent / "api.py"


def replace_once(source: str, old: str, new: str, label: str) -> str:
    count = source.count(old)
    if count != 1:
        raise RuntimeError(f"Cannot safely patch {label}: expected one match, found {count}.")
    return source.replace(old, new, 1)


def main() -> None:
    if not API_PATH.is_file():
        raise SystemExit(f"api.py not found: {API_PATH}")

    source = API_PATH.read_text(encoding="utf-8")
    if "EXCEL_TOOLS" in source or "resolve_excel_workbook" in source:
        raise SystemExit("Excel tool integration appears to be already installed. No changes made.")

    updated = source
    updated = replace_once(
        updated,
        "from fastapi.responses import StreamingResponse",
        "from fastapi.responses import FileResponse, StreamingResponse",
        "FastAPI FileResponse import",
    )
    updated = replace_once(
        updated,
        "from document_engine.documents_router import router as documents_router",
        "from document_engine.documents_router import router as documents_router\n"
        "from document_agent.excel.tools import (\n"
        "    EXCEL_TOOLS,\n"
        "    EXCEL_TOOL_FUNCTIONS,\n"
        "    resolve_excel_workbook,\n"
        ")",
        "Excel tool imports",
    )
    updated = replace_once(
        updated,
        'app.include_router(documents_router)\n',
        'app.include_router(documents_router)\n\n'
        '@app.get("/generated-files/excel/{workbook_id}")\n'
        'def download_generated_excel(workbook_id: str):\n'
        '    """Download an Excel workbook created by the controlled JARVIS tools."""\n'
        '    try:\n'
        '        resolved = resolve_excel_workbook(workbook_id)\n'
        '    except ValueError as exc:\n'
        '        raise HTTPException(status_code=400, detail=str(exc)) from exc\n'
        '    if resolved is None:\n'
        '        raise HTTPException(status_code=404, detail="Generated workbook not found.")\n'
        '    workbook_path, download_name = resolved\n'
        '    return FileResponse(\n'
        '        path=str(workbook_path),\n'
        '        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",\n'
        '        filename=download_name,\n'
        '    )\n',
        "Excel download endpoint",
    )
    updated = replace_once(
        updated,
        '        "Never claim that a tool was executed unless you received its result. "\n',
        '        "Never claim that a tool was executed unless you received its result. "\n'
        '        "When a tool result includes a download_url, include it as a clickable Markdown link in your final response. "\n',
        "download link instruction",
    )
    updated = replace_once(
        updated,
        'TOOL_FUNCTIONS = {\n'
        '    "calculate_area": _tool_calculate_area,\n'
        '    "calculate_average": _tool_calculate_average,\n'
        '    "celsius_to_fahrenheit": _tool_celsius_to_fahrenheit,\n'
        '}\n\n\n'
        'def execute_tool_call',
        'TOOL_FUNCTIONS = {\n'
        '    "calculate_area": _tool_calculate_area,\n'
        '    "calculate_average": _tool_calculate_average,\n'
        '    "celsius_to_fahrenheit": _tool_celsius_to_fahrenheit,\n'
        '}\n\n'
        '# Register the additional, explicitly allowlisted Excel tools.\n'
        'TOOLS.extend(EXCEL_TOOLS)\n'
        'TOOL_FUNCTIONS.update(EXCEL_TOOL_FUNCTIONS)\n\n\n'
        'def execute_tool_call',
        "Excel tool registration",
    )

    backup_path = API_PATH.with_name(
        f"api.py.backup-before-excel-tools-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    )
    backup_path.write_text(source, encoding="utf-8")
    API_PATH.write_text(updated, encoding="utf-8")

    # Syntax-check the patched API without importing/running the application.
    compile(updated, str(API_PATH), "exec")
    print("Excel tools registered successfully.")
    print(f"Backup: {backup_path}")
    print("Added tools: create_excel_workbook, read_excel_workbook, validate_excel_workbook")
    print("Added endpoint: GET /generated-files/excel/{workbook_id}")
    print("Existing agent loops were not modified; both use execute_tool_call().")


if __name__ == "__main__":
    main()
