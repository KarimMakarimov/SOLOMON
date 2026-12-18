"""Tests for settings.py: defaults, SOLOMON_* names, validation."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import re

import pytest

import settings
from settings import PROJECT_ROOT, SettingsError, load_settings


pytestmark = pytest.mark.unit


def test_defaults_match_the_values_used_before_task_3_1():
    s = load_settings({})

    assert s.llama_host == "127.0.0.1"
    assert s.llama_port == 8080
    assert s.llama_dir == Path.home() / "Projects" / "llama.cpp"
    assert s.llama_server == Path.home() / "Projects" / "llama.cpp" / "build" / "bin" / "llama-server"
    assert s.model_path == PROJECT_ROOT / "models" / "Qwen3.5-4B-Q4_K_M.gguf"
    assert s.model_base_url == "http://127.0.0.1:8080/v1"
    assert s.model_name == "local-model"
    assert s.api_host == "127.0.0.1"
    assert s.api_port == 8001
    assert s.public_base_url == "http://127.0.0.1:8001"
    assert s.storage_root == PROJECT_ROOT / "storage"
    assert s.document_storage_root == PROJECT_ROOT / "storage" / "documents"
    assert s.excel_output_root == PROJECT_ROOT / "storage" / "generated" / "excel"
    assert s.workspace_root == PROJECT_ROOT / "workspace"
    assert s.log_dir == PROJECT_ROOT / "logs"


def test_model_server_key_file_defaults(tmp_path):
    runtime = load_settings({"XDG_RUNTIME_DIR": "/run/user/1000", "HOME": "/home/u"})
    assert runtime.llama_api_key_file == Path("/run/user/1000/solomon/llama-api-key")
    assert runtime.api_token_file.parent == runtime.llama_api_key_file.parent
    assert load_settings({"HOME": str(tmp_path)}).llama_api_key_file == (
        tmp_path / ".local" / "state" / "solomon" / "llama-api-key"
    ).resolve()
    custom = tmp_path / "key"
    s = load_settings({"SOLOMON_LLAMA_API_KEY_FILE": str(custom)})
    assert s.llama_api_key_file == custom.resolve()
    # Only the path reaches child processes, never the key.
    assert s.to_environment()["SOLOMON_LLAMA_API_KEY_FILE"] == str(custom.resolve())


def test_default_upload_limit_matches_document_processor():
    from document_engine.document_processor import DEFAULT_MAX_FILE_SIZE

    assert load_settings({}).max_document_bytes == DEFAULT_MAX_FILE_SIZE


def test_solomon_names_override_defaults(tmp_path):
    s = load_settings({
        "SOLOMON_LLAMA_HOST": "10.0.0.5",
        "SOLOMON_LLAMA_PORT": "9090",
        "SOLOMON_API_HOST": "0.0.0.0",
        "SOLOMON_API_PORT": "9001",
        "SOLOMON_MODEL_NAME": "gpt-oss",
        "SOLOMON_MODEL_PATH": str(tmp_path / "m.gguf"),
        "SOLOMON_LLAMA_DIR": str(tmp_path / "llama"),
        "SOLOMON_STORAGE_ROOT": str(tmp_path / "store"),
        "SOLOMON_EXCEL_OUTPUT_ROOT": str(tmp_path / "xl"),
        "SOLOMON_MAX_DOCUMENT_BYTES": "1024",
        "SOLOMON_LOG_DIR": str(tmp_path / "logs"),
        "SOLOMON_WORKSPACE_ROOT": str(tmp_path / "ws"),
    })

    assert (s.llama_host, s.llama_port, s.api_host, s.api_port) == ("10.0.0.5", 9090, "0.0.0.0", 9001)
    assert s.model_name == "gpt-oss"
    assert s.model_path == tmp_path / "m.gguf"
    assert s.llama_server == tmp_path / "llama" / "build" / "bin" / "llama-server"
    assert s.excel_output_root == tmp_path / "xl"
    assert s.max_document_bytes == 1024
    assert s.log_dir == tmp_path / "logs"
    assert s.workspace_root == tmp_path / "ws"


def test_derived_defaults_follow_their_inputs(tmp_path):
    s = load_settings({
        "SOLOMON_LLAMA_PORT": "9090",
        "SOLOMON_API_PORT": "9001",
        "SOLOMON_STORAGE_ROOT": str(tmp_path),
    })

    assert s.model_base_url == "http://127.0.0.1:9090/v1"
    assert s.public_base_url == "http://127.0.0.1:9001"
    assert s.document_storage_root == tmp_path / "documents"
    assert s.excel_output_root == tmp_path / "generated" / "excel"


def test_ipv6_hosts_are_bracketed_in_derived_urls():
    s = load_settings({"SOLOMON_LLAMA_HOST": "::1", "SOLOMON_API_HOST": "::1"})

    assert s.model_base_url == "http://[::1]:8080/v1"
    assert s.public_base_url == "http://[::1]:8001"


def test_urls_lose_trailing_slash():
    s = load_settings({
        "SOLOMON_MODEL_BASE_URL": "http://gpu-box:8080/v1/",
        "SOLOMON_PUBLIC_BASE_URL": "https://solomon.local/",
    })

    assert s.model_base_url == "http://gpu-box:8080/v1"
    assert s.public_base_url == "https://solomon.local"


def test_paths_expand_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert load_settings({"SOLOMON_LOG_DIR": "~/solomon-logs"}).log_dir == tmp_path / "solomon-logs"


def test_empty_values_mean_not_set():
    assert load_settings({"SOLOMON_API_PORT": "  ", "SOLOMON_MODEL_NAME": ""}) == load_settings({})


@pytest.mark.parametrize(
    ("name", "setting", "value", "expected"),
    [
        ("MODEL_BASE_URL", "model_base_url", "http://other:1/v1", "http://other:1/v1"),
        ("MODEL_NAME", "model_name", "new-model", "new-model"),
        ("DOCUMENT_STORAGE_ROOT", "document_storage_root", "/tmp/new-docs", Path("/tmp/new-docs")),
        ("MAX_DOCUMENT_BYTES", "max_document_bytes", "4096", 4096),
    ],
)
def test_solomon_names_work_without_warning(caplog, name, setting, value, expected):
    with caplog.at_level(logging.WARNING, logger="solomon.settings"):
        s = load_settings({f"SOLOMON_{name}": value})

    assert getattr(s, setting) == expected
    assert caplog.messages == []


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        ("SOLOMON_API_PORT", "eighty", "SOLOMON_API_PORT must be an integer, got 'eighty'."),
        ("SOLOMON_LLAMA_PORT", "0", "SOLOMON_LLAMA_PORT must be between 1 and 65535, got 0."),
        ("SOLOMON_API_PORT", "70000", "SOLOMON_API_PORT must be between 1 and 65535, got 70000."),
        ("SOLOMON_MAX_DOCUMENT_BYTES", "-1", "SOLOMON_MAX_DOCUMENT_BYTES must be between 1 and 10737418240, got -1."),
        ("SOLOMON_MODEL_BASE_URL", "ftp://x/v1", "SOLOMON_MODEL_BASE_URL must be an http(s) URL, got 'ftp://x/v1'."),
        ("SOLOMON_PUBLIC_BASE_URL", "localhost:8001", "SOLOMON_PUBLIC_BASE_URL must be an http(s) URL, got 'localhost:8001'."),
        ("SOLOMON_API_HOST", "http://x", "SOLOMON_API_HOST must be a host name or IP address, got 'http://x'."),
    ],
)
def test_invalid_values_name_the_variable(variable, value, message):
    with pytest.raises(SettingsError) as excinfo:
        load_settings({variable: value})
    assert str(excinfo.value) == message


def test_to_environment_round_trips():
    s = load_settings({"SOLOMON_API_PORT": "9001", "SOLOMON_MODEL_NAME": "x"})

    environment = s.to_environment()

    assert environment["SOLOMON_API_PORT"] == "9001"
    assert environment["SOLOMON_PUBLIC_BASE_URL"] == "http://127.0.0.1:9001"
    assert load_settings(environment) == s


def test_get_settings_is_cached():
    assert settings.get_settings() is settings.get_settings()


def test_backend_modules_use_settings():
    import api
    from document_agent.excel import tools as excel_tools
    from document_engine import documents_router
    from document_engine.context import document_context_builder

    current = settings.get_settings()
    assert api.MODEL_BASE_URL == current.model_base_url
    assert api.MODEL_NAME == current.model_name
    assert documents_router.STORAGE_ROOT == current.document_storage_root
    assert documents_router.MAX_UPLOAD_BYTES == current.max_document_bytes
    assert document_context_builder.STORAGE_ROOT == current.document_storage_root
    assert excel_tools.EXCEL_OUTPUT_ROOT == current.excel_output_root
    assert excel_tools.DOWNLOAD_BASE_URL == f"{current.public_base_url}/generated-files/excel"


SYSTEM_PYTHON = Path("/usr/bin/python3")


@pytest.mark.skipif(not SYSTEM_PYTHON.exists(), reason="no system Python")
def test_runtime_manager_loads_settings_with_the_system_python(tmp_path):
    """The desktop entry runs launcher.py with /usr/bin/python3 (no venv);
    the Runtime Manager (roadmap 4.2) builds its commands from these settings."""

    script = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
        "from runtime.config import load_config, load_secret_file_module\n"
        "c = load_config()\n"
        "secret_file = load_secret_file_module()\n"
        "secret_file.write_secret_file(c.settings.llama_api_key_file, 'k')\n"
        "print(json.dumps({'llama': c.llama_command[c.llama_command.index('--host'):], 'api': c.api_command[-4:],"
        " 'key': secret_file.read_secret_file(c.settings.llama_api_key_file),"
        " 'llama_url': c.llama_url, 'api_url': c.api_url, 'log_dir': str(c.log_dir),"
        " 'child_port': c.environment['SOLOMON_API_PORT'], 'pythonpath': 'PYTHONPATH' in c.environment}))\n"
    )
    key_file = tmp_path / "run" / "llama-api-key"
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "PYTHONPATH": "/opt/ros/lib",
                   "SOLOMON_API_PORT": "9001", "SOLOMON_LOG_DIR": str(tmp_path / "logs"),
                   "SOLOMON_LLAMA_API_KEY_FILE": str(key_file)}

    completed = subprocess.run(
        [str(SYSTEM_PYTHON), "-I", "-c", script],
        capture_output=True, text=True, env=environment, timeout=30, check=True,
    )

    import json

    result = json.loads(completed.stdout)
    assert result == {
        "llama": ["--host", "127.0.0.1", "--port", "8080", "--api-key-file", str(key_file),
                  "--cors-origins", "localhost", "--no-webui"],
        "key": "k",
        "api": ["--host", "127.0.0.1", "--port", "9001"],
        "llama_url": "http://127.0.0.1:8080",
        "api_url": "http://127.0.0.1:9001",
        "log_dir": str(tmp_path / "logs"),
        "child_port": "9001",
        "pythonpath": False,
    }


def test_approval_timeout_default_and_bounds():
    assert load_settings({}).approval_timeout_s == 120
    assert load_settings({"SOLOMON_APPROVAL_TIMEOUT_S": "30"}).approval_timeout_s == 30
    for bad in ("4", "3601", "abc", "-1"):
        with pytest.raises(SettingsError):
            load_settings({"SOLOMON_APPROVAL_TIMEOUT_S": bad})
    assert load_settings({}).to_environment()["SOLOMON_APPROVAL_TIMEOUT_S"] == "120"


# ------------------------------------------------------- context manager (5.1)

def test_context_defaults():
    s = load_settings({})
    assert (s.llama_context, s.context_limit_tokens, s.context_reserve_tokens) == (32768, 0, 0)
    assert (s.context_safety_tokens, s.context_compact_percent) == (256, 75)
    assert (s.context_keep_tool_rounds, s.context_elide_tool_tokens, s.checkpoint_retention) == (2, 300, 5)


def test_context_settings_are_read_and_passed_to_children():
    s = load_settings({"SOLOMON_CONTEXT_LIMIT_TOKENS": "6000", "SOLOMON_CONTEXT_COMPACT_PERCENT": "60",
                       "SOLOMON_LLAMA_CONTEXT": "16384"})
    assert (s.context_limit_tokens, s.context_compact_percent, s.llama_context) == (6000, 60, 16384)
    assert s.to_environment()["SOLOMON_CONTEXT_LIMIT_TOKENS"] == "6000"


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        ("SOLOMON_CONTEXT_LIMIT_TOKENS", "1000", "0 (use the model server's context) or at least 2048"),
        ("SOLOMON_CONTEXT_COMPACT_PERCENT", "99", "between 30 and 95"),
        ("SOLOMON_LLAMA_CONTEXT", "512", "between 2048 and 262144"),
        ("SOLOMON_CHECKPOINT_RETENTION", "0", "between 1 and 100"),
    ],
)
def test_invalid_context_settings(variable, value, message):
    with pytest.raises(SettingsError, match=re.escape(message)):
        load_settings({variable: value})
