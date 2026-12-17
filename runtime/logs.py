"""Size-rotated log files for the services and the manager (roadmap 4.3, TD-21).

Service output goes through the manager (a pipe and a pump thread) instead
of straight into a file, so files rotate during long sessions too
(owner decision: 10 MiB × 5, like the audit trail).
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import BinaryIO

MAX_BYTES = 10 * 1024 * 1024
BACKUPS = 5


class RotatingLog:
    """Append-only file that becomes ``name.1`` … ``name.<backups>`` when full."""

    def __init__(self, path: Path, max_bytes: int = MAX_BYTES, backups: int = BACKUPS) -> None:
        if max_bytes <= 0 or backups < 1:
            raise ValueError("max_bytes must be positive and backups at least 1")
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        self._file: BinaryIO | None = None
        self._size = 0

    def _open(self) -> BinaryIO:
        if self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self.path.open("ab")
            self._size = self._file.tell()
        return self._file

    def _rotate(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        for index in range(self.backups - 1, 0, -1):
            older = self.path.with_name(f"{self.path.name}.{index}")
            if older.exists():
                os.replace(older, self.path.with_name(f"{self.path.name}.{index + 1}"))
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))

    def write(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        if not data:
            return
        with self._lock:
            file = self._open()
            if self._size and self._size + len(data) > self.max_bytes:
                self._rotate()
                file = self._open()
            file.write(data)
            file.flush()
            self._size += len(data)

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None

    def files(self) -> list[Path]:
        """The current file and its backups, newest first."""

        names = [self.path] + [self.path.with_name(f"{self.path.name}.{i}") for i in range(1, self.backups + 1)]
        return [path for path in names if path.exists()]


def pump(stream: BinaryIO, log: RotatingLog) -> threading.Thread:
    """Copy a child's output into ``log`` line by line until EOF."""

    def run() -> None:
        try:
            for line in iter(stream.readline, b""):
                log.write(line)
        except (OSError, ValueError):
            pass  # the pipe was closed under us
        finally:
            stream.close()

    thread = threading.Thread(target=run, name=f"log-pump-{log.path.name}", daemon=True)
    thread.start()
    return thread


def read_tail(path: Path, lines: int = 15, chunk: int = 16384) -> list[str]:
    try:
        with path.open("rb") as file:
            file.seek(0, os.SEEK_END)
            file.seek(max(0, file.tell() - chunk))
            text = file.read().decode("utf-8", "replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]
