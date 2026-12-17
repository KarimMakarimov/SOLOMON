from pathlib import Path

from docx import Document
from docx.text.paragraph import Paragraph
from docx.table import Table

from document_engine.models import ParsedDocument, ParsedPage


def _format_text(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\n", "<br>")
    )


def _format_paragraph(paragraph: Paragraph) -> str:
    """Preserve basic inline formatting."""

    parts = []

    for run in paragraph.runs:
        text = _format_text(run.text)

        if not text:
            continue

        if run.bold:
            text = f"**{text}**"

        if run.italic:
            text = f"*{text}*"

        if run.underline:
            text = f"<u>{text}</u>"

        parts.append(text)

    return "".join(parts).strip()


def _format_table(table: Table) -> str:
    """Convert a Word table into Markdown."""

    rows = []

    for row in table.rows:
        cells = [
            _format_text(" ".join(
                paragraph.text
                for paragraph in cell.paragraphs
            ).strip())
            for cell in row.cells
        ]

        rows.append(cells)

    if not rows:
        return ""

    column_count = max(len(row) for row in rows)

    for row in rows:
        row.extend([""] * (column_count - len(row)))

    header = rows[0]

    for index, value in enumerate(header):
        if not value:
            header[index] = f"Column {index + 1}"

    result = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * column_count) + " |",
    ]

    for row in rows[1:]:
        result.append("| " + " | ".join(row) + " |")

    return "\n".join(result)


def _extract_images(document, assets_dir: Path) -> list[str]:
    """Extract embedded images from Word document relationships."""

    assets_dir.mkdir(parents=True, exist_ok=True)

    references = []
    seen_parts = set()

    for relationship in document.part.rels.values():
        if not relationship.reltype.endswith("/image"):
            continue

        image_part = relationship.target_part

        part_name = str(image_part.partname)

        if part_name in seen_parts:
            continue

        seen_parts.add(part_name)

        extension = Path(part_name).suffix.lower()

        if extension not in {
            ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff"
        }:
            extension = ".bin"

        filename = f"docx_image_{len(references) + 1:03d}{extension}"
        image_path = assets_dir / filename

        image_path.write_bytes(image_part.blob)

        references.append(
            f"![Embedded image {len(references) + 1}]"
            f"({image_path.as_posix()})"
        )

    return references


def parse_docx(
    docx_path: str | Path,
    assets_dir: str | Path,
) -> ParsedDocument:
    """Parse DOCX into structured Markdown."""

    source = Path(docx_path)
    assets = Path(assets_dir)

    if not source.exists() or not source.is_file():
        raise FileNotFoundError("DOCX file not found.")

    if source.suffix.lower() != ".docx":
        raise ValueError("Only DOCX files are supported.")

    try:
        document = Document(str(source))
    except Exception as exc:
        raise ValueError(f"Unable to open DOCX: {exc}") from exc

    blocks = []
    headings = []
    table_count = 0

    for item in document.iter_inner_content():

        if isinstance(item, Paragraph):
            text = _format_paragraph(item)

            if not text:
                continue

            style = item.style.name if item.style else ""

            if style.startswith("Heading"):
                try:
                    level = int(style.split()[-1])
                    level = max(1, min(level, 6))
                except ValueError:
                    level = 2

                blocks.append(f"{'#' * (level + 2)} {text}")
                headings.append(text)

            elif "List Bullet" in style:
                blocks.append(f"- {text}")

            elif "List Number" in style:
                blocks.append(f"1. {text}")

            else:
                blocks.append(text)

        elif isinstance(item, Table):
            table_count += 1
            blocks.append(_format_table(item))

    image_references = _extract_images(document, assets)

    warnings = []

    if image_references:
        blocks.extend([
            "### Embedded Images",
            "",
            *image_references,
        ])

    if not blocks:
        warnings.append("The DOCX document contains no extractable content.")

    content = "\n\n".join(blocks)

    properties = document.core_properties

    metadata = {
        "title": properties.title,
        "author": properties.author,
        "subject": properties.subject,
        "headings": headings,
        "table_count": table_count,
        "image_count": len(image_references),
    }

    parsed_unit = ParsedPage(
        page_number=None,
        markdown=content,
        text_char_count=len(content),
        metadata={
            "heading_count": len(headings),
            "table_count": table_count,
            "image_count": len(image_references),
        },
        source_type="document",
        source_label="Document Content",
    )

    return ParsedDocument(
        page_count=0,
        metadata=metadata,
        pages=[parsed_unit],
        warnings=warnings,
        parser_version="python-docx 1.2.0",
        source_format="docx",
    )
