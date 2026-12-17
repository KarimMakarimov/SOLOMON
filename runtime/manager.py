"""Ordered start, health waits and reverse shutdown of the SOLOMON stack."""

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
from runtime.config import RuntimeConfig
from runtime.services import Service, ServiceError

LLAMA_HEALTH_TIMEOUT_S = 180
API_HEALTH_TIMEOUT_S = 60


class StartupFailed(Exception):
    def __init__(self, step: str, message: str, hint: str = "", log: Path | None = None, tail=()):
        super().__init__(message)
        self.step, self.message, self.hint, self.log, self.tail = step, message, hint, log, list(tail)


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
    _file: TextIO | None = field(default=None, repr=False)

    def open(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.log_path.open("a", encoding="utf-8", buffering=1)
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
        self.say(f"Start-up stopped at step '{error.step}': {error.message}")
        if error.hint:
            self.say(f"  → {error.hint}")
        if error.log is not None:
            self.say(f"  Log: {error.log}")
        for line in error.tail:
            self.say(f"  | {line}")
        if self.notify and shutil.which("notify-send"):
            body = error.message + (f"\n{error.hint}" if error.hint else "") + f"\nDetails: {self.log_path}"
            subprocess.run(["notify-send", "-u", "critical", "SOLOMON did not start", body],
                           check=False, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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
        self.checks = {
            "files": checks.check_files,
            "resources": checks.check_resources,
            "ports": checks.check_ports,
            "postgres": checks.check_postgres,
            "model": checks.check_model_identity,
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

        self._start_and_wait(self.llama, "model server")
        identity = self.checks["model"](self.config)
        self.reporter.check(identity)
        if identity.failed:
            raise StartupFailed("model identity", identity.message, identity.hint)

        self._start_and_wait(self.api, "API")

    def _start_and_wait(self, service: Service, step: str) -> None:
        self.reporter.say(f"Starting {service.name}…")
        try:
            service.start(self.config.environment)
        except OSError as error:
            raise StartupFailed(step, f"cannot start {service.name}: {error.strerror}", log=service.log_path)
        self.started.append(service)
        self.reporter.say(f"{service.name} PID {service.process.pid}; waiting for {service.health_url}")
        try:
            waited = service.wait_healthy()
        except ServiceError as error:
            raise StartupFailed(step, str(error), log=service.log_path, tail=service.log_tail())
        self.reporter.say(f"{service.name} is ready ({waited:.0f} s).")

    def run_desktop(self) -> int:
        self.reporter.say("All services are ready. Opening the desktop application…")
        try:
            self.desktop.start(self.config.environment)
        except OSError as error:
            raise StartupFailed("desktop application", f"cannot start: {error.strerror}", log=self.desktop.log_path)
        self.started.append(self.desktop)
        code = self.desktop.process.wait()
        self.reporter.say(f"Desktop application closed (exit code {code}).")
        return 0

    def run_headless(self, sleep: Callable[[float], None] = time.sleep) -> int:
        """Without the app: run until a signal, or until a service exits."""

        self.reporter.say(f"All services are ready. API: {self.config.api_url} — Ctrl-C to stop.")
        while True:
            for service in self.started:
                if not service.running:
                    self.reporter.say(f"{service.name} exited unexpectedly (code {service.process.returncode}).")
                    for line in service.log_tail():
                        self.reporter.say(f"  | {line}")
                    return 1
            sleep(1)

    def shutdown(self) -> None:
        """Reverse order of start: desktop → API → model server."""

        if self.handles_signals:
            # A second Ctrl-C or SIGTERM must not interrupt the shutdown itself.
            for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(signum, signal.SIG_IGN)
        for service in reversed(self.started):
            outcome = service.stop()
            if outcome != "not running":
                self.reporter.say(f"{service.name} {outcome}.")
        self.started.clear()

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
