"""SearchLimit, the rerank cap, and the "every child finishes" rule.

The invariant under test: a slot (or rerank permit) is freed only when the work
using it has ended, and waiting for one never leaks it.
"""

from __future__ import annotations

import asyncio
import gc
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from pipecat_context_hub.shared.interfaces import NoVersion
from pipecat_context_hub.server.search_limit import SearchBusyError, SearchLimit
from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker
from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
from pipecat_context_hub.shared.types import IndexQuery, IndexResult, SearchDocsInput
from tests.unit._concurrency import WAIT, Gate, until
from tests.unit.test_retrieval import _make_result

FIVE_CONCEPTS = "alpha + beta + gamma + delta + epsilon"


class _Search:
    """A search that runs until the test finishes it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.done: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.cancelled = False

    async def __call__(self) -> str:
        self.started.set()
        try:
            return await asyncio.shield(self.done)
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    def finish(self, value: str = "ok") -> None:
        if not self.done.done():
            self.done.set_result(value)


async def _value(value: str = "ok") -> str:
    return value


def _start(limit: SearchLimit, search: Callable[[], Awaitable[str]]) -> asyncio.Task[str]:
    return asyncio.ensure_future(limit.run(search))


async def _result(task: asyncio.Future[Any]) -> Any:
    return await asyncio.wait_for(task, WAIT)


async def _occupy(limit: SearchLimit) -> tuple[_Search, asyncio.Task[str]]:
    search = _Search()
    task = _start(limit, search)
    await asyncio.wait_for(search.started.wait(), WAIT)
    return search, task


async def _assert_free(limit: SearchLimit, slots: int) -> None:
    """Every slot is usable again and nothing is still counted."""
    await until(lambda: limit.running == 0)
    assert limit.waiting == 0
    held = [await _occupy(limit) for _ in range(slots)]
    assert limit.running == slots
    for search, task in held:
        search.finish()
        await _result(task)


class TestSlots:
    async def test_returns_the_result_and_frees_the_slot(self) -> None:
        limit = SearchLimit(1, 0)
        assert (limit.running, limit.waiting) == (0, 0)
        assert await _result(_start(limit, _value)) == "ok"
        await _assert_free(limit, 1)

    async def test_failing_search_propagates_and_frees_the_slot(self) -> None:
        limit = SearchLimit(1, 0)

        async def fail() -> str:
            raise KeyError("boom")

        with pytest.raises(KeyError):
            await _result(_start(limit, fail))
        await _assert_free(limit, 1)

    async def test_zero_wait_fails_at_once_when_full(self) -> None:
        limit = SearchLimit(1, 0)
        search, task = await _occupy(limit)
        refused = _Search()
        with pytest.raises(SearchBusyError, match=r"(?i)retry"):
            await _result(_start(limit, refused))
        assert not refused.started.is_set()
        search.finish()
        await _result(task)
        await _assert_free(limit, 1)

    async def test_waiters_run_in_arrival_order_and_never_exceed_the_limit(self) -> None:
        limit = SearchLimit(2, WAIT)
        order: list[int] = []
        searches = [_Search() for _ in range(6)]

        def numbered(i: int) -> Callable[[], Awaitable[str]]:
            async def run() -> str:
                order.append(i)
                assert limit.running <= 2
                return await searches[i]()

            return run

        tasks = []
        for i in range(6):
            tasks.append(_start(limit, numbered(i)))
            await asyncio.sleep(0)
        await until(lambda: len(order) == 2 and limit.waiting == 4)
        assert limit.running == 2
        for i, search in enumerate(searches):
            search.finish()
            await _result(tasks[i])
        assert order == list(range(6))
        await _assert_free(limit, 2)

    async def test_timed_out_waiter_leaks_nothing(self) -> None:
        limit = SearchLimit(1, 0.02)
        search, task = await _occupy(limit)
        refused = _Search()
        with pytest.raises(SearchBusyError, match=r"(?i)retry"):
            await _result(_start(limit, refused))
        assert not refused.started.is_set()
        assert (limit.running, limit.waiting) == (1, 0)
        search.finish()
        await _result(task)
        await _assert_free(limit, 1)

    async def test_cancelled_waiter_leaks_nothing(self) -> None:
        limit = SearchLimit(1, WAIT)
        search, task = await _occupy(limit)
        never = _Search()
        waiter = _start(limit, never)
        await until(lambda: limit.waiting == 1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await _result(waiter)
        assert (limit.running, limit.waiting) == (1, 0)
        search.finish()
        await _result(task)
        assert not never.started.is_set()
        await _assert_free(limit, 1)

    @pytest.mark.parametrize("steps", range(8))
    async def test_cancel_racing_the_slot_handover_leaks_nothing(self, steps: int) -> None:
        """Cancel the waiter at each loop step around the moment it is handed the slot."""
        limit = SearchLimit(1, WAIT)
        search, task = await _occupy(limit)
        waiter = _start(limit, _value)
        await until(lambda: limit.waiting == 1)
        search.finish()
        for _ in range(steps):
            await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.wait({task, waiter}, timeout=WAIT)
        assert task.done() and waiter.done()
        await _assert_free(limit, 1)

    @pytest.mark.parametrize("offset", [-0.002, -0.001, 0.0, 0.001, 0.002])
    async def test_timeout_racing_the_slot_handover_leaks_nothing(self, offset: float) -> None:
        limit = SearchLimit(1, 0.02)
        search, task = await _occupy(limit)
        waiter = _start(limit, _value)
        asyncio.get_running_loop().call_later(0.02 + offset, search.finish)
        await asyncio.wait({task, waiter}, timeout=WAIT)
        assert task.done() and waiter.done()
        assert waiter.exception() is None or isinstance(waiter.exception(), SearchBusyError)
        await _assert_free(limit, 1)


class TestCancelledCaller:
    async def test_slot_is_held_until_the_search_ends(self) -> None:
        limit = SearchLimit(1, 0)
        search, task = await _occupy(limit)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await _result(task)
        assert limit.running == 1
        assert not search.cancelled
        with pytest.raises(SearchBusyError):
            await _result(_start(limit, _value))
        search.finish()
        await _assert_free(limit, 1)

    async def test_abandoned_exception_is_never_logged(self) -> None:
        limit = SearchLimit(1, 0)
        logged: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: logged.append(context))
        try:
            release = asyncio.Event()

            async def fail() -> str:
                await release.wait()
                raise RuntimeError("secret query text")

            task = _start(limit, fail)
            await until(lambda: limit.running == 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await _result(task)
            del task
            release.set()
            await until(lambda: limit.running == 0)
            for _ in range(5):
                await asyncio.sleep(0)
            gc.collect()
            assert logged == []
        finally:
            loop.set_exception_handler(previous)


class TestStop:
    async def test_refuses_new_and_waiting_searches_but_not_running_ones(self) -> None:
        limit = SearchLimit(1, WAIT)
        search, task = await _occupy(limit)
        never = _Search()
        waiter = _start(limit, never)
        await until(lambda: limit.waiting == 1)
        limit.stop()
        limit.stop()
        with pytest.raises(SearchBusyError, match=r"(?i)shut"):
            await asyncio.wait_for(waiter, 1)
        with pytest.raises(SearchBusyError, match=r"(?i)shut"):
            await asyncio.wait_for(limit.run(never), 1)
        assert not never.started.is_set()
        assert (limit.running, limit.waiting) == (1, 0)
        search.finish("late")
        assert await _result(task) == "late"
        assert limit.running == 0

    async def test_full_and_shutting_down_have_different_messages(self) -> None:
        limit = SearchLimit(1, 0)
        search, task = await _occupy(limit)
        with pytest.raises(SearchBusyError) as full:
            await _result(_start(limit, _value))
        limit.stop()
        with pytest.raises(SearchBusyError) as stopping:
            await _result(_start(limit, _value))
        assert str(full.value) != str(stopping.value)
        search.finish()
        await _result(task)

    async def test_works_before_any_call(self) -> None:
        limit = SearchLimit(1, WAIT)
        limit.stop()
        with pytest.raises(SearchBusyError):
            await asyncio.wait_for(limit.run(_value), 1)

    async def test_from_another_thread_wakes_an_idle_loop(self) -> None:
        limit = SearchLimit(1, WAIT)
        search, task = await _occupy(limit)
        waiter = _start(limit, _value)
        await until(lambda: limit.waiting == 1)
        stopper = threading.Timer(0.05, limit.stop)
        started = time.monotonic()
        stopper.start()
        try:
            # Nothing else is scheduled: only a thread-safe wakeup ends this early.
            await asyncio.wait({waiter}, timeout=3)
            assert time.monotonic() - started < 2
            assert isinstance(waiter.exception(), SearchBusyError)
        finally:
            stopper.join(WAIT)
            search.finish()
            await _result(task)

    async def test_from_a_signal_handler_on_the_loop_thread(self) -> None:
        limit = SearchLimit(1, WAIT)
        search, task = await _occupy(limit)
        waiter = _start(limit, _value)
        await until(lambda: limit.waiting == 1)
        previous = signal.signal(signal.SIGINT, lambda *_: limit.stop())
        try:
            signal.raise_signal(signal.SIGINT)
            with pytest.raises(SearchBusyError):
                await asyncio.wait_for(waiter, 1)
        finally:
            signal.signal(signal.SIGINT, previous)
            search.finish()
            await _result(task)


class TestDrain:
    async def test_idle_limit_drains_and_stops(self) -> None:
        limit = SearchLimit(1, WAIT)
        assert await asyncio.wait_for(limit.drain(0), 1) is True
        with pytest.raises(SearchBusyError):
            await _result(_start(limit, _value))

    @pytest.mark.parametrize("wait_secs", [0, 0.02])
    async def test_false_while_a_search_runs_and_turns_waiters_away(self, wait_secs: float) -> None:
        limit = SearchLimit(1, WAIT)
        search, task = await _occupy(limit)
        waiter = _start(limit, _value)
        await until(lambda: limit.waiting == 1)
        assert await asyncio.wait_for(limit.drain(wait_secs), 1) is False
        with pytest.raises(SearchBusyError):
            await asyncio.wait_for(waiter, 1)
        assert limit.running == 1
        assert not search.cancelled
        search.finish()
        await _result(task)
        assert await asyncio.wait_for(limit.drain(0), 1) is True

    async def test_waits_for_a_search_whose_caller_was_cancelled(self) -> None:
        limit = SearchLimit(1, 0)
        search, task = await _occupy(limit)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await _result(task)
        drain = asyncio.ensure_future(limit.drain(WAIT))
        done, _ = await asyncio.wait({drain}, timeout=0.05)
        assert not done
        search.finish()
        assert await asyncio.wait_for(drain, 1) is True


# ---------------------------------------------------------------------------
# Rerank cap
# ---------------------------------------------------------------------------


class _Scores:
    """Stands in for ``CrossEncoderReranker._score``, holding each scoring thread."""

    def __init__(self) -> None:
        self.gate = Gate()
        self.active = 0
        self.peak = 0
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, candidates: list[IndexResult], query: str) -> list[IndexResult]:
        with self._lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            self.gate.block()
        finally:
            with self._lock:
                self.active -= 1
        return candidates


def _reranker(max_concurrent: int | None) -> tuple[CrossEncoderReranker, _Scores]:
    reranker = CrossEncoderReranker(enabled=True, max_concurrent=max_concurrent)
    scores = _Scores()
    reranker._score = scores  # type: ignore[method-assign]
    return reranker, scores


class TestRerankCap:
    async def test_no_cap_by_default(self) -> None:
        reranker, scores = _reranker(None)
        candidates = [_make_result("a")]
        tasks = [asyncio.ensure_future(reranker.rerank(candidates, "q")) for _ in range(3)]
        try:
            await until(lambda: scores.active == 3)
        finally:
            scores.gate.release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), WAIT)

    async def test_capped_reranks_stay_on_as_many_threads(self) -> None:
        """ONNX Runtime keeps memory for every thread that has run the model."""
        reranker = CrossEncoderReranker(enabled=True, max_concurrent=2)
        used: set[int] = set()

        def score(candidates: list[IndexResult], query: str) -> list[IndexResult]:
            used.add(threading.get_ident())
            time.sleep(0.005)
            return candidates

        reranker._score = score  # type: ignore[method-assign]
        # Other work has already started more threads in the default pool.
        barrier = threading.Barrier(4)
        await asyncio.gather(*(asyncio.to_thread(barrier.wait, WAIT) for _ in range(4)))

        await asyncio.gather(*(reranker.rerank([_make_result("a")], "q") for _ in range(24)))

        assert len(used) == 2

    async def test_cancelled_caller_keeps_its_place_until_the_thread_ends(self) -> None:
        reranker, scores = _reranker(1)
        candidates = [_make_result("a")]
        first = asyncio.ensure_future(reranker.rerank(candidates, "q"))
        second = None
        try:
            await until(scores.gate.entered.is_set)
            first.cancel()
            await asyncio.wait({first}, timeout=0.05)
            second = asyncio.ensure_future(reranker.rerank(candidates, "q"))
            await asyncio.wait({second}, timeout=0.1)
            assert scores.calls == 1
        finally:
            scores.gate.release.set()
        assert second is not None
        await asyncio.wait_for(second, WAIT)
        assert (scores.calls, scores.peak) == (2, 1)

    async def test_queued_reranks_run_in_order_past_cancelled_and_failed_ones(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        reranker = CrossEncoderReranker(enabled=True, max_concurrent=1)
        gate = Gate()
        ran: list[str] = []

        def score(candidates: list[IndexResult], query: str) -> list[IndexResult]:
            ran.append(query)
            if query == "first":
                gate.block()
            if query in ("first", "fails"):
                raise RuntimeError(query)
            return candidates

        reranker._score = score  # type: ignore[method-assign]
        candidates = [_make_result("a")]
        calls = {
            name: asyncio.ensure_future(reranker.rerank(candidates, name))
            for name in ("first", "leaves", "fails", "last")
        }
        try:
            await until(gate.entered.is_set)
            # One running (it then fails with nobody to tell) and one queued.
            calls["first"].cancel()
            calls["leaves"].cancel()
            await asyncio.wait({calls["first"], calls["leaves"]}, timeout=WAIT)
        finally:
            gate.release.set()

        assert await asyncio.wait_for(calls["last"], WAIT) == candidates
        with pytest.raises(RuntimeError, match="^fails$"):
            await calls["fails"]
        assert ran == ["first", "fails", "last"]
        gc.collect()
        await asyncio.sleep(0)
        assert not caplog.records

    async def test_waiting_takes_no_thread(self) -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        reranker, scores = _reranker(1)
        candidates = [_make_result("a")]
        tasks = [asyncio.ensure_future(reranker.rerank(candidates, "q")) for _ in range(5)]
        try:
            await until(scores.gate.entered.is_set)
            assert await asyncio.wait_for(asyncio.to_thread(lambda: 1), 1) == 1
        finally:
            scores.gate.release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), WAIT)
        assert scores.peak == 1

    async def test_limits_hold_with_five_concept_searches(self) -> None:
        class Reader(NoVersion):
            def snapshot(self) -> Any:
                return self

            async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
                return [_make_result(f"{query.query_text}-v", content=query.query_text)]

            async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
                return []

        reranker, scores = _reranker(2)
        retriever = HybridRetriever(Reader(), cross_encoder=reranker)
        limit = SearchLimit(3, WAIT)
        running = 0
        peak_searches = 0

        async def search() -> str:
            nonlocal running, peak_searches
            running += 1
            peak_searches = max(peak_searches, running)
            try:
                await retriever.search_docs(SearchDocsInput(query=FIVE_CONCEPTS))
            finally:
                running -= 1
            return "ok"

        tasks = [_start(limit, search) for _ in range(6)]
        try:
            await until(lambda: scores.active == 2 and limit.waiting == 3)
            # Give an uncapped third rerank the chance to start.
            await asyncio.sleep(0.05)
            assert scores.peak == 2
        finally:
            scores.gate.release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), WAIT)
        assert peak_searches == 3
        assert scores.peak == 2
        assert scores.calls == 30
        assert not scores.gate.timed_out


# ---------------------------------------------------------------------------
# A failed child must not end a search while its siblings still run
# ---------------------------------------------------------------------------


async def _assert_waits_then_raises(search: Awaitable[Any], release: Callable[[], None]) -> None:
    task = asyncio.ensure_future(search)
    try:
        done, _ = await asyncio.wait({task}, timeout=0.1)
        assert not done, "returned while a sibling was still running"
    finally:
        release()
    with pytest.raises(RuntimeError, match="^child failed$"):
        await asyncio.wait_for(task, WAIT)


class _FailingReader(NoVersion):
    """Fails one read at once and holds the others until released."""

    def __init__(self, fails: Callable[[str, IndexQuery], bool]) -> None:
        self.release = asyncio.Event()
        self._fails = fails

    def snapshot(self) -> Any:
        return self

    async def _read(self, kind: str, query: IndexQuery) -> list[IndexResult]:
        if self._fails(kind, query):
            raise RuntimeError("child failed")
        await self.release.wait()
        return []

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        return await self._read("vector", query)

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        return await self._read("keyword", query)


class TestEveryChildFinishes:
    @pytest.mark.parametrize("failing", ["vector", "keyword"])
    async def test_single_concept_reads(self, failing: str) -> None:
        reader = _FailingReader(lambda kind, _query: kind == failing)
        retriever = HybridRetriever(reader)
        await _assert_waits_then_raises(
            retriever.search_docs(SearchDocsInput(query="alpha")), reader.release.set
        )

    async def test_concept_searches(self) -> None:
        reader = _FailingReader(
            lambda kind, query: kind == "vector" and query.query_text == "alpha"
        )
        retriever = HybridRetriever(reader)
        await _assert_waits_then_raises(
            retriever.search_docs(SearchDocsInput(query="alpha + beta")), reader.release.set
        )

    async def test_concept_embeddings(self) -> None:
        gate = Gate()

        class Embedding:
            def embed_query(self, text: str) -> list[float]:
                if text == "alpha":
                    # Fail only once the sibling is really inside its thread.
                    gate.entered.wait(WAIT)
                    raise RuntimeError("child failed")
                gate.block()
                return [0.0]

        class Reader(NoVersion):
            def snapshot(self) -> Any:
                return self

            async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
                assert query.query_text == "beta", "this concept's embedding failed"
                return []

            keyword_search = vector_search

        retriever = HybridRetriever(Reader(), Embedding())  # type: ignore[arg-type]
        await _assert_waits_then_raises(
            retriever.search_docs(SearchDocsInput(query="alpha + beta")), gate.release.set
        )
