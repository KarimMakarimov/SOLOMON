"""Runtime state file for ``GET /system/status`` (roadmap 4.5, owner decision).

The manager records each service's state, restarts and last crash in
``runtime-status.json`` next to the API token (``$XDG_RUNTIME_DIR/solomon``),
mode 0600, replaced atomically on every change and removed at shutdown. The
API reads it; a file whose manager process is gone is stale.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

FILE_NAME = "runtime-status.json"
VERSION = 1


def status_file(settings: Any) -> Path:
    return Path(settings.api_token_file).parent / FILE_NAME


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


class RuntimeState:
    """In-memory state of the manager, written to ``path`` after each change."""

    def __init__(self, path: Path, *, mode: str, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self.data: dict[str, Any] = {
            "version": VERSION,
            "manager_pid": os.getpid(),
            "mode": mode,
            "phase": "starting",
            "started_at": _iso(clock()),
            "updated_at": None,
            "services": {},
        }
        self.write_errors = 0
        self.written = False

    def phase(self, phase: str) -> None:
        self.data["phase"] = phase
        self.write()

    def service(self, name: str, state: str, *, pid: int | None = None, note: str = "") -> None:
        entry = self.data["services"].setdefault(name, {"restarts": 0, "last_exit": None})
        entry.update(state=state, pid=pid, since=_iso(self.clock()), note=note)
        self.write()

    def crashed(self, name: str, code: int | None) -> None:
        entry = self.data["services"].setdefault(name, {"restarts": 0, "last_exit": None})
        entry["last_exit"] = {"code": code, "at": _iso(self.clock())}
        entry.update(state="crashed", pid=None, since=_iso(self.clock()), note="")
        self.write()

    def restarting(self, name: str, attempt: int, of: int) -> None:
        entry = self.data["services"].setdefault(name, {"restarts": 0, "last_exit": None})
        entry["restarts"] = entry.get("restarts", 0) + 1
        entry.update(state="restarting", pid=None, since=_iso(self.clock()), note=f"attempt {attempt} of {of}")
        self.write()

    def write(self) -> None:
        """Best effort: a status file must never stop the manager."""

        self.data["updated_at"] = _iso(self.clock())
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}")
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=1)
            os.replace(temporary, self.path)
            self.written = True
        except OSError:
            self.write_errors += 1
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def remove(self) -> None:
        """Remove the file only if this manager wrote it: a second ``solomon
        start`` that stops at its checks must not remove the running one's."""

        if not self.written:
            return
        try:
            if json.loads(self.path.read_text(encoding="utf-8")).get("manager_pid") == os.getpid():
                self.path.unlink()
        except (OSError, ValueError, AttributeError):
            pass
