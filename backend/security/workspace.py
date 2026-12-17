"""Filesystem sandbox for tool file access (roadmap 3.2).

Every file a tool reads or writes on behalf of the model goes through a
``Workspace`` rooted at ``SOLOMON_WORKSPACE_ROOT`` (default ``<root>/workspace``)
with three areas:

* ``input`` -- files the user places for the assistant; read-only for tools;
* ``output`` -- results for the user; new files only;
* ``temporary`` -- scratch space; new files only.

Paths are supplied relative to an area and are untrusted. A path is rejected
before any filesystem access if it is not a plain relative path: absolute or
home-relative paths, ``.``/``..`` components, empty components, backslashes,
control characters, Unicode format characters (bidi overrides, zero-width
characters), components that NFKC-normalise to ``.``/``..`` or contain a
slash, unencodable text, or over-long names.

The filesystem is then walked one component at a time from an open
directory descriptor with ``O_NOFOLLOW``, so a symbolic link anywhere below
the area is refused -- also one swapped in after a check (no TOCTOU window
between check and use). Reads accept only regular files with a single hard
link, opened without blocking. Writes create new files only (``O_EXCL``);
overwriting and deleting are not offered here because they are high-risk
actions that need an approval gate (roadmap 3.3/3.4).

Error messages name the path as ``<area>/<relative path>`` and never reveal
host filesystem locations.
"""

from __future__ import annotations

import errno
import os
import stat
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterator


MAX_PATH_CHARS = 1024
MAX_COMPONENT_BYTES = 255
MAX_DEPTH = 32
DEFAULT_MAX_READ_BYTES = 20 * 1024 * 1024

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class Area(str, Enum):
    INPUT = "input"
    OUTPUT = "output"
    TEMPORARY = "temporary"


WRITABLE_AREAS = frozenset({Area.OUTPUT, Area.TEMPORARY})


class WorkspaceErrorCode(str, Enum):
    INVALID_AREA = "INVALID_AREA"
    INVALID_PATH = "INVALID_PATH"
    SYMLINK = "SYMLINK"
    NOT_FOUND = "NOT_FOUND"
    NOT_A_FILE = "NOT_A_FILE"
    NOT_A_DIRECTORY = "NOT_A_DIRECTORY"
    ALREADY_EXISTS = "ALREADY_EXISTS"
    READ_ONLY = "READ_ONLY"
    TOO_LARGE = "TOO_LARGE"
    UNSAFE_FILE = "UNSAFE_FILE"
    INVALID_WORKSPACE = "INVALID_WORKSPACE"


class WorkspaceError(Exception):
    """A rejected workspace operation. ``str()`` is safe to show the model."""

    def __init__(self, code: WorkspaceErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WorkspaceEntry:
    name: str
    kind: str  # "file", "directory", "symlink" or "other"
    size: int | None


def _display(area: Area, parts: tuple[str, ...]) -> str:
    return "/".join((area.value, *parts))


def _is_forbidden_char(char: str) -> bool:
    category = unicodedata.category(char)
    # Cc: control characters (incl. NUL, newline, DEL); Cf: format characters
    # (bidi overrides, zero-width joiners/spaces, BOM); Cs: lone surrogates.
    return category in ("Cc", "Cf", "Cs") or char == "\\"


def split_relative_path(relative: object, *, allow_empty: bool = False) -> tuple[str, ...]:
    """Validate an untrusted relative path and return its components."""

    if not isinstance(relative, str):
        raise WorkspaceError(WorkspaceErrorCode.INVALID_PATH, "Path must be a string.")
    if relative == "" and allow_empty:
        return ()
    if not relative.strip():
        raise WorkspaceError(WorkspaceErrorCode.INVALID_PATH, "Path must not be empty.")
    if len(relative) > MAX_PATH_CHARS:
        raise WorkspaceError(
            WorkspaceErrorCode.INVALID_PATH,
            f"Path is longer than {MAX_PATH_CHARS} characters.",
        )
    if any(_is_forbidden_char(char) for char in relative):
        raise WorkspaceError(
            WorkspaceErrorCode.INVALID_PATH,
            "Path contains a backslash, control or invisible formatting character.",
        )
    if relative.startswith(("/", "~")) or (len(relative) >= 2 and relative[1] == ":"):
        raise WorkspaceError(
            WorkspaceErrorCode.INVALID_PATH,
            "Path must be relative to a workspace area.",
        )

    parts = tuple(relative.split("/"))
    if len(parts) > MAX_DEPTH:
        raise WorkspaceError(
            WorkspaceErrorCode.INVALID_PATH, f"Path is deeper than {MAX_DEPTH} levels."
        )
    for part in parts:
        if part == "":
            raise WorkspaceError(
                WorkspaceErrorCode.INVALID_PATH, "Path must not contain empty components."
            )
        normalized = unicodedata.normalize("NFKC", part)
        if normalized.strip() in (".", "..") or "/" in normalized or "\\" in normalized:
            raise WorkspaceError(
                WorkspaceErrorCode.INVALID_PATH,
                "Path must not contain '.' or '..' components.",
            )
        if part != part.strip():
            raise WorkspaceError(
                WorkspaceErrorCode.INVALID_PATH,
                "Path components must not start or end with whitespace.",
            )
        if len(part.encode("utf-8")) > MAX_COMPONENT_BYTES:
            raise WorkspaceError(
                WorkspaceErrorCode.INVALID_PATH,
                f"A path component is longer than {MAX_COMPONENT_BYTES} bytes.",
            )
    return parts


def _close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


class Workspace:
    """Sandboxed access to ``<root>/{input,output,temporary}``."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser().resolve()
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            for area in Area:
                area_path = self.root / area.value
                if area_path.is_symlink():
                    raise WorkspaceError(
                        WorkspaceErrorCode.INVALID_WORKSPACE,
                        f"Workspace area '{area.value}' must not be a symbolic link.",
                    )
                area_path.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise WorkspaceError(
                WorkspaceErrorCode.INVALID_WORKSPACE,
                f"Workspace could not be prepared ({exc.strerror}).",
            ) from None

    @classmethod
    def from_settings(cls) -> "Workspace":
        from settings import get_settings

        return cls(get_settings().workspace_root)

    # -- path handling ----------------------------------------------------

    @staticmethod
    def _area(area: object) -> Area:
        try:
            return Area(area)
        except ValueError:
            names = ", ".join(a.value for a in Area)
            raise WorkspaceError(
                WorkspaceErrorCode.INVALID_AREA, f"Unknown workspace area; use one of: {names}."
            ) from None

    @contextmanager
    def _open_dir(
        self,
        area: Area,
        parts: tuple[str, ...],
        *,
        create: bool = False,
        stop_at_missing: bool = False,
    ) -> Iterator[int]:
        """Yield a descriptor of ``area/parts``, refusing symlinks on the way."""

        fd = os.open(self.root / area.value, _DIR_FLAGS)
        try:
            for index, part in enumerate(parts):
                shown = _display(area, parts[: index + 1])
                try:
                    next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if stop_at_missing:
                        break
                    if not create:
                        raise WorkspaceError(
                            WorkspaceErrorCode.NOT_FOUND, f"'{shown}' does not exist."
                        ) from None
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    next_fd = self._reopen_dir(fd, part, shown)
                except OSError as exc:
                    raise self._walk_error(exc, fd, part, shown) from None
                _close(fd)
                fd = next_fd
            yield fd
        finally:
            _close(fd)

    def _reopen_dir(self, parent_fd: int, part: str, shown: str) -> int:
        try:
            return os.open(part, _DIR_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            raise self._walk_error(exc, parent_fd, part, shown) from None

    @staticmethod
    def _walk_error(exc: OSError, parent_fd: int, part: str, shown: str) -> WorkspaceError:
        try:
            info = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            info = None
        if info is not None and stat.S_ISLNK(info.st_mode):
            return WorkspaceError(
                WorkspaceErrorCode.SYMLINK, f"'{shown}' is a symbolic link; links are not followed."
            )
        if exc.errno == errno.ENOTDIR or (info is not None and not stat.S_ISDIR(info.st_mode)):
            return WorkspaceError(WorkspaceErrorCode.NOT_A_DIRECTORY, f"'{shown}' is not a directory.")
        return WorkspaceError(WorkspaceErrorCode.INVALID_PATH, f"'{shown}' cannot be opened.")

    def resolve(self, area: str | Area, relative: str) -> Path:
        """Canonical host path of ``area/relative`` (the file need not exist).

        Every existing directory on the way is checked (no symlinks, no
        files used as directories); missing ones are allowed. For internal use
        (e.g. handing an output path to a converter), never shown to the model.
        """

        area = self._area(area)
        parts = split_relative_path(relative)
        with self._open_dir(area, parts[:-1], stop_at_missing=True):
            pass
        return self.root / area.value / Path(*parts)

    # -- operations -------------------------------------------------------

    def read_bytes(
        self, area: str | Area, relative: str, *, max_bytes: int = DEFAULT_MAX_READ_BYTES
    ) -> bytes:
        area = self._area(area)
        parts = split_relative_path(relative)
        shown = _display(area, parts)
        with self._open_dir(area, parts[:-1]) as dir_fd:
            try:
                fd = os.open(parts[-1], _READ_FLAGS, dir_fd=dir_fd)
            except FileNotFoundError:
                raise WorkspaceError(WorkspaceErrorCode.NOT_FOUND, f"'{shown}' does not exist.") from None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise WorkspaceError(
                        WorkspaceErrorCode.SYMLINK,
                        f"'{shown}' is a symbolic link; links are not followed.",
                    ) from None
                raise WorkspaceError(WorkspaceErrorCode.NOT_A_FILE, f"'{shown}' cannot be read.") from None
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise WorkspaceError(WorkspaceErrorCode.NOT_A_FILE, f"'{shown}' is not a regular file.")
                if info.st_nlink > 1:
                    raise WorkspaceError(
                        WorkspaceErrorCode.UNSAFE_FILE,
                        f"'{shown}' has several hard links and is not read.",
                    )
                if info.st_size > max_bytes:
                    raise WorkspaceError(
                        WorkspaceErrorCode.TOO_LARGE,
                        f"'{shown}' is larger than {max_bytes} bytes.",
                    )
                os.set_blocking(fd, True)
                chunks = []
                remaining = max_bytes + 1
                while remaining > 0:
                    chunk = os.read(fd, min(remaining, 1024 * 1024))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                data = b"".join(chunks)
                if len(data) > max_bytes:
                    raise WorkspaceError(
                        WorkspaceErrorCode.TOO_LARGE,
                        f"'{shown}' is larger than {max_bytes} bytes.",
                    )
                return data
            finally:
                _close(fd)

    def read_text(
        self, area: str | Area, relative: str, *, max_bytes: int = DEFAULT_MAX_READ_BYTES
    ) -> str:
        data = self.read_bytes(area, relative, max_bytes=max_bytes)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            shown = _display(self._area(area), split_relative_path(relative))
            raise WorkspaceError(WorkspaceErrorCode.NOT_A_FILE, f"'{shown}' is not UTF-8 text.") from None

    def write_new(
        self,
        area: str | Area,
        relative: str,
        data: bytes | str,
        *,
        make_parents: bool = False,
    ) -> str:
        """Create a new file; never overwrites. Returns ``area/relative``."""

        area = self._area(area)
        parts = split_relative_path(relative)
        shown = _display(area, parts)
        if area not in WRITABLE_AREAS:
            raise WorkspaceError(WorkspaceErrorCode.READ_ONLY, f"'{area.value}' is read-only.")
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)

        with self._open_dir(area, parts[:-1], create=make_parents) as dir_fd:
            try:
                fd = os.open(parts[-1], _CREATE_FLAGS, 0o600, dir_fd=dir_fd)
            except FileExistsError:
                raise WorkspaceError(
                    WorkspaceErrorCode.ALREADY_EXISTS,
                    f"'{shown}' already exists; overwriting needs approval.",
                ) from None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise WorkspaceError(
                        WorkspaceErrorCode.SYMLINK,
                        f"'{shown}' is a symbolic link; links are not followed.",
                    ) from None
                raise WorkspaceError(WorkspaceErrorCode.INVALID_PATH, f"'{shown}' cannot be created.") from None
            try:
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            except BaseException:
                _close(fd)
                try:
                    os.unlink(parts[-1], dir_fd=dir_fd)
                except OSError:
                    pass
                raise
            _close(fd)
        return shown

    def make_dir(self, area: str | Area, relative: str) -> str:
        """Create a directory (and missing parents) in a writable area."""

        area = self._area(area)
        parts = split_relative_path(relative)
        if area not in WRITABLE_AREAS:
            raise WorkspaceError(WorkspaceErrorCode.READ_ONLY, f"'{area.value}' is read-only.")
        with self._open_dir(area, parts, create=True):
            pass
        return _display(area, parts)

    def list_dir(self, area: str | Area, relative: str = "") -> list[WorkspaceEntry]:
        """Entries of a directory, sorted by name; links are listed, not followed."""

        area = self._area(area)
        parts = split_relative_path(relative, allow_empty=True)
        entries = []
        with self._open_dir(area, parts) as dir_fd:
            with os.scandir(dir_fd) as iterator:
                for entry in iterator:
                    if entry.is_symlink():
                        kind, size = "symlink", None
                    elif entry.is_dir(follow_symlinks=False):
                        kind, size = "directory", None
                    elif entry.is_file(follow_symlinks=False):
                        kind, size = "file", entry.stat(follow_symlinks=False).st_size
                    else:
                        kind, size = "other", None
                    entries.append(WorkspaceEntry(entry.name, kind, size))
        return sorted(entries, key=lambda item: item.name)
