"""llama-server access (TD-25): per-start key, browser pages refused.

The Runtime Manager writes a key file and starts llama-server with
``--api-key-file``, ``--cors-origins localhost`` and ``--no-webui``
(``runtime/config.py``); the backend's model client sends the key.

The last tests start the real llama-server binary in router mode (no model
loaded, so it needs neither the GPU nor the 12 GB model) with exactly the
access flags the Runtime Manager uses.
"""

from __future__ import annotations

import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import openai
import pytest
from openai import OpenAI

import api
from security.secret_file import new_secret, write_secret_file

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from runtime import checks  # noqa: E402
from runtime.config import load_config  # noqa: E402

pytestmark = [pytest.mark.security]

FOREIGN_ORIGIN = "http://attacker.invalid"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def private_key_file(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "run" / "solomon" / "llama-api-key"
    key = new_secret()
    write_secret_file(path, key)
    return path, key


# ---------------------------------------------------------------- model client


@pytest.mark.unit
def test_model_api_key_reads_the_runtime_managers_file(tmp_path):
    path, key = private_key_file(tmp_path)

    assert api.model_api_key(path) == key


@pytest.mark.unit
def test_model_api_key_without_a_file_sends_a_placeholder_and_warns(tmp_path, caplog):
    assert api.model_api_key(tmp_path / "missing") == "no-key"
    assert any("No model server key" in message for message in caplog.messages)


@pytest.mark.unit
def test_the_api_client_is_built_from_the_settings_path():
    assert api.client.api_key == api.model_api_key(api.SETTINGS.llama_api_key_file)


class KeyedModelServer(http.server.ThreadingHTTPServer):
    """Answers ``GET /v1/models`` like llama-server with an API key."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.seen: list[str | None] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(handler):
                authorization = handler.headers.get("Authorization")
                self.seen.append(authorization)
                if authorization == f"Bearer {self.key}":
                    code, body = 200, {"object": "list", "data": [{"id": "/models/gpt-oss-20b-MXFP4.gguf",
                                                                   "object": "model", "owned_by": "llamacpp"}]}
                else:
                    code, body = 401, {"error": {"message": "Invalid API Key", "code": 401}}
                data = json.dumps(body).encode()
                handler.send_response(code)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(data)))
                handler.end_headers()
                handler.wfile.write(data)

            def log_message(handler, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)


@pytest.fixture
def keyed_server(tmp_path):
    path, key = private_key_file(tmp_path)
    server = KeyedModelServer(key)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, path
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.integration
def test_backend_reaches_a_keyed_model_server_only_with_the_key(monkeypatch, tmp_path, keyed_server):
    server, path = keyed_server
    base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"

    monkeypatch.setattr(api, "client", OpenAI(base_url=base_url, api_key=api.model_api_key(path)))
    assert api.loaded_model() == "gpt-oss-20b-MXFP4"
    assert server.seen[-1] == f"Bearer {server.key}"

    monkeypatch.setattr(api, "client", OpenAI(base_url=base_url, api_key=api.model_api_key(tmp_path / "none")))
    assert api.loaded_model() is None
    assert server.seen[-1] == "Bearer no-key"


# ------------------------------------------------------------ real llama-server


def _environ(**settings: str) -> dict[str, str]:
    environ = {"HOME": str(Path.home()), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if os.environ.get("SOLOMON_LLAMA_DIR"):
        environ["SOLOMON_LLAMA_DIR"] = os.environ["SOLOMON_LLAMA_DIR"]
    environ.update({f"SOLOMON_{name.upper()}": value for name, value in settings.items()})
    return environ


LLAMA_SERVER = load_config(_environ()).settings.llama_server


def _llama_config(tmp_path: Path):
    return load_config(_environ(
        llama_port=str(free_port()),
        llama_api_key_file=str(tmp_path / "run" / "solomon" / "llama-api-key"),
        log_dir=str(tmp_path / "logs"),
    ))


@pytest.fixture(scope="module")
def real_llama(tmp_path_factory):
    """llama-server in router mode with the Runtime Manager's access flags."""

    tmp_path = tmp_path_factory.mktemp("llama")
    config = _llama_config(tmp_path)
    key_file = config.settings.llama_api_key_file
    key = new_secret()
    write_secret_file(key_file, key)
    models_dir = tmp_path / "models"
    models_dir.mkdir()

    command = config.llama_command
    assert command[1] == "-m"
    # Router mode: the same command without the model file.
    router_command = [command[0], *command[3:], "--models-dir", str(models_dir)]
    log = (tmp_path / "llama-server.log").open("w")
    process = subprocess.Popen(
        router_command, cwd=str(config.settings.llama_dir), env=config.environment,
        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while _status(f"{config.llama_url}/health") != 200:
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail("llama-server did not start:\n" + (tmp_path / "llama-server.log").read_text()[-2000:])
            time.sleep(0.2)
        yield config, key
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        log.close()


def _request(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
             data: bytes | None = None) -> tuple[int, dict[str, str]]:
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers)
    except OSError:
        return 0, {}


def _status(url: str, **kwargs) -> int:
    return _request(url, **kwargs)[0]


requires_llama_server = pytest.mark.skipif(
    not LLAMA_SERVER.is_file(), reason=f"llama-server not built at {LLAMA_SERVER}",
)


@pytest.mark.integration
@requires_llama_server
def test_real_llama_server_requires_the_key(real_llama):
    config, key = real_llama
    models = f"{config.llama_url}/v1/models"

    assert _status(f"{config.llama_url}/health") == 200  # the Runtime Manager's health probe needs no key
    assert _status(models) == 401
    assert _status(models, headers={"Authorization": "Bearer wrong"}) == 401
    assert _status(models, headers={"Authorization": f"Bearer {key}"}) == 200
    assert _status(f"{config.llama_url}/props") == 401
    assert _status(f"{config.llama_url}/props", headers={"Authorization": f"Bearer {key}"}) == 200
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
    assert _status(f"{config.llama_url}/v1/chat/completions", method="POST", data=body,
                   headers={"Content-Type": "application/json"}) == 401


@pytest.mark.integration
@requires_llama_server
def test_real_llama_server_refuses_browser_pages(real_llama):
    config, key = real_llama
    models = f"{config.llama_url}/v1/models"
    authorized = {"Authorization": f"Bearer {key}"}

    # Cross-origin fetch, even if a page somehow had the key.
    assert _status(models, headers={**authorized, "Origin": FOREIGN_ORIGIN}) == 403
    # "Simple" cross-site POST (no preflight): refused before it reaches the model.
    assert _status(f"{config.llama_url}/v1/chat/completions", method="POST", data=b"{}",
                   headers={"Content-Type": "text/plain", "Origin": FOREIGN_ORIGIN}) == 403
    # no-cors request without Origin, marked cross-site by the browser.
    assert _status(models, headers={**authorized, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"}) == 403
    # DNS rebinding: a page's own name resolving to 127.0.0.1.
    assert _status(models, headers={**authorized, "Host": f"attacker.invalid:{config.settings.llama_port}"}) == 403
    # A preflight gets no Access-Control-Allow-Origin, so the browser blocks the real request.
    status, headers = _request(models, method="OPTIONS", headers={
        "Origin": FOREIGN_ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    })
    assert "access-control-allow-origin" not in {name.lower() for name in headers}
    # The built-in web chat is off.
    assert _status(f"{config.llama_url}/") in (401, 404)


@pytest.mark.integration
@requires_llama_server
def test_runtime_manager_access_check_passes_on_the_real_server(real_llama):
    config, _ = real_llama

    result = checks.check_model_access(config)

    assert result.status == "ok", result.message


@pytest.mark.integration
@requires_llama_server
def test_backend_client_with_the_key_reaches_the_real_server(real_llama):
    config, _ = real_llama
    base_url = f"{config.llama_url}/v1"

    keyed = OpenAI(base_url=base_url, api_key=api.model_api_key(config.settings.llama_api_key_file), max_retries=0)
    assert keyed.models.list().object == "list"

    keyless = OpenAI(base_url=base_url, api_key="no-key", max_retries=0)
    with pytest.raises(openai.AuthenticationError):
        keyless.models.list()
