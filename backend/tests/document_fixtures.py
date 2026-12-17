"""Small documents generated in tests (roadmap 3.10, TD-20).

Every fixture is built from code at test time, so the repository holds no
binary samples and each test states exactly what its input contains.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path


def png_bytes(size: int = 8, gray: int = 180) -> bytes:
    import pymupdf

    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, size, size), 0)
    pixmap.clear_with(gray)
    return pixmap.tobytes("png")


def make_pdf(
    path: Path,
    pages: list[str] = ("First page about solar panels and inverters.", "Second page: battery storage."),
    *,
    image: bool = False,
    password: str | None = None,
) -> Path:
    import pymupdf

    document = pymupdf.open()
    for text in pages:
        page = document.new_page()
        if text:
            page.insert_text((72, 72), text, fontsize=11)
        if image:
            page.insert_image(pymupdf.Rect(72, 120, 272, 320), stream=png_bytes(64))
    options = {}
    if password:
        options = {
            "encryption": pymupdf.PDF_ENCRYPT_AES_256,
            "owner_pw": password,
            "user_pw": password,
        }
    document.save(path, **options)
    document.close()
    return path


def make_docx(path: Path, *, image: bool = True, empty: bool = False) -> Path:
    from docx import Document
    from docx.shared import Inches

    document = Document()
    document.core_properties.title = "Quarterly report"
    document.core_properties.author = "Test Author"
    if not empty:
        document.add_heading("Revenue overview", level=1)
        paragraph = document.add_paragraph("Revenue grew ")
        paragraph.add_run("strongly").bold = True
        paragraph.add_run(" in ")
        paragraph.add_run("Q3").italic = True
        document.add_heading("Details", level=2)
        document.add_paragraph("First point", style="List Bullet")
        document.add_paragraph("Step one", style="List Number")
        table = document.add_table(rows=3, cols=2)
        for row, values in enumerate([("Region", ""), ("North | East", "120"), ("South", "80")]):
            for column, value in enumerate(values):
                table.cell(row, column).text = value
        if image:
            document.add_picture(io.BytesIO(png_bytes(16)), width=Inches(0.5))
    document.save(path)
    return path


def make_pptx(path: Path, *, empty_slide: bool = True) -> Path:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    presentation = Presentation()
    presentation.core_properties.title = "Roadmap deck"

    slide = presentation.slides.add_slide(presentation.slide_layouts[1])  # title + content
    slide.shapes.title.text = "Product roadmap"
    body = slide.placeholders[1].text_frame
    body.text = "Launch in spring"
    sub = body.add_paragraph()
    sub.text = "Beta with ten customers"
    sub.level = 1

    slide = presentation.slides.add_slide(presentation.slide_layouts[5])  # title only
    slide.shapes.title.text = "Numbers"
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    table.cell(0, 0).text = "Metric"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "Users"
    table.cell(1, 1).text = "1 200"
    slide.shapes.add_picture(io.BytesIO(png_bytes(16)), Inches(6), Inches(2))
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(Inches(1), Inches(4), Inches(2), Inches(1)).text_frame.text = "Grouped note"
    chart_data = CategoryChartData()
    chart_data.categories = ["Q1", "Q2"]
    chart_data.add_series("Sales", (1, 2))
    slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(5), Inches(4), Inches(3), Inches(2), chart_data
    ).name = "Sales chart"

    if empty_slide:
        presentation.slides.add_slide(presentation.slide_layouts[6])  # blank

    presentation.save(path)
    return path


def make_xlsx(path: Path, *, rows: int = 0) -> Path:
    from datetime import date

    from openpyxl import Workbook

    workbook = Workbook()
    workbook.properties.title = "Budget"
    sheet = workbook.active
    sheet.title = "Budget"
    sheet.append(["Item", "Amount", "Paid", "Due"])
    sheet.append(["Rent | office", 1200.5, True, date(2026, 1, 31)])
    sheet.append(["Line\nbreak", 300, False, None])
    sheet["B4"] = "=SUM(B2:B3)"
    sheet["A6"] = "Docs"
    sheet["A6"].hyperlink = "https://example.com/docs"
    sheet.merge_cells("C6:D6")

    hidden = workbook.create_sheet("Hidden data")
    hidden["A1"] = "secret-ish"
    hidden.sheet_state = "hidden"

    if rows:
        big = workbook.create_sheet("Big")
        for row in range(1, rows + 1):
            big.append([row, row * 2, row * 3])

    workbook.save(path)
    return path


def rewrite_zip(source: Path, target: Path, *, add: dict[str, bytes] | None = None,
                drop: set[str] = frozenset(), compress: int = zipfile.ZIP_DEFLATED) -> Path:
    """Copy an OOXML package, adding or dropping members."""

    with zipfile.ZipFile(source) as original, zipfile.ZipFile(target, "w", compress) as copy:
        for item in original.infolist():
            if item.filename not in drop:
                copy.writestr(item.filename, original.read(item.filename))
        for name, data in (add or {}).items():
            copy.writestr(name, data)
    return target


def lie_about_size(path: Path, member: str, declared: int) -> Path:
    """Rewrite the uncompressed size a ZIP declares for one member.

    Both the local header and the central directory are patched, as an
    attacker would, so ``ZipInfo.file_size`` reports ``declared``.
    """

    import struct

    data = bytearray(path.read_bytes())
    name = member.encode()
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo(member)
    local = info.header_offset
    assert data[local:local + 4] == b"PK\x03\x04"
    struct.pack_into("<I", data, local + 22, declared)
    central = data.find(b"PK\x01\x02" + bytes(), 0)
    while central != -1:
        name_length = struct.unpack_from("<H", data, central + 28)[0]
        if data[central + 46:central + 46 + name_length] == name:
            struct.pack_into("<I", data, central + 24, declared)
            break
        central = data.find(b"PK\x01\x02", central + 4)
    path.write_bytes(bytes(data))
    return path
