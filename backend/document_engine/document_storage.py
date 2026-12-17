"""Files of stored documents: layout, deletion and the consistency check (roadmap 3.9, TD-12).

Layout under the document storage root (``SOLOMON_DOCUMENT_STORAGE_ROOT``)::

    original/<id>_<file name>   uploaded file
    markdown/<id>.md            normalised content
    metadata/<id>.json          processing metadata
    assets/<id>/                extracted images
    .tmp/upload-*/              uploads in progress
    .trash/<id>-<random>/       files of a deletion in progress

Deleting a document moves its files into ``.trash`` first, deletes the
database row, commits, and only then removes the trash. If the database
step fails the files are moved back; if removing the trash fails, the
leftover is reported by the consistency check. Every path is resolved and
must stay inside the storage root.

The consistency check is report-only: it compares the database rows with
the files on disk and changes nothing.
CLI (from ``backend/``): ``python -m document_engine.document_storage``.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger("solomon.documents")

UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ORIGINAL = re.compile(rf"^({UUID_PATTERN})_.+$")
_MARKDOWN = re.compile(rf"^({UUID_PATTERN})\.md$")
_METADATA = re.compile(rf"^({UUID_PATTERN})\.json$")
_ASSETS = re.compile(rf"^({UUID_PATTERN})$")
AREAS = ("original", "markdown", "metadata", "assets")
TEMP_DIR = ".tmp"
TRASH_DIR = ".trash"
STALE_TEMP_S = 3600
MAX_LISTED = 100


class StoragePathError(ValueError):
    """A stored path points outside the storage root."""


def _inside(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise StoragePathError(f"Storage reference {relative!r} escapes the storage root.") from None
    return candidate


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if path.is_dir():
        return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    return 0


def document_files(root: Path, document_id: str, storage: dict[str, Any] | None) -> list[Path]:
    """Existing files and directories that belong to one document.

    Uses the references stored in the database row and the layout rule, so
    files of a row with incomplete references are found as well.
    """

    root = root.resolve()
    found: list[Path] = []
    for key in ("original", "markdown", "assets"):
        relative = (storage or {}).get(key)
        if isinstance(relative, str) and relative:
            found.append(_inside(root, relative))
    found.append(root / "metadata" / f"{document_id}.json")
    found.append(root / "markdown" / f"{document_id}.md")
    found.append(root / "assets" / document_id)
    original_dir = root / "original"
    if original_dir.is_dir():
        found.extend(original_dir.glob(f"{document_id}_*"))
    unique = list(dict.fromkeys(path.resolve() for path in found))
    return [path for path in unique if path.exists() or path.is_symlink()]


# ------------------------------------------------------------------ deletion

@dataclass
class StagedFiles:
    """Files of one document moved into ``.trash``; can be restored or purged."""

    trash: Path
    moves: list[tuple[Path, Path]] = field(default_factory=list)

    def restore(self) -> None:
        for original, moved in reversed(self.moves):
            try:
                original.parent.mkdir(parents=True, exist_ok=True)
                moved.rename(original)
            except OSError:
                logger.exception("Could not restore %s from the trash", original.name)
        shutil.rmtree(self.trash, ignore_errors=True)

    def purge(self) -> bool:
        try:
            shutil.rmtree(self.trash)
            return True
        except OSError:
            logger.exception("Could not empty %s; the consistency check will report it", self.trash.name)
            return False

    @property
    def bytes(self) -> int:
        return sum(_size(moved) for _, moved in self.moves)


def stage_files(root: Path, document_id: str, paths: Iterable[Path]) -> StagedFiles:
    """Move ``paths`` into a new directory under ``.trash`` (same file system)."""

    root = root.resolve()
    trash = root / TRASH_DIR / f"{document_id}-{uuid.uuid4().hex[:8]}"
    trash.mkdir(parents=True)
    staged = StagedFiles(trash)
    try:
        for index, path in enumerate(paths):
            target = trash / f"{index}-{path.parent.name}-{path.name}"
            path.rename(target)
            staged.moves.append((path, target))
    except OSError:
        staged.restore()
        raise
    return staged


def delete_document(document_id: str, root: Path, connect=None) -> dict[str, Any] | None:
    """Delete the database row and the files of one document; ``None`` if unknown."""

    if connect is None:
        from database import get_connection as connect

    document_id = str(uuid.UUID(str(document_id)))
    staged: StagedFiles | None = None
    try:
        with connect() as connection:
            row = connection.execute(
                "SELECT original_filename, storage FROM documents WHERE document_id = %s FOR UPDATE",
                (document_id,),
            ).fetchone()
            if row is None:
                return None
            filename, storage = row
            staged = stage_files(root, document_id, document_files(root, document_id, storage))
            connection.execute("DELETE FROM documents WHERE document_id = %s", (document_id,))
    except Exception:
        if staged is not None:
            staged.restore()
        raise
    removed = len(staged.moves)
    size = staged.bytes
    purged = staged.purge()
    return {
        "document_id": document_id,
        "original_filename": filename,
        "files_removed": removed,
        "bytes_removed": size,
        "trash_emptied": purged,
    }


# ----------------------------------------------------------- consistency

def _scan(root: Path) -> tuple[dict[str, list[Path]], list[Path], list[Path], list[Path]]:
    """Files on disk by document id, plus unknown entries, stale uploads and trash."""

    by_id: dict[str, list[Path]] = {}
    unknown: list[Path] = []
    patterns = {"original": _ORIGINAL, "markdown": _MARKDOWN, "metadata": _METADATA, "assets": _ASSETS}
    for area in AREAS:
        directory = root / area
        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir()):
            match = patterns[area].match(entry.name)
            expected_kind = entry.is_dir() if area == "assets" else entry.is_file()
            if match and expected_kind and not entry.is_symlink():
                by_id.setdefault(match.group(1), []).append(entry)
            else:
                unknown.append(entry)
    now = time.time()
    stale_uploads = [
        entry for entry in sorted((root / TEMP_DIR).glob("*")) if now - entry.stat().st_mtime > STALE_TEMP_S
    ] if (root / TEMP_DIR).is_dir() else []
    trash = sorted((root / TRASH_DIR).glob("*")) if (root / TRASH_DIR).is_dir() else []
    for entry in sorted(root.iterdir()) if root.is_dir() else []:
        if entry.name not in (*AREAS, TEMP_DIR, TRASH_DIR):
            unknown.append(entry)
    return by_id, unknown, stale_uploads, trash


def check_storage(root: Path, rows: Iterable[tuple[Any, Any]]) -> dict[str, Any]:
    """Compare database rows ``(document_id, storage)`` with the files under ``root``."""

    root = root.resolve()
    by_id, unknown, stale_uploads, trash = _scan(root)
    rel = lambda path: path.relative_to(root).as_posix()  # noqa: E731

    known: set[str] = set()
    missing: list[dict[str, Any]] = []
    unsafe: list[str] = []
    for document_id, storage in rows:
        document_id = str(document_id)
        known.add(document_id)
        storage = storage or {}
        absent = []
        for key in ("original", "markdown", "assets"):
            relative = storage.get(key)
            if not isinstance(relative, str) or not relative:
                absent.append(f"{key} (no reference)")
                continue
            try:
                path = _inside(root, relative)
            except StoragePathError:
                unsafe.append(document_id)
                continue
            if not path.exists():
                absent.append(relative)
        if absent:
            missing.append({"document_id": document_id, "missing": absent})

    orphans = []
    for document_id in sorted(set(by_id) - known):
        files = by_id[document_id]
        orphans.append({
            "document_id": document_id,
            "files": [rel(path) for path in files],
            "bytes": sum(_size(path) for path in files),
        })

    report = {
        "storage_root": str(root),
        "documents_in_database": len(known),
        "documents_on_disk": len(by_id),
        "orphan_documents": orphans[:MAX_LISTED],
        "orphan_count": len(orphans),
        "orphan_bytes": sum(item["bytes"] for item in orphans),
        "rows_with_missing_files": missing[:MAX_LISTED],
        "rows_with_unsafe_paths": unsafe[:MAX_LISTED],
        "unknown_entries": [rel(path) for path in unknown][:MAX_LISTED],
        "stale_uploads": [rel(path) for path in stale_uploads][:MAX_LISTED],
        "trash_leftovers": [rel(path) for path in trash][:MAX_LISTED],
    }
    report["consistent"] = not any(
        report[key] for key in (
            "orphan_documents", "rows_with_missing_files", "rows_with_unsafe_paths",
            "unknown_entries", "stale_uploads", "trash_leftovers",
        )
    )
    return report


def run_check(root: Path, connect=None) -> dict[str, Any]:
    """Load all rows and check the storage. Reads only."""

    if connect is None:
        from database import get_connection as connect
    with connect() as connection:
        rows = connection.execute("SELECT document_id, storage FROM documents").fetchall()
    return check_storage(root, rows)


def summary(report: dict[str, Any]) -> dict[str, Any]:
    """Counts for the start-up audit record."""

    return {
        "consistent": report["consistent"],
        "documents_in_database": report["documents_in_database"],
        "orphan_documents": report["orphan_count"],
        "orphan_bytes": report["orphan_bytes"],
        "rows_with_missing_files": len(report["rows_with_missing_files"]),
        "rows_with_unsafe_paths": len(report["rows_with_unsafe_paths"]),
        "unknown_entries": len(report["unknown_entries"]),
        "stale_uploads": len(report["stale_uploads"]),
        "trash_leftovers": len(report["trash_leftovers"]),
    }


if __name__ == "__main__":
    from settings import get_settings

    result = run_check(get_settings().document_storage_root)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    sys.exit(0 if result["consistent"] else 1)
