"""Downloads of files SOLOMON generated."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from document_agent.excel.tools import resolve_excel_workbook

router = APIRouter()


@router.get("/generated-files/excel/{workbook_id}")
def download_generated_excel(workbook_id: str):
    """Download an Excel workbook created by the controlled SOLOMON tools."""
    try:
        resolved = resolve_excel_workbook(workbook_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if resolved is None:
        raise HTTPException(status_code=404, detail="Generated workbook not found.")
    workbook_path, download_name = resolved
    return FileResponse(
        path=str(workbook_path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=download_name,
    )
