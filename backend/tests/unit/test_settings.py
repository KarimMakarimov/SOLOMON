"""Tests for settings.py: defaults, SOLOMON_* names, JARVIS_* aliases, validation."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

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
    assert s.model_path == PROJECT_ROOT / "models" / "gpt-oss-20b-MXFP4.gguf"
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
    assert load_settings({"SOLOMON_API_PORT": "  ", "JARVIS_MODEL_NAME": ""}) == load_settings({})


@pytest.mark.parametrize(
    ("name", "setting", "value", "expected"),
    [
        ("MODEL_BASE_URL", "model_base_url", "http://other:1/v1", "http://other:1/v1"),
        ("MODEL_NAME", "model_name", "legacy-model", "legacy-model"),
        ("DOCUMENT_STORAGE_ROOT", "document_storage_root", "/tmp/legacy-docs", Path("/tmp/legacy-docs")),
        ("MAX_DOCUMENT_BYTES", "max_document_bytes", "2048", 2048),
    ],
)
def test_legacy_jarvis_names_work_and_warn(caplog, name, setting, value, expected):
    with caplog.at_level(logging.WARNING, logger="solomon.settings"):
        s = load_settings({f"JARVIS_{name}": value})

    assert getattr(s, setting) == expected
    assert f"JARVIS_{name} is deprecated; rename it to SOLOMON_{name}." in caplog.messages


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


def test_solomon_name_wins_over_legacy_alias(caplog):
    with caplog.at_level(logging.WARNING, logger="solomon.settings"):
        s = load_settings({"SOLOMON_MODEL_NAME": "new", "JARVIS_MODEL_NAME": "old"})

    assert s.model_name == "new"
    assert caplog.messages == [
        "Both SOLOMON_MODEL_NAME and deprecated JARVIS_MODEL_NAME are set; using SOLOMON_MODEL_NAME."
    ]


def test_equal_values_under_both_names_do_not_warn(caplog):
    with caplog.at_level(logging.WARNING, logger="solomon.settings"):
        load_settings({"SOLOMON_MODEL_NAME": "same", "JARVIS_MODEL_NAME": "same"})

    assert caplog.messages == []


def test_new_settings_have_no_jarvis_alias():
    assert load_settings({"JARVIS_API_PORT": "9999"}).api_port == 8001


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        ("SOLOMON_API_PORT", "eighty", "SOLOMON_API_PORT must be an integer, got 'eighty'."),
        ("SOLOMON_LLAMA_PORT", "0", "SOLOMON_LLAMA_PORT must be between 1 and 65535, got 0."),
        ("SOLOMON_API_PORT", "70000", "SOLOMON_API_PORT must be between 1 and 65535, got 70000."),
        ("JARVIS_MAX_DOCUMENT_BYTES", "-1", "JARVIS_MAX_DOCUMENT_BYTES must be between 1 and 10737418240, got -1."),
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
def test_launcher_loads_settings_with_the_system_python(tmp_path):
    """The desktop entry runs launcher.py with /usr/bin/python3 (no venv)."""

    script = (
        "import importlib.util, json\n"
        f"spec = importlib.util.spec_from_file_location('launcher', {str(PROJECT_ROOT / 'launcher.py')!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print(json.dumps({'llama': m.LLAMA_COMMAND[-4:], 'api': m.API_COMMAND[-4:],"
        " 'llama_url': m.LLAMA_URL, 'api_url': m.API_URL, 'log_dir': str(m.LOG_DIR),"
        " 'child_port': m.ENV['SOLOMON_API_PORT']}))\n"
    )
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
                   "SOLOMON_API_PORT": "9001", "SOLOMON_LOG_DIR": str(tmp_path / "logs")}

    completed = subprocess.run(
        [str(SYSTEM_PYTHON), "-I", "-c", script],
        capture_output=True, text=True, env=environment, timeout=30, check=True,
    )

    import json

    result = json.loads(completed.stdout)
    assert result == {
        "llama": ["--host", "127.0.0.1", "--port", "8080"],
        "api": ["--host", "127.0.0.1", "--port", "9001"],
        "llama_url": "http://127.0.0.1:8080/v1/models",
        "api_url": "http://127.0.0.1:9001/health",
        "log_dir": str(tmp_path / "logs"),
        "child_port": "9001",
    }


def test_approval_timeout_default_and_bounds():
    assert load_settings({}).approval_timeout_s == 120
    assert load_settings({"SOLOMON_APPROVAL_TIMEOUT_S": "30"}).approval_timeout_s == 30
    for bad in ("4", "3601", "abc", "-1"):
        with pytest.raises(SettingsError):
            load_settings({"SOLOMON_APPROVAL_TIMEOUT_S": bad})
    assert load_settings({}).to_environment()["SOLOMON_APPROVAL_TIMEOUT_S"] == "120"
