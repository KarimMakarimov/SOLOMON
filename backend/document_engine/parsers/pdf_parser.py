from pathlib import Path
from typing import Any

import pymupdf

from document_engine.models import ParsedDocument, ParsedPage


def _safe_bbox(value: Any) -> list[float] | None:
    if value is None:
        return None

    try:
        return [float(item) for item in value]
    except (TypeError, ValueError):
        return None


def _extract_page_metadata(chunk: dict) -> dict:
    page_boxes = []

    for box in chunk.get("page_boxes", []):
        page_boxes.append({
            "index": box.get("index"),
            "class": box.get("class"),
            "bbox": _safe_bbox(box.get("bbox")),
            "position": list(box.get("pos", [])),
        })

    tables = []

    for table in chunk.get("tables", []):
        tables.append({
            "bbox": _safe_bbox(table.get("bbox")),
            "row_count": table.get("row_count"),
            "col_count": table.get("col_count"),
        })

    images = []

    for image in chunk.get("images", []):
        images.append({
            "bbox": _safe_bbox(image.get("bbox")),
            "width": image.get("width"),
            "height": image.get("height"),
            "xref": image.get("xref"),
        })

    return {
        "toc_items": chunk.get("toc_items", []),
        "page_boxes": page_boxes,
        "tables": tables,
        "images": images,
    }


def parse_pdf(
    pdf_path: str | Path,
    assets_dir: str | Path,
) -> ParsedDocument:
    """Extract a PDF into page-level Markdown without modifying the original."""

    source = Path(pdf_path)

    if not source.exists() or not source.is_file():
        raise FileNotFoundError(f"PDF file not found: {source}")

    if source.suffix.lower() != ".pdf":
        raise ValueError("Only PDF files are supported.")

    if source.stat().st_size == 0:
        raise ValueError("The PDF file is empty.")

    with source.open("rb") as file:
        header = file.read(1024)

    if b"%PDF-" not in header:
        raise ValueError("The file does not have a valid PDF signature.")

    assets = Path(assets_dir)
    assets.mkdir(parents=True, exist_ok=True)

    try:
        document = pymupdf.open(str(source))
    except Exception as exc:
        raise ValueError(f"Unable to open PDF: {exc}") from exc

    with document:
        if document.needs_pass:
            raise PermissionError(
                "The PDF is password-protected and requires a password."
            )

        page_count = document.page_count

        if page_count == 0:
            raise ValueError("The PDF contains no pages.")

        document_metadata = dict(document.metadata or {})

        try:
            chunks = document.to_markdown(
                page_chunks=True,
                write_images=True,
                image_path=str(assets.resolve()),
                filename=source.stem,
                image_format="png",
                use_ocr=False,
                force_text=True,
                show_progress=False,
            )
        except Exception as exc:
            raise RuntimeError(
                f"PDF to Markdown conversion failed: {exc}"
            ) from exc

        if not isinstance(chunks, list):
            raise RuntimeError(
                "Unexpected parser output: expected page chunks."
            )

        if len(chunks) != page_count:
            raise RuntimeError(
                f"Expected {page_count} page chunks, got {len(chunks)}."
            )

        parsed_pages: list[ParsedPage] = []
        warnings: list[str] = []

        for index, chunk in enumerate(chunks):
            chunk_metadata = chunk.get("metadata") or {}
            page_number = int(
                chunk_metadata.get("page_number", index + 1)
            )

            markdown = (chunk.get("text") or "").strip()

            page = document.load_page(page_number - 1)
            raw_text = page.get_text("text").strip()
            text_char_count = len(raw_text)

            needs_ocr = text_char_count < 20

            if needs_ocr:
                warnings.append(
                    f"Page {page_number}: little or no extractable text. "
                    "OCR may be required."
                )

            parsed_pages.append(
                ParsedPage(
                    page_number=page_number,
                    markdown=markdown,
                    text_char_count=text_char_count,
                    needs_ocr=needs_ocr,
                    metadata=_extract_page_metadata(chunk),
                )
            )

        return ParsedDocument(
            page_count=page_count,
            metadata=document_metadata,
            pages=parsed_pages,
            warnings=warnings,
            parser_version=getattr(
                pymupdf, "__version__", "unknown"
            ),
        )
