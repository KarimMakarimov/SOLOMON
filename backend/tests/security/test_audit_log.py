"""Audit trail (roadmap 3.5): JSONL file, hash chain, rotation, recorder, API wiring."""

from __future__ import annotations

import dataclasses
import json
import logging
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from security import audit
from security.audit import AuditFile, MemorySink, audit_files, verify


pytestmark = [pytest.mark.security, pytest.mark.unit]

BACKEND = Path(__file__).resolve().parents[2]


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def audit_file(tmp_path):
    return AuditFile(tmp_path / "logs" / "audit.jsonl", max_bytes=1024 * 1024, backups=3)


@pytest.fixture
def to_file(audit_file):
    previous = audit.configure(audit_file)
    yield audit_file
    audit.configure(previous)


# ---------------------------------------------------------------------------
# File format and chain
# ---------------------------------------------------------------------------


def test_records_are_json_lines_with_chain(to_file):
    audit.record("first", tool="a")
    audit.record("second", tool="b", ok=True)
    records = lines(to_file.path)
    assert [r["event"] for r in records] == ["first", "second"]
    assert [r["seq"] for r in records] == [1, 2]
    assert records[0]["prev"] == "0" * 64
    assert records[1]["prev"] == records[0]["hash"]
    assert records[0]["v"] == 1 and records[0]["ts"].endswith("+00:00")
    assert verify(to_file.files()).ok


def test_file_is_private(to_file):
    audit.record("x")
    assert stat.S_IMODE(to_file.path.stat().st_mode) == 0o600


def test_fields_are_redacted_before_writing(to_file):
    audit.record("tool_call", arguments={"password": "hunter2", "text": "token=abc123xyz"})
    text = to_file.path.read_text()
    assert "hunter2" not in text and "abc123xyz" not in text
    assert lines(to_file.path)[0]["arguments"] == {"password": "[REDACTED]", "text": "token=[REDACTED]"}


@pytest.mark.parametrize("tamper", ["edit", "delete", "swap", "insert", "garbage"])
def test_tampering_is_detected(to_file, tamper):
    for n in range(5):
        audit.record("e", n=n)
    raw = to_file.path.read_text().splitlines()
    if tamper == "edit":
        raw[2] = raw[2].replace('"n": 2', '"n": 7')
    elif tamper == "delete":
        del raw[2]
    elif tamper == "swap":
        raw[1], raw[2] = raw[2], raw[1]
    elif tamper == "insert":
        raw.insert(2, raw[2])
    else:
        raw[3] = "not json"
    to_file.path.write_text("\n".join(raw) + "\n")
    result = verify(to_file.files())
    assert not result.ok
    assert "audit.jsonl:" in result.message


def test_rotation_keeps_chain_and_limits_files(tmp_path):
    log = AuditFile(tmp_path / "audit.jsonl", max_bytes=2048, backups=2)
    for n in range(60):
        log.write({"event": "e", "n": n, "pad": "x" * 100})
    files = audit_files(log.path, 2)
    assert [f.name for f in files] == ["audit.jsonl.2", "audit.jsonl.1", "audit.jsonl"]
    assert all(f.stat().st_size <= 2048 for f in files)
    assert not (tmp_path / "audit.jsonl.3").exists()
    result = verify(files)
    assert result.ok, result.message
    assert lines(log.path)[-1]["seq"] == 60


def test_restart_continues_the_chain(tmp_path):
    path = tmp_path / "audit.jsonl"
    first = AuditFile(path, max_bytes=4096, backups=3)
    for n in range(3):
        first.write({"event": "before", "n": n})
    second = AuditFile(path, max_bytes=4096, backups=3)
    second.write({"event": "after"})
    records = lines(path)
    assert records[-1]["seq"] == 4
    assert records[-1]["prev"] == records[-2]["hash"]
    assert verify(audit_files(path, 3)).ok


def test_restart_after_rotation_resumes_from_backup(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditFile(path, max_bytes=1024, backups=3)
    for n in range(20):
        log.write({"event": "e", "pad": "x" * 60})
    last_in_backup = lines(path.with_name("audit.jsonl.1"))[-1]["seq"]
    path.unlink()  # current file gone (truncation of the newest records)
    AuditFile(path, max_bytes=1024, backups=3).write({"event": "after"})
    assert lines(path)[0]["seq"] == last_in_backup + 1
    assert verify(audit_files(path, 3)).ok  # documented limit: not detectable


def test_unreadable_last_record_starts_a_new_chain(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text('{"broken": \n')
    AuditFile(path, max_bytes=4096, backups=1).write({"event": "next"})
    records = [json.loads(line) for line in path.read_text().splitlines()[1:]]
    assert [r["event"] for r in records] == ["audit_chain_reset", "next"]
    assert records[0]["seq"] == 1


def test_oversized_record_is_bounded(to_file):
    audit.record("tool_call", call_id="big", arguments={f"k{i}": "v" * 190 for i in range(49)})
    record = lines(to_file.path)[0]
    assert record["truncated"] is True
    assert record["arguments"].startswith("…(omitted")
    assert record["call_id"] == "big"
    assert len(to_file.path.read_bytes()) < audit.MAX_RECORD_BYTES + 300


def test_concurrent_writers_keep_a_valid_chain(to_file):
    def worker(index):
        for n in range(50):
            audit.record("e", worker=index, n=n)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    records = lines(to_file.path)
    assert [r["seq"] for r in records] == list(range(1, 401))
    assert verify(to_file.files()).ok


def test_write_failure_never_raises(tmp_path, caplog):
    class Broken:
        def write(self, record):
            raise OSError("disk full")

    previous = audit.configure(Broken())
    try:
        with caplog.at_level(logging.ERROR, logger="solomon.audit.errors"):
            audit.record("x")
    finally:
        audit.configure(previous)
    assert "Could not write audit record x" in caplog.text


@pytest.mark.parametrize("kwargs", [{"max_bytes": 100, "backups": 1}, {"max_bytes": 4096, "backups": 0}])
def test_invalid_limits(tmp_path, kwargs):
    with pytest.raises(ValueError):
        AuditFile(tmp_path / "a.jsonl", **kwargs)


def test_default_sink_is_the_logger(caplog):
    assert isinstance(audit.current_sink(), audit.LoggerSink)
    with caplog.at_level(logging.INFO, logger="solomon.audit"):
        audit.record("ping", secret="x1")
    record = json.loads(caplog.records[-1].getMessage())
    assert record["event"] == "ping" and record["secret"] == "[REDACTED]"


def test_verify_command(tmp_path):
    log = AuditFile(tmp_path / "audit.jsonl", max_bytes=4096, backups=2)
    log.write({"event": "a"})
    command = [sys.executable, "-B", "-m", "security.audit", "verify", str(log.path)]
    ok = subprocess.run(command, cwd=BACKEND, capture_output=True, text=True)
    assert ok.returncode == 0 and ok.stdout.startswith("OK: 1 records")
    log.path.write_text(log.path.read_text().replace('"a"', '"b"'))
    broken = subprocess.run(command, cwd=BACKEND, capture_output=True, text=True)
    assert broken.returncode == 1 and broken.stdout.startswith("BROKEN:")


def test_settings_defaults_and_bounds(tmp_path):
    from settings import SettingsError, load_settings

    settings = load_settings({})
    assert (settings.audit_max_bytes, settings.audit_backups) == (10 * 1024 * 1024, 10)
    log = AuditFile.from_settings(dataclasses.replace(settings, log_dir=tmp_path))
    assert log.path == tmp_path / "audit.jsonl" and log.backups == 10
    for name, bad in (("SOLOMON_AUDIT_MAX_BYTES", "1000"), ("SOLOMON_AUDIT_BACKUPS", "0"), ("SOLOMON_AUDIT_BACKUPS", "101")):
        with pytest.raises(SettingsError):
            load_settings({name: bad})


# ---------------------------------------------------------------------------
# Every tool call and decision appears (API with the scripted fake LLM)
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_api_writes_every_call_and_decision(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import api
    from security.approvals import ApprovalGate, InMemoryApprovalStore
    from security.permissions import PermissionManager, PermissionPolicy
    from tests.fakes.fake_llm import FakeChatClient, call, parse_sse, reply, tool_turn
    from tools import ToolExecutor

    monkeypatch.setattr(api, "SETTINGS", dataclasses.replace(api.SETTINGS, log_dir=tmp_path))
    # No real database: migrations and the pool are tested in tests/integration/test_migrations.py.
    monkeypatch.setattr(api, "start_database", lambda settings: {"current": 1, "applied": []})
    monkeypatch.setattr(api, "stop_database", lambda: None)
    monkeypatch.setattr(api, "check_document_storage", lambda: {"consistent": True})
    token_file = tmp_path / "run" / "api-token"
    monkeypatch.setattr(api.API_ACCESS, "token_file", token_file)
    monkeypatch.setattr(api.API_ACCESS, "token", None)
    # Fresh rate-limit window: earlier tests already produced many rejections.
    monkeypatch.setattr(api.API_ACCESS, "_window_start", 0.0)
    monkeypatch.setattr(api.API_ACCESS, "_suppressed", 0)
    policy = PermissionPolicy(ask_tools=("calculate_area",), deny_tools=("calculate_average",))
    monkeypatch.setattr(api, "TOOL_EXECUTOR", ToolExecutor(api.TOOL_REGISTRY, permissions=PermissionManager(policy)))
    gate = ApprovalGate(InMemoryApprovalStore(), timeout_s=5)
    monkeypatch.setattr(api, "APPROVAL_GATE", gate)
    secret = "sk-ant-api03-" + "Q" * 40
    monkeypatch.setattr(api, "client", FakeChatClient([
        tool_turn(
            call("calculate_area", {"width": 2, "height": 3}, id="c_area"),
            call("calculate_average", {"values": [1, 2]}, id="c_avg"),
            call("celsius_to_fahrenheit", {"celsius": 30, "note": secret}, id="c_temp"),
        ),
        reply("Done."),
    ]))

    with TestClient(api.app, base_url="http://127.0.0.1:8001") as http:
        assert (tmp_path / "audit.jsonl").exists()
        assert http.get("/chats").status_code == 401
        http.headers["Authorization"] = "Bearer " + token_file.read_text().strip()
        rejected = http.post("/approvals/not-a-uuid", json={"decision": "approve"})
        assert rejected.status_code == 404
        events = []
        for chunk in api.stream_model_response(history=[{"role": "user", "content": "go"}]):
            for event in parse_sse([chunk]):
                events.append(event)
                if event.get("type") == "approval_required":
                    assert http.post(
                        f"/approvals/{event['id']}", json={"decision": "approve"}, headers={"Origin": "http://x"}
                    ).status_code == 403
                    assert http.post(f"/approvals/{event['id']}", json={"decision": "approve"}).status_code == 200

    records = lines(tmp_path / "audit.jsonl")
    names = [r["event"] for r in records]
    assert names == [
        "audit_started",
        "api_request_rejected",
        "approval_decision_rejected",
        "approval_requested",
        "api_request_rejected",
        "approval_decided",
        "tool_call",
        "tool_call",
        "tool_call",
        "audit_stopped",
    ]
    started = records[0]
    assert started["policy"]["ask_tools"] == ["calculate_area"]
    assert started["policy"]["deny_tools"] == ["calculate_average"]
    assert started["tools"] == api.TOOL_REGISTRY.names()
    assert started["database"] == {"current": 1, "applied": []}
    assert started["document_storage"] == {"consistent": True}
    assert records[1]["status_code"] == 401 and records[1]["path"] == "/chats"
    assert records[2]["status_code"] == 404
    assert records[4]["status_code"] == 403 and records[4]["origin"] == "http://x"
    assert not token_file.exists()  # revoked on shutdown
    assert api.API_ACCESS.token is None

    calls = {r["tool"]: r for r in records if r["event"] == "tool_call"}
    assert calls["calculate_area"]["policy"] == "ask"
    assert calls["calculate_area"]["approval_status"] == "approved"
    assert calls["calculate_area"]["arguments"] == {"width": 2, "height": 3}
    assert calls["calculate_area"]["ok"] is True
    assert calls["calculate_average"]["policy"] == "deny"
    assert calls["calculate_average"]["error_code"] == "PERMISSION_DENIED"
    assert calls["celsius_to_fahrenheit"]["error_code"] == "INVALID_ARGUMENTS"
    assert calls["celsius_to_fahrenheit"]["arguments"]["note"] == "[REDACTED]"
    assert secret not in (tmp_path / "audit.jsonl").read_text()
    assert verify(audit_files(tmp_path / "audit.jsonl", 10)).ok
    assert isinstance(audit.current_sink(), audit.LoggerSink)  # restored on shutdown
