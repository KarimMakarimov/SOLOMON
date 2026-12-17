import os
from pathlib import Path

from document_engine.models import ParsedDocument


def _neutralize_comments(text: str) -> str:
    """Keep document text from opening or closing HTML comments.

    The Markdown carries its structure in comments (``<!-- source_page: N -->``
    and the header). Text from the document, a sheet or slide label or the
    file name must not be able to forge or close one, or the context builder
    would cite pages that do not exist (roadmap 3.10). The entities still
    render as ``<!--`` / ``-->`` in a Markdown viewer.
    """

    return text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def build_markdown(
    document: ParsedDocument,
    document_id: str,
    original_filename: str,
    assets_dir: str | Path,
    output_path: str | Path,
) -> str:
    """Build structured Markdown with source references."""

    assets_path = Path(assets_dir).resolve()
    markdown_path = Path(output_path).resolve()

    relative_assets = Path(
        os.path.relpath(assets_path, markdown_path.parent)
    ).as_posix()

    original_filename = _neutralize_comments(
        original_filename.replace("\n", " ").replace("\r", " ")
    )

    lines = [
        f"<!-- document_id: {document_id} -->",
        f"<!-- original_filename: {original_filename} -->",
        f"<!-- source_format: {document.source_format} -->",
        "",
        f"# {original_filename}",
        "",
        f"> Document ID: `{document_id}`",
        f"> Format: {document.source_format.upper()}",
    ]

    if document.page_count > 0:
        lines.append(f"> Pages: {document.page_count}")
    else:
        lines.append(f"> Content units: {document.unit_count}")

    lines.extend([
        f"> Parser version: {document.parser_version}",
        "",
        "---",
        "",
    ])

    for unit in document.pages:
        content = _neutralize_comments(unit.markdown.strip())

        if str(assets_path) in content:
            content = content.replace(
                str(assets_path),
                relative_assets,
            )

        if unit.page_number is not None:
            lines.extend([
                f"<!-- source_page: {unit.page_number} -->",
                "",
                f"## Page {unit.page_number}",
                "",
            ])
        else:
            label = unit.source_label or "Content"

            safe_label = _neutralize_comments(
                label.replace("\n", " ")
                .replace("\r", " ")
            )

            lines.extend([
                f"<!-- source_{unit.source_type}: {safe_label} -->",
                "",
                f"## {safe_label}",
                "",
            ])

        if content:
            lines.append(content)
        else:
            lines.append("_No extractable content found._")

        lines.extend(["", "---", ""])

    if document.warnings:
        lines.extend([
            "## Processing warnings",
            "",
        ])

        for warning in document.warnings:
            lines.append(f"- {_neutralize_comments(warning)}")

    return "\n".join(lines).strip() + "\n"


def write_markdown(
    content: str,
    output_path: str | Path,
) -> Path:
    """Write Markdown atomically."""

    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)

    temporary = destination.with_name(destination.name + ".tmp")

    try:
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(destination)
    finally:
        if temporary.exists():
            temporary.unlink()

    return destination
