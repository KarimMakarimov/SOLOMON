"""``GET /system/status`` and the Runtime Manager's state file (roadmap 4.5)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import system_status
from llm import LLMGateway
from tests.unit.test_runtime_manager import PROJECT_ROOT, build, fake_server, ok_checks  # noqa: F401
from tests.unit.test_runtime_supervision import fast_policies, kill, supervise_until

sys.path.insert(0, str(PROJECT_ROOT))
from runtime.state import FILE_NAME, RuntimeState  # noqa: E402

pytestmark = pytest.mark.unit

GiB = 1024 ** 3


# ---------------------------------------------------------------- fakes


def settings(tmp_path: Path, **overrides) -> SimpleNamespace:
    values = dict(
        llama_host="127.0.0.1", llama_port=8080, model_path=tmp_path / "gpt-oss-20b-MXFP4.gguf",
        storage_root=tmp_path / "storage", log_dir=tmp_path / "logs",
        api_token_file=tmp_path / "run" / "api-token",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def model_server(health=200, props=None, props_status=200):
    props = {"model_path": "/models/gpt-oss-20b-MXFP4.gguf", "total_slots": 1,
             "default_generation_settings": {"n_ctx": 8192}} if props is None else props

    def get(url, timeout=2.0, headers=None):
        get.headers[url.rsplit("/", 1)[-1]] = headers
        if health is None:
            return None, None
        if url.endswith("/health"):
            return health, {"status": "ok"} if health == 200 else {"error": {"message": "Loading model"}}
        if props_status != 200:
            return props_status, {"error": {"code": props_status, "message": "Invalid API Key"}}
        return 200, props

    get.headers = {}
    return get


class FakeConnection:
    def __init__(self, pending=0, documents=(("completed", 3),)):
        self.pending, self.documents = pending, list(documents)
        self._rows = None

    def execute(self, sql):
        if "approvals" in sql:
            self._rows = [(self.pending,)]
        elif "documents" in sql:
            self._rows = self.documents
        else:
            self._rows = [(1,)]
        return self

    def fetchone(self):
        return self._rows[0]

    def fetchall(self):
        return self._rows


def connector(connection=None, error: Exception | None = None):
    @contextmanager
    def connect():
        if error:
            raise error
        yield connection or FakeConnection()

    return connect


def disk(free):
    return lambda path: SimpleNamespace(free=free)


def meminfo(available=8 * GiB, total=16 * GiB):
    return lambda: {"MemAvailable": available, "MemTotal": total}


class FakeAudit:
    def __init__(self, path):
        self.path = path
        self._seq = 42


def collect(tmp_path, **overrides):
    arguments = collect_arguments(tmp_path)
    arguments.update(overrides)
    return system_status.collect(settings(tmp_path), **arguments)


def collect_arguments(tmp_path):
    audit_path = tmp_path / "logs" / "audit.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text("{}\n")
    arguments = dict(
        version="0.3.0", started_at=1000.0, gateway=LLMGateway(), connect=connector(),
        pool_stats=lambda: {"pool_size": 2, "pool_available": 2, "requests_waiting": 0},
        migration_status=lambda connection: {"current": 1, "pending": []},
        policy={"medium_risk": "ask", "high_risk": "ask"}, audit_sink=FakeAudit(audit_path),
        token_active=True, consistency={"consistent": True}, gpu=lambda: None,
        get=model_server(), meminfo=meminfo(), disk_usage=disk(100 * GiB), clock=lambda: 1065.0,
    )
    return arguments


def by_id(report):
    return {component["id"]: component for component in report["components"]}


# ------------------------------------------------------------ the report


def test_all_healthy(tmp_path):
    report = collect(tmp_path)
    components = by_id(report)

    assert report["status"] == "ok"
    assert list(components) == ["api", "model", "database", "storage", "resources", "security", "runtime"]
    for component in report["components"]:
        assert set(component) == {"id", "title", "state", "summary", "details"}
    assert components["api"]["summary"] == "running for 1 min"
    assert components["model"]["state"] == "ok"
    assert components["model"]["summary"] == "gpt-oss-20b-MXFP4 ready; idle"
    assert components["model"]["details"]["context_tokens"] == 8192
    assert components["database"]["summary"] == "connected, schema version 1"
    assert "_pending_approvals" not in components["database"]["details"]
    assert components["storage"]["summary"] == "3 document(s), 100 GiB free"
    assert components["security"]["details"]["audit"] == {"records": 42, "file_kib": 0}
    assert components["runtime"]["state"] == "unknown"  # API started by hand


def test_report_is_json_and_has_no_secrets_or_paths(tmp_path):
    text = json.dumps(collect(tmp_path))
    assert str(tmp_path) not in text  # file names only, no local paths
    assert "password" not in text.lower()


@pytest.mark.parametrize(
    ("get", "state", "summary"),
    [
        (model_server(health=None), "error", "model server not reachable"),
        (model_server(health=503), "warning", "loading the model"),
        (model_server(health=500), "error", "model server answered HTTP 500"),
        (model_server(props={"model_path": "/m/other.gguf"}), "error",
         "wrong model loaded: other.gguf (expected gpt-oss-20b-MXFP4.gguf)"),
    ],
)
def test_model_states(tmp_path, get, state, summary):
    report = collect(tmp_path, get=get)
    assert by_id(report)["model"]["state"] == state
    assert by_id(report)["model"]["summary"] == summary
    assert report["status"] == state


def test_props_is_read_with_the_model_server_key(tmp_path):
    # TD-25 (merged in phase 5): llama-server requires its per-start key on /props.
    from security.secret_file import write_secret_file

    key_file = tmp_path / "run" / "solomon" / "llama-api-key"
    write_secret_file(key_file, "model-key")
    get = model_server()
    report = system_status.collect(settings(tmp_path, llama_api_key_file=key_file), **{
        **collect_arguments(tmp_path), "get": get})

    assert by_id(report)["model"]["details"]["context_tokens"] == 8192
    assert get.headers["props"] == {"Authorization": "Bearer model-key"}
    assert "model-key" not in json.dumps(report)


def test_refused_key_is_an_error(tmp_path):
    report = collect(tmp_path, get=model_server(props_status=401))
    assert by_id(report)["model"]["state"] == "error"
    assert by_id(report)["model"]["summary"] == "model server refused SOLOMON's key; restart SOLOMON"


def test_model_queue_is_shown(tmp_path):
    gateway = LLMGateway()
    held = gateway.reserve()
    model = by_id(collect(tmp_path, gateway=gateway))["model"]
    held.release()

    assert model["summary"] == "gpt-oss-20b-MXFP4 ready; 1 answering, 0 waiting"
    assert model["details"]["queue"]["active"] == 1


def test_database_down(tmp_path):
    report = collect(tmp_path, connect=connector(error=OSError("connection refused")))
    components = by_id(report)

    assert components["database"]["state"] == "error"
    assert components["database"]["details"] == {"error": "OSError"}
    assert components["storage"]["summary"] == "100 GiB free"
    assert components["security"]["details"]["pending_approvals"] is None
    assert report["status"] == "error"


def test_pending_migrations_and_approvals(tmp_path):
    report = collect(
        tmp_path, connect=connector(FakeConnection(pending=2)),
        migration_status=lambda connection: {"current": 1, "pending": [2]},
    )
    components = by_id(report)

    assert components["database"]["state"] == "warning"
    assert components["database"]["summary"].endswith("1 migration(s) pending")
    assert components["security"]["summary"].endswith("2 approval(s) waiting")


@pytest.mark.parametrize(("free", "state"), [(1 * GiB, "error"), (5 * GiB, "warning"), (50 * GiB, "ok")])
def test_disk_thresholds(tmp_path, free, state):
    assert by_id(collect(tmp_path, disk_usage=disk(free)))["storage"]["state"] == state


def test_failed_documents_and_inconsistent_storage_warn(tmp_path):
    connection = FakeConnection(documents=[("completed", 3), ("failed", 1)])
    storage = by_id(collect(tmp_path, connect=connector(connection), consistency={"consistent": False}))["storage"]

    assert storage["state"] == "warning"
    assert "1 failed" in storage["summary"] and "inconsistent at start" in storage["summary"]


def test_resources(tmp_path):
    gpu = lambda: {"name": "RTX", "used": 1 * GiB, "total": 6 * GiB}  # noqa: E731
    resources = by_id(collect(tmp_path, gpu=gpu, meminfo=meminfo(available=GiB // 2)))["resources"]

    assert resources["state"] == "warning"
    assert resources["summary"] == "RAM 0.5 of 16.0 GiB free, GPU 5.0 of 6.0 GiB free"


def test_gpu_probe_parses_and_caches():
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="NVIDIA RTX 4050, 600, 6141\n")

    probe = system_status.GpuProbe(run=run)
    assert probe() == {"name": "NVIDIA RTX 4050", "used": 600 * 1024 ** 2, "total": 6141 * 1024 ** 2}
    probe()
    assert len(calls) == 1

    def missing(command, **kwargs):
        raise FileNotFoundError("nvidia-smi")

    assert system_status.GpuProbe(run=missing)() is None


def test_security_without_audit_file_or_token(tmp_path):
    security = by_id(collect(tmp_path, audit_sink=object(), token_active=False))["security"]

    assert security["state"] == "error"
    assert security["details"]["audit"] == "not written to a file"
    assert security["details"]["api_token"] == "not issued"


# ------------------------------------------------------- runtime state file


def write_state(tmp_path, **changes):
    state = {
        "version": 1, "manager_pid": os.getpid(), "mode": "headless", "phase": "running",
        "started_at": "2026-12-17T10:00:00+00:00", "updated_at": "2026-12-17T10:01:00+00:00",
        "services": {
            "llama-server": {"state": "running", "pid": 1, "restarts": 0, "last_exit": None},
            "fastapi": {"state": "running", "pid": 2, "restarts": 0, "last_exit": None},
        },
    }
    state.update(changes)
    path = tmp_path / "run" / FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))
    return state


def test_runtime_running(tmp_path):
    write_state(tmp_path)
    runtime = by_id(collect(tmp_path))["runtime"]

    assert runtime["state"] == "ok"
    assert runtime["summary"] == "headless: llama-server running, fastapi running"


def test_runtime_restarting_model(tmp_path):
    services = {
        "llama-server": {"state": "restarting", "restarts": 1, "note": "attempt 1 of 3",
                         "last_exit": {"code": -9, "at": "x"}},
        "fastapi": {"state": "running", "restarts": 0},
    }
    write_state(tmp_path, services=services)
    report = collect(tmp_path, get=model_server(health=None))
    components = by_id(report)

    assert components["runtime"]["state"] == "warning"
    assert components["runtime"]["summary"].endswith("; 1 restart(s)")
    assert components["model"]["summary"] == "restarting (attempt 1 of 3)"


def test_runtime_gave_up_on_model(tmp_path):
    services = {"llama-server": {"state": "down", "restarts": 3}, "fastapi": {"state": "running"}}
    write_state(tmp_path, services=services)
    components = by_id(collect(tmp_path, get=model_server(health=None)))

    assert components["runtime"]["state"] == "error"
    assert components["model"]["summary"] == "down and not restarted; run: solomon doctor"


def test_stale_runtime_file(tmp_path):
    finished = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                              capture_output=True, text=True, check=True)
    write_state(tmp_path, manager_pid=int(finished.stdout))
    runtime = by_id(collect(tmp_path))["runtime"]

    assert runtime["state"] == "warning"
    assert runtime["summary"] == "status file left by a manager that is no longer running"


def test_unreadable_runtime_file(tmp_path):
    path = tmp_path / "run" / FILE_NAME
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert by_id(collect(tmp_path))["runtime"]["state"] == "unknown"


def test_state_file_is_private_and_replaced_atomically(tmp_path):
    path = tmp_path / "run" / FILE_NAME
    state = RuntimeState(path, mode="desktop", clock=lambda: 0.0)

    state.service("llama-server", "starting", pid=10)
    state.service("llama-server", "running", pid=10)
    state.crashed("llama-server", -9)
    state.restarting("llama-server", 1, 3)

    data = json.loads(path.read_text())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert data["manager_pid"] == os.getpid()
    assert data["services"]["llama-server"] == {
        "state": "restarting", "pid": None, "since": "1970-01-01T00:00:00+00:00", "note": "attempt 1 of 3",
        "restarts": 1, "last_exit": {"code": -9, "at": "1970-01-01T00:00:00+00:00"},
    }
    assert [p.name for p in path.parent.iterdir()] == [FILE_NAME]  # no temporary left
    state.remove()
    assert not path.exists()


def test_state_file_of_another_manager_is_kept(tmp_path):
    """A second ``solomon start`` stopping at its checks must not remove the running one's file."""

    path = tmp_path / "run" / FILE_NAME
    write_state(tmp_path, manager_pid=1)
    RuntimeState(path, mode="headless").remove()  # wrote nothing
    assert path.exists()

    mine = RuntimeState(path, mode="headless")
    mine.phase("running")
    write_state(tmp_path, manager_pid=1)  # another manager replaced it since
    mine.remove()
    assert path.exists()


def test_write_failure_does_not_stop_the_manager(tmp_path):
    blocker = tmp_path / "run"
    blocker.write_text("a file where the directory should be")
    state = RuntimeState(blocker / FILE_NAME, mode="headless")

    state.phase("running")

    assert state.write_errors == 1 and not state.written


def test_manager_records_start_crash_restart_and_removes_the_file(tmp_path, fake_server):
    manager, _out = build(tmp_path, fake_server, gui=False)
    fast_policies(manager)
    path = manager.state.path
    seen = []

    manager.start()
    manager.state.phase("running")
    running = json.loads(path.read_text())
    first_pid = manager.llama.process.pid
    kill(manager.llama)

    def done():
        if path.exists():
            seen.append(json.loads(path.read_text())["services"]["llama-server"]["state"])
        return manager.llama.running and manager.llama.process.pid != first_pid and seen[-1] == "running"

    try:
        supervise_until(manager, done)
        after = json.loads(path.read_text())
    finally:
        manager.shutdown()

    assert {name: s["state"] for name, s in running["services"].items()} == {
        "llama-server": "running", "fastapi": "running"}
    assert after["services"]["llama-server"]["restarts"] == 1
    assert after["services"]["llama-server"]["last_exit"]["code"] == -9
    assert after["services"]["llama-server"]["state"] == "running"
    assert after["services"]["llama-server"]["pid"] not in (None, first_pid)
    assert not path.exists()


def test_endpoint_needs_the_token_and_returns_the_report():
    from tests.api_client import api_client

    assert api_client(token=None).get("/system/status").status_code == 401
    response = api_client().get("/system/status")
    assert response.status_code == 200
    assert {c["id"] for c in response.json()["components"]} >= {"api", "model", "database", "runtime"}


# ------------------------------------------------------------- context (5.1)

def test_context_component_reports_the_last_turn_and_failures():
    from system_status import context_component

    quiet = context_component({"profile": "qwen3.5", "stats": {"compactions": 0}})
    assert quiet.state == "ok" and quiet.summary.startswith("no model turn")

    busy = context_component({"profile": "qwen3.5", "limit_tokens": 6000, "stats": {
        "compactions": 2, "checkpoint_failures": 0, "restore_failures": 0,
        "last_turn": {"prompt_tokens": 2100, "usable": 3696, "pressure": 0.57}}})
    assert busy.state == "ok" and busy.summary == "last turn 2100 of 3696 tokens; 2 compaction(s) since start"
    assert busy.details["last_turn"]["pressure"] == 0.57

    failing = context_component({"stats": {"restore_failures": 1}})
    assert failing.state == "warning" and "failed" in failing.summary
