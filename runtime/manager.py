"""Ordered start, health waits, supervision and reverse shutdown of the SOLOMON stack."""

from __future__ import annotations

import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TextIO

from runtime import checks
from runtime.checks import Check
from runtime.config import RuntimeConfig, load_secret_file_module
from runtime.logs import RotatingLog
from runtime.services import Service, ServiceError, ShutdownAborted
from runtime.state import RuntimeState, status_file

LLAMA_HEALTH_TIMEOUT_S = 180
API_HEALTH_TIMEOUT_S = 60
SUPERVISE_POLL_S = 1.0


class StartupFailed(Exception):
    """A step failed; ``while_running`` marks a failure after the start completed."""

    def __init__(self, step: str, message: str, hint: str = "", log: Path | None = None, tail=(),
                 *, while_running: bool = False):
        super().__init__(message)
        self.step, self.message, self.hint, self.log, self.tail = step, message, hint, log, list(tail)
        self.while_running = while_running


@dataclass
class RestartPolicy:
    """At most ``max_restarts`` within ``window_s``, waiting ``backoff_s`` between them.

    Owner decision (4.3): 3 restarts in 10 minutes with 2, 4 and 8 s pauses;
    the 4th crash in the window ends the attempts.
    """

    max_restarts: int = 3
    window_s: float = 600
    backoff_s: tuple[float, ...] = (2, 4, 8)
    restarts: list[float] = field(default_factory=list)

    def next_delay(self, now: float) -> float | None:
        """Pause before the next restart, or ``None`` when the budget is spent."""

        self.restarts = [t for t in self.restarts if now - t < self.window_s]
        if len(self.restarts) >= self.max_restarts:
            return None
        return self.backoff_s[min(len(self.restarts), len(self.backoff_s) - 1)]

    def record(self, now: float) -> int:
        self.restarts.append(now)
        return len(self.restarts)


class ShutdownRequested(Exception):
    """SIGTERM, SIGHUP or Ctrl-C while starting or running."""


@dataclass
class Reporter:
    """Writes progress to the terminal and to ``logs/runtime.log``.

    The desktop entry has no terminal, so the log file (and a desktop
    notification on failure) is where a failed start is explained.
    """

    log_path: Path
    stream: TextIO = field(default_factory=lambda: sys.stdout)
    notify: bool = False
    _file: RotatingLog | None = field(default=None, repr=False)

    def open(self) -> None:
        self._file = RotatingLog(self.log_path)
        self._file.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} runtime manager =====\n")

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def say(self, text: str) -> None:
        for line in text.splitlines() or [""]:
            print(f"[SOLOMON] {line}", file=self.stream, flush=True)
            if self._file is not None:
                self._file.write(f"{time.strftime('%H:%M:%S')} {line}\n")

    def check(self, result: Check) -> None:
        self.say(result.line())

    def failure(self, error: StartupFailed) -> None:
        if error.while_running:
            self.say(f"SOLOMON is stopping: {error.message}")
        else:
            self.say(f"Start-up stopped at step '{error.step}': {error.message}")
        if error.hint:
            self.say(f"  → {error.hint}")
        if error.log is not None:
            self.say(f"  Log: {error.log}")
        for line in error.tail:
            self.say(f"  | {line}")
        title = "SOLOMON stopped" if error.while_running else "SOLOMON did not start"
        self.desktop_notice(title, error.message + (f"\n{error.hint}" if error.hint else ""), critical=True)

    def desktop_notice(self, title: str, body: str, *, critical: bool = False) -> None:
        """Desktop notification (the desktop entry has no terminal)."""

        if not self.notify or not shutil.which("notify-send"):
            return
        command = ["notify-send", "-u", "critical" if critical else "normal", title,
                   f"{body}\nDetails: {self.log_path}"]
        try:
            subprocess.run(command, check=False, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass


class RuntimeManager:
    def __init__(
        self,
        config: RuntimeConfig,
        reporter: Reporter,
        *,
        gui: bool = True,
        check_functions: dict[str, Callable] | None = None,
    ) -> None:
        self.config = config
        self.reporter = reporter
        self.gui = gui
        self.handles_signals = False  # set by install_signal_handlers()
        self.started: list[Service] = []
        self.given_up: set[str] = set()
        self.policies = {"llama-server": RestartPolicy(), "fastapi": RestartPolicy()}
        self.poll_s = SUPERVISE_POLL_S
        self.clock: Callable[[], float] = time.monotonic
        self.sleep: Callable[[float], None] = time.sleep
        self.model_key: str | None = None  # per-start llama-server key (TD-25)
        self.checks = {
            "files": checks.check_files,
            "resources": checks.check_resources,
            "ports": checks.check_ports,
            "postgres": checks.check_postgres,
            "model": checks.check_model_identity,
            "access": checks.check_model_access,
            **(check_functions or {}),
        }
        log_dir = config.log_dir
        self.llama = Service(
            "llama-server", config.llama_command, config.settings.llama_dir, log_dir / "llama-server.log",
            health_url=f"{config.llama_url}/health", health_timeout_s=LLAMA_HEALTH_TIMEOUT_S,
        )
        self.api = Service(
            "fastapi", config.api_command, config.backend_dir, log_dir / "fastapi.log",
            health_url=f"{config.api_url}/health", health_timeout_s=API_HEALTH_TIMEOUT_S,
        )
        self.desktop = Service("desktop", [str(config.gui_app)], config.gui_app.parent, log_dir / "desktop.log")
        self.services = (self.llama, self.api, self.desktop)
        # For GET /system/status (roadmap 4.5); written only by start/run, not by check.
        self.state = RuntimeState(status_file(config.settings), mode="desktop" if gui else "headless")

    # ------------------------------------------------------------ pre-start

    def preflight(self) -> list[Check]:
        """Steps 1–4: every check runs, so one report shows all problems."""

        results = [
            *self.checks["files"](self.config, gui=self.gui),
            *self.checks["resources"](self.config),
            *self.checks["ports"](self.config),
        ]
        if not any(result.failed and result.name == "backend Python" for result in results):
            results.append(self.checks["postgres"](self.config))
        for result in results:
            self.reporter.check(result)
        return results

    # -------------------------------------------------------------- running

    def start(self) -> None:
        results = self.preflight()
        failed = [result for result in results if result.failed]
        if failed:
            first = failed[0]
            more = f" (and {len(failed) - 1} more problem(s) above)" if len(failed) > 1 else ""
            raise StartupFailed("checks", first.message + more, first.hint)

        self._issue_model_key()
        self._start_and_wait(self.llama, "model server")
        for step, name in (("model identity", "model"), ("model access", "access")):
            result = self.checks[name](self.config)
            self.reporter.check(result)
            if result.failed:
                raise StartupFailed(step, result.message, result.hint)

        self._start_and_wait(self.api, "API")

    def _issue_model_key(self) -> None:
        """Write a new llama-server key; the server and the backend read it from the file."""

        secret_file = load_secret_file_module()
        path = self.config.settings.llama_api_key_file
        key = secret_file.new_secret()
        try:
            secret_file.write_secret_file(path, key)
        except (OSError, secret_file.SecretFileError) as error:
            raise StartupFailed("model key", f"cannot write {path}: {error}",
                                "Set SOLOMON_LLAMA_API_KEY_FILE to a file in a private (0700) directory.")
        self.model_key = key

    def _revoke_model_key(self) -> None:
        if self.model_key is not None:
            load_secret_file_module().remove_secret_file(self.config.settings.llama_api_key_file, self.model_key)
            self.model_key = None

    def _start_and_wait(self, service: Service, step: str) -> None:
        self.reporter.say(f"Starting {service.name}…")
        try:
            service.start(self.config.environment)
        except OSError as error:
            raise StartupFailed(step, f"cannot start {service.name}: {error.strerror}", log=service.log_path)
        self.started.append(service)
        self.state.service(service.name, "starting", pid=service.process.pid)
        self.reporter.say(f"{service.name} PID {service.process.pid}; waiting for {service.health_url}")
        try:
            waited = service.wait_healthy()
        except ServiceError as error:
            raise StartupFailed(step, str(error), log=service.log_path, tail=service.log_tail())
        self.state.service(service.name, "running", pid=service.process.pid)
        self.reporter.say(f"{service.name} is ready ({waited:.0f} s).")

    def run_desktop(self) -> int:
        self.reporter.say("All services are ready. Opening the desktop application…")
        try:
            self.desktop.start(self.config.environment)
        except OSError as error:
            raise StartupFailed("desktop application", f"cannot start: {error.strerror}", log=self.desktop.log_path)
        self.started.append(self.desktop)
        self.state.service("desktop", "running", pid=self.desktop.process.pid)
        self.state.phase("running")
        return self.supervise()

    def run_headless(self) -> int:
        """Without the app: run until a signal (or until the API cannot be kept up)."""

        self.reporter.say(f"All services are ready. API: {self.config.api_url} — Ctrl-C to stop.")
        self.state.phase("running")
        return self.supervise()

    # ----------------------------------------------------------- supervision

    def supervise(self) -> int:
        """Watch the services; restart a crashed model server or API (roadmap 4.3).

        Returns 0 when the desktop app closes. Raises :class:`StartupFailed`
        when the API cannot be kept up (nothing works without it).
        """

        while True:
            if self._desktop_closed():
                self.reporter.say(f"Desktop application closed (exit code {self.desktop.exit_code}).")
                return 0
            for service in (self.llama, self.api):
                if service in self.started and not service.running and service.name not in self.given_up:
                    self._recover(service)
            self.sleep(self.poll_s)

    def _desktop_closed(self) -> bool:
        return self.gui and self.desktop in self.started and not self.desktop.running

    def _recover(self, service: Service) -> None:
        code = service.exit_code
        service.reap()
        self.state.crashed(service.name, code)
        self.reporter.say(f"{service.name} exited unexpectedly (code {code}).")
        for line in service.log_tail(5):
            self.reporter.say(f"  | {line}")
        policy = self.policies[service.name]

        while True:
            delay = policy.next_delay(self.clock())
            if delay is None:
                self._give_up(service, policy)
                return
            attempt = policy.record(self.clock())
            self.state.restarting(service.name, attempt, policy.max_restarts)
            self.reporter.say(f"Restarting {service.name} in {delay:.0f} s (attempt {attempt} of {policy.max_restarts})…")
            self.reporter.desktop_notice("SOLOMON is recovering", f"{service.name} stopped; restarting it.")
            self._pause(delay)
            if self._desktop_closed():
                return
            try:
                service.start(self.config.environment)
                waited = service.wait_healthy(abort=self._desktop_closed)
            except (OSError, ServiceError) as error:
                self.reporter.say(f"Restart of {service.name} failed: {error}")
                service.stop()
                continue
            except ShutdownAborted:
                return
            if service is self.llama:
                identity = self.checks["model"](self.config)
                self.reporter.check(identity)
                if identity.failed:
                    service.stop()
                    self._give_up(service, policy, reason=identity.message)
                    return
            self.state.service(service.name, "running", pid=service.process.pid)
            self.reporter.say(f"{service.name} is back ({waited:.0f} s).")
            return

    def _give_up(self, service: Service, policy: RestartPolicy, reason: str = "") -> None:
        why = reason or f"it stopped {policy.max_restarts + 1} times within {policy.window_s / 60:.0f} minutes"
        if service is self.api:
            raise StartupFailed(
                "API", f"the API could not be kept running: {why}", "See the log below; then run: solomon doctor",
                log=service.log_path, tail=service.log_tail(), while_running=True,
            )
        self.given_up.add(service.name)
        self.state.service(service.name, "down", note=f"not restarted: {why}")
        self.reporter.say(f"Giving up on {service.name}: {why}. The API keeps running without the model.")
        self.reporter.desktop_notice(
            "SOLOMON: the model is not available",
            f"{service.name} was not restarted: {why}. Chats need the model; documents and history still work.",
            critical=True,
        )

    def _pause(self, seconds: float) -> None:
        deadline = self.clock() + seconds
        while self.clock() < deadline and not self._desktop_closed():
            self.sleep(min(0.5, max(0.0, deadline - self.clock())))

    def shutdown(self) -> None:
        """Reverse order of start: desktop → API → model server."""

        if self.handles_signals:
            # A second Ctrl-C or SIGTERM must not interrupt the shutdown itself.
            for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(signum, signal.SIG_IGN)
        if self.started:
            self.state.phase("stopping")
        for service in reversed(self.started):
            outcome = service.stop()
            if outcome != "not running":
                self.reporter.say(f"{service.name} {outcome}.")
        for service in self.services:
            service.close()
        self.started.clear()
        self.state.remove()
        self._revoke_model_key()

    def run(self) -> int:
        try:
            self.start()
            return self.run_desktop() if self.gui else self.run_headless()
        except StartupFailed as error:
            self.reporter.failure(error)
            return 1
        except ShutdownRequested:
            self.reporter.say("Shutdown requested.")
            return 0
        finally:
            self.shutdown()
            self.reporter.say("All managed processes stopped.")


def install_signal_handlers(manager: RuntimeManager) -> None:
    """SIGTERM (logout, systemd) and SIGHUP stop the stack like Ctrl-C."""

    def handler(signum, frame):
        raise ShutdownRequested(signal.Signals(signum).name)

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, handler)
    manager.handles_signals = True
