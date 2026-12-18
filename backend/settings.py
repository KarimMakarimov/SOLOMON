"""SOLOMON runtime settings: one source of truth for hosts, ports, URLs and paths.

Standard library only, so the launcher can import this module with the
system Python (``/usr/bin/python3``) as well as the backend virtual
environment.

Values come from the process environment, then from ``backend/.env`` when
python-dotenv is available (existing variables win), then from the defaults
below. Variables use the ``SOLOMON_`` prefix.

Database credentials keep their ``DB_*`` names in ``backend/.env`` and are
read by ``database.py``; they are not part of this module.

| Setting | Variable | Default |
|---|---|---|
| ``llama_host`` | ``SOLOMON_LLAMA_HOST`` | ``127.0.0.1`` |
| ``llama_port`` | ``SOLOMON_LLAMA_PORT`` | ``8080`` |
| ``llama_dir`` | ``SOLOMON_LLAMA_DIR`` | ``~/Projects/llama.cpp`` |
| ``llama_api_key_file`` | ``SOLOMON_LLAMA_API_KEY_FILE`` | ``$XDG_RUNTIME_DIR/solomon/llama-api-key``, else ``~/.local/state/solomon/llama-api-key`` |
| ``model_path`` | ``SOLOMON_MODEL_PATH`` | ``<root>/models/gpt-oss-20b-MXFP4.gguf`` |
| ``model_base_url`` | ``SOLOMON_MODEL_BASE_URL`` | ``http://<llama_host>:<llama_port>/v1`` |
| ``model_name`` | ``SOLOMON_MODEL_NAME`` | ``local-model`` |
| ``api_host`` | ``SOLOMON_API_HOST`` | ``127.0.0.1`` |
| ``api_port`` | ``SOLOMON_API_PORT`` | ``8001`` |
| ``public_base_url`` | ``SOLOMON_PUBLIC_BASE_URL`` | ``http://<api_host>:<api_port>`` |
| ``storage_root`` | ``SOLOMON_STORAGE_ROOT`` | ``<root>/storage`` |
| ``document_storage_root`` | ``SOLOMON_DOCUMENT_STORAGE_ROOT`` | ``<storage_root>/documents`` |
| ``excel_output_root`` | ``SOLOMON_EXCEL_OUTPUT_ROOT`` | ``<storage_root>/generated/excel`` |
| ``workspace_root`` | ``SOLOMON_WORKSPACE_ROOT`` | ``<root>/workspace`` |
| ``approval_timeout_s`` | ``SOLOMON_APPROVAL_TIMEOUT_S`` | ``120`` |
| ``api_token_file`` | ``SOLOMON_API_TOKEN_FILE`` | ``$XDG_RUNTIME_DIR/solomon/api-token``, else ``~/.local/state/solomon/api-token`` |
| ``audit_max_bytes`` | ``SOLOMON_AUDIT_MAX_BYTES`` | ``10485760`` (10 MiB) |
| ``audit_backups`` | ``SOLOMON_AUDIT_BACKUPS`` | ``10`` |
| ``max_document_bytes`` | ``SOLOMON_MAX_DOCUMENT_BYTES`` | ``104857600`` (100 MiB) |
| ``log_dir`` | ``SOLOMON_LOG_DIR`` | ``<root>/logs`` |
| ``db_pool_min_size`` | ``SOLOMON_DB_POOL_MIN_SIZE`` | ``1`` |
| ``db_pool_max_size`` | ``SOLOMON_DB_POOL_MAX_SIZE`` | ``10`` (at least the minimum) |
| ``db_pool_timeout_s`` | ``SOLOMON_DB_POOL_TIMEOUT_S`` | ``10`` (wait for a free connection) |
| ``llm_concurrency`` | ``SOLOMON_LLM_CONCURRENCY`` | ``1`` (model turns at a time, 1–8; roadmap 4.4) |
| ``llm_queue_timeout_s`` | ``SOLOMON_LLM_QUEUE_TIMEOUT_S`` | ``120`` (wait for the model, then ``MODEL_BUSY``) |

``<root>`` is the repository root (the parent of ``backend/``).

The model server key is written per start by the Runtime Manager
(``runtime/``) and read by the backend's model client; only its path is
passed in the environment.

Tool permission policy (roadmap 3.3; see ``security/permissions.py``):

| Setting | Variable | Default |
|---|---|---|
| ``medium_risk_policy`` | ``SOLOMON_MEDIUM_RISK_POLICY`` (``allow``/``ask``/``deny``) | ``ask`` |
| ``high_risk_policy`` | ``SOLOMON_HIGH_RISK_POLICY`` (``ask``/``deny``; never ``allow``) | ``ask`` |
| ``deny_tools``, ``ask_tools`` | ``SOLOMON_DENY_TOOLS``, ``SOLOMON_ASK_TOOLS`` (comma-separated) | empty |
| ``deny_permissions``, ``ask_permissions`` | ``SOLOMON_DENY_PERMISSIONS``, ``SOLOMON_ASK_PERMISSIONS`` | empty |

Low-risk tools are allowed. The rules can only make the policy stricter.
"""

from __future__ import annotations

import functools
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import urlsplit


BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
DOTENV_PATH = BACKEND_DIR / ".env"

PREFIX = "SOLOMON_"


NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class SettingsError(ValueError):
    """A setting has an invalid value. The message names the variable."""


@dataclass(frozen=True)
class Settings:
    llama_host: str
    llama_port: int
    llama_dir: Path
    llama_api_key_file: Path
    model_path: Path
    model_base_url: str
    model_name: str
    api_host: str
    api_port: int
    public_base_url: str
    storage_root: Path
    document_storage_root: Path
    excel_output_root: Path
    workspace_root: Path
    approval_timeout_s: int
    api_token_file: Path
    audit_max_bytes: int
    audit_backups: int
    max_document_bytes: int
    log_dir: Path
    db_pool_min_size: int = 1
    db_pool_max_size: int = 10
    db_pool_timeout_s: int = 10
    llm_concurrency: int = 1
    llm_queue_timeout_s: int = 120
    medium_risk_policy: str = "ask"
    high_risk_policy: str = "ask"
    deny_tools: tuple[str, ...] = ()
    ask_tools: tuple[str, ...] = ()
    deny_permissions: tuple[str, ...] = ()
    ask_permissions: tuple[str, ...] = ()

    @property
    def llama_server(self) -> Path:
        return self.llama_dir / "build" / "bin" / "llama-server"

    def to_environment(self) -> dict[str, str]:
        """``SOLOMON_*`` variables that reproduce these settings in a child process."""

        environment = {}
        for field in fields(self):
            value = getattr(self, field.name)
            text = ",".join(value) if isinstance(value, tuple) else str(value)
            environment[PREFIX + field.name.upper()] = text
        return environment


class _Reader:
    """Looks up ``SOLOMON_<NAME>`` in the environment."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ

    def raw(self, name: str) -> tuple[str, str] | None:
        """Return ``(variable, value)`` for a non-empty setting, or ``None``."""

        variable = PREFIX + name
        value = self._environ.get(variable, "").strip()
        return (variable, value) if value else None

    def text(self, name: str, default: str) -> str:
        found = self.raw(name)
        return found[1] if found else default

    def host(self, name: str, default: str) -> str:
        found = self.raw(name)
        if not found:
            return default
        variable, value = found
        if any(char.isspace() for char in value) or "/" in value:
            raise SettingsError(f"{variable} must be a host name or IP address, got {value!r}.")
        return value

    def integer(self, name: str, default: int, *, minimum: int, maximum: int) -> int:
        found = self.raw(name)
        if not found:
            return default
        variable, value = found
        try:
            number = int(value)
        except ValueError:
            raise SettingsError(f"{variable} must be an integer, got {value!r}.") from None
        if not minimum <= number <= maximum:
            raise SettingsError(
                f"{variable} must be between {minimum} and {maximum}, got {number}."
            )
        return number

    def path(self, name: str, default: Path) -> Path:
        found = self.raw(name)
        value = Path(found[1]) if found else default
        return value.expanduser().resolve()

    def choice(self, name: str, default: str, allowed: tuple[str, ...]) -> str:
        found = self.raw(name)
        if not found:
            return default
        variable, value = found
        if value.lower() not in allowed:
            raise SettingsError(f"{variable} must be one of {', '.join(allowed)}, got {value!r}.")
        return value.lower()

    def names(self, name: str) -> tuple[str, ...]:
        found = self.raw(name)
        if not found:
            return ()
        variable, value = found
        items = sorted({item.strip() for item in value.split(",") if item.strip()})
        for item in items:
            if not NAME_PATTERN.fullmatch(item):
                raise SettingsError(f"{variable} contains an invalid name: {item!r}.")
        return tuple(items)

    def url(self, name: str, default: str) -> str:
        found = self.raw(name)
        variable, value = found if found else (PREFIX + name, default)
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise SettingsError(f"{variable} must be an http(s) URL, got {value!r}.")
        return value.rstrip("/")


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _runtime_file(environ: Mapping[str, str], name: str) -> Path:
    """Per-user runtime directory (tmpfs, cleared at logout) when available."""

    runtime = environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime and Path(runtime).is_absolute():
        return Path(runtime) / "solomon" / name
    home = environ.get("HOME", "").strip() or str(Path.home())
    return Path(home) / ".local" / "state" / "solomon" / name


def default_api_token_file(environ: Mapping[str, str]) -> Path:
    """The Flutter client (``frontend/lib/api_auth.dart``) uses the same rule."""

    return _runtime_file(environ, "api-token")


def default_llama_api_key_file(environ: Mapping[str, str]) -> Path:
    return _runtime_file(environ, "llama-api-key")


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build settings from ``environ`` (default: ``os.environ``)."""

    environ = os.environ if environ is None else environ
    read = _Reader(environ)

    llama_host = read.host("LLAMA_HOST", "127.0.0.1")
    llama_port = read.integer("LLAMA_PORT", 8080, minimum=1, maximum=65535)
    api_host = read.host("API_HOST", "127.0.0.1")
    api_port = read.integer("API_PORT", 8001, minimum=1, maximum=65535)
    storage_root = read.path("STORAGE_ROOT", PROJECT_ROOT / "storage")
    db_pool_min_size = read.integer("DB_POOL_MIN_SIZE", 1, minimum=1, maximum=50)
    db_pool_max_size = read.integer("DB_POOL_MAX_SIZE", max(10, db_pool_min_size), minimum=1, maximum=100)
    if db_pool_max_size < db_pool_min_size:
        raise SettingsError(
            f"SOLOMON_DB_POOL_MAX_SIZE ({db_pool_max_size}) must be at least "
            f"SOLOMON_DB_POOL_MIN_SIZE ({db_pool_min_size})."
        )

    return Settings(
        llama_host=llama_host,
        llama_port=llama_port,
        llama_dir=read.path("LLAMA_DIR", Path.home() / "Projects" / "llama.cpp"),
        llama_api_key_file=read.path("LLAMA_API_KEY_FILE", default_llama_api_key_file(environ)),
        model_path=read.path("MODEL_PATH", PROJECT_ROOT / "models" / "gpt-oss-20b-MXFP4.gguf"),
        model_base_url=read.url(
            "MODEL_BASE_URL", f"http://{_url_host(llama_host)}:{llama_port}/v1"
        ),
        model_name=read.text("MODEL_NAME", "local-model"),
        api_host=api_host,
        api_port=api_port,
        public_base_url=read.url(
            "PUBLIC_BASE_URL", f"http://{_url_host(api_host)}:{api_port}"
        ),
        storage_root=storage_root,
        document_storage_root=read.path("DOCUMENT_STORAGE_ROOT", storage_root / "documents"),
        excel_output_root=read.path("EXCEL_OUTPUT_ROOT", storage_root / "generated" / "excel"),
        workspace_root=read.path("WORKSPACE_ROOT", PROJECT_ROOT / "workspace"),
        approval_timeout_s=read.integer("APPROVAL_TIMEOUT_S", 120, minimum=5, maximum=3600),
        api_token_file=read.path("API_TOKEN_FILE", default_api_token_file(environ)),
        audit_max_bytes=read.integer("AUDIT_MAX_BYTES", 10 * 1024 * 1024, minimum=64 * 1024, maximum=1024**3),
        audit_backups=read.integer("AUDIT_BACKUPS", 10, minimum=1, maximum=100),
        max_document_bytes=read.integer(
            "MAX_DOCUMENT_BYTES", 100 * 1024 * 1024, minimum=1, maximum=10 * 1024**3
        ),
        log_dir=read.path("LOG_DIR", PROJECT_ROOT / "logs"),
        db_pool_min_size=db_pool_min_size,
        db_pool_max_size=db_pool_max_size,
        db_pool_timeout_s=read.integer("DB_POOL_TIMEOUT_S", 10, minimum=1, maximum=300),
        llm_concurrency=read.integer("LLM_CONCURRENCY", 1, minimum=1, maximum=8),
        llm_queue_timeout_s=read.integer("LLM_QUEUE_TIMEOUT_S", 120, minimum=5, maximum=3600),
        medium_risk_policy=read.choice("MEDIUM_RISK_POLICY", "ask", ("allow", "ask", "deny")),
        high_risk_policy=read.choice("HIGH_RISK_POLICY", "ask", ("ask", "deny")),
        deny_tools=read.names("DENY_TOOLS"),
        ask_tools=read.names("ASK_TOOLS"),
        deny_permissions=read.names("DENY_PERMISSIONS"),
        ask_permissions=read.names("ASK_PERMISSIONS"),
    )


def load_dotenv_file(path: Path = DOTENV_PATH) -> bool:
    """Load ``backend/.env`` without overriding the environment.

    Returns ``False`` when python-dotenv is not installed (e.g. the launcher
    under the system Python); the launcher passes its settings to the backend
    through the environment instead.
    """

    try:
        from dotenv import load_dotenv
    except ImportError:
        return False
    return bool(load_dotenv(path, override=False))


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Settings of this process, loaded once (after ``backend/.env``)."""

    load_dotenv_file()
    return load_settings()
