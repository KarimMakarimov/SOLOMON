"""Safe fetcher (roadmap 6.2): SSRF, rebinding, redirects, limits, content types."""

from __future__ import annotations

import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from internet.safe_fetch import FetchLimits, FetchRefused, SafeFetcher, check_url, is_public_address

pytestmark = pytest.mark.security


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "172.16.0.9", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "240.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "2002:7f00:0001::1", "64:ff9b::a00:1", "ff02::1", "not an ip",
])
def test_non_public_addresses_are_refused(address):
    assert is_public_address(address) is False


@pytest.mark.parametrize("address", ["93.184.215.14", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(address):
    assert is_public_address(address) is True


@pytest.mark.parametrize("url, code", [
    ("file:///etc/passwd", "BAD_URL"), ("ftp://example.com/", "BAD_URL"), ("gopher://x/", "BAD_URL"),
    ("http://user:pw@example.com/", "BAD_URL"), ("http://example.com@10.0.0.1/", "BAD_URL"),
    ("http://example.com:22/", "BLOCKED_ADDRESS"), ("http://example.com:8080/", "BLOCKED_ADDRESS"),
    ("http:///nohost", "BAD_URL"), ("http://exa mple.com/", "BAD_URL"), ("http://example.com/\r\nX: y", "BAD_URL"),
    ("javascript:alert(1)", "BAD_URL"), (123, "BAD_URL"),
])
def test_bad_urls_are_refused_before_any_lookup(url, code):
    with pytest.raises(FetchRefused) as refused:
        check_url(url)
    assert refused.value.code == code


def test_the_fragment_is_dropped_and_idna_is_applied():
    target = check_url("https://Bücher.example/a b?q=1#frag".replace(" ", "%20"))
    assert target.host == "xn--bcher-kva.example" and target.path == "/a%20b?q=1" and target.port == 443


def refused(fetcher, url):
    with pytest.raises(FetchRefused) as error:
        fetcher.fetch(url)
    return error.value.code


@pytest.mark.parametrize("answers", [["127.0.0.1"], ["10.0.0.5"], ["169.254.169.254"], ["93.184.215.14", "10.0.0.5"]])
def test_a_host_resolving_to_any_private_address_is_refused(answers):
    fetcher = SafeFetcher(resolver=lambda host, port: answers)
    assert refused(fetcher, "http://innocent.example/") == "BLOCKED_ADDRESS"


def test_ip_literals_are_checked_without_dns():
    fetcher = SafeFetcher(resolver=lambda host, port: pytest.fail("no DNS for a literal"))
    assert refused(fetcher, "http://127.0.0.1/") == "BLOCKED_ADDRESS"
    assert refused(fetcher, "http://[::1]/") == "BLOCKED_ADDRESS"
    assert refused(fetcher, "http://169.254.169.254/latest/meta-data/") == "BLOCKED_ADDRESS"


# ---------------------------------------------------------------- a local test server
BIG = b"x" * 5000


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path
        if path == "/page":
            self._send(200, b"<html><body>Hello \xc3\xa9</body></html>", "text/html; charset=utf-8",
                       {"Last-Modified": "Tue, 15 Dec 2026 10:00:00 GMT"})
        elif path == "/redirect-private":
            self._send(302, b"", "text/plain", {"Location": "http://10.0.0.1/secret"})
        elif path == "/redirect-ok":
            self._send(301, b"", "text/plain", {"Location": "/page"})
        elif path == "/loop":
            self._send(302, b"", "text/plain", {"Location": "/loop"})
        elif path == "/big":
            self._send(200, BIG, "text/plain")
        elif path == "/bomb":
            self._send(200, gzip.compress(b"a" * 200_000), "text/plain", {"Content-Encoding": "gzip"})
        elif path == "/gzip":
            self._send(200, gzip.compress(b"compressed text"), "text/plain", {"Content-Encoding": "gzip"})
        elif path == "/binary":
            self._send(200, b"\x7fELF...", "application/octet-stream")
        elif path == "/missing":
            self._send(404, b"no", "text/plain")
        else:
            self._send(200, b"?", "text/plain")

    def _send(self, status, body, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()


def local(server, **limits):
    """A fetcher whose only exception to the public-address rule is this loopback test server."""

    return SafeFetcher(FetchLimits(ports=(80, 443, server), **limits),
                       resolver=lambda host, port: ["127.0.0.1"],
                       address_allowed=lambda a: a == "127.0.0.1")


def test_a_page_is_read_with_its_dates_and_charset(server):
    result = local(server).fetch(f"http://site.test:{server}/page")
    assert result.status == 200 and result.text == "<html><body>Hello é</body></html>"
    assert result.charset == "utf-8" and result.headers["Last-Modified"].startswith("Tue, 15 Dec 2026")
    assert result.address == "127.0.0.1"


def test_the_default_policy_refuses_the_same_server(server):
    fetcher = SafeFetcher(FetchLimits(ports=(80, 443, server)), resolver=lambda host, port: ["127.0.0.1"])
    assert refused(fetcher, f"http://site.test:{server}/page") == "BLOCKED_ADDRESS"


def test_every_redirect_is_checked_again(server):
    fetcher = local(server)
    assert refused(fetcher, f"http://site.test:{server}/redirect-private") == "BLOCKED_ADDRESS"
    ok = fetcher.fetch(f"http://site.test:{server}/redirect-ok")
    assert ok.redirects == [f"http://site.test:{server}/page"] and "Hello" in ok.text
    assert refused(fetcher, f"http://site.test:{server}/loop") == "REDIRECT_REFUSED"


def test_size_limits_count_decompressed_bytes(server):
    assert refused(local(server, max_bytes=1000), f"http://site.test:{server}/big") == "TOO_LARGE"
    assert refused(local(server, max_bytes=50_000), f"http://site.test:{server}/bomb") == "TOO_LARGE"
    assert local(server).fetch(f"http://site.test:{server}/gzip").text == "compressed text"


def test_only_text_is_accepted_and_errors_are_typed(server):
    assert refused(local(server), f"http://site.test:{server}/binary") == "BAD_CONTENT_TYPE"
    assert refused(local(server), f"http://site.test:{server}/missing") == "HTTP_ERROR"


def test_the_total_time_budget(server):
    ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0])
    fetcher = SafeFetcher(FetchLimits(ports=(80, 443, server), total_timeout_s=10),
                          resolver=lambda host, port: ["127.0.0.1"], address_allowed=lambda a: a == "127.0.0.1",
                          clock=lambda: next(ticks, 100.0))
    assert refused(fetcher, f"http://site.test:{server}/page") == "TIMEOUT"


def test_https_to_http_redirects_are_refused():
    from internet import safe_fetch

    class Response:
        status = 302

        def getheader(self, name, default=None):
            return {"Location": "http://site.test/"}.get(name, default)

    class Connection:
        def close(self):
            pass

    fetcher = SafeFetcher(resolver=lambda host, port: ["93.184.215.14"])
    fetcher._request = lambda target, address, started: (Response(), Connection())
    assert refused(fetcher, "https://site.test/") == "REDIRECT_REFUSED"
    assert safe_fetch  # module imported for the patch above


def test_fetches_are_audited(server, audit_records):
    local(server).fetch(f"http://site.test:{server}/page")
    with pytest.raises(FetchRefused):
        local(server).fetch(f"http://site.test:{server}/binary")
    records = [r for r in audit_records.records if r["event"] == "web_fetch"]
    assert [(r["ok"], r.get("code")) for r in records[-2:]] == [(True, None), (False, "BAD_CONTENT_TYPE")]
    assert all("path" not in r and "url" not in r for r in records)  # the host only, never the query
