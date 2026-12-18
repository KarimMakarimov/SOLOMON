"""Pre-start checks: configuration, resources, ports, PostgreSQL, model identity and access.

Every check returns :class:`Check` results instead of raising, so the manager
(and later ``solomon doctor``, roadmap 4.3) can report all of them. A result
with ``status == "fail"`` stops the start; ``"warn"`` is reported only.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from runtime.config import RuntimeConfig, load_secret_file_module
from runtime.services import http_status

GiB = 1024 ** 3
MIN_FREE_DISK = 2 * GiB          # below this the start stops (owner decision)
MEMORY_HEADROOM = 2 * GiB        # KV cache, compute buffers, the API and the app
MIN_FREE_VRAM = 1 * GiB          # less: the model runs mostly on the CPU
POSTGRES_TIMEOUT_S = 30

Status = Literal["ok", "info", "warn", "fail"]


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    message: str
    hint: str = ""

    @property
    def failed(self) -> bool:
        return self.status == "fail"

    def line(self) -> str:
        mark = {"ok": "OK  ", "info": "INFO", "warn": "WARN", "fail": "FAIL"}[self.status]
        text = f"[{mark}] {self.name}: {self.message}"
        return f"{text}\n       → {self.hint}" if self.hint else text


# ---------------------------------------------------------------- configuration

def check_files(config: RuntimeConfig, *, gui: bool) -> list[Check]:
    s = config.settings
    results = [
        _executable("llama-server", s.llama_server, "Build llama.cpp or set SOLOMON_LLAMA_DIR."),
        _model_file(s.model_path),
        _executable("backend Python", config.python, "Create backend/.venv and install backend/requirements.txt."),
        _env_file(config.env_file),
    ]
    if gui:
        results.append(_executable(
            "desktop application", config.gui_app,
            "Build it: cd frontend && flutter build linux --release",
        ))
    return results


def _executable(name: str, path: Path, hint: str) -> Check:
    if not path.is_file():
        return Check(name, "fail", f"not found: {path}", hint)
    if not os.access(path, os.X_OK):
        return Check(name, "fail", f"not executable: {path}", f"chmod +x {path}")
    return Check(name, "ok", str(path))


def _model_file(path: Path) -> Check:
    hint = "Download the model or set SOLOMON_MODEL_PATH."
    if not path.is_file():
        return Check("model file", "fail", f"not found: {path}", hint)
    try:
        with path.open("rb") as file:
            magic = file.read(4)
    except OSError as error:
        return Check("model file", "fail", f"cannot read {path}: {error.strerror}", hint)
    if magic != b"GGUF":
        return Check("model file", "fail", f"not a GGUF model: {path}", hint)
    return Check("model file", "ok", f"{path.name} ({path.stat().st_size / GiB:.1f} GiB)")


def _env_file(path: Path) -> Check:
    if not path.is_file():
        return Check("database credentials", "fail", f"not found: {path}",
                     "Create backend/.env with DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD.")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        return Check("database credentials", "warn", f"{path} is readable by other users",
                     f"chmod 600 {path}")
    return Check("database credentials", "ok", str(path))


# -------------------------------------------------------------------- resources

def read_meminfo(path: Path = Path("/proc/meminfo")) -> dict[str, int]:
    values = {}
    for line in path.read_text().splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[key] = int(parts[0]) * 1024 if parts[1:2] == ["kB"] else int(parts[0])
    return values


def read_free_vram(run: Callable = subprocess.run) -> int | None:
    """Free memory of the first NVIDIA GPU in bytes; ``None`` without one."""

    if shutil.which("nvidia-smi") is None and run is subprocess.run:
        return None
    try:
        completed = run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        return int(completed.stdout.split()[0]) * 1024 * 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def check_resources(
    config: RuntimeConfig,
    *,
    meminfo: Callable[[], dict[str, int]] = read_meminfo,
    free_vram: Callable[[], int | None] = read_free_vram,
    disk_usage: Callable = shutil.disk_usage,
    model_running: bool = False,
) -> list[Check]:
    """``model_running``: the model is already loaded (doctor on a running
    stack), so RAM and VRAM are reported, not compared with its needs."""

    s = config.settings
    results = []

    for name, path in (("disk (storage)", s.storage_root), ("disk (logs)", s.log_dir)):
        existing = path
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        free = disk_usage(existing).free
        if free < MIN_FREE_DISK:
            results.append(Check(name, "fail", f"{free / GiB:.1f} GiB free at {existing}, need 2 GiB",
                                 "Free disk space."))
        else:
            results.append(Check(name, "ok", f"{free / GiB:.0f} GiB free"))

    vram = free_vram()
    if model_running:
        available = meminfo().get("MemAvailable", 0)
        gpu = "no NVIDIA GPU" if vram is None else f"{vram / GiB:.1f} GiB GPU memory free"
        results.append(Check("memory", "ok", f"model loaded; {available / GiB:.1f} GiB RAM available, {gpu}"))
        return results
    if vram is None:
        results.append(Check("GPU memory", "warn", "no NVIDIA GPU found (nvidia-smi)",
                             "The model will run on the CPU only, much slower."))
    elif vram < MIN_FREE_VRAM:
        results.append(Check("GPU memory", "warn", f"only {vram / GiB:.1f} GiB free",
                             "Close programs that use the GPU (nvidia-smi lists them); the model will be slower."))
    else:
        results.append(Check("GPU memory", "ok", f"{vram / GiB:.1f} GiB free"))

    model_size = s.model_path.stat().st_size if s.model_path.is_file() else 0
    available = meminfo().get("MemAvailable", 0)
    needed = model_size + MEMORY_HEADROOM - (vram or 0)
    if available < needed:
        results.append(Check(
            "memory", "warn",
            f"{available / GiB:.1f} GiB RAM available; the model needs about {needed / GiB:.1f} GiB of RAM besides the GPU",
            "Close memory-heavy programs; the system may swap and answer slowly.",
        ))
    else:
        results.append(Check("memory", "ok", f"{available / GiB:.1f} GiB RAM available"))
    return results


# ------------------------------------------------------------------------ ports

def port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex((host, port)) == 0


def check_ports(config: RuntimeConfig, *, in_use: Callable[[str, int], bool] = port_in_use) -> list[Check]:
    s = config.settings
    results = []
    for name, host, port in (("model port", s.llama_host, s.llama_port), ("API port", s.api_host, s.api_port)):
        if in_use(host, port):
            results.append(Check(name, "fail", f"{host}:{port} is already in use",
                                 f"Another SOLOMON may be running; see: ss -ltnp 'sport = :{port}'"))
        else:
            results.append(Check(name, "ok", f"{host}:{port} free"))
    return results


# ------------------------------------------------------------------- PostgreSQL

def check_postgres(config: RuntimeConfig, *, run: Callable = subprocess.run) -> Check:
    """Log in with backend/.env through the backend's venv (owner decision).

    ``python -m migrations status`` connects exactly as the API will and
    reports the schema version; pending migrations are fine (the API applies
    them at start-up).
    """

    try:
        completed = run(
            [str(config.python), "-B", "-m", "migrations", "status"],
            cwd=str(config.backend_dir), env=config.environment,
            capture_output=True, text=True, timeout=POSTGRES_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return Check("PostgreSQL", "fail", f"no answer within {POSTGRES_TIMEOUT_S} s",
                     "Check the service: systemctl status postgresql")
    except OSError as error:
        return Check("PostgreSQL", "fail", f"cannot run the check: {error.strerror}")

    if completed.returncode == 0:
        try:
            state = json.loads(completed.stdout)
        except ValueError:
            return Check("PostgreSQL", "fail", "unexpected output from the migration status")
        pending = state.get("pending") or []
        message = f"connected, schema version {state.get('current')}"
        if pending:
            message += f"; migrations {pending} will be applied by the API"
        return Check("PostgreSQL", "ok", message)

    error = (completed.stderr.strip().splitlines() or ["unknown error"])[-1]
    lowered = error.lower()
    if "connection refused" in lowered or "no such file" in lowered or "could not connect" in lowered:
        hint = "Start the database: sudo systemctl start postgresql"
    elif "password authentication failed" in lowered or "role" in lowered and "does not exist" in lowered:
        hint = "Check DB_USER and DB_PASSWORD in backend/.env."
    elif "database" in lowered and "does not exist" in lowered:
        hint = "Check DB_NAME in backend/.env."
    else:
        hint = "Details: cd backend && .venv/bin/python -m migrations status"
    return Check("PostgreSQL", "fail", error, hint)


# --------------------------------------------------------------- model identity

def model_auth_headers(config: RuntimeConfig) -> dict[str, str]:
    """``Authorization`` for llama-server from the per-start key file; empty if missing."""

    key = load_secret_file_module().read_secret_file(config.settings.llama_api_key_file)
    return {"Authorization": f"Bearer {key}"} if key else {}


def fetch_json(url: str, headers: dict[str, str] | None = None, timeout: float = 5) -> dict:
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def check_model_identity(config: RuntimeConfig, *, fetch: Callable[..., dict] = fetch_json) -> Check:
    """The model server must have loaded the configured file (owner decision: ``/props`` path)."""

    expected = config.settings.model_path
    try:
        props = fetch(f"{config.llama_url}/props", headers=model_auth_headers(config))
    except (OSError, ValueError, urllib.error.URLError) as error:
        return Check("model identity", "fail", f"cannot read {config.llama_url}/props: {error}")
    loaded = props.get("model_path")
    if not isinstance(loaded, str) or not loaded:
        return Check("model identity", "fail", "llama-server does not report model_path in /props",
                     "Update llama.cpp.")
    if os.path.realpath(loaded) != os.path.realpath(expected):
        return Check("model identity", "fail", f"loaded {loaded}, expected {expected}")
    return Check("model identity", "ok", expected.name)


# ---------------------------------------------------------------- model access

# Any cross-site origin will do: llama-server's --cors-origins localhost
# accepts only the server's own origin.
FOREIGN_ORIGIN = "http://attacker.invalid"


def check_model_access(config: RuntimeConfig, *, status: Callable[..., int] = http_status) -> Check:
    """llama-server must refuse callers without the key and requests from web pages (TD-25).

    Verifies the running server, not only the command line: an old llama.cpp
    build or a changed flag would otherwise leave the model open silently.
    """

    url = f"{config.llama_url}/v1/models"
    hint = "Update llama.cpp (needs --api-key-file and --cors-origins) and check runtime/config.py."
    without_key = status(url)
    if without_key != 401:
        return Check("model access", "fail", f"{url} answered HTTP {without_key} without the key, expected 401", hint)
    from_page = status(url, {**model_auth_headers(config), "Origin": FOREIGN_ORIGIN})
    if from_page != 403:
        return Check("model access", "fail",
                     f"{url} answered HTTP {from_page} to a cross-origin request, expected 403", hint)
    return Check("model access", "ok", "key required; browser pages refused")
