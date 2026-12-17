import hashlib
import logging
import os
import re
import shutil
import tempfile

from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse

from document_engine.document_processor import (
    DEFAULT_MAX_FILE_SIZE,
    process_document,
)
from document_engine.documents_repository import (
    create_document,
    find_document_by_sha256,
    get_document,
    list_documents,
)


logger = logging.getLogger("jarvis.documents")

router = APIRouter(
    prefix="/documents",
    tags=["documents"],
)


# ============================================================
# CONFIGURATION
# ============================================================

PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_STORAGE_ROOT = PROJECT_ROOT / "storage" / "documents"

STORAGE_ROOT = Path(
    os.getenv(
        "JARVIS_DOCUMENT_STORAGE_ROOT",
        str(DEFAULT_STORAGE_ROOT),
    )
).expanduser().resolve()

TEMP_ROOT = STORAGE_ROOT / ".tmp"

MAX_UPLOAD_BYTES = int(
    os.getenv(
        "JARVIS_MAX_DOCUMENT_BYTES",
        str(DEFAULT_MAX_FILE_SIZE),
    )
)

CHUNK_SIZE = 1024 * 1024

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
}

MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": (
        "application/vnd.openxmlformats-officedocument."
        "wordprocessingml.document"
    ),
    ".pptx": (
        "application/vnd.openxmlformats-officedocument."
        "presentationml.presentation"
    ),
    ".xlsx": (
        "application/vnd.openxmlformats-officedocument."
        "spreadsheetml.sheet"
    ),
}


# ============================================================
# HELPERS
# ============================================================

def _safe_upload_filename(filename: str | None) -> str:
    """Normalize the uploaded filename without trusting its path."""

    raw = (filename or "document").replace("\\", "/")
    name = Path(raw).name

    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = name.strip()

    if not name or name in {".", ".."}:
        name = "document"

    if len(name) > 200:
        suffix = Path(name).suffix
        name = name[: 200 - len(suffix)] + suffix

    return name


def _public_document(row: dict[str, Any]) -> dict[str, Any]:
    """Return public metadata without internal filesystem paths."""

    return {
        "document_id": str(row["document_id"]),
        "original_filename": row["original_filename"],
        "file_type": row["file_type"],
        "size_bytes": row["size_bytes"],
        "page_count": row["page_count"],
        "unit_count": row["unit_count"],
        "parser_version": row.get("parser_version"),
        "processing_status": row["processing_status"],
        "document_metadata": row.get("document_metadata", {}),
        "warnings": row.get("warnings", []),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _resolve_storage_path(relative_path: str) -> Path:
    """Resolve a database storage reference without allowing path escape."""

    if not isinstance(relative_path, str) or not relative_path:
        raise HTTPException(
            status_code=404,
            detail="Document file is unavailable.",
        )

    candidate = (STORAGE_ROOT / relative_path).resolve()

    try:
        candidate.relative_to(STORAGE_ROOT)
    except ValueError as exc:
        logger.error("Rejected unsafe document storage path.")
        raise HTTPException(
            status_code=400,
            detail="Invalid document storage reference.",
        ) from exc

    if not candidate.is_file():
        raise HTTPException(
            status_code=404,
            detail="Document file is unavailable.",
        )

    return candidate


def _cleanup_processed_files(metadata: dict[str, Any]) -> None:
    """Remove derived files if the database insert fails."""

    storage = metadata.get("storage", {})

    for key in ("original", "markdown"):
        relative_path = storage.get(key)

        if not relative_path:
            continue

        try:
            path = (STORAGE_ROOT / relative_path).resolve()
            path.relative_to(STORAGE_ROOT)

            if path.is_file():
                path.unlink()

        except (ValueError, OSError):
            logger.warning(
                "Could not clean up generated document file: %s",
                key,
            )

    assets_relative = storage.get("assets")

    if assets_relative:
        try:
            assets_path = (
                STORAGE_ROOT / assets_relative
            ).resolve()

            assets_path.relative_to(STORAGE_ROOT)

            if assets_path.is_dir():
                shutil.rmtree(assets_path)

        except (ValueError, OSError):
            logger.warning("Could not clean up extracted assets.")


# ============================================================
# UPLOAD DOCUMENT
# ============================================================

@router.post("/upload")
def upload_document(file: UploadFile = File(...)):
    """
    Upload and process a document.

    Supported: PDF, DOCX, PPTX, XLSX.
    """

    original_filename = _safe_upload_filename(file.filename)
    extension = Path(original_filename).suffix.lower()

    if extension not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=(
                "Unsupported document format. "
                "Supported formats: PDF, DOCX, PPTX and XLSX."
            ),
        )

    STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)

    try:
        with tempfile.TemporaryDirectory(
            prefix="upload-",
            dir=TEMP_ROOT,
        ) as temporary_directory:

            temporary_path = (
                Path(temporary_directory) / original_filename
            )

            digest = hashlib.sha256()
            total_size = 0

            # Stream the upload instead of loading it all into RAM.
            with temporary_path.open("wb") as destination:
                while True:
                    chunk = file.file.read(CHUNK_SIZE)

                    if not chunk:
                        break

                    total_size += len(chunk)

                    if total_size > MAX_UPLOAD_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail="Uploaded document exceeds the size limit.",
                        )

                    digest.update(chunk)
                    destination.write(chunk)

            if total_size == 0:
                raise HTTPException(
                    status_code=400,
                    detail="Uploaded document is empty.",
                )

            checksum = digest.hexdigest()

            # Avoid processing the same document twice.
            existing = find_document_by_sha256(checksum)

            if existing:
                existing_document = get_document(
                    existing["document_id"]
                )

                if existing_document:
                    return {
                        "status": "duplicate",
                        "document": _public_document(existing_document),
                    }

            # Convert the document into Markdown and save local assets.
            metadata = process_document(
                source_path=temporary_path,
                storage_root=STORAGE_ROOT,
                max_file_size=MAX_UPLOAD_BYTES,
            )

            try:
                database_record = create_document(metadata)

            except Exception:
                _cleanup_processed_files(metadata)
                raise

            return {
                "status": "created",
                "document": _public_document(database_record),
            }

    except HTTPException:
        raise

    except (ValueError, PermissionError) as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        logger.exception("Document upload or processing failed.")

        raise HTTPException(
            status_code=500,
            detail="Document processing or database storage failed.",
        ) from exc

    finally:
        file.file.close()


# ============================================================
# LIST DOCUMENTS
# ============================================================

@router.get("")
def get_documents(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    documents = list_documents(
        limit=limit,
        offset=offset,
    )

    return {
        "items": [
            _public_document(document)
            for document in documents
        ],
        "limit": limit,
        "offset": offset,
    }


# ============================================================
# GET DOCUMENT METADATA
# ============================================================

@router.get("/{document_id}")
def get_document_details(document_id: UUID):
    document = get_document(document_id)

    if document is None:
        raise HTTPException(
            status_code=404,
            detail="Document not found.",
        )

    return _public_document(document)


# ============================================================
# GET DOCUMENT MARKDOWN
# ============================================================

@router.get("/{document_id}/markdown")
def get_document_markdown(document_id: UUID):
    document = get_document(document_id)

    if document is None:
        raise HTTPException(
            status_code=404,
            detail="Document not found.",
        )

    storage = document.get("storage") or {}

    path = _resolve_storage_path(
        storage.get("markdown")
    )

    content = path.read_text(encoding="utf-8")

    return PlainTextResponse(
        content=content,
        media_type="text/markdown",
    )


# ============================================================
# DOWNLOAD ORIGINAL DOCUMENT
# ============================================================

@router.get("/{document_id}/original")
def download_original_document(document_id: UUID):
    document = get_document(document_id)

    if document is None:
        raise HTTPException(
            status_code=404,
            detail="Document not found.",
        )

    storage = document.get("storage") or {}

    path = _resolve_storage_path(
        storage.get("original")
    )

    extension = Path(
        document["original_filename"]
    ).suffix.lower()

    return FileResponse(
        path=path,
        media_type=MEDIA_TYPES.get(
            extension,
            "application/octet-stream",
        ),
        filename=document["original_filename"],
    )
