"""Service interface protocols for the Pipecat Context Hub.

Parallel agents code against these protocols and use mocks in unit tests.
Concrete implementations are wired together during integration (T8).
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any, Protocol

from pipecat_context_hub.shared.index_metadata import ServedVersion
from pipecat_context_hub.shared.types import (
    ChunkedRecord,
    GetCodeSnippetInput,
    GetCodeSnippetOutput,
    GetDocInput,
    GetDocOutput,
    GetExampleInput,
    GetExampleOutput,
    IndexQuery,
    IndexResult,
    IngestResult,
    SearchApiInput,
    SearchApiOutput,
    SearchDocsInput,
    SearchDocsOutput,
    SearchExamplesInput,
    SearchExamplesOutput,
)

# ---------------------------------------------------------------------------
# Index service protocols
# ---------------------------------------------------------------------------

# Synthetic key ``get_counts_by_repo`` adds for crawled doc chunks (they have
# no repo). Not a repo: readers that list repos must skip it.
DOCS_COUNT_KEY = "docs.pipecat.ai"


class IndexWriter(Protocol):
    """Writes chunked records into the index store."""

    async def upsert(self, records: list[ChunkedRecord]) -> int:
        """Insert or update records. Returns count of records written."""
        ...

    async def delete_by_source(self, source_url: str) -> int:
        """Delete all records from a given source. Returns count deleted."""
        ...


class IndexReader(Protocol):
    """Reads from the index store."""

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        """Return results ranked by embedding similarity."""
        ...

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        """Return results ranked by FTS5 keyword relevance.

        Only a lookup by ``chunk_id`` returns ``readme_content`` in the metadata of its
        record. Every other read leaves the key out.
        """
        ...

    def snapshot(self) -> IndexReader:
        """A reader for the reads of one search, which must not span two indexes.

        A reader that never replaces its index returns itself.
        """
        ...

    def served_version(self) -> ServedVersion | None:
        """The version that the index answers for, or None for the index of ``refresh``."""
        ...


class NoVersion:
    """The ``served_version`` of every index that is not one of ``builds create``."""

    def served_version(self) -> ServedVersion | None:
        return None


class ServingIndex(IndexReader, Protocol):
    """The read surface ``serve`` exposes to tool handlers.

    Satisfied by ``IndexStore``, by ``serve``'s reopening handle and by
    ``PostgresServingIndex``.
    """

    @property
    def location(self) -> str:
        """Where the index is, for ``get_hub_status``: its directory, or the address of
        its database without the user and the password."""
        ...

    def one_state(self) -> AbstractContextManager[object]:
        """Hold the index for several synchronous reads whose results are combined.

        They all come from one state of it, or the block raises
        ``IndexUnavailableError``, also where the caller has swallowed the refusal of a
        read. A search uses :meth:`snapshot` instead.
        """
        ...

    def get_index_stats(self) -> dict[str, Any]:
        """Return index statistics (counts by type, total, commit SHAs)."""
        ...

    def get_all_metadata(self) -> dict[str, str]:
        """Return all persistent index metadata as a dict."""
        ...

    def get_counts_by_repo(self) -> dict[str, int]:
        """Return the number of indexed records per repo.

        Keys are each repo's configured slug verbatim (not casefolded), plus the
        synthetic :data:`DOCS_COUNT_KEY` for crawled doc chunks (no repo) when any
        exist; that key is not a repo. Each record is counted under one key.
        """
        ...


class ManagedIndex(ServingIndex, Protocol):
    """A :class:`ServingIndex` whose lifetime ``serve`` manages."""

    def one_call(self) -> AbstractContextManager[object]:
        """Surround a whole tool call, so that all its reads come from one index if this
        storage can keep the old one. If not, it does nothing."""
        ...

    def open_now(self) -> None:
        """Make the index ready, or raise ``IndexUnavailableError`` with the reason."""
        ...

    def unavailable_reason(self) -> str | None:
        """Why a tool call cannot be answered now, or None."""
        ...

    def close(self, wait_secs: float = 0.0) -> bool:
        """Close, waiting at most *wait_secs* for reads. False if some still run."""
        ...


class FatalIndexError(RuntimeError):
    """The index is unsafe to keep using (incompatible or corrupt), or its database is lost.

    Raised by any use of an ``IndexWriter`` (or on open). Ingesters and ``refresh`` must
    re-raise it rather than record it as one more per-source error, so a refresh stops
    instead of going on to every remaining source.
    """


class IndexUnavailableError(RuntimeError):
    """The index cannot serve this call right now; ``str(exc)`` says why.

    The message is meant for the calling agent (e.g. "retry in 60-120
    seconds" while a refresh rewrites the index, or how to rebuild an empty
    or unreadable index).
    """


# ---------------------------------------------------------------------------
# Retrieval service protocol
# ---------------------------------------------------------------------------


class Retriever(Protocol):
    """High-level retrieval interface consumed by MCP tool handlers."""

    async def search_docs(self, input: SearchDocsInput) -> SearchDocsOutput: ...

    async def get_doc(self, input: GetDocInput) -> GetDocOutput: ...

    async def search_examples(self, input: SearchExamplesInput) -> SearchExamplesOutput: ...

    async def get_example(self, input: GetExampleInput) -> GetExampleOutput: ...

    async def get_code_snippet(self, input: GetCodeSnippetInput) -> GetCodeSnippetOutput: ...

    async def search_api(self, input: SearchApiInput) -> SearchApiOutput: ...


# ---------------------------------------------------------------------------
# Ingestion service protocol
# ---------------------------------------------------------------------------


class Ingester(Protocol):
    """Ingestion interface for crawling a source and writing to the index."""

    async def ingest(self) -> IngestResult:
        """Run a full ingestion pass."""
        ...
