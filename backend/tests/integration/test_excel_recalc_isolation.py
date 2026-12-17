"""LibreOffice recalculation cannot reach the network (roadmap 3.7, TD-10).

The roadmap asked first for a test proving or disproving that WEBSERVICE
reaches the network during headless recalculation. With LibreOffice 24.2
it did not, even with link updates forced on (WEBSERVICE gives #N/A), but
that protection belongs to LibreOffice and its configuration. These tests
keep both of our own layers honest: the formula allowlist, and running
LibreOffice in an empty network namespace.
"""

from __future__ import annotations

import http.server
import subprocess
import sys
import threading

import pytest
import xlsxwriter

from conftest import libreoffice_available
from document_agent.excel import validator

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.requires_libreoffice,
    pytest.mark.skipif(not libreoffice_available(), reason="LibreOffice/UNO not available"),
]

needs_isolation = pytest.mark.skipif(
    not validator.network_isolation_prefix(), reason="unprivileged network namespaces unavailable"
)


@pytest.fixture
def probe_server():
    """A local HTTP server that records every request path."""

    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server API)
            hits.append(self.path)
            body = b"<r><v>42</v></r>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", hits
    server.shutdown()
    server.server_close()


def _workbook(path, formulas):
    workbook = xlsxwriter.Workbook(str(path))
    sheet = workbook.add_worksheet("Data")
    sheet.write_number("A1", 2)
    for row, formula in enumerate(formulas, start=2):
        sheet.write_formula(f"A{row}", formula, None, 0)
    workbook.close()
    return path


@needs_isolation
def test_isolated_process_cannot_reach_a_local_server(probe_server):
    url, hits = probe_server
    port = url.rsplit(":", 1)[1]
    code = (
        "import socket,sys\n"
        "try:\n"
        f"    socket.create_connection(('127.0.0.1', {port}), timeout=3)\n"
        "except OSError:\n"
        "    sys.exit(7)\n"
    )

    isolated = subprocess.run([*validator.network_isolation_prefix(), sys.executable, "-c", code], check=False)
    direct = subprocess.run([sys.executable, "-c", code], check=False)

    assert isolated.returncode == 7
    assert direct.returncode == 0


@needs_isolation
def test_allowed_workbook_is_recalculated_without_network(tmp_path):
    path = _workbook(tmp_path / "ok.xlsx", ["=A1*21", "=SUM(A1:A2)"])

    result = validator.recalculate_with_libreoffice(path)

    assert result["status"] == "recalculated", result
    assert result["network_isolated"] is True


@needs_isolation
def test_webservice_does_not_reach_the_network_even_past_the_allowlist(tmp_path, monkeypatch, probe_server):
    url, hits = probe_server
    path = _workbook(
        tmp_path / "web.xlsx",
        [f'=_xlfn.WEBSERVICE("{url}/ws")', f'=_xlfn.FILTERXML(_xlfn.WEBSERVICE("{url}/fx"),"//v")'],
    )
    # Simulate an allowlist mistake: only the isolation is left.
    monkeypatch.setattr(validator, "workbook_formula_problems", lambda cells: [])

    result = validator.recalculate_with_libreoffice(path)

    assert hits == []
    assert result["status"] == "failed"  # the formulas give errors, the file is kept


def test_without_isolation_recalculation_is_logged_and_audited(tmp_path, monkeypatch, audit_records, caplog):
    path = _workbook(tmp_path / "plain.xlsx", ["=A1+1"])
    monkeypatch.setattr(validator, "network_isolation_prefix", lambda: ())

    result = validator.recalculate_with_libreoffice(path)

    assert result["status"] == "recalculated", result
    assert result["network_isolated"] is False
    assert audit_records.events("excel_recalc_without_network_isolation")[0]["file"] == "plain.xlsx"
    assert any("with network access" in message for message in caplog.messages)
