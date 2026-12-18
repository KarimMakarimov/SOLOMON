"""Per-start secrets in private files: the API token and the model server key.

Standard library only and free of package-relative imports: the Runtime
Manager (``runtime/``, run by ``/usr/bin/python3`` without the backend's
venv) loads this file by path to write the model server key, and
``security/api_access.py`` imports it for the API token.

A secret is written atomically with mode 0600 into a directory with mode
0700 that belongs to the current user. Other OS users cannot read it;
processes of the same user can, as they can read ``backend/.env`` anyway.
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path


class SecretFileError(RuntimeError):
    pass


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def check_private_dir(directory: Path) -> None:
    info = os.lstat(directory)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SecretFileError(f"{directory} must be a real directory.")
    if info.st_uid != os.getuid():
        raise SecretFileError(f"{directory} is not owned by the current user.")
    if info.st_mode & 0o077:
        raise SecretFileError(f"{directory} must not be accessible to other users (mode 0700).")


def write_secret_file(path: Path, value: str) -> None:
    """Atomically write ``value`` to ``path`` (mode 0600, parent 0700)."""

    path = Path(path)
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_private_dir(directory)
    temporary = directory / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, (value + "\n").encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def read_secret_file(path: Path) -> str | None:
    try:
        return Path(path).read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def remove_secret_file(path: Path, value: str) -> None:
    """Delete ``path`` only if it still holds ``value`` (a newer start may own it)."""

    if read_secret_file(path) == value:
        try:
            Path(path).unlink()
        except OSError:
            pass
