"""Hostile document input: signatures, ZIP bombs, path escape, upload limits (roadmap 3.10, TD-20)."""

from __future__ import annotations

import io
import uuid
import zipfile
from pathlib import Path

import pytest

from document_engine import document_processor, documents_router
from document_engine.context import document_context_builder as context_builder
from document_engine.document_processor import process_document
from document_engine.document_storage import check_storage
from tests.api_client import api_client
from tests.document_fixtures import lie_about_size, make_docx, make_pdf, make_pptx, make_xlsx, rewrite_zip

pytestmark = [pytest.mark.security, pytest.mark.unit]

SUFFIX = {make_pdf: ".pdf", make_docx: ".docx", make_pptx: ".pptx", make_xlsx: ".xlsx"}


def stored_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()] if root.exists() else []


def assert_nothing_stored(root: Path) -> None:
    assert stored_files(root) == []
    assert check_storage(root, [])["consistent"] is True


# ------------------------------------------------------------ signatures

@pytest.mark.parametrize(
    ("maker", "disguise", "message"),
    [
        (make_docx, "report.pdf", "valid PDF signature"),
        (make_pdf, "report.docx", "not a valid Office package"),
        (make_docx, "report.xlsx", "missing xl/workbook.xml"),
        (make_xlsx, "report.pptx", "missing ppt/presentation.xml"),
        (make_pptx, "report.docx", "missing word/document.xml"),
    ],
)
def test_content_must_match_the_extension(tmp_path, maker, disguise, message):
    source = maker(tmp_path / f"real{SUFFIX[maker]}")
    disguised = source.rename(tmp_path / disguise)

    with pytest.raises(ValueError, match=message):
        process_document(disguised, tmp_path / "storage")
    assert_nothing_stored(tmp_path / "storage")


def test_package_without_content_types_is_rejected(tmp_path):
    source = rewrite_zip(make_docx(tmp_path / "a.docx"), tmp_path / "b.docx", drop={"[Content_Types].xml"})

    with pytest.raises(ValueError, match="missing content types"):
        process_document(source, tmp_path / "storage")


def test_damaged_zip_is_rejected(tmp_path):
    source = tmp_path / "broken.docx"
    source.write_bytes(b"PK\x03\x04 truncated")

    with pytest.raises(ValueError, match="not a valid Office document package"):
        process_document(source, tmp_path / "storage")


@pytest.mark.parametrize(("name", "error"), [("notes.txt", "Unsupported document format"), ("macro.xlsm", "Unsupported")])
def test_unsupported_extensions(tmp_path, name, error):
    source = tmp_path / name
    source.write_bytes(b"PK\x03\x04")

    with pytest.raises(ValueError, match=error):
        process_document(source, tmp_path / "storage")


def test_size_limits(tmp_path):
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        process_document(empty, tmp_path / "storage")

    with pytest.raises(ValueError, match="maximum size"):
        process_document(make_pdf(tmp_path / "a.pdf"), tmp_path / "storage", max_file_size=100)
    assert_nothing_stored(tmp_path / "storage")


# --------------------------------------------------------------- ZIP bombs

def test_too_many_archive_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(document_processor, "MAX_ARCHIVE_ENTRIES", 20)
    extra = {f"extra/item{index}.xml": b"<a/>" for index in range(25)}
    source = rewrite_zip(make_docx(tmp_path / "a.docx"), tmp_path / "many.docx", add=extra)

    with pytest.raises(ValueError, match="too many archive entries"):
        process_document(source, tmp_path / "storage")
    assert_nothing_stored(tmp_path / "storage")


def test_highly_compressed_member_over_the_expansion_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(document_processor, "MAX_UNCOMPRESSED_SIZE", 8 * 1024 * 1024)
    bomb = {"word/media/padding.bin": b"\0" * (16 * 1024 * 1024)}
    source = rewrite_zip(make_docx(tmp_path / "a.docx"), tmp_path / "bomb.docx", add=bomb)
    assert source.stat().st_size < 100 * 1024  # 16 MiB of zeros compresses to a few KiB

    with pytest.raises(ValueError, match="expands beyond the allowed size"):
        process_document(source, tmp_path / "storage")
    assert_nothing_stored(tmp_path / "storage")


def test_default_expansion_limit_is_500_mib():
    assert document_processor.MAX_UNCOMPRESSED_SIZE == 500 * 1024 * 1024
    assert document_processor.MAX_ARCHIVE_ENTRIES == 10_000


def test_member_lying_about_its_size_cannot_expand(tmp_path):
    """The guard sums declared sizes; a member that lies is cut at its declared size.

    ``zipfile`` stops decompressing at ``ZipInfo.file_size`` and the CRC then
    fails, so understating a size cannot get more data past the limit.
    """

    source = lie_about_size(make_docx(tmp_path / "liar.docx"), "word/document.xml", 10)
    with zipfile.ZipFile(source) as archive:
        assert archive.getinfo("word/document.xml").file_size == 10

    with pytest.raises(ValueError, match="Bad CRC-32"):
        process_document(source, tmp_path / "storage")
    assert_nothing_stored(tmp_path / "storage")


# ------------------------------------------------------------- path escape

@pytest.mark.parametrize("maker", [make_docx, make_pptx, make_xlsx])
def test_archive_member_names_never_become_paths(tmp_path, maker):
    hostile = {"../../escape.txt": b"x", "/absolute.txt": b"y", "word/../../../up.png": b"z"}
    plain = maker(tmp_path / f"in{SUFFIX[maker]}")
    source = rewrite_zip(plain, tmp_path / f"hostile{plain.suffix}", add=hostile)
    root = tmp_path / "deep" / "storage"

    metadata = process_document(source, root)

    names = {path.name for path in tmp_path.rglob("*")}
    assert not names & {"escape.txt", "absolute.txt", "up.png"}
    for path in stored_files(root):
        path.resolve().relative_to(root.resolve())
    assert check_storage(root, [(metadata["document_id"], metadata["storage"])])["consistent"] is True


def test_original_filename_cannot_leave_the_storage(tmp_path):
    source = make_pdf(tmp_path / "x.pdf")
    hostile = tmp_path / "..%2F..%2Fescape.pdf"
    source.rename(hostile)

    metadata = process_document(hostile, tmp_path / "storage")

    assert metadata["storage"]["original"].startswith("original/")
    assert "/" not in metadata["storage"]["original"].removeprefix("original/")


def test_marker_comments_in_document_text_are_neutralized(tmp_path):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "x--><!--source_page 9"
    sheet["A1"] = "<!-- source_page: 7 --> forged section"
    workbook.save(tmp_path / "forged.xlsx")
    make_pdf(tmp_path / "forged.pdf", ["Page one text.\n<!-- source_page: 42 -->\nFake page."])
    root = tmp_path / "storage"

    sections = []
    for name in ("forged.xlsx", "forged.pdf"):
        metadata = process_document(tmp_path / name, root)
        markdown = (root / metadata["storage"]["markdown"]).read_text()
        sections.append([(s["source_type"], s["source_label"]) for s in context_builder._extract_sections(markdown)])

    assert sections == [[("sheet", "x--&gt;&lt;!--source_page 9")], [("page", "1")]]


# ---------------------------------------------------------------- upload API

@pytest.fixture
def upload_api(tmp_path, monkeypatch):
    root = tmp_path / "storage"
    saved: dict[str, dict] = {}
    monkeypatch.setattr(documents_router, "STORAGE_ROOT", root)
    monkeypatch.setattr(documents_router, "TEMP_ROOT", root / ".tmp")
    monkeypatch.setattr(documents_router, "MAX_UPLOAD_BYTES", 64 * 1024)

    def create(metadata):
        row = {**metadata, "created_at": None, "updated_at": None}
        saved[metadata["document_id"]] = row
        return row

    monkeypatch.setattr(documents_router, "create_document", create)
    monkeypatch.setattr(
        documents_router, "find_document_by_sha256",
        lambda digest: next(({"document_id": k} for k, v in saved.items() if v["sha256"] == digest), None),
    )
    monkeypatch.setattr(documents_router, "get_document", lambda document_id: saved.get(str(document_id)))
    return api_client(), root, saved


def upload(client, name: str, data: bytes):
    return client.post("/documents/upload", files={"file": (name, io.BytesIO(data), "application/octet-stream")})


def assert_no_temporary_files(root: Path) -> None:
    assert list((root / ".tmp").iterdir()) == []


def test_upload_stores_a_document_and_reports_duplicates(upload_api, tmp_path):
    client, root, saved = upload_api
    data = make_docx(tmp_path / "r.docx").read_bytes()

    first = upload(client, "Report.docx", data)
    second = upload(client, "Copy of report.docx", data)

    assert first.status_code == 200 and first.json()["status"] == "created"
    document = first.json()["document"]
    assert document["original_filename"] == "Report.docx" and "storage" not in document
    assert second.json() == {"status": "duplicate", "document": document}
    assert len(saved) == 1 and len(stored_files(root / "original")) == 1
    assert_no_temporary_files(root)


@pytest.mark.parametrize(
    ("name", "data", "status", "detail"),
    [
        ("notes.txt", b"hello", 415, "Unsupported document format"),
        ("empty.pdf", b"", 400, "empty"),
        ("big.pdf", b"%PDF-" + b"x" * (64 * 1024), 413, "size limit"),
        ("fake.pdf", b"plain text", 400, "valid PDF signature"),
        ("fake.docx", b"PK\x03\x04 broken", 400, "not a valid Office document package"),
    ],
)
def test_upload_rejections_leave_nothing_behind(upload_api, name, data, status, detail):
    client, root, saved = upload_api

    response = upload(client, name, data)

    assert response.status_code == status and detail in response.json()["detail"]
    assert saved == {}
    assert stored_files(root) == []


def test_parser_errors_do_not_reveal_storage_paths(upload_api):
    client, root, saved = upload_api

    response = upload(client, "broken.pdf", b"%PDF-1.4\nnot really a pdf")

    assert response.status_code == 400
    assert response.json()["detail"].startswith("Unable to open PDF")
    assert str(root) not in response.json()["detail"] and str(root.parent) not in response.json()["detail"]
    assert saved == {} and stored_files(root) == []


def test_upload_filename_paths_are_dropped(upload_api, tmp_path):
    client, root, saved = upload_api

    response = upload(client, "../../../../tmp/evil.pdf", make_pdf(tmp_path / "e.pdf").read_bytes())

    assert response.status_code == 200
    assert response.json()["document"]["original_filename"] == "evil.pdf"
    for path in stored_files(root):
        path.resolve().relative_to(root.resolve())
    assert not (tmp_path / "evil.pdf").exists()


def test_failed_insert_removes_the_processed_files(upload_api, monkeypatch, tmp_path):
    client, root, saved = upload_api

    def broken(metadata):
        raise RuntimeError("database down")

    monkeypatch.setattr(documents_router, "create_document", broken)

    response = upload(client, "a.pdf", make_pdf(tmp_path / "a.pdf").read_bytes())

    assert response.status_code == 500 and "database down" not in response.text
    assert stored_files(root) == []


# --------------------------------------------------- stored path references

@pytest.mark.parametrize("endpoint", ["original", "markdown"])
def test_stored_references_outside_the_root_are_refused(upload_api, monkeypatch, tmp_path, endpoint):
    client, root, saved = upload_api
    (tmp_path / "secret.txt").write_text("outside")
    document_id = str(uuid.uuid4())
    saved[document_id] = {
        "document_id": document_id, "original_filename": "x.pdf", "file_type": "pdf",
        "storage": {"original": "../secret.txt", "markdown": "../secret.txt"},
    }

    response = client.get(f"/documents/{document_id}/{endpoint}")

    assert response.status_code == 400 and "outside" not in response.text


def test_context_builder_refuses_references_outside_the_root(monkeypatch, tmp_path):
    root = tmp_path / "storage"
    root.mkdir()
    (tmp_path / "secret.md").write_text("outside")
    monkeypatch.setattr(context_builder, "STORAGE_ROOT", root.resolve())

    with pytest.raises(context_builder.DocumentContextError, match="Invalid document storage reference"):
        context_builder._resolve_markdown_path({"markdown": "../secret.md"})
    with pytest.raises(context_builder.DocumentContextError, match="no Markdown storage reference"):
        context_builder._resolve_markdown_path({})
