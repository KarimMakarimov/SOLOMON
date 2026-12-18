"""Safe fetching of public web pages (roadmap 6.2).

Every request SOLOMON makes to the internet goes through :class:`SafeFetcher`.

Guarantees:

- **Only public addresses.** The host is resolved first and *every* address
  it resolves to must be global unicast: loopback, private (RFC 1918, ULA),
  link-local, CGNAT, multicast, reserved and unspecified ranges are refused,
  including IPv4 addresses embedded in IPv6 (mapped, 6to4, Teredo, NAT64).
- **No DNS rebinding.** The connection goes to the address that was checked
  (the socket is opened to that IP; TLS still verifies the host name), so a
  second DNS answer cannot redirect the request.
- **Redirects are re-checked.** Each hop is validated like the first URL; at
  most ``max_redirects``; never from https to http.
- **Bounded.** Connect and total timeouts; at most ``max_bytes`` of decoded
  body (compressed bodies are counted after decompression, so a zip bomb
  stops at the cap).
- **Text only.** Only textual content types are accepted; nothing fetched is
  written to disk or executed.
- **No credentials.** URLs with user info are refused; no cookies are kept;
  only a generic User-Agent is sent.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
import zlib
from dataclasses import dataclass, field
from typing import Callable, Iterable
from urllib.parse import urljoin, urlsplit, urlunsplit

from security import audit

USER_AGENT = "SOLOMON/0.6 (local research assistant)"
TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain", "application/json", "application/xml",
              "text/xml", "application/rss+xml", "application/atom+xml")
CGNAT = ipaddress.ip_network("100.64.0.0/10")
NAT64 = ipaddress.ip_network("64:ff9b::/96")


class FetchRefused(Exception):
    """A fetch that SOLOMON refused or that failed; ``code`` is stable for tools and tests."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class FetchLimits:
    max_bytes: int = 5_000_000  # large encyclopaedia articles are 2–3 MB of HTML
    connect_timeout_s: float = 5.0
    total_timeout_s: float = 20.0
    max_redirects: int = 5
    ports: tuple[int, ...] = (80, 443)


@dataclass
class FetchResult:
    url: str  # after redirects
    status: int
    content_type: str
    charset: str
    text: str
    size: int  # decoded bytes
    headers: dict[str, str] = field(default_factory=dict)  # date, last-modified, content-type
    redirects: list[str] = field(default_factory=list)
    address: str = ""  # the checked IP the request went to


def _embedded_v4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address.sixtofour is not None:
        return address.sixtofour
    if address.teredo is not None:
        return address.teredo[1]
    if address in NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def is_public_address(value: str) -> bool:
    """True only for global unicast addresses (and their IPv6 forms of public IPv4)."""

    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        inner = _embedded_v4(address)
        if inner is not None:
            return is_public_address(str(inner))
    if address.version == 4 and address in CGNAT:
        return False
    return bool(address.is_global and not (address.is_multicast or address.is_reserved or address.is_loopback
                                           or address.is_link_local or address.is_private
                                           or address.is_unspecified))


@dataclass(frozen=True)
class Target:
    scheme: str
    host: str  # IDNA-encoded, lower case
    port: int
    path: str  # path + query, never the fragment

    @property
    def url(self) -> str:
        default = 443 if self.scheme == "https" else 80
        netloc = self.host if self.port == default else f"{self.host}:{self.port}"
        if ":" in self.host:  # IPv6 literal
            netloc = f"[{self.host}]" if self.port == default else f"[{self.host}]:{self.port}"
        return urlunsplit((self.scheme, netloc, self.path or "/", "", ""))


def check_url(url: str, limits: FetchLimits = FetchLimits()) -> Target:
    """Parse and check a URL before anything is resolved."""

    if not isinstance(url, str) or len(url) > 2048 or any(ch in url for ch in "\r\n\t\x00 "):
        raise FetchRefused("BAD_URL", "The URL is not a valid web address.")
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise FetchRefused("BAD_URL", "Only http and https addresses can be fetched.")
    if parts.username or parts.password or "@" in parts.netloc:
        raise FetchRefused("BAD_URL", "Addresses with user names or passwords are refused.")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise FetchRefused("BAD_URL", "The URL has no host.")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise FetchRefused("BAD_URL", "The URL has an invalid port.") from None
    if port not in limits.ports:
        raise FetchRefused("BLOCKED_ADDRESS", f"Port {port} is not allowed; only {', '.join(map(str, limits.ports))}.")
    try:
        encoded = host.encode("idna").decode("ascii").lower() if not _is_ip_literal(host) else host.lower()
    except UnicodeError:
        raise FetchRefused("BAD_URL", "The host name is not valid.") from None
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return Target(parts.scheme, encoded, port, path)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


Resolver = Callable[[str, int], Iterable[str]]


def system_resolver(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise FetchRefused("DNS_FAILED", f"The host {host} could not be found.") from None
    return list(dict.fromkeys(info[4][0] for info in infos))


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float, context: ssl.SSLContext) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._address = address
        self._context = context

    def connect(self) -> None:
        raw = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)  # certificate checked for the host


class SafeFetcher:
    def __init__(self, limits: FetchLimits = FetchLimits(), *, resolver: Resolver = system_resolver,
                 address_allowed: Callable[[str], bool] = is_public_address,
                 tls_context: ssl.SSLContext | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self.resolver = resolver
        self.address_allowed = address_allowed  # tests may allow a loopback test server; production never does
        self.tls_context = tls_context or ssl.create_default_context()
        self.clock = clock

    def resolve(self, target: Target) -> str:
        if _is_ip_literal(target.host):
            addresses = [target.host]
        else:
            addresses = list(self.resolver(target.host, target.port))
        if not addresses:
            raise FetchRefused("DNS_FAILED", f"The host {target.host} could not be found.")
        blocked = [a for a in addresses if not self.address_allowed(a)]
        if blocked:  # one private answer is enough to refuse: it may be the one a later lookup returns
            raise FetchRefused("BLOCKED_ADDRESS", f"{target.host} resolves to a non-public address; refused.")
        return addresses[0]

    def fetch(self, url: str) -> FetchResult:
        started = self.clock()
        target = check_url(url, self.limits)
        redirects: list[str] = []
        try:
            while True:
                address = self.resolve(target)
                response, connection = self._request(target, address, started)
                try:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.getheader("Location")
                        if not location:
                            raise FetchRefused("HTTP_ERROR", f"Redirect without a location from {target.host}.")
                        if len(redirects) >= self.limits.max_redirects:
                            raise FetchRefused("REDIRECT_REFUSED", "Too many redirects.")
                        following = check_url(urljoin(target.url, location), self.limits)
                        if target.scheme == "https" and following.scheme == "http":
                            raise FetchRefused("REDIRECT_REFUSED", "A redirect from https to http was refused.")
                        redirects.append(following.url)
                        target = following
                        continue
                    result = self._read(target, address, response, started)
                    result.redirects = redirects
                    audit.record("web_fetch", host=target.host, status=result.status, bytes=result.size,
                                 redirects=len(redirects), ok=True)
                    return result
                finally:
                    connection.close()
        except FetchRefused as refused:
            audit.record("web_fetch", host=target.host, ok=False, code=refused.code, redirects=len(redirects))
            raise

    def _remaining(self, started: float) -> float:
        left = self.limits.total_timeout_s - (self.clock() - started)
        if left <= 0:
            raise FetchRefused("TIMEOUT", "The page took too long to load.")
        return left

    def _request(self, target: Target, address: str, started: float):
        timeout = min(self.limits.connect_timeout_s, self._remaining(started))
        if target.scheme == "https":
            connection = _PinnedHTTPSConnection(target.host, target.port, address, timeout, self.tls_context)
        else:
            connection = _PinnedHTTPConnection(target.host, target.port, address, timeout)
        try:
            connection.request("GET", target.path, headers={
                "User-Agent": USER_AGENT, "Accept": ", ".join(TEXT_TYPES) + ";q=0.9, */*;q=0.1",
                "Accept-Encoding": "gzip, deflate", "Accept-Language": "en, *;q=0.5", "Connection": "close"})
            if connection.sock is not None:
                connection.sock.settimeout(min(self._remaining(started), self.limits.total_timeout_s))
            return connection.getresponse(), connection
        except FetchRefused:
            connection.close()
            raise
        except ssl.SSLError as error:
            connection.close()
            raise FetchRefused("TLS_ERROR", f"The secure connection to {target.host} failed: {error.reason}.") from None
        except (socket.timeout, TimeoutError):
            connection.close()
            raise FetchRefused("TIMEOUT", f"{target.host} did not answer in time.") from None
        except OSError as error:
            connection.close()
            raise FetchRefused("NETWORK", f"Could not connect to {target.host}: {type(error).__name__}.") from None

    def _read(self, target: Target, address: str, response, started: float) -> FetchResult:
        raw_type = response.getheader("Content-Type") or ""
        content_type = raw_type.split(";", 1)[0].strip().lower()
        if response.status >= 400:
            raise FetchRefused("HTTP_ERROR", f"{target.host} answered HTTP {response.status}.")
        if content_type not in TEXT_TYPES:
            raise FetchRefused("BAD_CONTENT_TYPE",
                               f"Only text pages are read; this address returned {content_type or 'no type'}.")
        encoding = (response.getheader("Content-Encoding") or "identity").lower().strip()
        if encoding not in ("identity", "gzip", "deflate", "x-gzip"):
            raise FetchRefused("BAD_CONTENT_TYPE", f"Unsupported content encoding {encoding}.")
        decompressor = (zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding in ("gzip", "x-gzip")
                        else zlib.decompressobj() if encoding == "deflate" else None)
        body = bytearray()
        try:
            while True:
                self._remaining(started)
                chunk = response.read(65536)
                if not chunk:
                    break
                if decompressor is not None:
                    chunk = decompressor.decompress(chunk, self.limits.max_bytes + 1 - len(body))
                body += chunk
                if len(body) > self.limits.max_bytes:
                    raise FetchRefused("TOO_LARGE", f"The page is larger than {self.limits.max_bytes} bytes.")
        except (socket.timeout, TimeoutError):
            raise FetchRefused("TIMEOUT", f"{target.host} sent the page too slowly.") from None
        except zlib.error:
            raise FetchRefused("BAD_CONTENT_TYPE", "The compressed page is corrupt.") from None
        charset = _charset(raw_type) or "utf-8"
        try:
            text = bytes(body).decode(charset, errors="replace")
        except LookupError:
            charset, text = "utf-8", bytes(body).decode("utf-8", errors="replace")
        headers = {name: value for name in ("Date", "Last-Modified", "Content-Type")
                   if (value := response.getheader(name))}
        return FetchResult(target.url, response.status, content_type, charset, text, len(body), headers,
                           address=address)


def _charset(content_type: str) -> str | None:
    for part in content_type.split(";")[1:]:
        name, _, value = part.strip().partition("=")
        if name.lower() == "charset" and value:
            return value.strip().strip('"').lower()
    return None
