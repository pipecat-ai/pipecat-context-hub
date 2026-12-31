"""A cap on how many searches and ``get_example`` calls run at once, for many clients."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TypeVar

_T = TypeVar("_T")

BUSY_MESSAGE = (
    "The Pipecat context hub is busy: all search slots are taken. Retry in a few seconds."
)
STOPPING_MESSAGE = (
    "The Pipecat context hub is shutting down and is not taking new searches. "
    "Retry in a few seconds."
)


class SearchBusyError(RuntimeError):
    """A search was turned away; the message is for the calling agent."""


class SearchLimit:
    """Run at most *max_running* searches at once, queueing the rest in order.

    A search holds its slot until its own task ends, so cancelling the caller
    never lets another search start while the first one's threads still work.
    """

    def __init__(self, max_running: int, max_wait_secs: float) -> None:
        self._max_running = max_running
        self._max_wait_secs = max_wait_secs
        self._running = 0
        # Only pending futures: one is removed as it is resolved (True: the
        # slot is yours; False: stopping) or given up.
        self._waiters: deque[asyncio.Future[bool]] = deque()
        # The event loop holds tasks only weakly, and a caller may be gone.
        self._tasks: set[asyncio.Task[object]] = set()
        self._stopped = False
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def max_running(self) -> int:
        """Slots in total."""
        return self._max_running

    @property
    def running(self) -> int:
        """Slots taken."""
        return self._running

    @property
    def waiting(self) -> int:
        """Calls queued for a slot."""
        return len(self._waiters)

    async def run(self, search: Callable[[], Awaitable[_T]]) -> _T:
        """Wait for a slot, then run *search* in its own task and return its result.

        Raises ``SearchBusyError`` when no slot frees up within the wait, or
        after :meth:`stop`.
        """
        await self._acquire()

        async def call() -> _T:
            return await search()

        task = asyncio.get_running_loop().create_task(call())
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        # Not asyncio.shield: newer Pythons log the exception of a shielded
        # task whose caller was cancelled, and it may contain query text.
        await asyncio.wait({task})
        return task.result()

    def stop(self) -> None:
        """Turn away new and waiting searches. Safe to call from a signal handler."""
        self._stopped = True
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._turn_away_waiters)

    async def drain(self, wait_secs: float) -> bool:
        """:meth:`stop`, then wait up to *wait_secs* for running searches.

        Returns ``False`` if one is still running.
        """
        self.stop()
        if self._tasks and wait_secs > 0:
            await asyncio.wait(set(self._tasks), timeout=wait_secs)
        return all(task.done() for task in self._tasks)

    async def _acquire(self) -> None:
        loop = self._loop = asyncio.get_running_loop()
        if self._stopped:
            raise SearchBusyError(STOPPING_MESSAGE)
        if self._running < self._max_running and not self._waiters:
            self._running += 1
            return
        if self._max_wait_secs <= 0:
            raise SearchBusyError(BUSY_MESSAGE)
        waiter: asyncio.Future[bool] = loop.create_future()
        self._waiters.append(waiter)
        try:
            # asyncio.wait, unlike wait_for, never cancels the future, so a slot
            # handed over as the wait ran out is still seen here.
            await asyncio.wait({waiter}, timeout=self._max_wait_secs)
        except asyncio.CancelledError:
            self._give_up(waiter)
            raise
        if not waiter.done():
            self._give_up(waiter)
            raise SearchBusyError(STOPPING_MESSAGE if self._stopped else BUSY_MESSAGE)
        if self._stopped:
            self._give_up(waiter)
            raise SearchBusyError(STOPPING_MESSAGE)

    def _give_up(self, waiter: asyncio.Future[bool]) -> None:
        if not waiter.done():
            self._waiters.remove(waiter)
        elif waiter.result():
            self._release()

    def _release(self) -> None:
        self._running -= 1
        while self._waiters and self._running < self._max_running and not self._stopped:
            self._running += 1
            self._waiters.popleft().set_result(True)

    def _turn_away_waiters(self) -> None:
        while self._waiters:
            self._waiters.popleft().set_result(False)

    def _finished(self, task: asyncio.Task[object]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved, so asyncio never logs an abandoned one
        self._release()
