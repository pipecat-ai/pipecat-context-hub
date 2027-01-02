"""An index handle for ``serve`` that is dropped and reopened after a refresh.

``serve`` holds one index handle for days. A ``refresh`` rewrites the Chroma
files underneath it, so the long-lived handle then serves a stale in-memory
graph, and (per the 2026-10-15 spikes) opening an index mid-write is a likely
trigger for the graph corruption in chroma#7510. This handle lets ``serve``
(a) start without opening the index while a refresh is running, (b) notice
any refresh since it opened (the refresh lock file's generation) and reopen,
and (c) never open while a refresh runs: every open happens under
:func:`refresh_excluded`.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pipecat_context_hub.shared.env_keys import DATABASE_URL_ENV, INDEX_VERSION_ENV
from pipecat_context_hub.shared.index_lock import (
    REFRESH_IN_PROGRESS_MESSAGE,
    RefreshInProgressError,
    refresh_excluded,
    refresh_generation,
    refresh_in_progress,
)
from pipecat_context_hub.shared.index_metadata import rebuild_command
from pipecat_context_hub.shared.interfaces import IndexUnavailableError, NoVersion
from pipecat_context_hub.shared.paths import redact_home_in_text, shown_path
from pipecat_context_hub.shared.support_links import bug_report_hint
from pipecat_context_hub.shared.terminal import shown
from pipecat_context_hub.shared.types import IndexQuery, IndexResult
from pipecat_context_hub.shared.versioning import LOCAL_INDEX

if TYPE_CHECKING:
    from pipecat_context_hub.services.index.postgres import PostgresServingIndex
    from pipecat_context_hub.services.index.store import IndexStore
    from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap
    from pipecat_context_hub.shared.config import StorageConfig

logger = logging.getLogger(__name__)

_V = TypeVar("_V")

REOPEN_PENDING_MESSAGE = (
    "The Pipecat context index was just rebuilt by a `refresh`, and the server is "
    "switching to it once a call still using the old one finishes. Retry in a few seconds."
)
CLOSED_MESSAGE = "The Pipecat context hub is shutting down and its index is closed."


def open_ready_index_store(storage: StorageConfig) -> IndexStore:
    """Open the index for reading and check it can answer queries.

    The one reader open path: ``serve``'s first open and every reopen, each
    one-shot CLI query and (both through :func:`open_index_for_reading`) the
    dashboard scripts. The caller holds :func:`refresh_excluded` (``serve``
    holds it around more than this open).
    Raises ``IndexUnavailableError`` (after closing whatever came up) when the
    index is missing, incompatible, unreadable, mid-compaction, or empty (either
    half); its message is the home-redacted operator guidance, ending with the
    bug-report hint.
    """
    from pipecat_context_hub.services.index import IncompatibleIndexFormatError
    from pipecat_context_hub.services.index.errors import (
        RESET_INDEX_REMEDIATION,
        IndexNotBuiltError,
    )
    from pipecat_context_hub.services.index.fts import is_transient_open_error
    from pipecat_context_hub.services.index.store import IndexStore as _IndexStore

    store: IndexStore | None = None
    try:
        store = _IndexStore(storage, create=False)  # a reader never creates the index
        if int(store.get_index_stats().get("total", 0)) == 0:
            raise IndexNotBuiltError(storage.data_dir)
    except Exception as exc:
        if store is not None:
            with contextlib.suppress(Exception):
                store.close()
        if isinstance(exc, (IncompatibleIndexFormatError, IndexUnavailableError)):
            # Typed errors carry their own remediation (an incompatible or
            # corrupt graph: reset; an interrupted compaction: refresh).
            message = redact_home_in_text(str(exc))
        elif is_transient_open_error(exc):
            # Busy, locked, I/O or permissions: the index may be healthy, so
            # never advise deleting it (refresh gives no reset advice either).
            message = (
                f"Failed to open index at {shown_path(storage.data_dir)}: "
                f"{redact_home_in_text(str(exc))}. This looks temporary (busy, locked, "
                "I/O or permissions): check the index files are readable, then retry."
            )
        else:
            message = (
                f"Failed to open index at {shown_path(storage.data_dir)}: "
                f"{redact_home_in_text(str(exc))}. {RESET_INDEX_REMEDIATION}"
            )
        raise IndexUnavailableError(f"{message} {bug_report_hint()}") from exc
    return store


def open_serving_index(storage: StorageConfig) -> ReopeningIndexStore | PostgresServingIndex:
    """The index handle for ``serve``, in the configured storage.

    It may still be unopened: call ``open_now()`` before the first read.
    """
    _require_database_for_version(storage)
    if storage.database_url is not None:
        return open_postgres_reader(storage)
    return ReopeningIndexStore(storage.data_dir, lambda: open_ready_index_store(storage))


def open_postgres_reader(storage: StorageConfig) -> PostgresServingIndex:
    """Connect to the configured database, or raise ``IndexUnavailableError``."""
    index: PostgresServingIndex = load_postgres_backend().PostgresServingIndex(storage)
    return index


def load_postgres_backend() -> ModuleType:
    """The Postgres module, whose driver is an optional extra."""
    try:
        from pipecat_context_hub.services.index import postgres
    except ImportError as exc:
        raise IndexUnavailableError(
            f"PIPECAT_HUB_DATABASE_URL is set, but the Postgres driver cannot be loaded ({exc}). "
            'Install it with: pip install "pipecat-ai-context-hub[postgres]"'
        ) from exc
    return postgres


def load_deprecation_map(
    storage: StorageConfig, index: IndexStore | ReopeningIndexStore | PostgresServingIndex
) -> DeprecationMap:
    """The deprecation map that belongs to *index*: a file, or for a version that
    ``builds create`` made, a part of its build. Only this decides which, and the map says
    where it was looked for and what makes it again."""
    from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

    if storage.database_url is None or storage.index_version == LOCAL_INDEX:
        path = storage.deprecation_map_for(index.get_all_metadata)
        found = DeprecationMap.load(path)
        found.source = shown_path(path)
        return found
    text = cast("PostgresServingIndex", index).deprecation_map_json()
    try:
        found = DeprecationMap(load_error="missing")
        if text is not None:
            found = DeprecationMap.from_json(text)
    except ValueError:
        found = DeprecationMap(load_error="unreadable")
    found.source = index.location
    if found.load_error is not None:
        found.rebuilt_by = rebuild_command(index)
    return found


def _require_database_for_version(storage: StorageConfig) -> None:
    """Refuse to answer for a version from the index in the data dir, which is not one."""
    if storage.database_url is None and storage.index_version != LOCAL_INDEX:
        raise IndexUnavailableError(
            f"{INDEX_VERSION_ENV} is {shown(storage.index_version)}, but {DATABASE_URL_ENV} is "
            "not set. Versions are in a Postgres database only."
        )


def open_index_for_reading(storage: StorageConfig) -> IndexStore | PostgresServingIndex:
    """The ready index in the configured storage, for the one-shot commands and the
    dashboard scripts.

    Embedded storage is opened under :func:`refresh_excluded`, so a running
    refresh raises ``RefreshInProgressError``. Postgres stays readable during one.
    """
    _require_database_for_version(storage)
    if storage.database_url is not None:
        index = open_postgres_reader(storage)
        try:
            index.open_now()
            index.pin()
        except BaseException:
            index.close()
            raise
        return index
    with refresh_excluded(storage.data_dir):
        return open_ready_index_store(storage)


@dataclass
class _Handle:
    store: IndexStore
    # refresh_generation() when this store was opened; any later refresh
    # start changes it.
    generation: tuple[int, int, int] | None
    users: int = 0
    retired: bool = False
    # Results of whole-table counts, by name, each with the data version it was
    # taken at. The generation above is not enough: a refresh that cannot create
    # or open its lock file writes without changing it.
    counts: dict[str, tuple[int, Any]] = field(default_factory=dict)


class IndexSnapshot(NoVersion):
    """Reads that all come from one state of the index, or fail with a retry message.

    A read is refused if the index was reopened since the first one, or if a
    ``refresh`` has started since the index was opened. It holds no use of the
    index between reads, so a slow search never delays a reopen or a close; it
    keeps the first handle only to notice a reopen.

    A ``refresh`` that cannot use its lock file (it warns about that) is not
    noticed, so a search during one can still mix old and new records.
    """

    def __init__(self, index: ReopeningIndexStore) -> None:
        self._index = index
        self._handle: _Handle | None = None
        self._lock = threading.Lock()

    def snapshot(self) -> IndexSnapshot:
        return self

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        return await asyncio.to_thread(self._read, lambda store: store.vector_search_sync(query))

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        return await asyncio.to_thread(self._read, lambda store: store.keyword_search_sync(query))

    # Acquire, search and release all run in one worker thread: a reopen never
    # blocks the event loop, and a cancelled caller cannot release the handle
    # while its read still runs.
    def _read(self, search: Callable[[IndexStore], list[IndexResult]]) -> list[IndexResult]:
        with self._index._using() as handle:
            with self._lock:
                if self._handle is None:
                    self._handle = handle
            if self._handle is not handle:
                raise IndexUnavailableError(REOPEN_PENDING_MESSAGE)
            return search(handle.store)


class ReopeningIndexStore(NoVersion):
    """Lazily opened, replaceable read handle satisfying ``ServingIndex``.

    *opener* builds a ready ``IndexStore`` or raises ``IndexUnavailableError``
    with the message for the caller; it runs for the initial open and every
    reopen, so a reopened index gets the same readiness checks as startup.

    Each read checks the store out for the duration of the call. There is only
    ever one store: one made stale by a refresh is closed once no call is still
    using it, and only then is the next one opened (until then calls get
    ``REOPEN_PENDING_MESSAGE``). Opening it earlier would not help: Chroma
    hands every client on a path the same native System, so the new client
    would serve the stale graph.
    """

    def __init__(self, data_dir: Path, opener: Callable[[], IndexStore]) -> None:
        self._data_dir = data_dir
        self._opener = opener
        self._handle: _Handle | None = None
        self._closed = False
        self._open_listeners: list[Callable[[], None]] = []
        self._lock = threading.RLock()
        # Notified when a handle's last user leaves.
        self._idle = threading.Condition(self._lock)

    @property
    def data_dir(self) -> Path:
        """The index data directory. Never opens the index."""
        return self._data_dir

    @property
    def location(self) -> str:
        """The data directory, as ``get_hub_status`` reports it."""
        return str(self._data_dir)

    def add_open_listener(self, listener: Callable[[], None]) -> None:
        """Run *listener* after every later (re)open, still under the refresh hold.

        For state that a refresh rewrites alongside the index (the
        deprecation map), so it is reloaded together with the index.
        """
        self._open_listeners.append(listener)

    def open_now(self) -> None:
        """Open the index if it is not open (or a refresh made it stale).

        Raises ``IndexUnavailableError`` (``RefreshInProgressError`` while a
        refresh runs) with the caller-facing reason.
        """
        self._release(self._acquire())

    def unavailable_reason(self) -> str | None:
        """Gate run before every tool call: a message to answer with, or None.

        While a refresh runs this answers "retry in 60-120 seconds" without
        touching the index. Otherwise it (re)opens the index if needed, so a
        refresh that started and finished between two calls is still noticed.
        After :meth:`close` it answers ``CLOSED_MESSAGE``, refresh or not.
        """
        if self._closed:
            return CLOSED_MESSAGE
        if refresh_in_progress(self._data_dir):
            return REFRESH_IN_PROGRESS_MESSAGE
        try:
            self.open_now()
        except IndexUnavailableError as exc:
            return str(exc)
        return None

    # -- ServingIndex ------------------------------------------------------

    def snapshot(self) -> IndexSnapshot:
        """A reader for one search: see :class:`IndexSnapshot`."""
        return IndexSnapshot(self)

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        return await self.snapshot().vector_search(query)

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        return await self.snapshot().keyword_search(query)

    @contextmanager
    def one_state(self) -> Iterator[None]:
        # A read inside cannot reopen the index, because this use holds it, and
        # the check at the end covers a refusal that the caller has swallowed.
        with self._using():
            yield

    def one_call(self) -> contextlib.AbstractContextManager[None]:
        # Holding the index for a slow search would delay a reopen. The generation
        # refuses a read that no longer fits instead.
        return contextlib.nullcontext()

    def get_index_stats(self) -> dict[str, Any]:
        return self._counted("stats", lambda store: store.get_index_stats())

    def get_all_metadata(self) -> dict[str, str]:
        with self._using() as handle:
            return handle.store.get_all_metadata()

    def get_counts_by_repo(self) -> dict[str, int]:
        return self._counted("by_repo", lambda store: store.get_counts_by_repo())

    def close(self, wait_secs: float = 0.0) -> bool:
        """Close the current store (shutdown) and report whether it was closed.

        Waits at most *wait_secs* (for the lock and then for current users) and
        returns ``False``, closing nothing, if the store is still in use or
        another thread still holds the lock. With 0 even a brief hold counts,
        so pass a small wait when a clean close matters.
        Either way this is terminal: a call arriving afterwards gets
        ``CLOSED_MESSAGE`` rather than reopening an index nobody will close
        again.
        """
        # Marked before the lock: a slow reopen holds it, and new calls must
        # be refused meanwhile.
        self._closed = True
        wait_secs = min(max(wait_secs, 0.0), threading.TIMEOUT_MAX)
        deadline = time.monotonic() + wait_secs
        if not self._lock.acquire(timeout=wait_secs):
            return False
        try:
            if not self._idle.wait_for(
                lambda: self._handle is None or not self._handle.users,
                timeout=max(deadline - time.monotonic(), 0.0),
            ):
                return False
            handle, self._handle = self._handle, None
            if handle is not None:
                handle.store.close()
            return True
        finally:
            self._lock.release()

    # -- lifecycle ---------------------------------------------------------

    def _counted(self, name: str, count: Callable[[IndexStore], dict[str, _V]]) -> dict[str, _V]:
        """*count*, run again only once another process has written the index.

        It scans the whole table (0.2 s for 63,000 chunks) under the lock
        that keyword searches need.
        """
        with self._using() as handle:
            # Read before counting: a write in between then causes a recount.
            version = handle.store.keyword_data_version()
            cached = handle.counts.get(name)
            if cached is None or cached[0] != version:
                cached = handle.counts[name] = (version, count(handle.store))
            result: dict[str, _V] = copy.deepcopy(cached[1])
            return result

    @contextmanager
    def _using(self) -> Iterator[_Handle]:
        """The open handle, for one read. Every read of the index goes through here.

        If a refresh began since the handle was opened, the read is refused with
        a retry message, whether it returned or failed. That is checked after
        the read: `refresh` changes the generation before it writes anything, so
        an unchanged one means that the read saw only old records.
        """
        handle = self._acquire()
        try:
            try:
                yield handle
            except Exception as exc:
                self._require_unchanged(handle, cause=exc)
                raise
            self._require_unchanged(handle)
        finally:
            self._release(handle)

    def _acquire(self) -> _Handle:
        if self._closed:
            raise IndexUnavailableError(CLOSED_MESSAGE)
        with self._lock:
            if self._closed:
                raise IndexUnavailableError(CLOSED_MESSAGE)
            handle = self._handle
            if (
                handle is not None
                and not handle.retired
                and refresh_generation(self._data_dir) != handle.generation
            ):
                handle.retired = True
            if handle is not None and handle.retired:
                if handle.users:
                    # Chroma shares one native System per path among all open
                    # clients, so a client opened now would reuse the stale
                    # graph this handle loaded. Reopen only once it is closed.
                    raise IndexUnavailableError(REOPEN_PENDING_MESSAGE)
                self._close_quietly(handle)
                self._handle = handle = None
            if handle is None:
                handle = self._open()
                if self._closed:  # close() gave up on the lock during the open
                    self._close_quietly(handle)
                    raise IndexUnavailableError(CLOSED_MESSAGE)
                self._handle = handle
            handle.users += 1
            return handle

    def _require_unchanged(self, handle: _Handle, cause: Exception | None = None) -> None:
        """Raise ``RefreshInProgressError`` if a refresh began since *handle* was opened.

        That type even if the refresh has ended: a later call can succeed, so
        ``serve`` must not give up when this happens while it starts.
        """
        if refresh_generation(self._data_dir) != handle.generation:
            running = refresh_in_progress(self._data_dir)
            raise RefreshInProgressError("" if running else REOPEN_PENDING_MESSAGE) from cause

    def _release(self, handle: _Handle) -> None:
        with self._lock:
            handle.users -= 1
            if handle.users:
                return
            if handle.retired:
                self._close_quietly(handle)
                if self._handle is handle:
                    self._handle = None
            self._idle.notify_all()

    def _open(self) -> _Handle:
        # The hold keeps a refresh from starting until the open (and the
        # listeners) finished, and raises RefreshInProgressError if one runs.
        with refresh_excluded(self._data_dir):
            generation = refresh_generation(self._data_dir)
            store = self._opener()
            for listener in self._open_listeners:
                try:
                    listener()
                except Exception:
                    logger.warning("Index reopen listener failed", exc_info=True)
        return _Handle(store=store, generation=generation)

    @staticmethod
    def _close_quietly(handle: _Handle) -> None:
        try:
            handle.store.close()
        except Exception:
            logger.warning("Failed to close a replaced index store", exc_info=True)
