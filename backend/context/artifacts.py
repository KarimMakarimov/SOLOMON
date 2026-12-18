"""Artifacts a task produced, found in tool results and checked on disk.

Artifacts are addressed only by opaque references (``workbook:<uuid>``),
never by path. ``resolve_artifact`` returns ``(sha256, size_bytes)`` of the
file behind a reference, or ``None`` when it is missing.
"""

from __future__ import annotations

import hashlib
from typing import Any

# result field -> (artifact kind, reference prefix)
ARTIFACT_FIELDS = {"workbook_id": ("excel_workbook", "workbook")}


def download_url(result: Any) -> str | None:
    """SOLOMON's own download link in a tool result (an API URL, never a file path)."""

    payload = result.get("result") if isinstance(result, dict) else None
    url = payload.get("download_url") if isinstance(payload, dict) else None
    return url if isinstance(url, str) and url.startswith(("http://", "https://")) else None


def artifacts_in(result: Any) -> list[tuple[str, str]]:
    """``[(kind, ref)]`` named by a successful tool result."""

    if not isinstance(result, dict) or result.get("ok") is not True:
        return []
    payload = result.get("result")
    if not isinstance(payload, dict):
        return []
    found = []
    for field, (kind, prefix) in ARTIFACT_FIELDS.items():
        value = payload.get(field)
        if isinstance(value, str) and value:
            found.append((kind, f"{prefix}:{value}"))
    return found


def resolve_artifact(ref: str) -> tuple[str, int] | None:
    prefix, _, identifier = ref.partition(":")
    if prefix != "workbook":
        return None
    from document_agent.excel.tools import resolve_excel_workbook

    try:
        resolved = resolve_excel_workbook(identifier)
    except ValueError:
        return None
    if resolved is None:
        return None
    path = resolved[0]
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest(), path.stat().st_size
