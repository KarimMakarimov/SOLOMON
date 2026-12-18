"""Restart policy, rotated logs and ``solomon doctor`` (roadmap 4.3, TD-14, TD-21)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_runtime_manager import (  # noqa: F401  (fixtures and helpers)
    PROJECT_ROOT, assert_all_stopped, build, fake_server, free_port, lines, make_config, ok_checks,
)

from runtime import doctor  # noqa: E402
from runtime.checks import Check  # noqa: E402
from runtime.logs import RotatingLog, pump, read_tail  # noqa: E402
from runtime.manager import RestartPolicy, ShutdownRequested  # noqa: E402
from runtime.services import Service  # noqa: E402

pytestmark = pytest.mark.unit


# ------------------------------------------------------------------ restart policy

def test_policy_backs_off_and_gives_up_after_three_restarts_in_ten_minutes():
    policy = RestartPolicy()
    delays = []
    for now in (0, 10, 20, 30):
        delay = policy.next_delay(now)
        delays.append(delay)
        if delay is not None:
            policy.record(now)

    assert delays == [2, 4, 8, None]
    assert policy.next_delay(599) is None
    assert policy.next_delay(601) == 8  # the first restart left the window; two remain


def kill(service: Service) -> None:
    os.killpg(service.process.pid, signal.SIGKILL)
    service.process.wait()


def supervise_until(manager, done, *, on_first_tick=None, limit_s=20):
    """Run the headless supervision loop; ``done()`` ends it with a shutdown signal."""

    deadline = time.monotonic() + limit_s
    ticks = []

    def sleep(seconds):
        ticks.append(seconds)
        if len(ticks) == 1 and on_first_tick:
            on_first_tick()
        if done() or time.monotonic() > deadline:
            raise ShutdownRequested("test")
        time.sleep(min(seconds, 0.05))

    manager.sleep = sleep
    with pytest.raises(ShutdownRequested):
        manager.supervise()


def fast_policies(manager, **kwargs):
    for name in manager.policies:
        manager.policies[name] = RestartPolicy(backoff_s=(0.05,), **kwargs)


def test_crashed_model_server_is_restarted_and_checked_again(tmp_path, fake_server):
    identity_checks = []
    checks_ = ok_checks(model=lambda config: identity_checks.append(1) or Check("model identity", "ok", "model.gguf"))
    manager, out = build(tmp_path, fake_server, gui=False, checks_=checks_)
    fast_policies(manager)
    manager.start()
    first_pid = manager.llama.process.pid
    try:
        supervise_until(manager, lambda: any(line.startswith("llama-server is back") for line in lines(out)),
                        on_first_tick=lambda: kill(manager.llama))
        assert manager.llama.running and manager.llama.process.pid != first_pid
        assert manager.api.running
    finally:
        manager.shutdown()

    text = lines(out)
    assert "llama-server exited unexpectedly (code -9)." in text
    assert "Restarting llama-server in 0 s (attempt 1 of 3)…" in text
    assert len(identity_checks) == 2  # at start and after the restart
    log = (tmp_path / "logs" / "llama-server.log").read_text()
    assert log.count("starting llama-server") == 2
    assert_all_stopped(manager)


def test_model_server_that_keeps_crashing_is_given_up_and_the_api_stays(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server, gui=False)
    fast_policies(manager)
    manager.start()
    manager.llama.command = [*manager.llama.command[:3], "crash", *manager.llama.command[4:]]
    try:
        supervise_until(manager, lambda: "llama-server" in manager.given_up,
                        on_first_tick=lambda: kill(manager.llama))
        assert manager.api.running
    finally:
        manager.shutdown()

    text = lines(out)
    assert [line for line in text if line.startswith("Restarting llama-server")] == [
        f"Restarting llama-server in 0 s (attempt {n} of 3)…" for n in (1, 2, 3)
    ]
    assert sum(line.startswith("Restart of llama-server failed: llama-server exited with code 3") for line in text) == 3
    assert any(line.startswith("Giving up on llama-server: it stopped 4 times within 10 minutes.") for line in text)


def test_api_that_cannot_be_kept_up_stops_everything(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server, gui=False)
    fast_policies(manager)
    manager.policies["fastapi"] = RestartPolicy(max_restarts=1, backoff_s=(0.05,))
    original_start = manager.start

    def start_then_break_api():
        original_start()
        manager.api.command = [*manager.api.command[:3], "crash", ""]
        kill(manager.api)

    manager.start = start_then_break_api
    manager.sleep = lambda seconds: time.sleep(min(seconds, 0.05))

    assert manager.run() == 1

    text = lines(out)
    assert any(line.startswith("SOLOMON is stopping: the API could not be kept running: it stopped 2 times")
               for line in text)
    assert text[-2:] == ["llama-server stopped.", "All managed processes stopped."]
    assert_all_stopped(manager)


def test_closing_the_app_during_a_restart_ends_promptly(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server, gui=True)
    manager.desktop.command = [sys.executable, "-c", "import time; time.sleep(1.5)"]  # the user closes it
    manager.policies["llama-server"] = RestartPolicy(backoff_s=(60,))  # a long pause before the restart
    original_start = manager.start

    def start_then_crash():
        original_start()
        kill(manager.llama)

    manager.start = start_then_crash
    begun = time.monotonic()

    assert manager.run() == 0

    assert time.monotonic() - begun < 20
    text = lines(out)
    assert "Restarting llama-server in 60 s (attempt 1 of 3)…" in text
    assert "Desktop application closed (exit code 0)." in text
    assert sum(line.startswith("Starting llama-server") for line in text) == 1  # no restart after closing
    assert_all_stopped(manager)


# ------------------------------------------------------------------------- logs

def test_rotating_log_keeps_five_backups(tmp_path):
    log = RotatingLog(tmp_path / "x.log", max_bytes=100, backups=5)
    for n in range(40):
        log.write(f"line {n:02d} " + "x" * 30 + "\n")
    log.close()

    files = log.files()
    assert [path.name for path in files] == ["x.log", "x.log.1", "x.log.2", "x.log.3", "x.log.4", "x.log.5"]
    assert all(path.stat().st_size <= 100 for path in files)
    assert "line 39" in files[0].read_text()
    assert "line 00" not in "".join(path.read_text() for path in files)  # the oldest were dropped


def test_rotating_log_continues_an_existing_file(tmp_path):
    path = tmp_path / "x.log"
    path.write_bytes(b"a" * 90)
    log = RotatingLog(path, max_bytes=100, backups=1)
    log.write("b" * 20)
    log.close()

    assert path.read_bytes() == b"b" * 20 and (tmp_path / "x.log.1").read_bytes() == b"a" * 90
    with pytest.raises(ValueError):
        RotatingLog(path, max_bytes=0)


def test_service_output_is_rotated_while_it_runs(tmp_path):
    script = "import sys\nfor n in range(3000):\n    print(f'output line {n:04d} ' + 'y' * 40)\n"
    service = Service("chatty", [sys.executable, "-c", script], tmp_path, tmp_path / "chatty.log")
    service._log = RotatingLog(service.log_path, max_bytes=20_000, backups=3)

    service.start(dict(os.environ))
    service.process.wait(timeout=10)
    service.stop()
    service.close()

    files = service.log.files()
    assert len(files) == 4 and all(path.stat().st_size <= 20_000 for path in files)
    assert read_tail(service.log_path, 1) == ["output line 2999 " + "y" * 40]


def test_pump_survives_a_closed_stream(tmp_path):
    read, write = os.pipe()
    os.write(write, b"one\ntwo\n")
    os.close(write)
    log = RotatingLog(tmp_path / "p.log")

    pump(os.fdopen(read, "rb"), log).join(timeout=5)
    log.close()

    assert (tmp_path / "p.log").read_text() == "one\ntwo\n"


def test_runtime_log_is_rotated(tmp_path, fake_server):
    manager, out = build(tmp_path, fake_server)
    manager.reporter._file.max_bytes = 300
    for n in range(30):
        manager.reporter.say(f"message {n}")
    manager.reporter.close()

    assert (tmp_path / "logs" / "runtime.log.1").exists()


# ------------------------------------------------------------------------ doctor

def answers(mapping):
    return lambda url, headers=None: next((value for key, value in mapping.items() if url.endswith(key)), (0, {}))


def services_report(tmp_path, *, ports=(), fetch=None, token_mode=None):
    config = make_config(tmp_path)
    s = config.settings
    s.api_token_file = tmp_path / "run" / "api-token"
    if token_mode is not None:
        s.api_token_file.parent.mkdir()
        s.api_token_file.write_text("t")
        s.api_token_file.chmod(token_mode)
    busy = {"llama": s.llama_port, "api": s.api_port}
    in_use = lambda host, port: any(busy[name] == port for name in ports)  # noqa: E731
    return {c.name: c for c in doctor.check_services(config, in_use=in_use, fetch=fetch or answers({}))}, config


def test_doctor_services_when_nothing_runs(tmp_path):
    report, _ = services_report(tmp_path)

    assert {name: c.status for name, c in report.items()} == {
        "model server": "info", "API": "info", "API token": "info",
    }


def test_doctor_services_when_everything_runs(tmp_path):
    config = make_config(tmp_path / "c")
    s = config.settings
    s.api_token_file = tmp_path / "token"
    s.api_token_file.write_text("t")
    s.api_token_file.chmod(0o600)

    from security.secret_file import write_secret_file
    write_secret_file(s.llama_api_key_file, "model-key")
    sent = {}

    def fetch_by_port(url, headers=None):
        if f":{s.llama_port}/health" in url:
            return 200, {}
        if url.endswith("/props"):
            sent["props"] = headers
            return 200, {"model_path": str(s.model_path)}
        return 200, {"application": "SOLOMON", "database": "connected", "model": "model"}

    report = {c.name: c for c in doctor.check_services(config, in_use=lambda h, p: True, fetch=fetch_by_port)}

    assert {name: c.status for name, c in report.items()} == {
        "model server": "ok", "model identity": "ok", "API": "ok", "API token": "ok",
    }
    assert report["API"].message == "running; database connected; model model"
    # since TD-25 /props needs the per-start key (merged with 4.3 in phase 5)
    assert sent["props"] == {"Authorization": "Bearer model-key"}


def test_doctor_services_problems(tmp_path):
    config = make_config(tmp_path)
    s = config.settings
    s.api_token_file = tmp_path / "token"
    s.api_token_file.write_text("t")
    s.api_token_file.chmod(0o644)

    def fetch(url, headers=None):
        if f":{s.llama_port}/" in url:
            return 404, {}  # something else on the model port
        return 503, {"detail": "Database connection failed."}

    report = {c.name: c for c in doctor.check_services(config, in_use=lambda h, p: True, fetch=fetch)}

    assert report["model server"].failed and "not llama-server" in report["model server"].message
    assert report["API"].failed and "database check fails" in report["API"].message
    assert report["API token"].failed and report["API token"].hint == f"chmod 600 {s.api_token_file}"


def test_doctor_loading_model_is_a_warning(tmp_path):
    config = make_config(tmp_path)
    port = config.settings.llama_port

    report = {c.name: c for c in doctor.check_services(
        config, in_use=lambda h, p: p == port, fetch=lambda url, headers=None: (503, {"error": "Loading model"}))}

    assert report["model server"].status == "warn"


def run_results(*results):
    queue = list(results)
    return lambda *a, **k: queue.pop(0)


def test_doctor_data_ok_and_problems(tmp_path):
    config = make_config(tmp_path)
    good_storage = json.dumps({"consistent": True, "documents_in_database": 3})
    bad_storage = json.dumps({"consistent": False, "documents_in_database": 3, "orphan_count": 1,
                              "stale_uploads": [".tmp/upload-x"]})

    ok = {c.name: c for c in doctor.check_data(config, run=run_results(
        SimpleNamespace(returncode=0, stdout="OK: 59 records, chain intact\n", stderr=""),
        SimpleNamespace(returncode=0, stdout=good_storage, stderr=""),
    ))}
    bad = {c.name: c for c in doctor.check_data(config, run=run_results(
        SimpleNamespace(returncode=1, stdout="BROKEN: record 12 does not follow record 11\n", stderr=""),
        SimpleNamespace(returncode=1, stdout=bad_storage, stderr=""),
    ))}

    assert ok["audit trail"].status == "ok" and ok["document storage"].message == "consistent; 3 document(s)"
    assert bad["audit trail"].failed and "BROKEN" in bad["audit trail"].message
    assert bad["document storage"].status == "warn"
    assert bad["document storage"].message == "3 document(s); found 1 orphan documents, 1 stale uploads"


def test_doctor_data_runs_the_backend_tools(tmp_path):
    config = make_config(tmp_path)
    commands = []

    def run(command, **kwargs):
        commands.append((command[2:], kwargs["cwd"]))
        return SimpleNamespace(returncode=0, stdout='{"consistent": true}', stderr="")

    doctor.check_data(config, run=run)

    assert commands == [(["-m", "security.audit", "verify"], str(tmp_path)),
                        (["-m", "document_engine.document_storage"], str(tmp_path))]


def test_doctor_logs(tmp_path):
    config = make_config(tmp_path)
    logs = config.log_dir
    logs.mkdir()
    (logs / "llama-server.log").write_text("0.01 I srv  ready\n0.02 E srv  load_model: failed to load model\n0.03 I ok\n")
    (logs / "fastapi.log").write_text("INFO: started\n")
    (logs / "runtime.log").write_text("10:00:00 fastapi exited unexpectedly (code 1).\n10:00:02 fastapi is back (1 s).\n")
    (logs / "llama-server.log.1").write_text("old")
    (logs / "notes.pid").write_text("1")

    report = {c.name: c for c in doctor.check_logs(config)}

    assert report["log directory"].status == "ok" and "5 file(s)" in report["log directory"].message
    assert report["llama-server.log"].message == "last error line: 0.02 E srv  load_model: failed to load model"
    assert "fastapi.log" not in report
    assert report["last incident"].message == "10:00:00 fastapi exited unexpectedly (code 1)."
    assert report["other files"].message == "notes.pid"


def test_doctor_report_and_exit_code(tmp_path):
    config = make_config(tmp_path)
    sections = doctor.run_doctor(
        config,
        files=lambda: [Check("files", "ok", "fine")],
        resources=lambda: [Check("memory", "warn", "low", "close programs")],
        services=lambda: [Check("API", "info", "not running")],
        postgres=lambda: [Check("PostgreSQL", "fail", "connection refused", "start it")],
        data=lambda: [],
        logs=lambda: [],
    )

    text, code = doctor.render(sections)

    assert code == 1
    assert [s.title for s in sections] == ["Configuration", "Resources", "Services", "Database", "Data", "Logs"]
    assert "== Database\n  [FAIL] PostgreSQL: connection refused\n         → start it" in text
    assert text.endswith("1 problem(s), 1 warning(s).")
    assert json.loads(doctor.as_json(sections))[3]["checks"][0]["status"] == "fail"


@pytest.mark.parametrize(("args", "message"), [(["start", "--json"], "--json applies to doctor only"),
                                               (["doctor", "--no-gui"], "--no-gui applies to start only")])
def test_cli_rejects_mismatched_options(args, message):
    completed = subprocess.run([sys.executable, "-I", str(PROJECT_ROOT / "launcher.py"), *args],
                               capture_output=True, text=True, timeout=30)

    assert completed.returncode == 2 and message in completed.stderr


def test_solomon_wrapper_runs_the_launcher(tmp_path):
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "SOLOMON_API_PORT": "bad",
                   "SOLOMON_LOG_DIR": str(tmp_path)}
    link = tmp_path / "solomon"
    link.symlink_to(PROJECT_ROOT / "scripts" / "solomon")

    completed = subprocess.run([str(link), "doctor"], capture_output=True, text=True, env=environment, timeout=30)

    assert completed.returncode == 2 and "SOLOMON_API_PORT" in completed.stderr
