import hashlib
import json
import re
import shutil
import uuid

from datetime import datetime, timezone
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from document_engine.models import ParsedDocument
from document_engine.parsers.pdf_parser import parse_pdf
from document_engine.parsers.docx_parser import parse_docx
from document_engine.parsers.pptx_parser import parse_pptx
from document_engine.parsers.xlsx_parser import parse_xlsx
from document_engine.normalizers.markdown_normalizer import (
    build_markdown,
    write_markdown,
)


DEFAULT_MAX_FILE_SIZE = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10_000
MAX_UNCOMPRESSED_SIZE = 500 * 1024 * 1024


PARSER_REGISTRY = {
    ".pdf": {
        "format": "pdf",
        "parser": parse_pdf,
    },
    ".docx": {
        "format": "docx",
        "parser": parse_docx,
    },
    ".pptx": {
        "format": "pptx",
        "parser": parse_pptx,
    },
    ".xlsx": {
        "format": "xlsx",
        "parser": parse_xlsx,
    },
}


def _calculate_sha256(path: Path) -> str:
    """Calculate SHA-256 checksum without loading the whole file."""

    digest = hashlib.sha256()

    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)

    return digest.hexdigest()


def _safe_filename(filename: str) -> str:
    """Return a filesystem-safe filename."""

    name = Path(filename).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    name = name.strip("._")

    return name or "document"


def _validate_office_package(
    path: Path,
    required_member: str,
) -> None:
    """Validate an Office OOXML package before parsing."""

    try:
        with ZipFile(path) as archive:
            entries = archive.infolist()

            if len(entries) > MAX_ARCHIVE_ENTRIES:
                raise ValueError(
                    "Office document contains too many archive entries."
                )

            uncompressed_size = sum(
                entry.file_size for entry in entries
            )

            if uncompressed_size > MAX_UNCOMPRESSED_SIZE:
                raise ValueError(
                    "Office document expands beyond the allowed size."
                )

            names = {entry.filename for entry in entries}

            if "[Content_Types].xml" not in names:
                raise ValueError(
                    "Invalid Office document: missing content types."
                )

            if required_member not in names:
                raise ValueError(
                    f"Invalid Office document: missing {required_member}."
                )

    except BadZipFile as exc:
        raise ValueError(
            "The file is not a valid Office document package."
        ) from exc


def _validate_source(path: Path, extension: str) -> None:
    """Validate file signature and basic package structure."""

    if extension == ".pdf":
        with path.open("rb") as file:
            header = file.read(1024)

        if b"%PDF-" not in header:
            raise ValueError("The file does not have a valid PDF signature.")

        return

    office_members = {
        ".docx": "word/document.xml",
        ".pptx": "ppt/presentation.xml",
        ".xlsx": "xl/workbook.xml",
    }

    required_member = office_members.get(extension)

    if required_member:
        with path.open("rb") as file:
            signature = file.read(4)

        if signature[:2] != b"PK":
            raise ValueError("The file is not a valid Office package.")

        _validate_office_package(path, required_member)


def _write_json(path: Path, data: dict) -> None:
    """Write JSON metadata atomically."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")

    try:
        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def process_document(
    source_path: str | Path,
    storage_root: str | Path,
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
) -> dict:
    """
    Process PDF, DOCX, PPTX or XLSX.

    The original file is preserved.
    Parsed content is normalized to Markdown.
    Metadata and extracted assets are stored locally.
    """

    source = Path(source_path).expanduser().resolve()

    if not source.exists() or not source.is_file():
        raise FileNotFoundError("Source document does not exist.")

    extension = source.suffix.lower()
    parser_config = PARSER_REGISTRY.get(extension)

    if parser_config is None:
        supported = ", ".join(PARSER_REGISTRY)
        raise ValueError(
            f"Unsupported document format: {extension}. "
            f"Supported formats: {supported}"
        )

    file_size = source.stat().st_size

    if file_size == 0:
        raise ValueError("The document is empty.")

    if file_size > max_file_size:
        raise ValueError(
            f"Document exceeds the maximum size of "
            f"{max_file_size // (1024 * 1024)} MB."
        )

    _validate_source(source, extension)

    document_id = str(uuid.uuid4())
    original_filename = source.name
    safe_name = _safe_filename(original_filename)

    root = Path(storage_root).expanduser().resolve()

    original_dir = root / "original"
    markdown_dir = root / "markdown"
    assets_dir = root / "assets" / document_id
    metadata_dir = root / "metadata"

    for directory in (
        original_dir,
        markdown_dir,
        assets_dir,
        metadata_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    original_path = original_dir / f"{document_id}_{safe_name}"
    markdown_path = markdown_dir / f"{document_id}.md"
    metadata_path = metadata_dir / f"{document_id}.json"

    # Keep the original file unchanged.
    shutil.copy2(source, original_path)

    try:
        checksum = _calculate_sha256(original_path)

        parser = parser_config["parser"]

        parsed: ParsedDocument = parser(
            original_path,
            assets_dir,
        )

        markdown_content = build_markdown(
            document=parsed,
            document_id=document_id,
            original_filename=original_filename,
            assets_dir=assets_dir,
            output_path=markdown_path,
        )

        write_markdown(markdown_content, markdown_path)

        metadata = {
            "document_id": document_id,
            "original_filename": original_filename,
            "file_type": parser_config["format"],
            "size_bytes": file_size,
            "sha256": checksum,
            "page_count": parsed.page_count,
            "unit_count": parsed.unit_count,
            "parser_version": parsed.parser_version,
            "processing_status": "completed",
            "processed_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "document_metadata": parsed.metadata,
            "storage": {
                "original": original_path.relative_to(root).as_posix(),
                "markdown": markdown_path.relative_to(root).as_posix(),
                "assets": assets_dir.relative_to(root).as_posix(),
            },
            "content_units": [
                {
                    "source_type": unit.source_type,
                    "source_label": unit.source_label,
                    "page_number": unit.page_number,
                    "text_char_count": unit.text_char_count,
                    "needs_ocr": unit.needs_ocr,
                    "metadata": unit.metadata,
                }
                for unit in parsed.pages
            ],
            "warnings": parsed.warnings,
        }

        _write_json(metadata_path, metadata)

        return metadata

    except Exception:
        # Remove everything written for this document, the copied original
        # included: without a database row nothing can reach these files
        # (roadmap 3.9, TD-12). The uploaded source itself is not touched.
        for path in (original_path, markdown_path, metadata_path):
            path.unlink(missing_ok=True)

        shutil.rmtree(assets_dir, ignore_errors=True)

        raise


def process_pdf(
    source_path: str | Path,
    storage_root: str | Path,
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
) -> dict:
    """Backward-compatible PDF-only entry point."""

    source = Path(source_path)

    if source.suffix.lower() != ".pdf":
        raise ValueError("process_pdf accepts PDF files only.")

    return process_document(
        source_path=source,
        storage_root=storage_root,
        max_file_size=max_file_size,
    )
