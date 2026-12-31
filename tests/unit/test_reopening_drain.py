"""Index handle use, reopen, and ``ReopeningIndexStore.close(wait_secs)``.

The invariant under test: the event loop never takes the handle lock or reads
the index, a handle is released only when the thread reading it has ended, and
every read of one search comes from one index that no refresh has begun to change.
"""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from pipecat_context_hub.services.index.reopening import (
    CLOSED_MESSAGE,
    REOPEN_PENDING_MESSAGE,
    ReopeningIndexStore,
)
from pipecat_context_hub.services.index.store import IndexStore
from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
from pipecat_context_hub.shared.config import StorageConfig
from pipecat_context_hub.shared.index_lock import (
    REFRESH_IN_PROGRESS_MESSAGE,
    REFRESH_LOCK,
    IndexLock,
    RefreshInProgressError,
)
from pipecat_context_hub.shared.interfaces import IndexUnavailableError
from pipecat_context_hub.shared.types import (
    GetCodeSnippetInput,
    GetDocInput,
    GetExampleInput,
    IndexQuery,
    IndexResult,
    SearchApiInput,
    SearchDocsInput,
    SearchExamplesInput,
)
from tests.unit._concurrency import WAIT, Gate, until
from tests.unit.test_index_lock import _simulate_refresh
from tests.unit.test_index_store import _make_record

SEARCHES = ["vector_search", "keyword_search"]


def _query() -> IndexQuery:
    return IndexQuery(query_text="x", query_embedding=[1.0, 0.0], limit=1)


def _blocking_store(gate: Gate) -> MagicMock:
    """A store whose reads hold their thread until the gate is released."""

    def read(_query: IndexQuery) -> list[Any]:
        gate.block()
        return []

    store = MagicMock()
    store.vector_search_sync.side_effect = read
    store.keyword_search_sync.side_effect = read
    return store


async def _close(store: ReopeningIndexStore, wait_secs: float) -> bool:
    return await asyncio.wait_for(asyncio.to_thread(store.close, wait_secs), WAIT)


def _search(store: ReopeningIndexStore, name: str) -> asyncio.Task[Any]:
    method: Callable[[IndexQuery], Awaitable[Any]] = getattr(store, name)
    return asyncio.ensure_future(method(_query()))


async def _cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT)


@pytest.mark.parametrize("name", SEARCHES)
async def test_index_store_async_search_runs_the_sync_one_off_the_loop(
    tmp_path: Path, name: str
) -> None:
    index = IndexStore(StorageConfig(data_dir=tmp_path), create=True)
    try:
        await index.upsert([_make_record("a", embedding=[1.0, 0.0], content="x")])
        sync = getattr(index, f"{name}_sync")
        assert [hit.chunk.chunk_id for hit in sync(_query())] == ["a"]
        threads: list[int] = []

        def recording(query: IndexQuery) -> Any:
            threads.append(threading.get_ident())
            return sync(query)

        setattr(index, f"{name}_sync", recording)
        assert [hit.chunk.chunk_id for hit in await getattr(index, name)(_query())] == ["a"]
        assert len(threads) == 1 and threads[0] != threading.get_ident()
    finally:
        index.close()


@pytest.mark.parametrize("name", SEARCHES)
async def test_open_search_and_release_share_one_worker_thread(tmp_path: Path, name: str) -> None:
    data_dir = tmp_path / "hub"
    threads: dict[str, int] = {}
    inner = MagicMock()

    def read(_query: IndexQuery) -> list[Any]:
        threads["search"] = threading.get_ident()
        # Retire the handle mid-read, so that the release is what closes it.
        _simulate_refresh(data_dir)
        store.unavailable_reason()
        return []

    getattr(inner, f"{name}_sync").side_effect = read
    inner.close.side_effect = lambda: threads.__setitem__("close", threading.get_ident())

    def opener() -> Any:
        threads["open"] = threading.get_ident()
        return inner

    store = ReopeningIndexStore(data_dir, opener)
    with pytest.raises(IndexUnavailableError):
        await asyncio.wait_for(_search(store, name), WAIT)
    assert threads["open"] == threads["search"] == threads["close"] != threading.get_ident()


@pytest.mark.parametrize("name", SEARCHES)
async def test_cancelled_search_holds_the_handle_until_its_thread_ends(
    tmp_path: Path, name: str
) -> None:
    gate = Gate()
    inner = _blocking_store(gate)
    store = ReopeningIndexStore(tmp_path / "hub", lambda: inner)
    task = _search(store, name)
    try:
        await until(gate.entered.is_set)
        await _cancel(task)
        assert await _close(store, 0) is False
        inner.close.assert_not_called()
    finally:
        gate.release.set()
    assert await _close(store, WAIT) is True
    inner.close.assert_called_once()
    assert not gate.timed_out


async def test_cancelled_get_doc_holds_the_handle_until_its_thread_ends(tmp_path: Path) -> None:
    gate = Gate()
    inner = _blocking_store(gate)
    store = ReopeningIndexStore(tmp_path / "hub", lambda: inner)
    retriever = HybridRetriever(store)
    task = asyncio.ensure_future(retriever.get_doc(GetDocInput(doc_id="d1")))
    try:
        await until(gate.entered.is_set)
        await _cancel(task)
        assert await _close(store, 0) is False
        inner.close.assert_not_called()
    finally:
        gate.release.set()
    assert await _close(store, WAIT) is True
    inner.close.assert_called_once()


@pytest.mark.parametrize("name", SEARCHES)
async def test_slow_reopen_leaves_the_loop_free(tmp_path: Path, name: str) -> None:
    gate = Gate()
    inner = MagicMock()
    getattr(inner, f"{name}_sync").return_value = []

    def opener() -> Any:
        gate.block()
        return inner

    store = ReopeningIndexStore(tmp_path / "hub", opener)
    other = threading.Thread(target=store.open_now)
    other.start()
    task = None
    try:
        await until(gate.entered.is_set)
        task = _search(store, name)
        await asyncio.sleep(0.02)
        assert not task.done()
        assert not gate.finished.is_set()
    finally:
        gate.release.set()
        other.join(WAIT)
    assert task is not None
    assert await asyncio.wait_for(task, WAIT) == []
    assert not gate.timed_out
    store.close()


class TestClose:
    @pytest.mark.parametrize("wait_secs", [0, 0.5])
    def test_never_opened(self, tmp_path: Path, wait_secs: float) -> None:
        opener = MagicMock()
        store = ReopeningIndexStore(tmp_path / "hub", opener)
        assert store.close(wait_secs) is True
        assert store.unavailable_reason() == CLOSED_MESSAGE
        opener.assert_not_called()

    def test_zero_wait_closes_an_idle_handle(self, tmp_path: Path) -> None:
        inner = MagicMock()
        opener = MagicMock(return_value=inner)
        store = ReopeningIndexStore(tmp_path / "hub", opener)
        store.open_now()
        assert store.close(0) is True
        inner.close.assert_called_once()
        with pytest.raises(IndexUnavailableError) as refused:
            store.get_index_stats()
        assert str(refused.value) == CLOSED_MESSAGE
        opener.assert_called_once()

    @pytest.mark.parametrize("wait", [(), (0,), (0.02,)])
    def test_never_closes_under_a_running_call(
        self, tmp_path: Path, wait: tuple[float, ...]
    ) -> None:
        inner = MagicMock()
        store = ReopeningIndexStore(tmp_path / "hub", lambda: inner)
        handle = store._acquire()
        assert store.close(*wait) is False
        inner.close.assert_not_called()
        assert store.unavailable_reason() == CLOSED_MESSAGE
        with pytest.raises(IndexUnavailableError) as refused:
            store.get_index_stats()
        assert str(refused.value) == CLOSED_MESSAGE
        store._release(handle)
        inner.close.assert_not_called()
        assert store.close(*wait) is True
        assert store.close(*wait) is True
        inner.close.assert_called_once()

    async def test_refuses_new_calls_while_waiting_then_closes_after_the_read(
        self, tmp_path: Path
    ) -> None:
        gate = Gate()
        inner = _blocking_store(gate)
        inner.close.side_effect = lambda: closed_after_read.append(gate.finished.is_set())
        closed_after_read: list[bool] = []
        store = ReopeningIndexStore(tmp_path / "hub", lambda: inner)
        task = _search(store, "keyword_search")
        closing = None
        try:
            await until(gate.entered.is_set)
            closing = asyncio.ensure_future(asyncio.to_thread(store.close, WAIT))
            await until(lambda: store.unavailable_reason() == CLOSED_MESSAGE)
            with pytest.raises(IndexUnavailableError) as refused:
                await asyncio.wait_for(_search(store, "vector_search"), 1)
            assert str(refused.value) == CLOSED_MESSAGE
            assert not closing.done()
            inner.close.assert_not_called()
        finally:
            gate.release.set()
        assert closing is not None
        assert await asyncio.wait_for(closing, WAIT) is True
        await asyncio.wait_for(task, WAIT)
        assert closed_after_read == [True]

    async def test_bounded_and_refusing_while_a_slow_reopen_holds_the_lock(
        self, tmp_path: Path
    ) -> None:
        gate = Gate()
        inner = MagicMock()

        def opener() -> Any:
            gate.block()
            return inner

        store = ReopeningIndexStore(tmp_path / "hub", opener)
        opening = _search(store, "keyword_search")
        try:
            await until(gate.entered.is_set)
            started = time.monotonic()
            assert await _close(store, 0.1) is False
            assert time.monotonic() - started < 2
            # Both answer while the opening thread still holds the lock.
            reason = await asyncio.wait_for(asyncio.to_thread(store.unavailable_reason), 1)
            assert reason == CLOSED_MESSAGE
            with pytest.raises(IndexUnavailableError) as refused:
                await asyncio.wait_for(_search(store, "vector_search"), 1)
            assert str(refused.value) == CLOSED_MESSAGE
            assert not gate.finished.is_set()
        finally:
            gate.release.set()
        with pytest.raises(IndexUnavailableError) as late:
            await asyncio.wait_for(opening, WAIT)
        assert str(late.value) == CLOSED_MESSAGE
        inner.keyword_search_sync.assert_not_called()
        assert await _close(store, WAIT) is True
        inner.close.assert_called_once()


@pytest.mark.parametrize("name", ["get_index_stats", "get_counts_by_repo"])
def test_whole_table_counts_run_once_until_a_refresh(tmp_path: Path, name: str) -> None:
    """get_hub_status took 0.4 s per call, holding the lock keyword searches need."""
    stores = [MagicMock(), MagicMock()]
    getattr(stores[0], name).return_value = {"a": 1, "nested": ["x"]}
    getattr(stores[1], name).return_value = {"a": 2}
    store = ReopeningIndexStore(tmp_path, MagicMock(side_effect=stores))

    first = getattr(store, name)()
    first["a"] = 99
    first["nested"].append("caller's own copy")
    assert getattr(store, name)() == {"a": 1, "nested": ["x"]}
    getattr(stores[0], name).assert_called_once_with()

    _simulate_refresh(tmp_path)

    assert getattr(store, name)() == {"a": 2}
    store.close()


async def test_counts_follow_a_refresh_that_could_not_lock(tmp_path: Path) -> None:
    """Without its lock file (a read-only parent directory), a refresh does not
    change the generation, so the open handle stays and must not keep old counts."""
    config = StorageConfig(data_dir=tmp_path / "hub")
    writer = IndexStore(config, create=True)
    try:
        await writer.upsert([_make_record("a", embedding=[1.0, 0.0])])
        opener = MagicMock(side_effect=lambda: IndexStore(config))
        store = ReopeningIndexStore(config.data_dir, opener)
        assert store.get_index_stats()["total"] == 1
        before = store.get_counts_by_repo()

        await writer.upsert([_make_record("b", embedding=[0.0, 1.0])])

        assert store.get_index_stats()["total"] == 2
        assert sum(store.get_counts_by_repo().values()) == sum(before.values()) + 1
        opener.assert_called_once_with()
        assert store.close(WAIT)
    finally:
        writer.close()


def test_a_failed_count_is_not_remembered(tmp_path: Path) -> None:
    index = MagicMock()
    index.get_counts_by_repo.side_effect = [RuntimeError("locked"), {"a": 1}]
    store = ReopeningIndexStore(tmp_path, lambda: index)

    with pytest.raises(RuntimeError):
        store.get_counts_by_repo()

    assert store.get_counts_by_repo() == {"a": 1}
    assert store.close(0.5)


@pytest.mark.parametrize(
    ("tool", "args", "reads"),
    [
        ("search_docs", SearchDocsInput(query="alpha"), 2),
        ("search_docs", SearchDocsInput(query="alpha + beta + gamma"), 6),
        ("search_examples", SearchExamplesInput(query="alpha + beta"), 4),
        ("search_api", SearchApiInput(query="alpha + beta"), 4),
        ("get_code_snippet", GetCodeSnippetInput(symbol="Alpha"), 6),
        ("get_example", GetExampleInput(example_id="alpha"), 2),
    ],
)
@pytest.mark.parametrize("when", ["during", "after"])
async def test_a_refresh_at_any_point_never_mixes_two_indexes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: Any,
    reads: int,
    when: str,
) -> None:
    """One refresh runs during, or just after, read number N, for every N."""
    # One thread runs the reads in turn, so N names the same point every time.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
    outcomes = []
    # `get_example` reads the file of a record that it found; the others need nothing found.
    example = _make_record("alpha", content_type="code", metadata={"chunk_index": 0})
    found = [IndexResult(chunk=example, score=1.0, match_type="keyword")]
    for refresh_at in range(1, reads + 1):
        data_dir = tmp_path / str(refresh_at)
        read_from: list[int] = []

        def maybe_refresh(
            data_dir: Path = data_dir,
            read_from: list[int] = read_from,
            refresh_at: int = refresh_at,
            pending: Any = iter([True]),
        ) -> None:
            if read_from == [0] * refresh_at and next(pending, False):
                _simulate_refresh(data_dir)

        def opener(
            read_from: list[int] = read_from,
            maybe_refresh: Callable[[], None] = maybe_refresh,
            number: Any = itertools.count(),
        ) -> Any:
            index = next(number)

            def read(_query: IndexQuery) -> list[Any]:
                read_from.append(index)
                if when == "during":
                    maybe_refresh()
                return found if tool == "get_example" else []

            opened = MagicMock()
            opened.vector_search_sync.side_effect = read
            opened.keyword_search_sync.side_effect = read
            return opened

        store = ReopeningIndexStore(data_dir, opener)
        if when == "after":
            release = store._release

            def release_then_refresh(
                handle: Any, release: Any = release, maybe_refresh: Any = maybe_refresh
            ) -> None:
                release(handle)
                maybe_refresh()

            monkeypatch.setattr(store, "_release", release_then_refresh)
        search = getattr(HybridRetriever(store), tool)
        try:
            await asyncio.wait_for(search(args), WAIT)
            outcomes.append("answered")
        except IndexUnavailableError as exc:
            assert str(exc) == REOPEN_PENDING_MESSAGE
            outcomes.append("retry")
        assert set(read_from) == {0}

        read_from.clear()
        await asyncio.wait_for(search(args), WAIT)
        assert len(read_from) == reads, "the retry reads the new index throughout"
        assert set(read_from) == {1}
        store.close()
    last = "answered" if when == "after" else "retry"
    assert outcomes == ["retry"] * (reads - 1) + [last]


_READS = [*SEARCHES, "get_index_stats", "get_counts_by_repo", "get_all_metadata"]


@pytest.mark.parametrize("name", _READS)
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("refresh", ["none", "running", "finished"])
async def test_the_generation_judges_every_outcome_of_a_read(
    tmp_path: Path, name: str, fails: bool, refresh: str
) -> None:
    """Chroma's `NotFoundError`, from a collection that a refresh had deleted,
    reached the client instead of the retry message."""
    lock = IndexLock(tmp_path / "hub", REFRESH_LOCK, exclusive=True)
    failure = RuntimeError("Collection [...] does not exist.")
    answer: Any = [] if name in SEARCHES else {"a": 1}

    def read(*_: Any) -> Any:
        if refresh != "none":
            lock.acquire()
        if refresh == "finished":
            lock.release()
        if fails:
            raise failure
        return answer

    inner = MagicMock()
    getattr(inner, f"{name}_sync" if name in SEARCHES else name).side_effect = read
    store = ReopeningIndexStore(tmp_path / "hub", lambda: inner)
    store.open_now()

    async def call() -> Any:
        if name in SEARCHES:
            return await asyncio.wait_for(_search(store, name), WAIT)
        return getattr(store, name)()

    try:
        if refresh == "none" and not fails:
            assert await call() == answer
        elif refresh == "none":
            with pytest.raises(RuntimeError) as raised:
                await call()
            assert raised.value is failure
        else:
            # Not the parent class: that one makes a starting `serve` exit 2.
            with pytest.raises(RefreshInProgressError) as refused:
                await call()
            assert str(refused.value) == (
                REFRESH_IN_PROGRESS_MESSAGE if refresh == "running" else REOPEN_PENDING_MESSAGE
            )
            assert refused.value.__cause__ is (failure if fails else None)
        assert store.close(WAIT), "the read gave its handle back"
    finally:
        lock.release()


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("first", SEARCHES)
async def test_a_read_that_finds_a_refreshs_own_writes_is_refused(
    tmp_path: Path, first: str, running: bool
) -> None:
    """Both reads of a search had the index before the refresh began, so only a
    check after the read can tell that the second one saw its records."""
    (second,) = set(SEARCHES) - {first}
    config = StorageConfig(data_dir=tmp_path / "hub")
    refresh = IndexLock(config.data_dir, REFRESH_LOCK, exclusive=True)
    writer = IndexStore(config, create=True)
    gate = Gate()
    try:
        await writer.upsert([_make_record("a", embedding=[1.0, 0.0], content="x old")])
        index = IndexStore(config)
        read = getattr(index, f"{second}_sync")

        def delayed(query: IndexQuery) -> Any:
            gate.block()
            return read(query)

        setattr(index, f"{second}_sync", delayed)
        store = ReopeningIndexStore(config.data_dir, lambda: index)
        snapshot = store.snapshot()
        late = asyncio.ensure_future(getattr(snapshot, second)(_query()))
        await until(gate.entered.is_set)
        early = await asyncio.wait_for(getattr(snapshot, first)(_query()), WAIT)
        assert [hit.chunk.content for hit in early] == ["x old"]

        refresh.acquire()
        await writer.upsert([_make_record("a", embedding=[1.0, 0.0], content="x new")])
        assert [hit.chunk.content for hit in read(_query())] == ["x new"]
        if not running:
            refresh.release()
        gate.release.set()

        with pytest.raises(IndexUnavailableError) as refused:
            await asyncio.wait_for(late, WAIT)
        assert str(refused.value) == (
            REFRESH_IN_PROGRESS_MESSAGE if running else REOPEN_PENDING_MESSAGE
        )
        assert store.close(WAIT)
    finally:
        gate.release.set()
        refresh.release()
        writer.close()
