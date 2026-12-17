"""Structured, append-only audit trail (roadmap 3.5).

Every tool call, policy decision and approval event is recorded with
``record(event, **fields)``. Fields are redacted (``security.redaction``)
before they reach any sink.

Sinks:

* ``LoggerSink`` (default): one JSON line on logger ``solomon.audit``.
  Used by tests and scripts that never configure the file.
* ``AuditFile``: ``<log dir>/audit.jsonl``, installed by the API at start-up
  with ``configure()``. One JSON object per line, mode 0600, flushed and
  fsynced per record, rotated by size (``audit.jsonl.1`` ... ``.N``; the
  oldest file is deleted). Records form a hash chain: each carries ``seq``,
  ``prev`` (hash of the previous record) and ``hash`` (SHA-256 of the
  record without ``hash``), across rotations and restarts. ``verify()``
  finds edited, inserted, reordered or deleted records; deleting the newest
  records (truncation) is not detectable from the file alone.

Writing never raises into the caller: a failure is logged on
``solomon.audit.errors`` and the request continues. Single process only
(one uvicorn worker), as is the rest of the backend.

Verify from ``backend/``:  ``env -u PYTHONPATH .venv/bin/python -m security.audit verify``
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol

from .redaction import redact

SCHEMA_VERSION = 1
MAX_RECORD_BYTES = 8192
GENESIS = "0" * 64

logger = logging.getLogger("solomon.audit")
error_logger = logging.getLogger("solomon.audit.errors")


class AuditSink(Protocol):
    def write(self, record: dict[str, Any]) -> None: ...


class LoggerSink:
    def write(self, record: dict[str, Any]) -> None:
        logger.info(json.dumps(record, ensure_ascii=False, sort_keys=True))


class MemorySink:
    """Collects records; for tests."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def write(self, record: dict[str, Any]) -> None:
        self.records.append(record)

    def events(self, name: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.records if name is None or r["event"] == name]


def _canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(record: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record)).hexdigest()


def _bounded(record: dict[str, Any], limit: int = MAX_RECORD_BYTES) -> dict[str, Any]:
    """Keep the serialised record under ``limit`` bytes by dropping bulky fields."""

    if len(_canonical(record)) <= limit:
        return record
    record = dict(record)
    for field in ("arguments", "raw_arguments", "error_message", "details"):
        if field in record:
            record[field] = "…(omitted: record too large)"
            record["truncated"] = True
            if len(_canonical(record)) <= limit:
                return record
    keep = {k: record[k] for k in ("event", "call_id", "tool", "ok", "error_code") if k in record}
    return {**keep, "truncated": True}


class AuditFile:
    """Hash-chained JSONL file with size-based rotation."""

    FILE_MODE = 0o600

    def __init__(self, path: Path, *, max_bytes: int, backups: int) -> None:
        if max_bytes < 1024:
            raise ValueError("max_bytes must be at least 1024.")
        if backups < 1:
            raise ValueError("backups must be at least 1.")
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq, self._prev, resumed_ok = self._resume()
        if not resumed_ok:
            self._write_locked({"event": "audit_chain_reset", "reason": "last record unreadable"})

    @classmethod
    def from_settings(cls, settings=None) -> "AuditFile":
        if settings is None:
            from settings import get_settings

            settings = get_settings()
        return cls(
            settings.log_dir / "audit.jsonl",
            max_bytes=settings.audit_max_bytes,
            backups=settings.audit_backups,
        )

    def files(self) -> list[Path]:
        """Existing files, oldest first."""

        return audit_files(self.path, self.backups)

    def _resume(self) -> tuple[int, str, bool]:
        for candidate in reversed(self.files()):
            last = _last_line(candidate)
            if last is None:
                continue
            try:
                record = json.loads(last)
                return int(record["seq"]), str(record["hash"]), True
            except (ValueError, KeyError, TypeError):
                return 0, GENESIS, False
        return 0, GENESIS, True

    def write(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._write_locked(record)

    def _write_locked(self, record: dict[str, Any]) -> None:
        chained = {**record, "seq": self._seq + 1, "prev": self._prev}
        chained["hash"] = _digest(chained)
        line = json.dumps(chained, ensure_ascii=False, sort_keys=True) + "\n"
        data = line.encode("utf-8")
        if self.path.exists() and self.path.stat().st_size + len(data) > self.max_bytes:
            self._rotate()
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, self.FILE_MODE)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        self._seq = chained["seq"]
        self._prev = chained["hash"]

    def _rotate(self) -> None:
        oldest = self.path.with_name(f"{self.path.name}.{self.backups}")
        if oldest.exists():
            oldest.unlink()
        for n in range(self.backups - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{n}")
            if source.exists():
                source.rename(self.path.with_name(f"{self.path.name}.{n + 1}"))
        self.path.rename(self.path.with_name(f"{self.path.name}.1"))


def audit_files(path: Path, backups: int) -> list[Path]:
    """Existing audit files for ``path``, oldest first."""

    path = Path(path)
    rotated = [path.with_name(f"{path.name}.{n}") for n in range(backups, 0, -1)]
    return [p for p in (*rotated, path) if p.exists()]


def _last_line(path: Path) -> str | None:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size == 0:
            return None
        chunk = min(size, MAX_RECORD_BYTES * 4)
        handle.seek(size - chunk)
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
    lines = [line for line in lines if line.strip()]
    return lines[-1] if lines else None


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    records: int
    message: str


def verify(paths: Iterable[Path]) -> VerifyResult:
    """Check the hash chain over ``paths`` (oldest first)."""

    count = 0
    prev: str | None = None
    seq: int | None = None
    for path in paths:
        with Path(path).open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                where = f"{path}:{number}"
                try:
                    record = json.loads(line)
                    stored = record.pop("hash")
                except (ValueError, KeyError, AttributeError):
                    return VerifyResult(False, count, f"{where}: not a valid audit record")
                if _digest(record) != stored:
                    return VerifyResult(False, count, f"{where}: record was modified (seq {record.get('seq')})")
                if prev is not None and (record.get("prev") != prev or record.get("seq") != seq + 1):
                    return VerifyResult(
                        False, count, f"{where}: chain broken before seq {record.get('seq')} (missing, inserted or reordered records)"
                    )
                prev, seq = stored, record.get("seq")
                count += 1
    return VerifyResult(True, count, f"{count} records, chain intact")


# ---------------------------------------------------------------------------
# Module-level recorder
# ---------------------------------------------------------------------------

_sink: AuditSink = LoggerSink()
_sink_lock = threading.Lock()


def configure(sink: AuditSink) -> AuditSink:
    """Install ``sink``; returns the previous one."""

    global _sink
    with _sink_lock:
        previous, _sink = _sink, sink
    return previous


def current_sink() -> AuditSink:
    return _sink


def record(event: str, **fields: Any) -> None:
    """Redact ``fields`` and write one audit record. Never raises."""

    try:
        entry = {
            "v": SCHEMA_VERSION,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event,
            **redact(fields),
        }
        _sink.write(_bounded(entry))
    except Exception:
        error_logger.exception("Could not write audit record %s", event)


def _main(argv: list[str]) -> int:
    if len(argv) < 1 or argv[0] != "verify":
        print("usage: python -m security.audit verify [AUDIT_JSONL]", file=sys.stderr)
        return 2
    if len(argv) > 1:
        path, backups = Path(argv[1]), 1000
    else:
        from settings import get_settings

        settings = get_settings()
        path, backups = settings.log_dir / "audit.jsonl", settings.audit_backups
    files = audit_files(path, backups)
    if not files:
        print(f"No audit files at {path}")
        return 1
    result = verify(files)
    print(("OK: " if result.ok else "BROKEN: ") + result.message)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
