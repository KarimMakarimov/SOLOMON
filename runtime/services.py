"""Managed child processes: start with a log file, wait for health, stop the group."""

from __future__ import annotations

import os
import signal
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

STOP_TIMEOUT_S = 10


class ServiceError(RuntimeError):
    """A service exited or did not become healthy."""


@dataclass
class Service:
    name: str
    command: list[str]
    cwd: Path
    log_path: Path
    health_url: str | None = None
    health_timeout_s: float = 30
    poll_s: float = 1.0
    process: subprocess.Popen | None = field(default=None, repr=False)
    _log: object = field(default=None, repr=False)

    def start(self, environment: dict[str, str]) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = self.log_path.open("a", encoding="utf-8", buffering=1)
        self._log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} starting {self.name} =====\n")
        try:
            self.process = subprocess.Popen(
                self.command, cwd=str(self.cwd), env=environment,
                stdout=self._log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True,  # own process group: stop() reaches its children
            )
        except OSError:
            self._log.close()
            self._log = None
            raise

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def wait_healthy(
        self,
        *,
        probe: Callable[[str], int] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> float:
        """Poll ``health_url`` until HTTP 200; returns the seconds waited."""

        probe = probe or http_status
        started = clock()
        deadline = started + self.health_timeout_s
        while True:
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
        if self._log is not None:
            self._log.close()
            self._log = None
        return outcome

    def log_tail(self, lines: int = 15) -> list[str]:
        try:
            with self.log_path.open("rb") as file:
                file.seek(0, os.SEEK_END)
                file.seek(max(0, file.tell() - 16384))
                text = file.read().decode("utf-8", "replace")
        except OSError:
            return []
        return text.splitlines()[-lines:]


def http_status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (OSError, ValueError):
        return 0
