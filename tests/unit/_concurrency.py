"""Event-based timing helpers for the concurrency tests."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable

WAIT = 5.0


class Gate:
    """Holds a worker thread until the test releases it.

    ``timed_out`` records that nobody released it in time, which is how a test
    notices that the thread being held was the event loop's own.
    """

    def __init__(self, timeout: float = WAIT) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.timed_out = False
        self._timeout = timeout

    def block(self) -> None:
        self.entered.set()
        if not self.release.wait(self._timeout):
            self.timed_out = True
        self.finished.set()


async def until(predicate: Callable[[], object], timeout: float = WAIT) -> None:
    """Poll without taking a worker thread, so a saturated pool cannot stall it."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition was not reached in time"
        await asyncio.sleep(0.001)
