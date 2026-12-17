from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from document_engine.models import ParsedDocument, ParsedPage


SUPPORTED_IMAGE_EXTENSIONS = {
    "png", "jpg", "jpeg", "gif", "bmp", "tif", "tiff",
    "svg", "emf", "wmf",
}


def _escape_markdown(text: str) -> str:
    """Escape characters that can break Markdown tables."""
    return (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", "\n")
        .replace("\n", "<br>")
    )


def _format_paragraph(paragraph: Any) -> str:
    """Preserve basic formatting of PowerPoint text runs."""
    parts = []

    for run in paragraph.runs:
        text = _escape_markdown(run.text)

        if not text:
            continue

        if run.font.bold:
            text = f"**{text}**"

        if run.font.italic:
            text = f"*{text}*"

        if run.font.underline:
            text = f"<u>{text}</u>"

        parts.append(text)

    if parts:
        return "".join(parts).strip()

    return _escape_markdown(paragraph.text).strip()


def _format_text_frame(text_frame: Any) -> str:
    """Convert a text frame into Markdown paragraphs and lists."""
    result = []

    for paragraph in text_frame.paragraphs:
        text = _format_paragraph(paragraph)

        if not text:
            continue

        style_name = ""

        try:
            style_name = paragraph.style.name.lower()
        except (AttributeError, ValueError):
            pass

        if "bullet" in style_name or paragraph.level > 0:
            indentation = "  " * paragraph.level
            text = f"{indentation}- {text}"

        result.append(text)

    return "\n\n".join(result)


def _format_table(table: Any) -> str:
    """Convert a PowerPoint table into Markdown."""
    rows = []

    for row in table.rows:
        cells = []

        for cell in row.cells:
            text = " ".join(
                paragraph.text
                for paragraph in cell.text_frame.paragraphs
            ).strip()

            cells.append(_escape_markdown(text))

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


def _extract_picture(
    shape: Any,
    assets_dir: Path,
    slide_number: int,
    image_number: int,
) -> str:
    """Save an embedded PowerPoint image and return its Markdown reference."""

    image = shape.image

    extension = image.ext.lower().lstrip(".")

    if extension not in SUPPORTED_IMAGE_EXTENSIONS:
        extension = "bin"

    filename = (
        f"slide_{slide_number:03d}_image_{image_number:03d}.{extension}"
    )

    image_path = assets_dir / filename
    image_path.write_bytes(image.blob)

    return f"![Slide {slide_number} image]({image_path.as_posix()})"


def _extract_shape_content(
    shape: Any,
    assets_dir: Path,
    slide_number: int,
    image_counter: list[int],
    warnings: list[str],
) -> list[str]:
    """Extract supported content from a shape, including grouped shapes."""

    blocks = []

    if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
        for child in shape.shapes:
            blocks.extend(
                _extract_shape_content(
                    child,
                    assets_dir,
                    slide_number,
                    image_counter,
                    warnings,
                )
            )

        return blocks

    if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
        image_counter[0] += 1

        reference = _extract_picture(
            shape,
            assets_dir,
            slide_number,
            image_counter[0],
        )

        blocks.append(reference)
        return blocks

    if getattr(shape, "has_table", False):
        table_markdown = _format_table(shape.table)

        if table_markdown:
            blocks.append(table_markdown)

        return blocks

    if getattr(shape, "has_chart", False):
        warnings.append(
            f"Slide {slide_number}: chart '{shape.name}' "
            "was detected but its underlying data was not extracted."
        )

        blocks.append(
            f"_[Chart detected: {shape.name}. "
            "Chart data extraction is not implemented yet.]_"
        )

        return blocks

    if getattr(shape, "has_text_frame", False):
        text = _format_text_frame(shape.text_frame)

        if text:
            blocks.append(text)

    return blocks


def parse_pptx(
    pptx_path: str | Path,
    assets_dir: str | Path,
) -> ParsedDocument:
    """Extract a PowerPoint presentation into slide-level Markdown."""

    source = Path(pptx_path)
    assets = Path(assets_dir)

    if not source.exists() or not source.is_file():
        raise FileNotFoundError("PPTX file not found.")

    if source.suffix.lower() != ".pptx":
        raise ValueError("Only PPTX files are supported.")

    if source.stat().st_size == 0:
        raise ValueError("The PPTX file is empty.")

    with source.open("rb") as file:
        header = file.read(4096)

    # A PPTX file is an OOXML ZIP package.
    if not header.startswith(b"PK"):
        raise ValueError("The file is not a valid PPTX package.")

    assets.mkdir(parents=True, exist_ok=True)

    try:
        presentation = Presentation(str(source))
    except Exception as exc:
        raise ValueError(f"Unable to open PPTX: {exc}") from exc

    slide_count = len(presentation.slides)

    if slide_count == 0:
        raise ValueError("The presentation contains no slides.")

    warnings = []
    parsed_slides = []

    total_images = 0
    total_tables = 0
    total_charts = 0

    for slide_number, slide in enumerate(
        presentation.slides,
        start=1,
    ):
        blocks = []
        image_counter = [0]

        title_shape = slide.shapes.title
        title_shape_id = (
            title_shape.shape_id if title_shape is not None else None
        )

        for shape in slide.shapes:
            shape_blocks = _extract_shape_content(
                shape=shape,
                assets_dir=assets,
                slide_number=slide_number,
                image_counter=image_counter,
                warnings=warnings,
            )

            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                blocks.extend(shape_blocks)
                continue

            if (
                title_shape_id is not None
                and shape.shape_id == title_shape_id
            ):
                for block in shape_blocks:
                    blocks.append(f"### {block}")
            else:
                blocks.extend(shape_blocks)

            if getattr(shape, "has_table", False):
                total_tables += 1

            if getattr(shape, "has_chart", False):
                total_charts += 1

        total_images += image_counter[0]

        content = "\n\n".join(blocks).strip()

        if not content:
            warnings.append(
                f"Slide {slide_number} contains no extractable text."
            )

        parsed_slides.append(
            ParsedPage(
                page_number=None,
                markdown=content,
                text_char_count=len(content),
                metadata={
                    "slide_id": slide.slide_id,
                    "shape_count": len(slide.shapes),
                    "image_count": image_counter[0],
                },
                source_type="slide",
                source_label=f"Slide {slide_number}",
            )
        )

    properties = presentation.core_properties

    metadata = {
        "title": properties.title,
        "author": properties.author,
        "subject": properties.subject,
        "slide_count": slide_count,
        "image_count": total_images,
        "table_count": total_tables,
        "chart_count": total_charts,
        "slide_width_emu": presentation.slide_width,
        "slide_height_emu": presentation.slide_height,
    }

    return ParsedDocument(
        page_count=0,
        metadata=metadata,
        pages=parsed_slides,
        warnings=warnings,
        parser_version="python-pptx 1.0.2",
        source_format="pptx",
    )
