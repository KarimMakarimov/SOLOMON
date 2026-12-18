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
| ``model_path`` | ``SOLOMON_MODEL_PATH`` | ``<root>/models/Qwen3.5-4B-Q4_K_M.gguf`` (model decision 2026-12-18; GPT-OSS-20B stays installed as the baseline) |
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
| ``llama_context`` | ``SOLOMON_LLAMA_CONTEXT`` | ``32768`` (llama-server ``-c``; per slot, one slot per allowed model turn) |

Context Manager (roadmap 5.1; see ``context/``):

| Setting | Variable | Default |
|---|---|---|
| ``context_limit_tokens`` | ``SOLOMON_CONTEXT_LIMIT_TOKENS`` | ``0`` = the server's ``n_ctx``; a smaller value caps it (tests, e2e) |
| ``context_reserve_tokens`` | ``SOLOMON_CONTEXT_RESERVE_TOKENS`` | ``0`` = the model profile's output reserve |
| ``context_safety_tokens`` | ``SOLOMON_CONTEXT_SAFETY_TOKENS`` | ``256`` |
| ``context_compact_percent`` | ``SOLOMON_CONTEXT_COMPACT_PERCENT`` | ``75`` (compact at this share of the usable budget) |
| ``context_keep_tool_rounds`` | ``SOLOMON_CONTEXT_KEEP_TOOL_ROUNDS`` | ``2`` (latest rounds whose tool results are never elided) |
| ``context_elide_tool_tokens`` | ``SOLOMON_CONTEXT_ELIDE_TOOL_TOKENS`` | ``300`` (older tool results above this size become references) |
| ``checkpoint_retention`` | ``SOLOMON_CHECKPOINT_RETENTION`` | ``5`` (checkpoints kept per finished task) |
| ``context_model_summary`` | ``SOLOMON_CONTEXT_MODEL_SUMMARY`` | ``on``: at a handoff the model also summarises the conversation leaving the context (untrusted, optional; ``off`` = deterministic checkpoints only) |
| ``planner`` | ``SOLOMON_PLANNER`` | ``on``: one planning call per request turns it into a validated plan (roadmap 5.2); ``off`` = unplanned agent loop |
| ``planner_max_steps`` | ``SOLOMON_PLANNER_MAX_STEPS`` | ``8`` (1–12) steps per plan |
| ``planner_timeout_s`` | ``SOLOMON_PLANNER_TIMEOUT_S`` | ``60`` (5–600) seconds per planning call |
| ``temperature`` / ``top_p`` / ``top_k`` | ``SOLOMON_TEMPERATURE`` / ``SOLOMON_TOP_P`` / ``SOLOMON_TOP_K`` | unset: the model profile's sampling (5.10); set: override it for agent turns (evaluation) |
| ``max_turn_output_tokens`` | ``SOLOMON_MAX_TURN_OUTPUT_TOKENS`` | ``4096`` (256–65536) tokens one agent turn may write; stops a repetition loop early (5.10) |
| ``model_retries`` | ``SOLOMON_MODEL_RETRIES`` | ``3`` (0–3) repeats of a model turn that failed before any output (5.7) |
| ``blender`` | ``SOLOMON_BLENDER`` (``on``/``off``) | ``on``: the Blender connector is offered when Blender is found (6.8) |
| ``blender_path`` | ``SOLOMON_BLENDER_PATH`` | empty = ``blender`` on ``PATH`` |
| ``blender_output_root`` | ``SOLOMON_BLENDER_OUTPUT_ROOT`` | ``<storage_root>/generated/blender`` |
| ``blender_timeout_s`` | ``SOLOMON_BLENDER_TIMEOUT_S`` | ``180`` (10–3600) seconds per Blender process |
| ``internet`` | ``SOLOMON_INTERNET`` (``on``/``off``) | ``off``: no web tools and no research agent until the user turns it on (6.6) |
| ``search_provider`` | ``SOLOMON_SEARCH_PROVIDER`` (``wikipedia``/``searxng``) | ``wikipedia`` (6.3) |
| ``searxng_url`` | ``SOLOMON_SEARXNG_URL`` | empty; the user's SearXNG instance for ``searxng`` |
| ``search_language`` | ``SOLOMON_SEARCH_LANGUAGE`` | ``en`` (Wikipedia language edition) |
| ``web_page_ttl_s`` / ``web_search_ttl_s`` | ``SOLOMON_WEB_PAGE_TTL_S`` / ``SOLOMON_WEB_SEARCH_TTL_S`` | ``3600`` / ``900`` seconds in the web cache; 0 turns caching off (6.5) |
| ``task_max_stalled_rounds`` | ``SOLOMON_TASK_MAX_STALLED_ROUNDS`` | ``3`` (1–25) tool rounds in a row without new successful work before the model must answer (5.8) |
| ``task_max_seconds`` | ``SOLOMON_TASK_MAX_SECONDS`` | ``1800`` (30–86400) seconds per task, resumed runs included (5.6) |
| ``step_max_seconds`` | ``SOLOMON_STEP_MAX_SECONDS`` | ``600`` (10–86400) seconds per plan step |
| ``task_max_llm_calls`` | ``SOLOMON_TASK_MAX_LLM_CALLS`` | ``40`` (2–1000) model calls per task, planning included |
| ``task_max_retries`` | ``SOLOMON_TASK_MAX_RETRIES`` | ``3`` (0–50) calls to a tool whose previous call failed |
| ``task_max_input_tokens`` | ``SOLOMON_TASK_MAX_INPUT_TOKENS`` | ``1000000`` (10000–100000000) prompt tokens per task |
| ``task_max_output_tokens`` | ``SOLOMON_TASK_MAX_OUTPUT_TOKENS`` | ``60000`` (1000–10000000) tokens the model writes per task |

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

# Working model since 2026-12-18 (docs/benchmarks/2026-12-18-model-selection-phase5.md).
DEFAULT_MODEL_FILE = "Qwen3.5-4B-Q4_K_M.gguf"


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
    llama_context: int = 32768
    context_limit_tokens: int = 0
    context_reserve_tokens: int = 0
    context_safety_tokens: int = 256
    context_compact_percent: int = 75
    context_keep_tool_rounds: int = 2
    context_elide_tool_tokens: int = 300
    checkpoint_retention: int = 5
    context_model_summary: bool = True
    planner: bool = True
    planner_max_steps: int = 8
    planner_timeout_s: int = 60
    model_retries: int = 3
    max_turn_output_tokens: int = 4096
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    task_max_stalled_rounds: int = 3
    internet: bool = False
    blender: bool = True
    blender_path: str = ""
    blender_output_root: Path | None = None
    blender_timeout_s: int = 180
    search_provider: str = "wikipedia"
    searxng_url: str = ""
    search_language: str = "en"
    web_page_ttl_s: int = 3600
    web_search_ttl_s: int = 900
    task_max_seconds: int = 1800
    step_max_seconds: int = 600
    task_max_llm_calls: int = 40
    task_max_retries: int = 3
    task_max_input_tokens: int = 1_000_000
    task_max_output_tokens: int = 60_000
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
            if value is None:  # an unset optional setting: empty means "not set"
                text = ""
            elif isinstance(value, bool):
                text = "on" if value else "off"
            else:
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

    def optional_number(self, name: str, *, minimum: float, maximum: float) -> float | None:
        found = self.raw(name)
        if not found:
            return None
        variable, value = found
        try:
            number = float(value)
        except ValueError:
            raise SettingsError(f"{variable} must be a number, got {value!r}.") from None
        if not minimum <= number <= maximum:
            raise SettingsError(f"{variable} must be between {minimum:g} and {maximum:g}, got {number:g}.")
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
    context_limit_tokens = read.integer("CONTEXT_LIMIT_TOKENS", 0, minimum=0, maximum=1048576)
    if 0 < context_limit_tokens < 2048:
        raise SettingsError(
            f"SOLOMON_CONTEXT_LIMIT_TOKENS must be 0 (use the model server's context) or at least 2048, "
            f"got {context_limit_tokens}."
        )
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
        model_path=read.path("MODEL_PATH", PROJECT_ROOT / "models" / DEFAULT_MODEL_FILE),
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
        llama_context=read.integer("LLAMA_CONTEXT", 32768, minimum=2048, maximum=262144),
        context_limit_tokens=context_limit_tokens,
        context_reserve_tokens=read.integer("CONTEXT_RESERVE_TOKENS", 0, minimum=0, maximum=65536),
        context_safety_tokens=read.integer("CONTEXT_SAFETY_TOKENS", 256, minimum=0, maximum=8192),
        context_compact_percent=read.integer("CONTEXT_COMPACT_PERCENT", 75, minimum=30, maximum=95),
        context_keep_tool_rounds=read.integer("CONTEXT_KEEP_TOOL_ROUNDS", 2, minimum=0, maximum=25),
        context_elide_tool_tokens=read.integer("CONTEXT_ELIDE_TOOL_TOKENS", 300, minimum=50, maximum=100000),
        checkpoint_retention=read.integer("CHECKPOINT_RETENTION", 5, minimum=1, maximum=100),
        context_model_summary=read.choice("CONTEXT_MODEL_SUMMARY", "on", ("on", "off")) == "on",
        planner=read.choice("PLANNER", "on", ("on", "off")) == "on",
        planner_max_steps=read.integer("PLANNER_MAX_STEPS", 8, minimum=1, maximum=12),
        planner_timeout_s=read.integer("PLANNER_TIMEOUT_S", 60, minimum=5, maximum=600),
        model_retries=read.integer("MODEL_RETRIES", 3, minimum=0, maximum=3),
        max_turn_output_tokens=read.integer("MAX_TURN_OUTPUT_TOKENS", 4096, minimum=256, maximum=65536),
        temperature=read.optional_number("TEMPERATURE", minimum=0, maximum=2),
        top_p=read.optional_number("TOP_P", minimum=0.01, maximum=1),
        top_k=(int(k) if (k := read.optional_number("TOP_K", minimum=1, maximum=200)) is not None else None),
        task_max_stalled_rounds=read.integer("TASK_MAX_STALLED_ROUNDS", 3, minimum=1, maximum=25),
        internet=read.choice("INTERNET", "off", ("on", "off")) == "on",
        blender=read.choice("BLENDER", "on", ("on", "off")) == "on",
        blender_path=read.text("BLENDER_PATH", ""),
        blender_output_root=read.path("BLENDER_OUTPUT_ROOT", storage_root / "generated" / "blender"),
        blender_timeout_s=read.integer("BLENDER_TIMEOUT_S", 180, minimum=10, maximum=3600),
        search_provider=read.choice("SEARCH_PROVIDER", "wikipedia", ("wikipedia", "searxng")),
        searxng_url=read.text("SEARXNG_URL", ""),
        search_language=read.choice("SEARCH_LANGUAGE", "en", ("en", "ru", "de", "fr", "es", "it", "uk", "kk",
                                                              "uz", "tr", "pl", "pt", "zh", "ja")),
        web_page_ttl_s=read.integer("WEB_PAGE_TTL_S", 3600, minimum=0, maximum=7 * 86400),
        web_search_ttl_s=read.integer("WEB_SEARCH_TTL_S", 900, minimum=0, maximum=86400),
        task_max_seconds=read.integer("TASK_MAX_SECONDS", 1800, minimum=30, maximum=86400),
        step_max_seconds=read.integer("STEP_MAX_SECONDS", 600, minimum=10, maximum=86400),
        task_max_llm_calls=read.integer("TASK_MAX_LLM_CALLS", 40, minimum=2, maximum=1000),
        task_max_retries=read.integer("TASK_MAX_RETRIES", 3, minimum=0, maximum=50),
        task_max_input_tokens=read.integer("TASK_MAX_INPUT_TOKENS", 1_000_000, minimum=10_000, maximum=100_000_000),
        task_max_output_tokens=read.integer("TASK_MAX_OUTPUT_TOKENS", 60_000, minimum=1000, maximum=10_000_000),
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
