"""Managed child processes: start with a rotated log, wait for health, stop the group."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from runtime.logs import RotatingLog, pump, read_tail

STOP_TIMEOUT_S = 10


class ServiceError(RuntimeError):
    """A service exited or did not become healthy."""


class ShutdownAborted(Exception):
    """A wait was cut short because the desktop app closed."""


@dataclass
class Service:
    name: str
    command: list[str]
    cwd: Path
    log_path: Path
    health_url: str | None = None
    health_timeout_s: float = 30
    poll_s: float = 1.0
    restartable: bool = False
    process: subprocess.Popen | None = field(default=None, repr=False)
    _log: RotatingLog | None = field(default=None, repr=False)
    _pump: threading.Thread | None = field(default=None, repr=False)

    @property
    def log(self) -> RotatingLog:
        if self._log is None:
            self._log = RotatingLog(self.log_path)
        return self._log

    def start(self, environment: dict[str, str]) -> None:
        """Start (or restart) the process; its output goes to the rotated log."""

        self.log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} starting {self.name} =====\n")
        self.process = subprocess.Popen(
            self.command, cwd=str(self.cwd), env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True,  # own process group: stop() reaches its children
        )
        self._pump = pump(self.process.stdout, self.log)

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    @property
    def exit_code(self) -> int | None:
        return None if self.process is None else self.process.poll()

    def wait_healthy(
        self,
        *,
        probe: Callable[[str], int] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        abort: Callable[[], bool] | None = None,
    ) -> float:
        """Poll ``health_url`` until HTTP 200; returns the seconds waited.

        ``abort`` returning true ends the wait with ``ShutdownAborted``
        (the desktop app closed while a service was restarting).
        """

        probe = probe or http_status
        started = clock()
        deadline = started + self.health_timeout_s
        while True:
            if abort is not None and abort():
                raise ShutdownAborted(self.name)
            if self.process is not None and self.process.poll() is not None:
                raise ServiceError(f"{self.name} exited with code {self.process.returncode}")
            if probe(self.health_url) == 200:
                return clock() - started
            if clock() >= deadline:
                raise ServiceError(f"{self.name} was not ready within {self.health_timeout_s:.0f} s")
            sleep(self.poll_s)

    def stop(self, timeout_s: float = STOP_TIMEOUT_S) -> str:
        """SIGTERM the process group, SIGKILL after ``timeout_s``; returns what happened."""

        outcome = "not running"
        if self.running:
            outcome = "stopped"
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
                outcome = "killed"
            except ProcessLookupError:
                pass
        self._finish_pump()
        return outcome

    def reap(self) -> None:
        """After an unexpected exit: end the rest of the group and flush the log."""

        if self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self._finish_pump()

    def _finish_pump(self) -> None:
        if self._pump is not None:
            self._pump.join(timeout=2)
            self._pump = None

    def close(self) -> None:
        if self._log is not None:
            self._log.close()

    def log_tail(self, lines: int = 15) -> list[str]:
        return read_tail(self.log_path, lines)


def http_status(url: str, headers: dict[str, str] | None = None) -> int:
    try:
        request = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (OSError, ValueError):
        return 0
