from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from database import get_connection


ALLOWED_STATUSES = {
    "uploaded",
    "processing",
    "completed",
    "failed",
}


def _normalize_uuid(document_id: str | UUID) -> UUID:
    """Validate and normalize a document UUID."""

    try:
        return UUID(str(document_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Invalid document ID.") from exc


def find_document_by_sha256(sha256: str) -> dict[str, Any] | None:
    """Find an existing document by its SHA-256 checksum."""

    if len(sha256) != 64:
        raise ValueError("Invalid SHA-256 checksum.")

    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT
                    document_id,
                    original_filename,
                    file_type,
                    sha256,
                    size_bytes,
                    page_count,
                    unit_count,
                    processing_status,
                    created_at
                FROM documents
                WHERE sha256 = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (sha256,),
            )

            return cursor.fetchone()


def create_document(metadata: dict[str, Any]) -> dict[str, Any]:
    """Insert a successfully processed document into PostgreSQL."""

    required_fields = {
        "document_id",
        "original_filename",
        "file_type",
        "sha256",
        "size_bytes",
    }

    missing = required_fields - set(metadata)

    if missing:
        raise ValueError(
            f"Missing document fields: {', '.join(sorted(missing))}"
        )

    document_id = _normalize_uuid(metadata["document_id"])

    file_type = metadata["file_type"]

    if file_type not in {"pdf", "docx", "pptx", "xlsx"}:
        raise ValueError("Unsupported document format.")

    sha256 = metadata["sha256"]

    if (
        not isinstance(sha256, str)
        or len(sha256) != 64
        or any(char not in "0123456789abcdef" for char in sha256.lower())
    ):
        raise ValueError("Invalid SHA-256 checksum.")

    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                INSERT INTO documents (
                    document_id,
                    original_filename,
                    file_type,
                    sha256,
                    size_bytes,
                    page_count,
                    unit_count,
                    parser_version,
                    processing_status,
                    document_metadata,
                    storage,
                    content_units,
                    warnings
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                RETURNING
                    document_id,
                    original_filename,
                    file_type,
                    sha256,
                    size_bytes,
                    page_count,
                    unit_count,
                    parser_version,
                    processing_status,
                    created_at,
                    updated_at
                """,
                (
                    document_id,
                    metadata["original_filename"],
                    file_type,
                    sha256,
                    metadata["size_bytes"],
                    metadata.get("page_count", 0),
                    metadata.get("unit_count", 0),
                    metadata.get("parser_version"),
                    metadata.get("processing_status", "completed"),
                    Jsonb(metadata.get("document_metadata", {})),
                    Jsonb(metadata.get("storage", {})),
                    Jsonb(metadata.get("content_units", [])),
                    Jsonb(metadata.get("warnings", [])),
                ),
            )

            return cursor.fetchone()


def get_document(document_id: str | UUID) -> dict[str, Any] | None:
    """Retrieve one document by UUID."""

    normalized_id = _normalize_uuid(document_id)

    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT *
                FROM documents
                WHERE document_id = %s
                """,
                (normalized_id,),
            )

            return cursor.fetchone()


def list_documents(
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return documents ordered by most recent upload."""

    if not 1 <= limit <= 100:
        raise ValueError("Limit must be between 1 and 100.")

    if offset < 0:
        raise ValueError("Offset cannot be negative.")

    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT
                    document_id,
                    original_filename,
                    file_type,
                    sha256,
                    size_bytes,
                    page_count,
                    unit_count,
                    parser_version,
                    processing_status,
                    document_metadata,
                    warnings,
                    created_at,
                    updated_at
                FROM documents
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
                """,
                (limit, offset),
            )

            return cursor.fetchall()


def update_document_status(
    document_id: str | UUID,
    status: str,
    error_message: str | None = None,
) -> dict[str, Any] | None:
    """Update a document's processing status."""

    normalized_id = _normalize_uuid(document_id)

    if status not in ALLOWED_STATUSES:
        raise ValueError("Invalid processing status.")

    with get_connection() as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                UPDATE documents
                SET
                    processing_status = %s,
                    error_message = %s,
                    updated_at = NOW()
                WHERE document_id = %s
                RETURNING
                    document_id,
                    processing_status,
                    error_message,
                    updated_at
                """,
                (status, error_message, normalized_id),
            )

            return cursor.fetchone()
