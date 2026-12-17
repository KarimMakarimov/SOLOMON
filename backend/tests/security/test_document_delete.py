"""Document deletion behind approval and the storage consistency check (roadmap 3.9, TD-12)."""

from __future__ import annotations

import contextlib
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import api
from document_engine import document_processor, document_storage, documents_router
from document_engine.document_storage import check_storage, delete_document, document_files
from security.approvals import ApprovalGate, ApprovalStatus, DecisionError, InMemoryApprovalStore
from tests.api_client import api_client

pytestmark = [pytest.mark.security, pytest.mark.unit]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def detached_gate(timeout_s=120):
    clock = Clock()
    gate = ApprovalGate(InMemoryApprovalStore(), timeout_s=timeout_s, clock=clock)
    gate._stale_expired = True
    return gate, clock


ARGS = {"document_id": "d1", "original_filename": "a.pdf"}


def open_delete(gate, arguments=ARGS):
    return gate.open(
        call_id="http-delete_document-d1", tool="delete_document", risk_level="high",
        policy_rule="action:delete_document", arguments=arguments, detached=True,
    )


# ------------------------------------------------------- detached approvals

def test_detached_request_is_decided_and_redeemed_once(audit_records):
    gate, _ = detached_gate()
    request = open_delete(gate)

    assert gate.decide(request.id, approve=True).status is ApprovalStatus.APPROVED
    redeemed = gate.redeem(request.id, tool="delete_document", arguments=ARGS)
    assert redeemed.id == request.id
    with pytest.raises(DecisionError) as again:
        gate.redeem(request.id, tool="delete_document", arguments=ARGS)

    assert again.value.status_code == 409
    assert [r["event"] for r in audit_records.records] == [
        "approval_requested", "approval_decided", "approval_redeemed",
    ]


@pytest.mark.parametrize(
    ("approve", "message"),
    [(None, "has not been approved yet"), (False, "was denied")],
)
def test_only_an_approved_request_can_be_redeemed(approve, message):
    gate, _ = detached_gate()
    request = open_delete(gate)
    if approve is not None:
        gate.decide(request.id, approve=approve)

    with pytest.raises(DecisionError, match=message) as raised:
        gate.redeem(request.id, tool="delete_document", arguments=ARGS)
    assert raised.value.status_code == 409


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("delete_document", {**ARGS, "document_id": "d2"}), ("other_action", ARGS)],
)
def test_approval_is_bound_to_the_action_and_its_arguments(tool, arguments):
    gate, _ = detached_gate()
    request = open_delete(gate)
    gate.decide(request.id, approve=True)

    with pytest.raises(DecisionError, match="different action") as raised:
        gate.redeem(request.id, tool=tool, arguments=arguments)
    assert raised.value.status_code == 403
    # The right action can still use it.
    gate.redeem(request.id, tool="delete_document", arguments=ARGS)


def test_expired_detached_request_cannot_be_approved(audit_records):
    gate, clock = detached_gate(timeout_s=60)
    request = open_delete(gate)
    clock.advance(61)

    with pytest.raises(DecisionError) as raised:
        gate.decide(request.id, approve=True)

    assert raised.value.status_code == 409
    assert gate.store.get(request.id).status is ApprovalStatus.EXPIRED
    assert "approval_expired" in [r["event"] for r in audit_records.records]


def test_pending_request_past_expiry_is_expired_on_redeem():
    gate, clock = detached_gate(timeout_s=60)
    request = open_delete(gate)
    clock.advance(60)

    with pytest.raises(DecisionError, match="expired"):
        gate.redeem(request.id, tool="delete_document", arguments=ARGS)
    assert gate.store.get(request.id).status is ApprovalStatus.EXPIRED


def test_approval_must_be_used_within_the_timeout():
    gate, clock = detached_gate(timeout_s=60)
    request = open_delete(gate)
    gate.decide(request.id, approve=True)
    clock.advance(61)

    with pytest.raises(DecisionError, match="ask again"):
        gate.redeem(request.id, tool="delete_document", arguments=ARGS)


def test_stream_requests_and_unknown_ids_cannot_be_redeemed():
    gate, _ = detached_gate()
    streamed = gate.open(
        call_id="c1", tool="delete_document", risk_level="high", policy_rule="risk:high", arguments=ARGS,
    )
    gate.decide(streamed.id, approve=True)

    with pytest.raises(DecisionError) as not_detached:
        gate.redeem(streamed.id, tool="delete_document", arguments=ARGS)
    with pytest.raises(DecisionError) as unknown:
        gate.redeem(str(uuid.uuid4()), tool="delete_document", arguments=ARGS)
    with pytest.raises(DecisionError) as malformed:
        gate.redeem("nope", tool="delete_document", arguments=ARGS)

    assert not_detached.value.status_code == 409
    assert unknown.value.status_code == malformed.value.status_code == 404


# ------------------------------------------------------------------ storage

def make_document(root: Path, document_id: str | None = None, name="report.pdf") -> tuple[str, dict]:
    document_id = document_id or str(uuid.uuid4())
    (root / "original").mkdir(parents=True, exist_ok=True)
    (root / "markdown").mkdir(exist_ok=True)
    (root / "metadata").mkdir(exist_ok=True)
    (root / "assets" / document_id).mkdir(parents=True, exist_ok=True)
    (root / "original" / f"{document_id}_{name}").write_bytes(b"%PDF" + b"x" * 96)
    (root / "markdown" / f"{document_id}.md").write_text("# text")
    (root / "metadata" / f"{document_id}.json").write_text("{}")
    (root / "assets" / document_id / "p1.png").write_bytes(b"png")
    storage = {
        "original": f"original/{document_id}_{name}",
        "markdown": f"markdown/{document_id}.md",
        "assets": f"assets/{document_id}",
    }
    return document_id, storage


def test_consistent_storage(tmp_path):
    document_id, storage = make_document(tmp_path)

    report = check_storage(tmp_path, [(document_id, storage)])

    assert report["consistent"] is True
    assert report["documents_in_database"] == report["documents_on_disk"] == 1


def test_orphans_missing_files_and_unsafe_paths_are_reported(tmp_path):
    kept, kept_storage = make_document(tmp_path)
    orphan, _ = make_document(tmp_path, name="old.pdf")
    broken, broken_storage = make_document(tmp_path)
    (tmp_path / broken_storage["markdown"]).unlink()
    unsafe = str(uuid.uuid4())
    rows = [
        (kept, kept_storage),
        (broken, broken_storage),
        (unsafe, {"original": "../../etc/passwd", "markdown": "markdown/x.md", "assets": "assets/x"}),
    ]

    report = check_storage(tmp_path, rows)

    assert report["consistent"] is False
    assert report["orphan_count"] == 1
    assert report["orphan_documents"][0]["document_id"] == orphan
    assert sorted(report["orphan_documents"][0]["files"]) == sorted([
        f"assets/{orphan}", f"markdown/{orphan}.md", f"metadata/{orphan}.json", f"original/{orphan}_old.pdf",
    ])
    assert report["orphan_bytes"] == 100 + 6 + 2 + 3
    assert report["rows_with_missing_files"][0] == {"document_id": broken, "missing": [broken_storage["markdown"]]}
    assert report["rows_with_unsafe_paths"] == [unsafe]


def test_unknown_entries_stale_uploads_and_trash_are_reported(tmp_path):
    make_document(tmp_path)
    (tmp_path / "markdown" / "notes.txt").write_text("?")
    (tmp_path / "stray.bin").write_bytes(b"?")
    stale = tmp_path / ".tmp" / "upload-old"
    stale.mkdir(parents=True)
    old = time.time() - 2 * 3600
    os.utime(stale, (old, old))
    (tmp_path / ".tmp" / "upload-now").mkdir()
    (tmp_path / ".trash" / "x-1").mkdir(parents=True)

    report = check_storage(tmp_path, [])

    assert report["unknown_entries"] == ["markdown/notes.txt", "stray.bin"]
    assert report["stale_uploads"] == [".tmp/upload-old"]
    assert report["trash_leftovers"] == [".trash/x-1"]


def test_check_reads_only(tmp_path):
    make_document(tmp_path)
    before = sorted(str(p) for p in tmp_path.rglob("*"))

    check_storage(tmp_path, [])

    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def test_document_files_stay_inside_the_root(tmp_path):
    document_id, storage = make_document(tmp_path)

    found = document_files(tmp_path, document_id, storage)

    assert len(found) == 4
    with pytest.raises(ValueError, match="escapes the storage root"):
        document_files(tmp_path, document_id, {"original": "../outside.pdf"})


class FakeConnection:
    """Stands in for a pooled connection: one documents row, optional failure."""

    def __init__(self, rows, fail_on_delete=False):
        self.rows = rows
        self.fail_on_delete = fail_on_delete
        self.committed = False

    def execute(self, query, params=()):
        document_id = params[0]
        if query.startswith("SELECT"):
            row = self.rows.get(document_id)
            return type("Result", (), {"fetchone": lambda self_: row})()
        if self.fail_on_delete:
            raise RuntimeError("database down")
        self.rows.pop(document_id, None)
        return None

    @contextlib.contextmanager
    def connect(self):
        snapshot = dict(self.rows)
        try:
            yield self
            self.committed = True
        except Exception:
            self.rows.clear()
            self.rows.update(snapshot)
            raise


def test_delete_removes_the_row_and_every_file(tmp_path):
    document_id, storage = make_document(tmp_path)
    other, other_storage = make_document(tmp_path)
    db = FakeConnection({document_id: ("report.pdf", storage), other: ("report.pdf", other_storage)})

    result = delete_document(document_id, tmp_path, connect=db.connect)

    assert result["files_removed"] == 4 and result["trash_emptied"] is True
    assert result["bytes_removed"] == 100 + 6 + 2 + 3
    assert document_id not in db.rows and db.committed
    assert check_storage(tmp_path, [(other, other_storage)])["consistent"] is True


def test_failed_database_delete_restores_the_files(tmp_path):
    document_id, storage = make_document(tmp_path)
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if ".trash" not in p.parts)
    db = FakeConnection({document_id: ("report.pdf", storage)}, fail_on_delete=True)

    with pytest.raises(RuntimeError, match="database down"):
        delete_document(document_id, tmp_path, connect=db.connect)

    after = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if ".trash" not in p.parts)
    assert after == before
    assert document_id in db.rows
    assert check_storage(tmp_path, [(document_id, storage)])["consistent"] is True


def test_unknown_document_is_not_deleted(tmp_path):
    db = FakeConnection({})

    assert delete_document(str(uuid.uuid4()), tmp_path, connect=db.connect) is None


# --------------------------------------------------------------- endpoint

@pytest.fixture
def delete_api(tmp_path, monkeypatch):
    gate, clock = detached_gate()
    monkeypatch.setattr(api, "APPROVAL_GATE", gate)
    monkeypatch.setattr(documents_router, "STORAGE_ROOT", tmp_path)
    document_id, storage = make_document(tmp_path)
    db = FakeConnection({document_id: ("report.pdf", storage)})
    monkeypatch.setattr(
        documents_router, "get_document",
        lambda doc_id: {"original_filename": "report.pdf"} if str(doc_id) in db.rows else None,
    )
    monkeypatch.setattr(
        documents_router, "delete_document",
        lambda doc_id, root: delete_document(doc_id, root, connect=db.connect),
    )
    return api_client(), document_id, db, tmp_path


def test_delete_needs_an_approval_then_removes_everything(delete_api, audit_records):
    client, document_id, db, root = delete_api

    first = client.delete(f"/documents/{document_id}")
    assert first.status_code == 202
    approval = first.json()["approval"]
    assert first.json()["status"] == "approval_required"
    assert approval["name"] == "delete_document" and approval["risk"] == "high"
    assert approval["reason"] == "action:delete_document"
    assert approval["expires_in_s"] == 120 and "report.pdf" in approval["arguments"]
    assert document_id in db.rows  # nothing deleted yet

    early = client.delete(f"/documents/{document_id}", params={"approval_id": approval["id"]})
    assert early.status_code == 409
    assert client.post(f"/approvals/{approval['id']}", json={"decision": "approve"}).status_code == 200

    done = client.delete(f"/documents/{document_id}", params={"approval_id": approval["id"]})
    assert done.status_code == 200
    assert done.json()["status"] == "deleted" and done.json()["files_removed"] == 4
    assert document_id not in db.rows
    assert check_storage(root, [])["consistent"] is True
    assert client.delete(f"/documents/{document_id}", params={"approval_id": approval["id"]}).status_code == 404

    events = [r["event"] for r in audit_records.records]
    assert events.count("document_delete_rejected") == 1
    deleted = audit_records.events("document_deleted")[0]
    assert deleted["document_id"] == document_id and deleted["approval_id"] == approval["id"]


def test_denied_delete_keeps_the_document(delete_api):
    client, document_id, db, root = delete_api
    approval = client.delete(f"/documents/{document_id}").json()["approval"]
    client.post(f"/approvals/{approval['id']}", json={"decision": "deny"})

    response = client.delete(f"/documents/{document_id}", params={"approval_id": approval["id"]})

    assert response.status_code == 409 and "denied" in response.json()["detail"]
    assert document_id in db.rows
    assert check_storage(root, [(document_id, db.rows[document_id][1])])["consistent"] is True


def test_approval_for_one_document_does_not_delete_another(delete_api, tmp_path):
    client, document_id, db, root = delete_api
    other, other_storage = make_document(root)
    db.rows[other] = ("report.pdf", other_storage)
    approval = client.delete(f"/documents/{document_id}").json()["approval"]
    client.post(f"/approvals/{approval['id']}", json={"decision": "approve"})

    response = client.delete(f"/documents/{other}", params={"approval_id": approval["id"]})

    assert response.status_code == 403
    assert other in db.rows and document_id in db.rows


def test_unknown_document_gives_404_without_an_approval(delete_api, audit_records):
    client, *_ = delete_api

    assert client.delete(f"/documents/{uuid.uuid4()}").status_code == 404
    assert audit_records.events("approval_requested") == []


# ------------------------------------------------------- upload clean-up

def test_failed_processing_leaves_no_files(tmp_path, monkeypatch):
    source = tmp_path / "in" / "broken.pdf"
    source.parent.mkdir()
    source.write_bytes(b"%PDF-1.4 broken")
    root = tmp_path / "storage"

    def failing_parser(path, assets_dir):
        (assets_dir / "half.png").write_bytes(b"x")
        raise ValueError("cannot parse")

    monkeypatch.setitem(document_processor.PARSER_REGISTRY, ".pdf", {"format": "pdf", "parser": failing_parser})
    monkeypatch.setattr(document_processor, "_validate_source", lambda path, extension: None)

    with pytest.raises(ValueError, match="cannot parse"):
        document_processor.process_document(source, root)

    assert [p for p in root.rglob("*") if p.is_file()] == []
    assert source.exists()  # the uploaded source is not touched
    assert check_storage(root, [])["consistent"] is True


def test_failed_database_insert_cleans_up_every_file(tmp_path, monkeypatch):
    document_id, storage = make_document(tmp_path)
    monkeypatch.setattr(documents_router, "STORAGE_ROOT", tmp_path)

    documents_router._cleanup_processed_files({"document_id": document_id, "storage": storage})

    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []
    assert check_storage(tmp_path, [])["orphan_count"] == 0


def test_startup_summary_counts(tmp_path):
    make_document(tmp_path)

    summary = document_storage.summary(check_storage(tmp_path, []))

    assert summary["consistent"] is False and summary["orphan_documents"] == 1
    assert set(summary) >= {"rows_with_missing_files", "trash_leftovers", "stale_uploads"}


# ------------------------------------------------- real PostgreSQL (temp schema)

@pytest.mark.requires_db
@pytest.mark.integration
def test_delete_and_check_against_postgres(tmp_path):
    psycopg = pytest.importorskip("psycopg")
    import database
    import migrations
    from psycopg.types.json import Jsonb

    try:
        admin = database.connect_direct(autocommit=True)
    except (ValueError, psycopg.Error) as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    schema = f"solomon_test_{uuid.uuid4().hex[:12]}"
    admin.execute(f'CREATE SCHEMA "{schema}"')
    try:
        migrations.apply(admin, schema=schema)
        document_id, storage = make_document(tmp_path)
        admin.execute(
            f'INSERT INTO "{schema}".documents (document_id, original_filename, file_type, sha256, '
            "size_bytes, storage) VALUES (%s, 'report.pdf', 'pdf', %s, 100, %s)",
            (document_id, "0" * 64, Jsonb(storage)),
        )

        @contextlib.contextmanager
        def connect():
            with database.connect_direct() as connection:
                connection.execute(f'SET search_path TO "{schema}"')
                yield connection

        assert document_storage.run_check(tmp_path, connect=connect)["consistent"] is True
        result = delete_document(document_id, tmp_path, connect=connect)

        assert result["files_removed"] == 4 and result["original_filename"] == "report.pdf"
        assert admin.execute(f'SELECT count(*) FROM "{schema}".documents').fetchone()[0] == 0
        assert document_storage.run_check(tmp_path, connect=connect)["consistent"] is True
    finally:
        admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.close()
