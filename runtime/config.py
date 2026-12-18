"""Runtime configuration derived from ``backend/settings.py``."""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
PYTHON = BACKEND / ".venv" / "bin" / "python"
FRONTEND_BUNDLE = ROOT / "frontend" / "build" / "linux" / "x64" / "release" / "bundle"
GUI_APP = FRONTEND_BUNDLE / "solomon_app"
ENV_FILE = BACKEND / ".env"
CUDA_LIB = "/usr/local/cuda/lib64"
CUDA_BIN = "/usr/local/cuda/bin"


def _load_backend_module(name: str, path: Path):
    """Load a stdlib-only backend file by path; the backend package is not importable here."""

    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_settings_module():
    return _load_backend_module("solomon_settings", BACKEND / "settings.py")


def load_secret_file_module():
    """``backend/security/secret_file.py``: the same 0600/0700 rules as the API token."""

    return _load_backend_module("solomon_secret_file", BACKEND / "security" / "secret_file.py")


@dataclass(frozen=True)
class RuntimeConfig:
    settings: Any
    environment: dict[str, str] = field(repr=False)
    python: Path = PYTHON
    gui_app: Path = GUI_APP
    backend_dir: Path = BACKEND
    env_file: Path = ENV_FILE

    @property
    def llama_command(self) -> list[str]:
        # GPU/CPU placement is left to llama.cpp's memory fitting (--fit, default
        # on): whatever does not fit in VRAM stays in system RAM (ADR-001; the
        # 2026-12-18 working model, Qwen3.5-4B, fits entirely on the GPU).
        #
        # Context (roadmap 5.1): -c is per slot because -np equals the number
        # of model turns the LLM Gateway allows at once; each turn owns a slot,
        # so parallel turns cannot exhaust a shared KV cache mid-generation.
        # The Context Manager reads the effective n_ctx from /props.
        #
        # Access (TD-25): the key comes from a 0600 file, never the command
        # line (other users see it in ps); every path but /health needs it.
        # --cors-origins localhost refuses browser pages (cross-origin and
        # DNS-rebinding requests get 403); the built-in web chat is off.
        s = self.settings
        return [
            str(s.llama_server), "-m", str(s.model_path), "--fit", "on",
            "-c", str(s.llama_context * s.llm_concurrency), "-np", str(s.llm_concurrency),
            "--host", s.llama_host, "--port", str(s.llama_port),
            "--api-key-file", str(s.llama_api_key_file), "--cors-origins", "localhost", "--no-webui",
        ]

    @property
    def api_command(self) -> list[str]:
        s = self.settings
        return [str(self.python), "-m", "uvicorn", "api:app", "--host", s.api_host, "--port", str(s.api_port)]

    @property
    def llama_url(self) -> str:
        return f"http://{self.settings.llama_host}:{self.settings.llama_port}"

    @property
    def api_url(self) -> str:
        return f"http://{self.settings.api_host}:{self.settings.api_port}"

    @property
    def log_dir(self) -> Path:
        return self.settings.log_dir


def child_environment(settings, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for every child process.

    The backend sees exactly the settings the manager uses. ``PYTHONPATH``
    is dropped: a ROS 2 ``setup.bash`` sourced in the shell would otherwise
    load foreign packages into the backend's venv. CUDA is added so the model
    finds its libraries when started from the desktop rather than a terminal.
    """

    environment = dict(os.environ if base is None else base)
    environment.pop("PYTHONPATH", None)
    environment.update(settings.to_environment())
    library_path = environment.get("LD_LIBRARY_PATH", "")
    environment["LD_LIBRARY_PATH"] = f"{CUDA_LIB}:{library_path}" if library_path else CUDA_LIB
    environment["PATH"] = f"{CUDA_BIN}:{environment.get('PATH', '')}"
    return environment


def load_config(environ: Mapping[str, str] | None = None, **overrides) -> RuntimeConfig:
    """Load and validate settings; raises the settings module's ``SettingsError``."""

    module = load_settings_module()
    environ = os.environ if environ is None else environ
    settings = module.load_settings(environ)
    return RuntimeConfig(settings=settings, environment=child_environment(settings, environ), **overrides)
