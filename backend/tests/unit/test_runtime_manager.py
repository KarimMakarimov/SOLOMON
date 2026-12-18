"""Runtime Manager: checks, ordered start, failures and reverse shutdown (roadmap 4.2, TD-14).

The services are small Python HTTP servers started as real processes, so the
start, health waits, process-group stop and log tails run for real without a
model.
"""

from __future__ import annotations

import io
import json
import os
import signal
import stat
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from runtime import checks  # noqa: E402
from runtime.checks import Check  # noqa: E402
from runtime.config import RuntimeConfig, child_environment  # noqa: E402
from runtime.manager import Reporter, RestartPolicy, RuntimeManager, ShutdownRequested  # noqa: E402
from runtime.services import Service, ServiceError  # noqa: E402

pytestmark = pytest.mark.unit

GiB = 1024 ** 3


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_settings(tmp_path: Path, **overrides) -> SimpleNamespace:
    llama_dir = tmp_path / "llama"
    server = llama_dir / "build" / "bin" / "llama-server"
    server.parent.mkdir(parents=True)
    server.write_text("#!/bin/sh\n")
    server.chmod(0o755)
    model = tmp_path / "models" / "model.gguf"
    model.parent.mkdir()
    model.write_bytes(b"GGUF" + b"\0" * 60)
    values = dict(
        llama_dir=llama_dir, llama_server=server, model_path=model,
        llama_host="127.0.0.1", llama_port=free_port(), api_host="127.0.0.1", api_port=free_port(),
        storage_root=tmp_path / "storage", log_dir=tmp_path / "logs",
        llama_context=32768, llm_concurrency=1,
        api_token_file=tmp_path / "run" / "api-token",
        llama_api_key_file=tmp_path / "run" / "solomon" / "llama-api-key",
    )
    values.update(overrides)
    settings = SimpleNamespace(**values)
    settings.to_environment = lambda: {"SOLOMON_API_PORT": str(settings.api_port)}
    return settings


def make_config(tmp_path: Path, **overrides) -> RuntimeConfig:
    settings = make_settings(tmp_path, **overrides)
    python = tmp_path / "venv" / "python"
    python.parent.mkdir()
    python.symlink_to(sys.executable)
    gui = tmp_path / "bundle" / "solomon_app"
    gui.parent.mkdir()
    gui.write_text("#!/bin/sh\nexit 0\n")
    gui.chmod(0o755)
    env_file = tmp_path / "backend.env"
    env_file.write_text("DB_PASSWORD=x\n")
    env_file.chmod(0o600)
    return RuntimeConfig(settings=settings, environment=dict(os.environ), python=python,
                         gui_app=gui, backend_dir=tmp_path, env_file=env_file)


# ------------------------------------------------------------------ fake services

FAKE_SERVER = textwrap.dedent('''
    import http.server, json, signal, sys, time
    port, mode, model, key_file = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    print("fake server starting", mode, flush=True)
    if mode == "crash":
        print("error loading model: broken file", flush=True)
        sys.exit(3)
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    started = time.monotonic()
    def refused(handler):
        # Like llama-server with --api-key-file and --cors-origins localhost.
        if handler.path == "/health" or not key_file or mode == "open":
            return None
        if handler.headers.get("Origin"):
            return 403
        with open(key_file) as file:
            key = file.read().strip()
        return None if handler.headers.get("Authorization") == "Bearer " + key else 401
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = refused(self)
            if code:
                body = b'{"error": "refused"}'
            elif self.path == "/props":
                body, code = json.dumps({"model_path": model}).encode(), 200
            elif self.path == "/v1/models":
                body, code = b'{"data": []}', 200
            elif mode == "never-ready" or time.monotonic() - started < 0.3:
                body, code = b'{"error": "Loading model"}', 503
            else:
                body, code = b'{"status": "ok"}', 200
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()
''')


@pytest.fixture
def fake_server(tmp_path):
    script = tmp_path / "fake_server.py"
    script.write_text(FAKE_SERVER)
    return lambda port, mode="ok", model="", key_file="": [
        sys.executable, str(script), str(port), mode, model, str(key_file)]


def ok_checks(**replace):
    functions = {
        "files": lambda config, gui: [Check("files", "ok", "fine")],
        "resources": lambda config: [Check("memory", "warn", "a little low", "close programs")],
        "ports": lambda config: [Check("ports", "ok", "free")],
        "postgres": lambda config: Check("PostgreSQL", "ok", "connected"),
        "model": lambda config: Check("model identity", "ok", "model.gguf"),
        "access": lambda config: Check("model access", "ok", "key required; browser pages refused"),
    }
    functions.update(replace)
    return functions


def build(tmp_path, fake_server, *, gui=True, llama_mode="ok", api_mode="ok", checks_=None, timeouts=(10, 10)):
    config = make_config(tmp_path)
    out = io.StringIO()
    reporter = Reporter(tmp_path / "logs" / "runtime.log", stream=out)
    reporter.open()
    manager = RuntimeManager(config, reporter, gui=gui, check_functions=checks_ or ok_checks())
    s = config.settings
    manager.llama.command = fake_server(s.llama_port, llama_mode, str(s.model_path), s.llama_api_key_file)
    manager.api.command = fake_server(s.api_port, api_mode)
    manager.llama.health_timeout_s, manager.api.health_timeout_s = timeouts
    manager.llama.poll_s = manager.api.poll_s = 0.1
    return manager, out


def lines(out: io.StringIO) -> list[str]:
    return [line.removeprefix("[SOLOMON] ") for line in out.getvalue().splitlines()]


def assert_all_stopped(manager):
    for service in (manager.llama, manager.api, manager.desktop):
        assert service.process is None or service.process.poll() is not None


# --------------------------------------------------------------- start and stop

def test_full_start_then_reverse_shutdown_when_the_app_closes(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server)

    assert manager.run() == 0

    text = lines(out)
    order = [line for line in text if line.startswith(("Starting", "llama-server stopped", "fastapi stopped"))]
    assert order == ["Starting llama-server…", "Starting fastapi…", "fastapi stopped.", "llama-server stopped."]
    assert text.index("[OK  ] model identity: model.gguf") < text.index("Starting fastapi…")
    assert "[WARN] memory: a little low" in text  # warnings are reported, start continues
    assert "Desktop application closed (exit code 0)." in text
    assert_all_stopped(manager)
    log = (tmp_path / "logs" / "runtime.log").read_text()
    assert "fastapi is ready" in log and "All managed processes stopped." in log
    assert "starting llama-server" in (tmp_path / "logs" / "llama-server.log").read_text()


def test_failed_check_starts_nothing(tmp_path, fake_server):
    failing = ok_checks(
        ports=lambda config: [Check("API port", "fail", "127.0.0.1:8001 is already in use", "stop the other")],
        postgres=lambda config: Check("PostgreSQL", "fail", "connection refused", "start it"),
    )
    manager, out = build(tmp_path, fake_server, checks_=failing)

    assert manager.run() == 1

    text = lines(out)
    assert "Start-up stopped at step 'checks': 127.0.0.1:8001 is already in use (and 1 more problem(s) above)" in text
    assert "[FAIL] PostgreSQL: connection refused" in text  # every problem is listed
    assert manager.llama.process is None and manager.api.process is None


def test_model_server_crash_is_explained_with_its_log(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server, llama_mode="crash")

    assert manager.run() == 1

    text = lines(out)
    assert "Start-up stopped at step 'model server': llama-server exited with code 3" in text
    assert "  | error loading model: broken file" in text
    assert f"  Log: {tmp_path / 'logs' / 'llama-server.log'}" in text
    assert manager.api.process is None


def test_wrong_model_stops_the_model_server(tmp_path, fake_server):
    wrong = ok_checks(model=lambda config: Check("model identity", "fail", "loaded /other.gguf, expected model.gguf"))
    manager, out = build(tmp_path, fake_server, checks_=wrong)

    assert manager.run() == 1

    assert "Start-up stopped at step 'model identity': loaded /other.gguf, expected model.gguf" in lines(out)
    assert manager.api.process is None
    assert_all_stopped(manager)


# ------------------------------------------------------ model server key (TD-25)

def test_llama_command_reads_the_key_from_a_file_and_refuses_browsers(tmp_path):
    config = make_config(tmp_path)
    command = config.llama_command

    assert command[command.index("--api-key-file") + 1] == str(config.settings.llama_api_key_file)
    assert command[command.index("--cors-origins") + 1] == "localhost"
    assert "--no-webui" in command
    assert "--api-key" not in command  # a key on the command line is visible to every user in ps
    assert command[3:5] == ["--fit", "on"]


@pytest.mark.parametrize(("concurrency", "context", "total"), [(1, 32768, "32768"), (2, 16384, "32768")])
def test_llama_command_gives_every_model_turn_its_own_slot(tmp_path, concurrency, context, total):
    # Roadmap 5.1: -np equals the gateway's concurrency and -c is the context
    # per slot times the slots, so each turn has the whole configured context.
    command = make_config(tmp_path, llm_concurrency=concurrency, llama_context=context).llama_command

    assert command[command.index("-c") + 1] == total
    assert command[command.index("-np") + 1] == str(concurrency)


def test_start_issues_a_private_key_the_probes_use_and_shutdown_removes_it(tmp_path, fake_server):
    seen = {}

    def access(config):
        path = config.settings.llama_api_key_file
        seen["key"] = path.read_text().strip()
        seen["file_mode"] = stat.S_IMODE(path.stat().st_mode)
        seen["dir_mode"] = stat.S_IMODE(path.parent.stat().st_mode)
        return checks.check_model_access(config)

    # The real identity and access checks run against a server that enforces the key.
    real = ok_checks(model=checks.check_model_identity, access=access)
    manager, out = build(tmp_path, fake_server, checks_=real)

    assert manager.run() == 0

    text = lines(out)
    assert "[OK  ] model identity: model.gguf" in text
    assert "[OK  ] model access: key required; browser pages refused" in text
    assert len(seen["key"]) >= 40 and seen["file_mode"] == 0o600 and seen["dir_mode"] == 0o700
    assert seen["key"] not in out.getvalue()
    assert seen["key"] not in (tmp_path / "logs" / "runtime.log").read_text()
    assert not manager.config.settings.llama_api_key_file.exists()
    assert manager.model_key is None


def test_each_start_gets_a_new_key(tmp_path, fake_server):
    keys = []

    def remember(config):
        keys.append(config.settings.llama_api_key_file.read_text().strip())
        return Check("model access", "ok", "fine")

    manager, _ = build(tmp_path, fake_server, checks_=ok_checks(access=remember))
    assert manager.run() == 0
    assert manager.run() == 0
    assert len(keys) == 2 and keys[0] != keys[1]


def test_open_model_server_stops_the_start(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server, llama_mode="open",
                         checks_=ok_checks(access=checks.check_model_access))

    assert manager.run() == 1

    url = f"{manager.config.llama_url}/v1/models"
    assert f"Start-up stopped at step 'model access': {url} answered HTTP 200 without the key, expected 401" in lines(out)
    assert manager.api.process is None
    assert_all_stopped(manager)
    assert not manager.config.settings.llama_api_key_file.exists()


def test_key_file_in_a_shared_directory_starts_nothing(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server)
    shared = manager.config.settings.llama_api_key_file.parent
    shared.mkdir(parents=True)
    shared.chmod(0o777)

    assert manager.run() == 1

    text = lines(out)
    assert any(line.startswith("Start-up stopped at step 'model key': cannot write") for line in text)
    assert "  → Set SOLOMON_LLAMA_API_KEY_FILE to a file in a private (0700) directory." in text
    assert manager.llama.process is None and manager.api.process is None


def test_shutdown_keeps_a_key_written_by_a_newer_start(tmp_path, fake_server):
    manager, _ = build(tmp_path, fake_server, gui=False)
    manager.start()
    path = manager.config.settings.llama_api_key_file
    path.write_text("newer-key\n")
    manager.shutdown()
    assert path.read_text() == "newer-key\n"


@pytest.mark.parametrize(
    ("without_key", "from_page", "status", "message"),
    [
        (401, 403, "ok", "key required; browser pages refused"),
        (200, 403, "fail", "answered HTTP 200 without the key, expected 401"),
        (0, 403, "fail", "answered HTTP 0 without the key, expected 401"),
        (401, 200, "fail", "answered HTTP 200 to a cross-origin request, expected 403"),
        (401, 401, "fail", "answered HTTP 401 to a cross-origin request, expected 403"),
    ],
)
def test_check_model_access(tmp_path, without_key, from_page, status, message):
    config = make_config(tmp_path)
    key_file = config.settings.llama_api_key_file
    key_file.parent.mkdir(parents=True, mode=0o700)
    key_file.write_text("the-key\n")
    requests = []

    def probe(url, headers=None):
        requests.append((url, headers))
        return without_key if headers is None else from_page

    result = checks.check_model_access(config, status=probe)

    assert result.status == status and result.message.endswith(message)
    assert requests[0] == (f"{config.llama_url}/v1/models", None)
    if len(requests) > 1:
        assert requests[1][1] == {"Authorization": "Bearer the-key", "Origin": checks.FOREIGN_ORIGIN}


def test_api_that_never_gets_healthy_times_out_and_both_stop(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server, api_mode="never-ready", timeouts=(10, 1.5))

    assert manager.run() == 1

    text = lines(out)
    assert "Start-up stopped at step 'API': fastapi was not ready within 2 s" in text
    assert text[-3:] == ["fastapi stopped.", "llama-server stopped.", "All managed processes stopped."]
    assert_all_stopped(manager)


def test_signal_during_start_shuts_down(tmp_path, fake_server):
    def interrupted(config):
        raise ShutdownRequested("SIGTERM")

    manager, out = build(tmp_path, fake_server, checks_=ok_checks(model=interrupted))

    assert manager.run() == 0
    assert "Shutdown requested." in lines(out) and "llama-server stopped." in lines(out)
    assert_all_stopped(manager)


def test_stop_kills_a_process_that_ignores_sigterm(tmp_path, fake_server):
    port = free_port()
    service = Service("stubborn", fake_server(port, "stubborn"), tmp_path, tmp_path / "s.log",
                      health_url=f"http://127.0.0.1:{port}/health")
    service.start(dict(os.environ))
    service.wait_healthy()

    assert service.stop(timeout_s=0.5) == "killed"
    assert service.process.poll() is not None
    assert service.stop() == "not running"


def test_wait_healthy_uses_the_clock(tmp_path):
    service = Service("x", ["true"], tmp_path, tmp_path / "x.log", health_url="http://h/health", health_timeout_s=5)
    now = [0.0]

    with pytest.raises(ServiceError, match="not ready within 5 s"):  # polls once a second
        service.wait_healthy(probe=lambda url: 503, clock=lambda: now[0],
                             sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert now[0] == 5


# ------------------------------------------------------------------------ checks

def test_check_files(tmp_path):
    config = make_config(tmp_path)

    assert [c.status for c in checks.check_files(config, gui=True)] == ["ok"] * 5
    assert len(checks.check_files(config, gui=False)) == 4

    config.settings.model_path.write_bytes(b"PK\x03\x04 not a model")
    config.settings.llama_server.chmod(0o644)
    config.env_file.chmod(0o664)
    config.gui_app.unlink()
    results = {c.name: c for c in checks.check_files(config, gui=True)}

    assert results["model file"].status == "fail" and "not a GGUF" in results["model file"].message
    assert results["llama-server"].status == "fail" and results["llama-server"].hint.startswith("chmod +x")
    assert results["database credentials"].status == "warn"
    assert results["database credentials"].hint == f"chmod 600 {config.env_file}"
    assert results["desktop application"].status == "fail" and "flutter build linux" in results["desktop application"].hint


def test_missing_credentials_file_fails(tmp_path):
    config = make_config(tmp_path)
    config.env_file.unlink()

    result = checks._env_file(config.env_file)

    assert result.status == "fail" and "DB_PASSWORD" in result.hint


def resources(config, *, free_disk=100 * GiB, vram=5 * GiB, available=12 * GiB, model_size=None):
    if model_size is not None:
        with config.settings.model_path.open("r+b") as file:
            file.truncate(model_size)
    return {c.name: c for c in checks.check_resources(
        config,
        meminfo=lambda: {"MemAvailable": available},
        free_vram=lambda: vram,
        disk_usage=lambda path: SimpleNamespace(free=free_disk),
    )}


def test_resources_ok(tmp_path):
    results = resources(make_config(tmp_path))

    assert {name: c.status for name, c in results.items()} == {
        "disk (storage)": "ok", "disk (logs)": "ok", "GPU memory": "ok", "memory": "ok",
    }


def test_low_disk_stops_the_start(tmp_path):
    results = resources(make_config(tmp_path), free_disk=GiB)

    assert results["disk (storage)"].failed and "need 2 GiB" in results["disk (storage)"].message


def test_low_memory_and_vram_only_warn(tmp_path):
    config = make_config(tmp_path)

    low = resources(config, vram=GiB // 2, available=4 * GiB, model_size=12 * GiB)
    no_gpu = resources(config, vram=None)

    assert low["GPU memory"].status == "warn" and "0.5 GiB free" in low["GPU memory"].message
    # 12 GiB model + 2 GiB headroom − 0.5 GiB on the GPU = 13.5 GiB needed, 4 available
    assert low["memory"].status == "warn" and "needs about 13.5 GiB of RAM besides the GPU" in low["memory"].message
    assert no_gpu["GPU memory"].status == "warn" and "CPU only" in no_gpu["GPU memory"].hint
    assert not any(c.failed for c in (*low.values(), *no_gpu.values()))


def test_meminfo_and_nvidia_smi_parsing(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16000000 kB\nMemAvailable:    1000 kB\nHugePages_Total:       0\n")

    assert checks.read_meminfo(meminfo) == {"MemTotal": 16000000 * 1024, "MemAvailable": 1024000, "HugePages_Total": 0}
    smi = lambda *a, **k: SimpleNamespace(stdout="5214\n")  # noqa: E731
    assert checks.read_free_vram(run=smi) == 5214 * 1024 * 1024

    def missing(*a, **k):
        raise FileNotFoundError("nvidia-smi")

    assert checks.read_free_vram(run=missing) is None


def test_ports(tmp_path):
    config = make_config(tmp_path)
    busy = config.settings.api_port

    results = checks.check_ports(config, in_use=lambda host, port: port == busy)

    assert [c.status for c in results] == ["ok", "fail"]
    assert results[1].hint.endswith(f"'sport = :{busy}'")


def test_port_in_use_detects_a_listener():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        assert checks.port_in_use("127.0.0.1", port) is True
    assert checks.port_in_use("127.0.0.1", port) is False


def completed(code=0, stdout="", stderr=""):
    return lambda *a, **k: SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


@pytest.mark.parametrize(
    ("result", "status", "text"),
    [
        (completed(stdout=json.dumps({"current": 1, "pending": []})), "ok", "connected, schema version 1"),
        (completed(stdout=json.dumps({"current": 1, "pending": [2]})), "ok", "migrations [2] will be applied by the API"),
        (completed(2, stderr="Database connection failed: connection to server at 127.0.0.1, port 5432 failed: Connection refused"),
         "fail", "sudo systemctl start postgresql"),
        (completed(2, stderr='Database connection failed: FATAL: password authentication failed for user "solomon_user"'),
         "fail", "DB_USER and DB_PASSWORD"),
        (completed(2, stderr='Database connection failed: FATAL: database "solomon_db" does not exist'),
         "fail", "DB_NAME"),
        (completed(1, stderr="Traceback\nSomething odd"), "fail", "migrations status"),
        (completed(stdout="not json"), "fail", "unexpected output"),
    ],
)
def test_postgres_check(tmp_path, result, status, text):
    check = checks.check_postgres(make_config(tmp_path), run=result)

    assert check.status == status and text in check.line()


def test_postgres_check_timeout(tmp_path):
    def slow(*a, **k):
        raise subprocess.TimeoutExpired("python", 30)

    assert "no answer within 30 s" in checks.check_postgres(make_config(tmp_path), run=slow).message


def test_postgres_check_runs_the_migration_status_in_the_backend(tmp_path):
    config = make_config(tmp_path)
    seen = {}

    def run(command, **kwargs):
        seen.update(command=command, **kwargs)
        return SimpleNamespace(returncode=0, stdout='{"current": 1}', stderr="")

    checks.check_postgres(config, run=run)

    assert seen["command"] == [str(config.python), "-B", "-m", "migrations", "status"]
    assert seen["cwd"] == str(config.backend_dir) and seen["env"] is config.environment


def test_model_identity(tmp_path):
    config = make_config(tmp_path)
    model = config.settings.model_path
    link = tmp_path / "link.gguf"
    link.symlink_to(model)

    key_file = config.settings.llama_api_key_file
    key_file.parent.mkdir(parents=True, mode=0o700)
    key_file.write_text("the-key\n")
    requests = []

    def props(url, headers):
        requests.append((url, headers))
        return {"model_path": str(link)}

    assert checks.check_model_identity(config, fetch=props).status == "ok"
    # /props needs the key once llama-server has one (only /health is public).
    assert requests == [(f"{config.llama_url}/props", {"Authorization": "Bearer the-key"})]
    wrong = checks.check_model_identity(config, fetch=lambda url, headers: {"model_path": "/models/other.gguf"})
    assert wrong.failed and wrong.message == f"loaded /models/other.gguf, expected {model}"
    assert checks.check_model_identity(config, fetch=lambda url, headers: {}).failed

    def down(url, headers):
        raise OSError("connection refused")

    assert "cannot read" in checks.check_model_identity(config, fetch=down).message


# ------------------------------------------------------------------- environment

def test_child_environment(tmp_path):
    settings = make_settings(tmp_path)

    environment = child_environment(settings, {"PYTHONPATH": "/opt/ros/jazzy/lib", "PATH": "/usr/bin",
                                               "LD_LIBRARY_PATH": "/opt/lib"})

    assert "PYTHONPATH" not in environment
    assert environment["SOLOMON_API_PORT"] == str(settings.api_port)
    assert environment["LD_LIBRARY_PATH"] == "/usr/local/cuda/lib64:/opt/lib"
    assert environment["PATH"] == "/usr/local/cuda/bin:/usr/bin"


def test_check_mode_exits_2_on_invalid_settings(tmp_path):
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "SOLOMON_API_PORT": "not-a-port",
                   "SOLOMON_LOG_DIR": str(tmp_path / "logs")}

    completed_run = subprocess.run([sys.executable, "-I", str(PROJECT_ROOT / "launcher.py"), "--check"],
                                   capture_output=True, text=True, env=environment, timeout=30)

    assert completed_run.returncode == 2
    assert "[FAIL] configuration:" in completed_run.stderr and "SOLOMON_API_PORT" in completed_run.stderr


def test_resources_when_the_model_is_already_loaded(tmp_path):
    config = make_config(tmp_path)
    with config.settings.model_path.open("r+b") as file:
        file.truncate(12 * GiB)

    results = {c.name: c for c in checks.check_resources(
        config, meminfo=lambda: {"MemAvailable": 2 * GiB}, free_vram=lambda: GiB // 2,
        disk_usage=lambda path: SimpleNamespace(free=100 * GiB), model_running=True,
    )}

    assert set(results) == {"disk (storage)", "disk (logs)", "memory"}
    assert results["memory"].status == "ok"
    assert results["memory"].message == "model loaded; 2.0 GiB RAM available, 0.5 GiB GPU memory free"
