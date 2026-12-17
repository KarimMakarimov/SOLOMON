"""Local API access control (roadmap 3.6, TD-09).

Threat model: the API listens on loopback, so the attackers are web pages in
the user's browser (cross-site requests, DNS rebinding) and other OS users.
Processes of the same OS user can read the token file and are trusted, as
they can read the database credentials in ``backend/.env`` anyway.

Every HTTP request passes three checks, in this order:

1. ``Host`` must name this server (``127.0.0.1:<port>``, ``localhost:<port>``,
   ``[::1]:<port>`` or the configured host) -- 400 otherwise. Defeats DNS
   rebinding.
2. Requests that come from a browser page are refused -- 403: any ``Origin``
   header, or ``Sec-Fetch-Site`` other than ``none``. The desktop app sends
   neither. There is no CORS configuration, so preflights are refused too.
3. ``Authorization: Bearer <token>`` must match the token issued at start-up
   -- 401 otherwise. Only ``GET``/``HEAD /health`` is open.

The token is random per server start (``secrets.token_urlsafe(32)``) and is
written with mode 0600 into a 0700 directory (default
``$XDG_RUNTIME_DIR/solomon/api-token``); the Flutter app reads it from
there. Rejections are audited, at most ``AUDIT_BURST`` per minute (the rest
are counted) so a page cannot rotate the audit log away.
"""

from __future__ import annotations

import hmac
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import audit

OPEN_PATHS = frozenset({("GET", "/health"), ("HEAD", "/health")})
AUDIT_BURST = 20
AUDIT_WINDOW_S = 60.0


class TokenFileError(RuntimeError):
    pass


def _check_private_dir(directory: Path) -> None:
    info = os.lstat(directory)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise TokenFileError(f"{directory} must be a real directory.")
    if info.st_uid != os.getuid():
        raise TokenFileError(f"{directory} is not owned by the current user.")
    if info.st_mode & 0o077:
        raise TokenFileError(f"{directory} must not be accessible to other users (mode 0700).")


def write_token_file(path: Path, token: str) -> None:
    """Atomically write ``token`` to ``path`` (mode 0600, parent 0700)."""

    path = Path(path)
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private_dir(directory)
    temporary = directory / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (token + "\n").encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def read_token_file(path: Path) -> str | None:
    try:
        return Path(path).read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _allowed_hosts(api_host: str, api_port: int) -> frozenset[str]:
    configured = f"[{api_host}]" if ":" in api_host and not api_host.startswith("[") else api_host
    names = {configured, "127.0.0.1", "localhost", "[::1]"}
    return frozenset(f"{name}:{api_port}".lower() for name in names)


class ApiAccess:
    """Holds the session token and the allowed ``Host`` values."""

    def __init__(self, api_host: str, api_port: int, token_file: Path) -> None:
        self.allowed_hosts = _allowed_hosts(api_host, api_port)
        self.token_file = Path(token_file)
        self.token: str | None = None
        self._audit_lock = threading.Lock()
        self._window_start = 0.0
        self._window_count = 0
        self._suppressed = 0

    @classmethod
    def from_settings(cls, settings) -> "ApiAccess":
        return cls(settings.api_host, settings.api_port, settings.api_token_file)

    def issue(self) -> str:
        token = secrets.token_urlsafe(32)
        write_token_file(self.token_file, token)
        self.token = token
        return token

    def revoke(self) -> None:
        """Forget the token; delete the file only if it still holds our token."""

        token, self.token = self.token, None
        if token is not None and read_token_file(self.token_file) == token:
            try:
                self.token_file.unlink()
            except OSError:
                pass

    # -- checks ---------------------------------------------------------

    def check(self, method: str, path: str, headers: dict[str, str]) -> tuple[int, str] | None:
        """``None`` if allowed, else ``(status, reason)``."""

        host = headers.get("host", "").lower()
        if host not in self.allowed_hosts:
            return 400, "Invalid Host header."
        if "origin" in headers:
            return 403, "Cross-origin requests are not allowed."
        if headers.get("sec-fetch-site", "none").lower() != "none":
            return 403, "Requests from web pages are not allowed."
        if (method, path) in OPEN_PATHS:
            return None
        if self.token is None:
            return 503, "API token is not initialised."
        scheme, _, supplied = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not supplied:
            return 401, "Missing API token."
        if not hmac.compare_digest(supplied.strip().encode(), self.token.encode()):
            return 401, "Invalid API token."
        return None

    def audit_rejection(self, method: str, path: str, status: int, reason: str, headers: dict[str, str]) -> None:
        now = time.monotonic()
        with self._audit_lock:
            if now - self._window_start > AUDIT_WINDOW_S:
                self._window_start, self._window_count = now, 0
            self._window_count += 1
            if self._window_count > AUDIT_BURST:
                self._suppressed += 1
                return
            suppressed, self._suppressed = self._suppressed, 0
        audit.record(
            "api_request_rejected",
            method=method,
            path=path,
            status_code=status,
            reason=reason,
            host=headers.get("host"),
            origin=headers.get("origin"),
            sec_fetch_site=headers.get("sec-fetch-site"),
            suppressed_before=suppressed or None,
        )


ASGIApp = Callable[[dict, Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]]


class ApiAccessMiddleware:
    """Pure ASGI middleware (does not buffer streaming responses)."""

    def __init__(self, app: ASGIApp, access: ApiAccess) -> None:
        self.app = app
        self.access = access

    async def __call__(self, scope: dict[str, Any], receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        refused = self.access.check(method, path, headers)
        if refused is None:
            await self.app(scope, receive, send)
            return
        status, reason = refused
        self.access.audit_rejection(method, path, status, reason, headers)
        body = ('{"detail": "' + reason + '"}').encode()
        response_headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        if status == 401:
            response_headers.append((b"www-authenticate", b"Bearer"))
        await send({"type": "http.response.start", "status": status, "headers": response_headers})
        await send({"type": "http.response.body", "body": body})
