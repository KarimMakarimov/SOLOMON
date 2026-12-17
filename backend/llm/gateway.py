"""Concurrency limit for model turns (roadmap 4.4, TD-13).

Owner decision: one model turn at a time (configurable), reserved per agent
round rather than per answer, so a chat waiting for an approval or running a
tool does not hold the model. A turn that cannot get a slot waits up to
``queue_timeout_s`` (default 120 s) and then fails with ``MODEL_BUSY``.

The OpenAI client itself stays in ``api.py`` (tests replace it); the gateway
manages slots, statistics and the short "which model is loaded" probe.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from llm.errors import ErrorCode, LLMError

logger = logging.getLogger("solomon.llm")


@dataclass
class Reservation:
    """One slot for one model turn; ``release()`` is idempotent."""

    gateway: "LLMGateway"
    ready: bool = False
    _released: bool = field(default=False, repr=False)

    def wait(self) -> None:
        """Block until a slot is free; ``MODEL_BUSY`` after the queue timeout."""

        if self.ready:
            return
        self.gateway._wait(self)

    def release(self) -> None:
        if self.ready and not self._released:
            self._released = True
            self.gateway._release()


class LLMGateway:
    def __init__(self, *, concurrency: int = 1, queue_timeout_s: float = 120,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if concurrency < 1 or queue_timeout_s <= 0:
            raise ValueError("concurrency must be at least 1 and queue_timeout_s positive")
        self.concurrency = concurrency
        self.queue_timeout_s = queue_timeout_s
        self._clock = clock
        self._slots = threading.BoundedSemaphore(concurrency)
        self._lock = threading.Lock()
        self._active = 0
        self._waiting = 0
        self._totals = {"turns": 0, "waited": 0, "busy": 0}

    # ------------------------------------------------------------- slots

    def reserve(self) -> Reservation:
        """Try to take a slot at once; the caller ``wait()``s if not ready."""

        reservation = Reservation(self)
        if self._slots.acquire(blocking=False):
            reservation.ready = True
            self._taken()
        return reservation

    def _wait(self, reservation: Reservation) -> None:
        with self._lock:
            self._waiting += 1
            self._totals["waited"] += 1
        started = self._clock()
        try:
            acquired = self._slots.acquire(timeout=self.queue_timeout_s)
        finally:
            with self._lock:
                self._waiting -= 1
        if not acquired:
            with self._lock:
                self._totals["busy"] += 1
            raise LLMError(ErrorCode.MODEL_BUSY, cause=f"no free slot within {self.queue_timeout_s:.0f} s")
        reservation.ready = True
        self._taken()
        logger.info("Model slot acquired after %.1f s in the queue", self._clock() - started)

    def _taken(self) -> None:
        with self._lock:
            self._active += 1
            self._totals["turns"] += 1

    def _release(self) -> None:
        with self._lock:
            self._active -= 1
        self._slots.release()

    def stats(self) -> dict[str, Any]:
        """For ``/system/status`` (roadmap 4.5) and tests."""

        with self._lock:
            return {
                "concurrency": self.concurrency,
                "active": self._active,
                "waiting": self._waiting,
                "queue_timeout_s": self.queue_timeout_s,
                **self._totals,
            }
