"""API access control (roadmap 3.6, TD-09): Host check, browser refusal, bearer token."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

import api
from security import api_access
from security.api_access import ApiAccess, TokenFileError, read_token_file, write_token_file
from settings import load_settings
from tests.api_client import BASE_URL, TEST_TOKEN, api_client


pytestmark = [pytest.mark.security, pytest.mark.unit]

GOOD = {"host": "127.0.0.1:8001", "authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture
def access(tmp_path):
    access = ApiAccess("127.0.0.1", 8001, tmp_path / "run" / "api-token")
    access.token = TEST_TOKEN
    return access


# ---------------------------------------------------------------------------
# check()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1:8001", "localhost:8001", "LOCALHOST:8001", "[::1]:8001"])
def test_loopback_hosts_are_allowed(access, host):
    assert access.check("GET", "/chats", {**GOOD, "host": host}) is None


@pytest.mark.parametrize("host", [
    "", "attacker.example", "attacker.example:8001", "127.0.0.1", "127.0.0.1:8002",
    "localhost", "127.0.0.2:8001", "0.0.0.0:8001", "127.0.0.1:8001.evil.example", "testserver",
])
def test_other_hosts_are_rejected(access, host):
    headers = {**GOOD, "host": host} if host else {"authorization": GOOD["authorization"]}
    assert access.check("GET", "/health", headers) == (400, "Invalid Host header.")


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://127.0.0.1:8001", "file://"])
def test_any_origin_is_rejected(access, origin):
    assert access.check("POST", "/documents/upload", {**GOOD, "origin": origin})[0] == 403
    assert access.check("GET", "/health", {**GOOD, "origin": origin})[0] == 403


@pytest.mark.parametrize("site, refused", [("cross-site", True), ("same-site", True), ("same-origin", True), ("none", False)])
def test_sec_fetch_site(access, site, refused):
    result = access.check("GET", "/chats", {**GOOD, "sec-fetch-site": site})
    assert (result is not None) is refused


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_health_is_open(access, method):
    assert access.check(method, "/health", {"host": "127.0.0.1:8001"}) is None


@pytest.mark.parametrize("authorization, reason", [
    (None, "Missing API token."),
    ("", "Missing API token."),
    (f"Basic {TEST_TOKEN}", "Missing API token."),
    ("Bearer", "Missing API token."),
    ("Bearer wrong", "Invalid API token."),
    (f"Bearer {TEST_TOKEN[:-1]}", "Invalid API token."),
    (f"Bearer {TEST_TOKEN}x", "Invalid API token."),
    (f"Bearer {TEST_TOKEN.upper()}", "Invalid API token."),
])
def test_bad_tokens_are_rejected(access, authorization, reason):
    headers = {"host": "127.0.0.1:8001"}
    if authorization is not None:
        headers["authorization"] = authorization
    assert access.check("GET", "/chats", headers) == (401, reason)
    assert access.check("POST", "/health", headers) == (401, reason)


def test_bearer_scheme_is_case_insensitive(access):
    assert access.check("GET", "/chats", {**GOOD, "authorization": f"bearer {TEST_TOKEN}"}) is None


def test_without_issued_token_everything_but_health_is_refused(tmp_path):
    access = ApiAccess("127.0.0.1", 8001, tmp_path / "t")
    assert access.check("GET", "/chats", GOOD) == (503, "API token is not initialised.")
    assert access.check("GET", "/health", {"host": "127.0.0.1:8001"}) is None


def test_configured_host_is_allowed(tmp_path):
    assert "myhost:9000" in ApiAccess("myhost", 9000, tmp_path / "t").allowed_hosts
    assert "[::1]:9000" in ApiAccess("::1", 9000, tmp_path / "t").allowed_hosts


# ---------------------------------------------------------------------------
# Every endpoint over HTTP
# ---------------------------------------------------------------------------


PATH_VALUES = {
    "{conversation_id}": "1",
    "{document_id}": "doc",
    "{workbook_id}": "wb",
    "{approval_id}": "00000000-0000-4000-8000-000000000000",
}


def app_routes():
    """Every endpoint from the OpenAPI schema, plus the documentation pages."""

    routes = [("GET", "/openapi.json"), ("GET", "/docs"), ("GET", "/redoc")]
    for path, operations in api.app.openapi()["paths"].items():
        for name, value in PATH_VALUES.items():
            path = path.replace(name, value)
        routes.extend((method.upper(), path) for method in sorted(operations))
    return routes


ROUTES = app_routes()


def test_route_list_is_complete():
    assert ("POST", "/documents/upload") in ROUTES
    assert ("POST", "/approvals/00000000-0000-4000-8000-000000000000") in ROUTES
    assert len(ROUTES) >= 18


@pytest.mark.parametrize("method, path", [r for r in ROUTES if r != ("GET", "/health")])
def test_every_endpoint_requires_the_token(method, path):
    response = api_client(token=None).request(method, path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert api_client(token="wrong").request(method, path).status_code == 401


@pytest.mark.parametrize("method, path", ROUTES)
def test_every_endpoint_rejects_browser_origins(method, path):
    response = api_client().request(method, path, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


@pytest.mark.parametrize("method, path", ROUTES)
def test_every_endpoint_rejects_foreign_hosts(method, path):
    response = api_client().request(method, path, headers={"Host": "attacker.example:8001"})
    assert response.status_code == 400


def test_cross_origin_upload_is_rejected_before_the_handler(monkeypatch):
    called = []
    import document_engine.documents_router as router

    monkeypatch.setattr(router, "_safe_upload_filename", lambda name: called.append(name) or name)
    files = {"file": ("report.pdf", b"%PDF-1.4 fake", "application/pdf")}
    browser = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
    response = api_client(token=None).post("/documents/upload", files=files, headers=browser)
    assert response.status_code == 403
    assert called == []


def test_health_works_without_token():
    response = api_client(token=None).get("/health")
    assert response.status_code != 401


def test_default_test_client_host_is_rejected():
    from fastapi.testclient import TestClient

    assert TestClient(api.app).get("/health").status_code == 400


def test_rejections_are_audited_with_a_burst_limit(access, audit_records, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(api_access.time, "monotonic", lambda: clock[0])
    for _ in range(api_access.AUDIT_BURST + 5):
        access.audit_rejection("GET", "/chats", 401, "Missing API token.", {"host": "x", "authorization": "Bearer s3cr3t-value"})
    assert len(audit_records.records) == api_access.AUDIT_BURST
    clock[0] += api_access.AUDIT_WINDOW_S + 1
    access.audit_rejection("GET", "/chats", 401, "Missing API token.", {"host": "x"})
    last = audit_records.records[-1]
    assert last["event"] == "api_request_rejected"
    assert last["suppressed_before"] == 5
    assert "s3cr3t-value" not in str(audit_records.records)


# ---------------------------------------------------------------------------
# Token file
# ---------------------------------------------------------------------------


def test_issue_writes_private_file(tmp_path):
    access = ApiAccess("127.0.0.1", 8001, tmp_path / "run" / "solomon" / "api-token")
    token = access.issue()
    path = access.token_file
    assert read_token_file(path) == token
    assert len(token) >= 40
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["api-token"]  # no temp files left


def test_each_start_gets_a_new_token(tmp_path):
    access = ApiAccess("127.0.0.1", 8001, tmp_path / "d" / "api-token")
    first = access.issue()
    second = access.issue()
    assert first != second
    assert read_token_file(access.token_file) == second


def test_revoke_deletes_only_our_token(tmp_path):
    path = tmp_path / "d" / "api-token"
    ours = ApiAccess("127.0.0.1", 8001, path)
    ours.issue()
    newer = ApiAccess("127.0.0.1", 8001, path)
    newer_token = newer.issue()  # another server started meanwhile
    ours.revoke()
    assert read_token_file(path) == newer_token
    newer.revoke()
    assert not path.exists()
    assert newer.token is None


def test_symlinked_directory_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(TokenFileError):
        write_token_file(tmp_path / "link" / "api-token", "t")


def test_shared_directory_is_refused(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(TokenFileError):
        write_token_file(shared / "api-token", "t")


def test_existing_symlink_at_token_path_is_replaced_not_followed(tmp_path):
    directory = tmp_path / "d"
    directory.mkdir(mode=0o700)
    target = tmp_path / "victim.txt"
    target.write_text("keep")
    (directory / "api-token").symlink_to(target)
    write_token_file(directory / "api-token", "new-token")
    assert target.read_text() == "keep"
    assert not (directory / "api-token").is_symlink()
    assert read_token_file(directory / "api-token") == "new-token"


def test_read_missing_or_empty_file(tmp_path):
    assert read_token_file(tmp_path / "missing") is None
    (tmp_path / "empty").write_text("\n")
    assert read_token_file(tmp_path / "empty") is None


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_token_file_defaults(tmp_path):
    assert load_settings({"XDG_RUNTIME_DIR": "/run/user/1000", "HOME": "/home/u"}).api_token_file == Path(
        "/run/user/1000/solomon/api-token"
    )
    assert load_settings({"HOME": str(tmp_path)}).api_token_file == (
        tmp_path / ".local" / "state" / "solomon" / "api-token"
    ).resolve()
    assert load_settings({"XDG_RUNTIME_DIR": "relative", "HOME": str(tmp_path)}).api_token_file.is_relative_to(tmp_path.resolve())
    custom = tmp_path / "custom-token"
    assert load_settings({"SOLOMON_API_TOKEN_FILE": str(custom)}).api_token_file == custom.resolve()


def test_api_uses_the_settings_path():
    assert api.API_ACCESS.token_file == api.SETTINGS.api_token_file
    assert api.API_ACCESS.allowed_hosts >= {"127.0.0.1:8001", "localhost:8001"}
