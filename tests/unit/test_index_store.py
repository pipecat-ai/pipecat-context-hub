"""Tests for the index store: VectorIndex, FTSIndex, and unified IndexStore."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import random
import re
import sqlite3
import tracemalloc
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from unittest.mock import Mock, patch

import pytest

from pipecat_context_hub.services.index.errors import CorruptKeywordIndexError
from pipecat_context_hub.services.index.fts import FTSIndex
from pipecat_context_hub.services.index.store import IndexStore
from pipecat_context_hub.services.index.vector import _CHROMA_BATCH_SIZE, VectorIndex
from pipecat_context_hub.shared.config import StorageConfig
from pipecat_context_hub.shared.types import ChunkedRecord, IndexQuery, IndexResult

EMBEDDING_DIM = 384


def _random_embedding(seed: int = 0) -> list[float]:
    """Generate a deterministic pseudo-random embedding vector."""
    rng = random.Random(seed)
    return [rng.gauss(0, 1) for _ in range(EMBEDDING_DIM)]


def _make_record(
    chunk_id: str = "chunk-1",
    content: str = "Pipecat is a framework for building voice agents.",
    content_type: Literal["doc", "code", "readme", "source"] = "doc",
    source_url: str = "https://docs.pipecat.ai/intro",
    repo: str | None = "pipecat-ai/pipecat",
    path: str = "/docs/intro.md",
    embedding: list[float] | None = None,
    metadata: dict[str, Any] | None = None,
) -> ChunkedRecord:
    if embedding is None:
        embedding = _random_embedding(hash(chunk_id) % 10000)
    return ChunkedRecord(
        chunk_id=chunk_id,
        content=content,
        content_type=content_type,
        source_url=source_url,
        repo=repo,
        path=path,
        indexed_at=datetime.now(tz=UTC),
        embedding=embedding,
        metadata=metadata or {},
    )


def _make_records(
    count: int, source_url: str = "https://docs.pipecat.ai/intro"
) -> list[ChunkedRecord]:
    """Create multiple unique records."""
    return [
        _make_record(
            chunk_id=f"chunk-{i}",
            content=f"Content for chunk {i} about pipecat voice agents.",
            source_url=source_url,
            path=f"/docs/page{i}.md",
            embedding=_random_embedding(i),
        )
        for i in range(count)
    ]


def _docs_site_and_readme_fallback() -> list[ChunkedRecord]:
    """A docs-site chunk (no repo) beside a README-fallback chunk (repo set).

    Both are ``content_type="doc"``; only the docs-site one belongs to the docs
    re-crawl (regression: issue #146).
    """
    return [
        _make_record(chunk_id="site1", repo=None, content="pipecat docs site page"),
        _make_record(
            chunk_id="readme1",
            repo="pipecat-ai/pipecat-client-ios",
            content="pipecat ios client readme",
            source_url="https://github.com/pipecat-ai/pipecat-client-ios/blob/abc/README.md",
            path="README.md",
            metadata={"is_readme_fallback": True},
        ),
        _make_record(chunk_id="c1", content_type="code", content="pipecat code one"),
    ]


# ---------------------------------------------------------------------------
# VectorIndex tests
# ---------------------------------------------------------------------------


class TestVectorIndex:
    @pytest.fixture()
    def vector_index(self, tmp_path: Path) -> Generator[VectorIndex, None, None]:
        index = VectorIndex(tmp_path / "chroma", create=True)
        yield index
        index.close()

    def test_disables_chroma_telemetry(self, tmp_path: Path):
        mock_client = Mock()
        mock_client.list_collections.return_value = []
        mock_client.get_or_create_collection.return_value = Mock()
        mock_client._identifier = "mock-client"

        with patch(
            "pipecat_context_hub.services.index.vector.chromadb.PersistentClient",
            return_value=mock_client,
        ) as persistent_client:
            index = VectorIndex(tmp_path / "chroma", create=True)
            index.close()

        settings = persistent_client.call_args.kwargs["settings"]
        assert settings.anonymized_telemetry is False
        assert settings.chroma_product_telemetry_impl == (
            "pipecat_context_hub.services.index.vector.NoOpProductTelemetryClient"
        )

    def test_upsert_and_search(self, vector_index: VectorIndex):
        records = _make_records(3)
        count = vector_index.upsert(records)
        assert count == 3

        query = IndexQuery(
            query_text="pipecat",
            query_embedding=records[0].embedding,
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 3
        assert all(isinstance(r, IndexResult) for r in results)
        assert all(r.match_type == "vector" for r in results)
        # First result should be the most similar (same embedding)
        assert results[0].chunk.chunk_id == "chunk-0"
        assert results[0].score > 0

    def test_upsert_empty(self, vector_index: VectorIndex):
        count = vector_index.upsert([])
        assert count == 0

    def test_upsert_no_embedding(self, vector_index: VectorIndex):
        record = _make_record()
        record.embedding = None
        count = vector_index.upsert([record])
        assert count == 0

    def test_upsert_idempotent(self, vector_index: VectorIndex):
        record = _make_record(chunk_id="idem-1", content="original content")
        vector_index.upsert([record])

        # Upsert again with updated content
        updated = _make_record(chunk_id="idem-1", content="updated content")
        vector_index.upsert([updated])

        query = IndexQuery(
            query_text="test",
            query_embedding=updated.embedding,
            limit=10,
        )
        results = vector_index.search(query)
        # Should have exactly 1, not 2
        assert len(results) == 1
        assert results[0].chunk.content == "updated content"

    def test_delete_by_source(self, vector_index: VectorIndex):
        records = [
            _make_record(chunk_id="a1", source_url="https://a.com"),
            _make_record(chunk_id="a2", source_url="https://a.com"),
            _make_record(chunk_id="b1", source_url="https://b.com"),
        ]
        vector_index.upsert(records)

        deleted = vector_index.delete_by_source("https://a.com")
        assert deleted == 2

        # Only b1 should remain
        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "b1"

    def test_delete_nonexistent_source(self, vector_index: VectorIndex):
        deleted = vector_index.delete_by_source("https://nonexistent.com")
        assert deleted == 0

    def test_delete_by_content_type_without_repo_keeps_repo_scoped_records(
        self, vector_index: VectorIndex
    ):
        vector_index.upsert(_docs_site_and_readme_fallback())

        deleted = vector_index.delete_by_content_type("doc", without_repo=True)
        assert deleted == 1

        remaining = set(vector_index._collection.get(include=[])["ids"])
        assert remaining == {"readme1", "c1"}

    def test_delete_by_content_type_without_repo_above_batch_size(self, vector_index: VectorIndex):
        count = _CHROMA_BATCH_SIZE + 10
        site = [
            _make_record(chunk_id=f"site-{i}", repo=None, embedding=_random_embedding(i))
            for i in range(count)
        ]
        readme = _make_record(chunk_id="readme1", repo="pipecat-ai/pipecat-client-ios")
        vector_index.upsert([*site, readme])

        assert vector_index.delete_by_content_type("doc", without_repo=True) == count
        assert vector_index._collection.get(include=[])["ids"] == ["readme1"]

    def test_delete_by_content_type_without_repo_fails_closed_on_missing_metadatas(
        self, vector_index: VectorIndex, monkeypatch: pytest.MonkeyPatch
    ):
        vector_index.upsert(_docs_site_and_readme_fallback())
        real_get = vector_index._collection.get
        with monkeypatch.context() as mp:
            mp.setattr(
                vector_index._collection,
                "get",
                lambda **kw: {**real_get(**kw), "metadatas": None},
            )
            with pytest.raises(RuntimeError, match="refusing to delete"):
                vector_index.delete_by_content_type("doc", without_repo=True)

        assert set(vector_index._collection.get(include=[])["ids"]) == {"site1", "readme1", "c1"}

    def test_delete_by_content_type_without_repo_fails_closed_on_null_metadata_entry(
        self, vector_index: VectorIndex, monkeypatch: pytest.MonkeyPatch
    ):
        vector_index.upsert(_docs_site_and_readme_fallback())
        real_get = vector_index._collection.get

        def get_with_null_entry(**kw: Any) -> Any:
            result = real_get(**kw)
            # Blank the repo-owned README-fallback record's metadata entry.
            metadatas = [
                None if id_ == "readme1" else meta
                for id_, meta in zip(result["ids"], result["metadatas"], strict=True)
            ]
            return {**result, "metadatas": metadatas}

        with monkeypatch.context() as mp:
            mp.setattr(vector_index._collection, "get", get_with_null_entry)
            with pytest.raises(RuntimeError, match="refusing to delete"):
                vector_index.delete_by_content_type("doc", without_repo=True)

        assert set(vector_index._collection.get(include=[])["ids"]) == {"site1", "readme1", "c1"}

    def test_delete_by_content_type_without_repo_fails_closed_on_short_metadatas(
        self, vector_index: VectorIndex, monkeypatch: pytest.MonkeyPatch
    ):
        """Fewer metadatas than ids: zip(strict=True) would raise anyway, but the
        explicit length check must refuse first, with the diagnostic message."""
        vector_index.upsert(_docs_site_and_readme_fallback())
        real_get = vector_index._collection.get

        def get_with_short_metadatas(**kw: Any) -> Any:
            result = real_get(**kw)
            return {**result, "metadatas": list(result["metadatas"])[:-1]}

        with monkeypatch.context() as mp:
            mp.setattr(vector_index._collection, "get", get_with_short_metadatas)
            with pytest.raises(RuntimeError, match="refusing to delete"):
                vector_index.delete_by_content_type("doc", without_repo=True)

        assert set(vector_index._collection.get(include=[])["ids"]) == {"site1", "readme1", "c1"}

    def test_delete_by_content_type(self, vector_index: VectorIndex):
        records = [
            _make_record(chunk_id="d1", content_type="doc"),
            _make_record(chunk_id="d2", content_type="doc"),
            _make_record(chunk_id="c1", content_type="code"),
        ]
        vector_index.upsert(records)

        deleted = vector_index.delete_by_content_type("doc")
        assert deleted == 2

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.content_type == "code"

    def test_delete_by_repo(self, vector_index: VectorIndex):
        records = [
            _make_record(chunk_id="r1", repo="pipecat-ai/pipecat", content_type="code"),
            _make_record(chunk_id="r2", repo="pipecat-ai/pipecat", content_type="source"),
            _make_record(chunk_id="r3", repo="pipecat-ai/pipecat-examples"),
        ]
        vector_index.upsert(records)

        deleted = vector_index.delete_by_repo("pipecat-ai/pipecat")
        assert deleted == 2

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.repo == "pipecat-ai/pipecat-examples"

    def test_delete_by_repo_nonexistent(self, vector_index: VectorIndex):
        deleted = vector_index.delete_by_repo("nonexistent/repo")
        assert deleted == 0

    def test_search_without_embedding(self, vector_index: VectorIndex):
        query = IndexQuery(query_text="test", limit=10)
        results = vector_index.search(query)
        assert results == []

    def test_filter_by_repo(self, vector_index: VectorIndex):
        records = [
            _make_record(chunk_id="r1", repo="pipecat-ai/pipecat"),
            _make_record(chunk_id="r2", repo="pipecat-ai/pipecat-examples"),
        ]
        vector_index.upsert(records)

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            filters={"repo": "pipecat-ai/pipecat"},
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.repo == "pipecat-ai/pipecat"

    def test_filter_by_content_type(self, vector_index: VectorIndex):
        records = [
            _make_record(chunk_id="d1", content_type="doc"),
            _make_record(chunk_id="c1", content_type="code"),
        ]
        vector_index.upsert(records)

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            filters={"content_type": "code"},
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.content_type == "code"

    def test_filter_by_path_prefix(self, vector_index: VectorIndex):
        records = [
            _make_record(chunk_id="p1", path="/docs/guides/setup.md"),
            _make_record(chunk_id="p2", path="/docs/api/ref.md"),
            _make_record(chunk_id="p3", path="/examples/basic.py"),
        ]
        vector_index.upsert(records)

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            filters={"path": "/docs/"},
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 2
        paths = {r.chunk.path for r in results}
        assert paths == {"/docs/guides/setup.md", "/docs/api/ref.md"}

    def test_filter_by_capability_tags(self, vector_index: VectorIndex):
        records = [
            _make_record(chunk_id="t1", metadata={"capability_tags": ["tts", "stt"]}),
            _make_record(chunk_id="t2", metadata={"capability_tags": ["vision"]}),
        ]
        vector_index.upsert(records)

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            filters={"capability_tags": "tts"},
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "t1"

    def test_clear(self, vector_index: VectorIndex):
        """clear() should drop all records so searches return nothing."""
        vector_index.upsert(_make_records(5))
        vector_index.clear()

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        results = vector_index.search(query)
        assert results == []

    def test_clear_then_upsert(self, vector_index: VectorIndex):
        """Index should be usable after clear()."""
        vector_index.upsert(_make_records(3))
        vector_index.clear()

        new_records = [_make_record(chunk_id="new-1", content="fresh data")]
        vector_index.upsert(new_records)

        query = IndexQuery(
            query_text="test",
            query_embedding=new_records[0].embedding,
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "new-1"

    def test_reset_then_upsert(self, vector_index: VectorIndex):
        """reset() should rebuild persisted storage and allow reuse."""
        vector_index.upsert(_make_records(3))
        vector_index.reset()
        assert vector_index._collection.count() == 0

        new_record = _make_record(chunk_id="reset-1", content="fresh reset data")
        vector_index.upsert([new_record])
        query = IndexQuery(
            query_text="test",
            query_embedding=new_record.embedding,
            limit=10,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "reset-1"

    def test_close_is_idempotent(self, vector_index: VectorIndex):
        """close() can be called more than once."""
        vector_index.close()
        vector_index.close()
        assert vector_index._client is None
        assert vector_index._collection is None

    def test_persistence(self, tmp_path: Path):
        """Verify data survives creating a new VectorIndex on the same path."""
        chroma_path = tmp_path / "chroma"
        idx1 = VectorIndex(chroma_path, create=True)
        records = _make_records(2)
        idx1.upsert(records)

        # Create a new index pointing at the same directory
        idx2 = VectorIndex(chroma_path, create=True)
        query = IndexQuery(
            query_text="test",
            query_embedding=records[0].embedding,
            limit=10,
        )
        results = idx2.search(query)
        assert len(results) == 2
        idx2.close()
        idx1.close()

    def test_get_or_create_preserves_existing_collection(self, tmp_path: Path):
        """get_or_create with explicit hnsw:space must not recreate/empty data.

        chromadb 1.x moved HNSW config to a ``configuration`` API and deprecated
        ``metadata={"hnsw:space": ...}``. Guard against a regression where the
        legacy metadata form silently drops an existing collection's rows
        (risk #11) — re-opening a populated index must keep every record.
        """
        chroma_path = tmp_path / "chroma"
        idx1 = VectorIndex(chroma_path, create=True)
        records = _make_records(3)
        known_id = records[0].chunk_id
        idx1.upsert(records)
        idx1.close()

        # Re-open: _open_client calls get_or_create_collection with cosine.
        idx2 = VectorIndex(chroma_path, create=True)
        query = IndexQuery(query_text="test", query_embedding=records[0].embedding, limit=10)
        results = idx2.search(query)
        assert len(results) == 3, "get_or_create dropped rows on reopen"
        assert any(r.chunk.chunk_id == known_id for r in results)
        idx2.close()


# ---------------------------------------------------------------------------
# ChromaDB batch stress tests
# ---------------------------------------------------------------------------


class TestVectorIndexBatchStress:
    """Stress tests for ChromaDB batch operations above _CHROMA_BATCH_SIZE.

    These verify that upsert, delete_by_content_type, and delete_by_source
    work correctly when record counts exceed ChromaDB's per-call limit.
    """

    # Just over the batch size to trigger multi-batch code paths.
    OVER_LIMIT = _CHROMA_BATCH_SIZE + 100

    @pytest.fixture()
    def vector_index(self, tmp_path: Path) -> Generator[VectorIndex, None, None]:
        index = VectorIndex(tmp_path / "chroma", create=True)
        yield index
        index.close()

    @pytest.mark.benchmark
    def test_upsert_above_batch_size(self, vector_index: VectorIndex):
        """Upsert more records than _CHROMA_BATCH_SIZE without error."""
        records = _make_records(self.OVER_LIMIT)
        count = vector_index.upsert(records)
        assert count == self.OVER_LIMIT
        assert vector_index._collection.count() == self.OVER_LIMIT

    @pytest.mark.benchmark
    def test_delete_by_content_type_above_batch_size(self, vector_index: VectorIndex):
        """Delete more records than _CHROMA_BATCH_SIZE by content_type."""
        records = [
            _make_record(
                chunk_id=f"doc-{i}",
                content=f"doc content {i}",
                content_type="doc",
                embedding=_random_embedding(i),
            )
            for i in range(self.OVER_LIMIT)
        ]
        # Add a few code records that should survive the delete
        survivors = [
            _make_record(
                chunk_id=f"code-{i}",
                content=f"code content {i}",
                content_type="code",
                embedding=_random_embedding(self.OVER_LIMIT + i),
            )
            for i in range(3)
        ]
        vector_index.upsert(records + survivors)
        assert vector_index._collection.count() == self.OVER_LIMIT + 3

        deleted = vector_index.delete_by_content_type("doc")
        assert deleted == self.OVER_LIMIT
        assert vector_index._collection.count() == 3

    @pytest.mark.benchmark
    def test_delete_by_source_above_batch_size(self, vector_index: VectorIndex):
        """Delete more records than _CHROMA_BATCH_SIZE by source URL."""
        source_url = "https://example.com/big-source"
        records = [
            _make_record(
                chunk_id=f"src-{i}",
                content=f"source content {i}",
                source_url=source_url,
                embedding=_random_embedding(i),
            )
            for i in range(self.OVER_LIMIT)
        ]
        other = _make_record(
            chunk_id="other-1",
            content="other content",
            source_url="https://example.com/other",
            embedding=_random_embedding(self.OVER_LIMIT + 1),
        )
        vector_index.upsert(records + [other])
        assert vector_index._collection.count() == self.OVER_LIMIT + 1

        deleted = vector_index.delete_by_source(source_url)
        assert deleted == self.OVER_LIMIT
        assert vector_index._collection.count() == 1

    @pytest.mark.benchmark
    def test_upsert_then_search_above_batch_size(self, vector_index: VectorIndex):
        """Records upserted in multiple batches are all searchable."""
        records = _make_records(self.OVER_LIMIT)
        vector_index.upsert(records)

        # Search for a record from the second batch
        target_idx = _CHROMA_BATCH_SIZE + 50
        query = IndexQuery(
            query_text="test",
            query_embedding=records[target_idx].embedding,
            limit=1,
        )
        results = vector_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == f"chunk-{target_idx}"


# ---------------------------------------------------------------------------
# FTSIndex tests
# ---------------------------------------------------------------------------


# What the metadata around a README, and the README, can hold. In SQL it is removed from the
# text of the JSON, so quotes, escapes, look-alikes and the place of the key matter.
_README = "readme_content"
_AROUND_README: list[dict[str, Any]] = [
    {},
    {"a": 1, "z": [True, None, 1.5, "é漢😀"]},
    {"a": 1, _README: "# plain\n" * 9000, "z": "last"},
    {_README: "é漢😀" * 9000, "z": 1},
    {"a": 1, _README: "\\"},
    {_README: ""},
    {_README: None, "a": 1},
    {_README: '"' * 9000 + "\\" * 9001, "a": "b"},
    {"a": "\0", _README: "\0\x01" * 9000, "z": "\ud800"},
    {_README: "half \ud800 pair", "a": [_README]},
    {"a": f'"{_README}": "kept" \\', _README: f'"{_README}": "in" \\', "z": f'"{_README}'},
    {"a": f', "{_README}": "', "z": f'", "{_README}": "kept"'},
]
README_RECORDS = [
    _make_record(f"readme-{i}", source_url="https://example.com/readme", metadata=metadata)
    for i, metadata in enumerate(_AROUND_README)
]


_README_URL = "https://example.com/readme"
# Every read by metadata filters alone: of a file, of a page by its path, and of a type.
README_FILTER_READS = [
    IndexQuery(query_text="", filters=filters, filter_only=True, limit=100)
    for filters in ({"source_url": _README_URL}, {"path": "/docs/"}, {"content_type": "doc"})
]


def assert_only_the_lookup_by_id_has_a_readme(
    keyword_search: Callable[[IndexQuery], list[IndexResult]],
    vector_search: Callable[[IndexQuery], list[IndexResult]],
) -> None:
    """Over an index that holds ``README_RECORDS``."""
    without: list[ChunkedRecord] = []
    for record in README_RECORDS:
        for filter_only in (False, True):
            query = IndexQuery(
                query_text="", filters={"chunk_id": record.chunk_id}, filter_only=filter_only
            )
            (found,) = keyword_search(query)
            assert (found.chunk.metadata, found.score) == (record.metadata, 1.0)
        metadata = {k: v for k, v in found.chunk.metadata.items() if k != _README}
        without.append(found.chunk.model_copy(update={"metadata": metadata}))

    for query in README_FILTER_READS:
        got = keyword_search(query)
        assert [result.chunk for result in got] == without, query.filters
        assert {result.score for result in got} == {1.0}

    # The records have the same text, so their scores tie and their order says nothing.
    ranked = keyword_search(IndexQuery(query_text="pipecat", limit=100))
    assert sorted((r.chunk for r in ranked), key=lambda c: c.chunk_id) == sorted(
        without, key=lambda c: c.chunk_id
    )
    assert len({r.score for r in ranked}) == 1 and ranked[0].score > 0

    query = IndexQuery(query_text="q", query_embedding=_random_embedding(), limit=100)
    nearest = vector_search(query)
    assert {r.chunk.chunk_id for r in nearest} == {r.chunk_id for r in README_RECORDS}
    assert not any(_README in r.chunk.metadata for r in nearest)


def _fts_row(chunk_id: str, content: str = "old") -> ChunkedRecord:
    return _make_record(
        chunk_id=chunk_id, content=content, content_type="code", source_url="s", repo="r"
    )


_OLD, _ZERO = {"a": "old", "b": "old"}, {"a": "0", "b": "0"}
# Every write of `FTSIndex`, with the records and the metadata after it.
FTS_WRITES: dict[str, tuple[Callable[[FTSIndex], object], dict[str, str], dict[str, str]]] = {
    "clear": (lambda i: i.clear(), {}, _ZERO),
    "clear_metadata": (lambda i: i.clear_metadata(), _OLD, {}),
    "convert_readmes": (lambda i: i.convert_readmes(), _OLD, _ZERO),
    "upsert": (
        lambda i: i.upsert([_fts_row("a", "new"), _fts_row("b", "new")]),
        {"a": "new", "b": "new"},
        _ZERO,
    ),
    "delete_by_content_type": (lambda i: i.delete_by_content_type("code"), {}, _ZERO),
    "delete_by_repo": (lambda i: i.delete_by_repo("r"), {}, _ZERO),
    "delete_by_source": (lambda i: i.delete_by_source("s"), {}, _ZERO),
    "set_metadata": (lambda i: i.set_metadata("b", "1"), _OLD, {"a": "0", "b": "1"}),
    "delete_metadata": (lambda i: i.delete_metadata("b"), _OLD, {"a": "0"}),
    "set_metadata_batch": (
        lambda i: i.set_metadata_batch({"a": "1", "b": "1"}),
        _OLD,
        {"a": "1", "b": "1"},
    ),
    "set_metadata_batch with a delete": (
        lambda i: i.set_metadata_batch({"a": "1"}, delete_keys=["b"]),
        _OLD,
        {"a": "1"},
    ),
}


class TestFTSIndex:
    @pytest.fixture()
    def fts_index(self, tmp_path: Path) -> Generator[FTSIndex, None, None]:
        index = FTSIndex(tmp_path / "metadata.db", create=True)
        yield index
        index.close()

    def test_upsert_and_search(self, fts_index: FTSIndex):
        records = _make_records(3)
        count = fts_index.upsert(records)
        assert count == 3

        query = IndexQuery(query_text="pipecat voice", limit=10)
        results = fts_index.search(query)
        assert len(results) == 3
        assert all(r.match_type == "keyword" for r in results)
        assert all(r.score > 0 for r in results)

    def test_upsert_empty(self, fts_index: FTSIndex):
        count = fts_index.upsert([])
        assert count == 0

    def test_upsert_idempotent(self, fts_index: FTSIndex):
        record = _make_record(chunk_id="idem-1", content="original pipecat content")
        fts_index.upsert([record])

        updated = _make_record(chunk_id="idem-1", content="updated pipecat content")
        fts_index.upsert([updated])

        query = IndexQuery(query_text="pipecat", limit=10)
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.content == "updated pipecat content"

    def test_a_failed_upsert_leaves_nothing(self, fts_index: FTSIndex):
        """The next write that succeeds must not store the first part of the failed one."""
        good, bad = _make_records(2)
        bad = bad.model_copy(update={"metadata": {"not": object()}})
        with pytest.raises(TypeError):
            fts_index.upsert([good, bad])
        fts_index.upsert([_make_record(chunk_id="later", content="pipecat later")])

        results = fts_index.search(IndexQuery(query_text="pipecat", limit=10))
        assert [r.chunk.chunk_id for r in results] == ["later"]

    def test_a_failed_metadata_batch_leaves_nothing(self, fts_index: FTSIndex):
        with pytest.raises(sqlite3.Error):
            fts_index.set_metadata_batch({"a": "1", "b": object()})  # type: ignore[dict-item]
        fts_index.set_metadata("later", "1")
        assert fts_index.get_all_metadata() == {"later": "1"}

    @pytest.mark.parametrize("failure", ["statement", "COMMIT", None])
    @pytest.mark.parametrize("call", FTS_WRITES)
    def test_a_write_is_stored_whole_or_not_at_all(
        self, fts_index: FTSIndex, call: str, failure: str | None
    ):
        """And at once: a later write must not store what an earlier one has left."""
        # Imported here: that module imports this one.
        from tests.unit._readme_cases import (
            assert_readme_invariant,
            dump_index,
            old_hub_upsert,
            readme_copies,
        )

        write, chunks, metadata = FTS_WRITES[call]
        fts_index.upsert([_fts_row("a"), _fts_row("b")])
        fts_index.set_metadata_batch({"a": "0", "b": "0"})
        # Rows as an older hub writes them, so that there is something to convert.
        path = fts_index._sqlite_path
        old_hub_upsert(
            path,
            [_fts_row(key).model_copy(update={"metadata": {_README: key}}) for key in "ab"],
        )
        conn = fts_index._conn
        other = sqlite3.connect(fts_index._sqlite_path, timeout=0)

        def stored() -> tuple[dict[str, str], dict[str, str]]:
            words = "SELECT chunk_id FROM chunks_fts f JOIN chunks c ON c.rowid = f.rowid"
            texts = dict(other.execute("SELECT chunk_id, content FROM chunks"))
            for word in ("old", "new"):  # the search table goes with the other one
                found = {row[0] for row in other.execute(f"{words} WHERE f.content MATCH '{word}'")}
                assert found == {key for key, text in texts.items() if text == word}
            return texts, dict(other.execute("SELECT key, value FROM index_metadata"))

        before, rows_before = stored(), dump_index(path)
        assert before == ({"a": "old", "b": "old"}, {"a": "0", "b": "0"})
        if failure == "statement":  # at the row "b", which comes after another one
            for table, key in (("chunks", "chunk_id"), ("index_metadata", "key")):
                for event, row in (("INSERT", "new"), ("DELETE", "old"), ("UPDATE", "old")):
                    conn.execute(
                        f"CREATE TEMP TRIGGER no_{event}_{table} BEFORE {event} ON main.{table}"
                        f" WHEN {row}.{key} = 'b' BEGIN SELECT RAISE(ABORT, 'refused'); END"
                    )
        elif failure == "COMMIT":
            conn.set_authorizer(
                lambda action, what, *_: (
                    sqlite3.SQLITE_DENY
                    if (action, what) == (sqlite3.SQLITE_TRANSACTION, "COMMIT")
                    else sqlite3.SQLITE_OK
                )
            )
        # The conversion says of an error that is not of the moment that the file is unusable.
        error = (sqlite3.Error, CorruptKeywordIndexError)
        with pytest.raises(error) if failure else contextlib.nullcontext():
            write(fts_index)
        conn.set_authorizer(None)
        after = before if failure else (chunks, metadata)
        assert stored() == after
        if failure:
            assert dump_index(path) == rows_before
        else:
            assert_readme_invariant(path)
            if call == "convert_readmes":
                assert readme_copies(path) == []
        assert not conn.in_transaction
        other.execute("BEGIN IMMEDIATE")  # no lock is left either
        other.rollback()

        fts_index.set_metadata("later", "1")
        fts_index.upsert([_fts_row("later")])
        assert stored() == ({**after[0], "later": "old"}, {**after[1], "later": "1"})
        other.close()

    def test_every_write_is_in_the_table_above(self):
        writes = {
            name
            for name, method in vars(FTSIndex).items()
            if inspect.isfunction(method)
            and re.search(r"INSERT INTO|DELETE FROM|UPDATE ", inspect.getsource(method))
        }
        assert writes - {"__init__"} == {call.split()[0] for call in FTS_WRITES}

    def test_a_delete_that_finds_nothing_begins_no_write(self, fts_index: FTSIndex):
        statements: list[str] = []
        fts_index._conn.set_trace_callback(statements.append)
        assert fts_index.delete_by_content_type("code") == 0
        assert fts_index.delete_by_repo("r") == 0
        assert fts_index.delete_by_source("s") == 0
        assert len(statements) == 3 and all(s.startswith("SELECT") for s in statements)

    def test_delete_by_source(self, fts_index: FTSIndex):
        records = [
            _make_record(chunk_id="a1", source_url="https://a.com", content="pipecat a1"),
            _make_record(chunk_id="a2", source_url="https://a.com", content="pipecat a2"),
            _make_record(chunk_id="b1", source_url="https://b.com", content="pipecat b1"),
        ]
        fts_index.upsert(records)

        deleted = fts_index.delete_by_source("https://a.com")
        assert deleted == 2

        query = IndexQuery(query_text="pipecat", limit=10)
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "b1"

    def test_delete_nonexistent_source(self, fts_index: FTSIndex):
        deleted = fts_index.delete_by_source("https://nonexistent.com")
        assert deleted == 0

    def test_delete_by_content_type_without_repo_keeps_repo_scoped_records(
        self, fts_index: FTSIndex
    ):
        fts_index.upsert(_docs_site_and_readme_fallback())

        deleted = fts_index.delete_by_content_type("doc", without_repo=True)
        assert deleted == 1

        results = fts_index.search(IndexQuery(query_text="pipecat", limit=10))
        assert {r.chunk.chunk_id for r in results} == {"readme1", "c1"}

    def test_delete_by_content_type(self, fts_index: FTSIndex):
        records = [
            _make_record(chunk_id="d1", content_type="doc", content="pipecat doc one"),
            _make_record(chunk_id="d2", content_type="doc", content="pipecat doc two"),
            _make_record(chunk_id="c1", content_type="code", content="pipecat code one"),
        ]
        fts_index.upsert(records)

        deleted = fts_index.delete_by_content_type("doc")
        assert deleted == 2

        query = IndexQuery(query_text="pipecat", limit=10)
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.content_type == "code"

    def test_delete_by_repo(self, fts_index: FTSIndex):
        records = [
            _make_record(
                chunk_id="r1",
                repo="pipecat-ai/pipecat",
                content_type="code",
                content="pipecat code r1",
            ),
            _make_record(
                chunk_id="r2",
                repo="pipecat-ai/pipecat",
                content_type="source",
                content="pipecat source r2",
            ),
            _make_record(
                chunk_id="r3", repo="pipecat-ai/pipecat-examples", content="pipecat examples r3"
            ),
        ]
        fts_index.upsert(records)

        deleted = fts_index.delete_by_repo("pipecat-ai/pipecat")
        assert deleted == 2

        query = IndexQuery(query_text="pipecat", limit=10)
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.repo == "pipecat-ai/pipecat-examples"

    def test_delete_by_repo_nonexistent(self, fts_index: FTSIndex):
        deleted = fts_index.delete_by_repo("nonexistent/repo")
        assert deleted == 0

    def test_search_empty_query(self, fts_index: FTSIndex):
        fts_index.upsert(_make_records(1))
        query = IndexQuery(query_text="", limit=10)
        results = fts_index.search(query)
        assert results == []

    def test_search_whitespace_query(self, fts_index: FTSIndex):
        fts_index.upsert(_make_records(1))
        query = IndexQuery(query_text="   ", limit=10)
        results = fts_index.search(query)
        assert results == []

    def test_filter_by_repo(self, fts_index: FTSIndex):
        records = [
            _make_record(chunk_id="r1", repo="pipecat-ai/pipecat", content="pipecat core"),
            _make_record(chunk_id="r2", repo="pipecat-ai/examples", content="pipecat examples"),
        ]
        fts_index.upsert(records)

        query = IndexQuery(
            query_text="pipecat",
            filters={"repo": "pipecat-ai/pipecat"},
            limit=10,
        )
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.repo == "pipecat-ai/pipecat"

    def test_filter_by_content_type(self, fts_index: FTSIndex):
        records = [
            _make_record(chunk_id="d1", content_type="doc", content="pipecat doc"),
            _make_record(chunk_id="c1", content_type="code", content="pipecat code"),
        ]
        fts_index.upsert(records)

        query = IndexQuery(
            query_text="pipecat",
            filters={"content_type": "code"},
            limit=10,
        )
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.content_type == "code"

    def test_filter_by_path_prefix(self, fts_index: FTSIndex):
        records = [
            _make_record(chunk_id="p1", path="/docs/guides/setup.md", content="pipecat setup"),
            _make_record(chunk_id="p2", path="/docs/api/ref.md", content="pipecat api"),
            _make_record(chunk_id="p3", path="/examples/basic.py", content="pipecat example"),
        ]
        fts_index.upsert(records)

        query = IndexQuery(
            query_text="pipecat",
            filters={"path": "/docs/"},
            limit=10,
        )
        results = fts_index.search(query)
        assert len(results) == 2
        paths = {r.chunk.path for r in results}
        assert paths == {"/docs/guides/setup.md", "/docs/api/ref.md"}

    def test_filter_by_source_url_is_exact(self, fts_index: FTSIndex):
        fts_index.upsert(
            [
                _make_record(chunk_id=name, source_url=f"https://github.com/o/r/blob/sha/{name}")
                for name in ("a.ts", "a.tsx", "A.ts")
            ]
        )
        query = IndexQuery(
            query_text="",
            filters={"source_url": "https://github.com/o/r/blob/sha/a.ts"},
            filter_only=True,
        )
        assert [r.chunk.chunk_id for r in fts_index.search(query)] == ["a.ts"]

    def test_only_the_lookup_by_id_returns_a_readme(self, tmp_path: Path):
        store = IndexStore(StorageConfig(data_dir=tmp_path / "both"), create=True)
        try:
            asyncio.run(store.upsert(README_RECORDS))
            assert_only_the_lookup_by_id_has_a_readme(
                store.keyword_search_sync, store.vector_search_sync
            )
        finally:
            store.close()

    @pytest.mark.parametrize("rows", [1, 40])
    @pytest.mark.parametrize(
        "metadata",
        [{"a": 1, _README: "# line\n" * 9000}, {"a": 1}, {}],
        ids=["readme", "none", "{}"],
    )
    def test_filter_only_reads_row_by_row(
        self, fts_index: FTSIndex, metadata: dict[str, Any], rows: int
    ):
        """The memory for what is not returned does not grow with the number of rows."""
        fts_index.upsert(
            [_make_record(str(i), source_url="u", metadata=metadata) for i in range(rows)]
        )
        # SQLite can be built with FTS5 but without JSON (``SQLITE_OMIT_JSON``).
        fts_index._conn.set_authorizer(
            lambda action, _, name, *__: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_FUNCTION and (name or "").startswith("json")
                else sqlite3.SQLITE_OK
            )
        )
        query = IndexQuery(query_text="", filters={"source_url": "u"}, filter_only=True, limit=100)
        tracemalloc.start()
        try:
            got = fts_index.search(query)
            kept, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        left = {k: v for k, v in metadata.items() if k != _README}
        assert [result.chunk.metadata for result in got] == [left] * rows
        # The row before, the row being read and its parsed form: 4 copies at most, never 40.
        assert peak - kept < 4 * 70_000

    def test_a_row_that_cannot_be_read_leaves_no_open_statement(self, tmp_path: Path):
        """An open one would keep its state of the database, and block a checkpoint."""
        path = tmp_path / "metadata.db"
        index = FTSIndex(path, create=True)
        other = sqlite3.connect(path, timeout=0)
        try:
            index.upsert([_make_record(name, source_url="u") for name in ("a", "b", "c")])
            other.execute("UPDATE chunks SET metadata_json = '{' WHERE chunk_id = 'b'")
            other.commit()
            query = IndexQuery(query_text="", filters={"source_url": "u"}, filter_only=True)
            with pytest.raises(json.JSONDecodeError) as error:
                index.search(query)
            busy = other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            assert (error.value.pos, busy) == (1, 0)
        finally:
            other.close()
            index.close()

    def test_filter_by_capability_tags(self, fts_index: FTSIndex):
        records = [
            _make_record(
                chunk_id="t1",
                content="pipecat with tts",
                metadata={"capability_tags": ["tts", "stt"]},
            ),
            _make_record(
                chunk_id="t2",
                content="pipecat with vision",
                metadata={"capability_tags": ["vision"]},
            ),
        ]
        fts_index.upsert(records)

        query = IndexQuery(
            query_text="pipecat",
            filters={"capability_tags": "tts"},
            limit=10,
        )
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "t1"

    def test_clear(self, fts_index: FTSIndex):
        """clear() should drop all records so searches return nothing."""
        fts_index.upsert(_make_records(5))
        fts_index.clear()

        query = IndexQuery(query_text="pipecat", limit=10)
        results = fts_index.search(query)
        assert results == []

    def test_clear_then_upsert(self, fts_index: FTSIndex):
        """Index should be usable after clear()."""
        fts_index.upsert(_make_records(3))
        fts_index.clear()

        new_records = [_make_record(chunk_id="new-1", content="fresh pipecat data")]
        fts_index.upsert(new_records)

        query = IndexQuery(query_text="pipecat", limit=10)
        results = fts_index.search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "new-1"

    def test_persistence(self, tmp_path: Path):
        """Verify data survives creating a new FTSIndex on the same path."""
        db_path = tmp_path / "metadata.db"
        idx1 = FTSIndex(db_path, create=True)
        idx1.upsert([_make_record(content="pipecat persists")])
        idx1.close()

        idx2 = FTSIndex(db_path, create=True)
        query = IndexQuery(query_text="pipecat", limit=10)
        results = idx2.search(query)
        assert len(results) == 1
        idx2.close()

    def test_result_limit(self, fts_index: FTSIndex):
        records = [
            _make_record(chunk_id=f"lim-{i}", content=f"pipecat content {i}") for i in range(5)
        ]
        fts_index.upsert(records)

        query = IndexQuery(query_text="pipecat", limit=2)
        results = fts_index.search(query)
        assert len(results) == 2

    def test_delete_metadata(self, fts_index: FTSIndex):
        fts_index.set_metadata("repo:org/repo:commit_sha", "abc123")
        assert fts_index.get_metadata("repo:org/repo:commit_sha") == "abc123"

        fts_index.delete_metadata("repo:org/repo:commit_sha")
        assert fts_index.get_metadata("repo:org/repo:commit_sha") is None

    def test_delete_metadata_nonexistent(self, fts_index: FTSIndex):
        """Deleting a nonexistent key should not raise."""
        fts_index.delete_metadata("nonexistent:key")

    def test_close_is_idempotent(self, fts_index: FTSIndex):
        """close() can be called more than once."""
        fts_index.close()
        fts_index.close()


# ---------------------------------------------------------------------------
# Unified IndexStore tests
# ---------------------------------------------------------------------------


class TestIndexStoreInitRollback:
    """If Vector construction fails after FTS opens, the FTS handle must be
    closed before the exception propagates."""

    def test_vector_failure_closes_fts(self, tmp_path: Path, monkeypatch):
        from unittest.mock import MagicMock

        from pipecat_context_hub.services.index import store as store_mod

        fake_fts = MagicMock()
        fake_fts.has_records.return_value = False
        monkeypatch.setattr(store_mod, "FTSIndex", MagicMock(return_value=fake_fts))
        monkeypatch.setattr(
            store_mod, "VectorIndex", MagicMock(side_effect=RuntimeError("chroma boom"))
        )

        with pytest.raises(RuntimeError, match="chroma boom"):
            IndexStore(StorageConfig(data_dir=tmp_path / "hub-data"), create=True)
        fake_fts.close.assert_called_once()


def _lose_vector_half(config: StorageConfig, *, records: int = 3, empty_latest: bool) -> None:
    """Build an index with *records*, then lose its ``latest`` collection.

    *empty_latest* leaves an empty ``latest`` in its place (what a refresh
    that recreated it before refusing, or ``get_or_create``, used to leave).
    """
    import asyncio

    from pipecat_context_hub.services.index.vector import COLLECTION_NAME

    store = IndexStore(config, create=True)
    asyncio.run(store.upsert(_make_records(records)))
    store._vector._client.delete_collection(COLLECTION_NAME)
    if empty_latest:
        store._vector._client.create_collection(COLLECTION_NAME)
    store.close()


def _collection_names(config: StorageConfig) -> list[str]:
    from pipecat_context_hub.services.index.chroma_schema import query_chroma_sqlite

    rows = query_chroma_sqlite(
        config.chroma_path, "SELECT name FROM collections ORDER BY name", immutable=True
    )
    return [row[0] for row in rows or ()]


class TestLostVectorHalf:
    """Regression (cli.py:105/115/123, errors.py:131): refresh opened with
    create=True, so a lost ``latest`` was recreated empty *before* the CLI
    compared counts and refused; after that refusal readers (which only
    counted the keyword half) served with vector search silently empty. The
    store now refuses a missing or empty vector half beside a populated
    keyword half, for readers and for a refresh without ``rebuild``, before
    anything is written."""

    def test_refused_refresh_open_writes_nothing(self, tmp_path: Path) -> None:
        """I1: no empty ``latest``, no schema change."""
        from pipecat_context_hub.services.index.errors import MissingVectorCollectionError

        config = StorageConfig(data_dir=tmp_path / "hub-data")
        _lose_vector_half(config, empty_latest=False)
        before = _collection_names(config)

        with pytest.raises(MissingVectorCollectionError, match="refresh --force"):
            IndexStore(config, recover=True, create=True)  # refresh without --force
        assert _collection_names(config) == before
        assert "latest" not in before

    @pytest.mark.parametrize("empty_latest", [False, True])
    def test_reader_refuses_a_lost_vector_half(self, tmp_path: Path, empty_latest: bool) -> None:
        """I2: however the state arose, including a pre-existing empty ``latest``."""
        from pipecat_context_hub.services.index.errors import MissingVectorCollectionError
        from pipecat_context_hub.services.index.reopening import open_ready_index_store
        from pipecat_context_hub.shared.interfaces import IndexUnavailableError

        config = StorageConfig(data_dir=tmp_path / "hub-data")
        _lose_vector_half(config, empty_latest=empty_latest)

        with pytest.raises(MissingVectorCollectionError, match="refresh --force"):
            IndexStore(config)
        with pytest.raises(IndexUnavailableError, match="refresh --force"):
            open_ready_index_store(config)

    def test_reader_with_a_missing_vector_database_says_force(self, tmp_path: Path) -> None:
        """I5: with keyword records, plain ``refresh`` is refused, so a missing
        chroma.sqlite3 must not prescribe it."""
        import shutil

        from pipecat_context_hub.services.index.errors import MissingVectorCollectionError

        config = StorageConfig(data_dir=tmp_path / "hub-data")
        _lose_vector_half(config, empty_latest=False)
        shutil.rmtree(config.chroma_path)

        with pytest.raises(MissingVectorCollectionError, match="refresh --force"):
            IndexStore(config)
        with pytest.raises(MissingVectorCollectionError):
            IndexStore(config, recover=True, create=True)
        assert not config.chroma_path.exists()

    @pytest.mark.parametrize("empty_latest", [False, True])
    def test_rebuild_recreates_it(self, tmp_path: Path, empty_latest: bool) -> None:
        """I4: ``refresh --force`` still opens (and refills) it."""
        config = StorageConfig(data_dir=tmp_path / "hub-data")
        _lose_vector_half(config, empty_latest=empty_latest)

        store = IndexStore(config, recover=True, create=True, rebuild=True)
        try:
            assert store.vector_count() == 0
            assert store.vector_empty
        finally:
            store.close()
        assert _collection_names(config) == ["latest"]

    def test_rebuild_without_create_is_rejected(self, tmp_path: Path) -> None:
        """Regression (store.py:34): ``rebuild=True`` without ``create`` was a
        silent no-op (the vector half may only be recreated with *create*)."""
        data_dir = tmp_path / "hub-data"
        with pytest.raises(ValueError, match="rebuild=True requires create=True"):
            IndexStore(StorageConfig(data_dir=data_dir), rebuild=True)
        assert not data_dir.exists()

    def test_first_run_and_healthy_reopen_are_unchanged(self, tmp_path: Path) -> None:
        """I4: an empty data dir and a healthy index open as before."""
        import asyncio

        config = StorageConfig(data_dir=tmp_path / "hub-data")
        store = IndexStore(config, recover=True, create=True)  # first run
        assert store.vector_empty  # created empty: no skip marker may vouch for it
        asyncio.run(store.upsert(_make_records(3)))
        store.close()
        for kwargs in ({}, {"recover": True, "create": True}):
            store = IndexStore(config, **kwargs)
            try:
                assert store.vector_count() == 3
                assert not store.vector_empty
            finally:
                store.close()


class TestLostKeywordHalf:
    """Regression (store.py:71): with ``index.db`` lost beside a populated
    vector half, a refresh (``--force`` included) created an empty keyword
    half and went on. The repo commit markers lived in the lost half, so the
    refresh could not find a retained, unconfigured repo's vectors: they
    survived (and were compacted forward) as vector-only records that neither
    cleanup nor ``--prune`` could reach. Every open now refuses that state
    before writing to the vector half."""

    @staticmethod
    def _lose_keyword_half(config: StorageConfig, *, records: int = 3, empty: bool) -> None:
        """Build an index with *records*, then delete (or empty) its keyword half."""
        import asyncio

        store = IndexStore(config, create=True)
        asyncio.run(store.upsert(_make_records(records)))
        if empty:
            store._fts.clear()
        store.close()
        if not empty:
            config.sqlite_path.unlink()

    @pytest.mark.parametrize("empty", [False, True])
    @pytest.mark.parametrize("rebuild", [False, True])
    def test_refresh_open_refuses(self, tmp_path: Path, empty: bool, rebuild: bool) -> None:
        from pipecat_context_hub.services.index.errors import LostKeywordIndexError

        config = StorageConfig(data_dir=tmp_path / "hub-data")
        self._lose_keyword_half(config, empty=empty)

        with pytest.raises(LostKeywordIndexError, match="refresh --force --reset-index"):
            IndexStore(config, recover=True, create=True, rebuild=rebuild)
        # The vector half is untouched, and a retry refuses again (the empty
        # keyword database the refused open may leave is no way past it).
        with pytest.raises(LostKeywordIndexError):
            IndexStore(config, recover=True, create=True, rebuild=rebuild)
        vector = VectorIndex(config.chroma_path)
        try:
            assert vector.count() == 3
        finally:
            vector.close()

    def test_reader_refuses_with_the_reset_remedy(self, tmp_path: Path) -> None:
        from pipecat_context_hub.services.index.errors import (
            LostKeywordIndexError,
            MissingKeywordIndexError,
        )
        from pipecat_context_hub.services.index.reopening import open_ready_index_store
        from pipecat_context_hub.shared.interfaces import IndexUnavailableError

        config = StorageConfig(data_dir=tmp_path / "hub-data")
        self._lose_keyword_half(config, empty=False)
        # Missing: the keyword half's own error, which now prescribes the reset
        # (`refresh --force` alone would be refused here).
        with pytest.raises(MissingKeywordIndexError, match="--reset-index"):
            IndexStore(config)
        # Empty (what a refused refresh leaves): the store's error, not
        # "index is empty, run refresh".
        with pytest.raises(LostKeywordIndexError):
            IndexStore(config, create=True)
        with pytest.raises(LostKeywordIndexError):
            IndexStore(config)
        with pytest.raises(IndexUnavailableError, match="--reset-index"):
            open_ready_index_store(config)

    @pytest.mark.parametrize("vector_batches_written", [0, 1])
    def test_interrupted_first_refresh_is_not_a_lost_keyword_half(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vector_batches_written: int
    ) -> None:
        """Regression (store.py:94): upsert wrote the vector half first, so a
        first refresh killed during its (batched, long) vector write left
        vectors beside an empty keyword half: indistinguishable from a lost
        ``index.db``, it was refused on every later refresh until
        ``--reset-index``. Keyword rows are now written first, so the same
        interruption leaves keyword records ahead of the vectors, which
        ``refresh --force`` rebuilds."""
        import asyncio

        from chromadb.api.models.Collection import Collection

        from pipecat_context_hub.services.index.errors import MissingVectorCollectionError

        monkeypatch.setattr("pipecat_context_hub.services.index.vector._CHROMA_BATCH_SIZE", 2)
        config = StorageConfig(data_dir=tmp_path / "hub-data")
        records = _make_records(5)
        real_upsert = Collection.upsert
        calls = 0

        def killed_mid_write(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            if calls == vector_batches_written:
                raise RuntimeError("killed")
            calls += 1
            return real_upsert(self, *args, **kwargs)

        store = IndexStore(config, recover=True, create=True)  # the first refresh
        try:
            with (
                patch.object(Collection, "upsert", killed_mid_write),
                pytest.raises(RuntimeError, match="killed"),
            ):
                asyncio.run(store.upsert(records))
        finally:
            store.close()

        if vector_batches_written == 0:
            # Nothing vectorised: a plain refresh says to run --force.
            with pytest.raises(MissingVectorCollectionError, match="refresh --force"):
                IndexStore(config, recover=True, create=True)
        store = IndexStore(config, recover=True, create=True, rebuild=True)  # refresh --force
        try:
            asyncio.run(store.upsert(records))
            assert store.vector_count() == 5
            assert store.get_index_stats()["total"] == 5
        finally:
            store.close()

    def test_missing_keyword_half_beside_an_empty_vector_half_is_rebuilt(
        self, tmp_path: Path
    ) -> None:
        """Unchanged: with no vectors either, refresh recreates the keyword half."""
        config = StorageConfig(data_dir=tmp_path / "hub-data")
        IndexStore(config, create=True).close()
        config.sqlite_path.unlink()
        for rebuild in (False, True):
            store = IndexStore(config, recover=True, create=True, rebuild=rebuild)
            try:
                assert store.vector_empty
            finally:
                store.close()
        assert config.sqlite_path.is_file()


class TestIndexStoreReaderCreatesNothing:
    """Regression (store.py:38, vector.py:353): ``create=False`` reached only
    the vector half, so a reader open still created ``index.db`` and its
    schema; and ``create`` defaulted to True, so a reader that forgot to opt
    out (scripts/smoke_check_framework_version.py) created the whole index."""

    def test_default_open_of_a_missing_index_creates_nothing(self, tmp_path: Path) -> None:
        from pipecat_context_hub.services.index.errors import IndexNotBuiltError

        data_dir = tmp_path / "hub-data"
        with pytest.raises(IndexNotBuiltError, match=r"is empty \(0 records\)"):
            IndexStore(StorageConfig(data_dir=data_dir))
        assert not data_dir.exists()

    def test_reader_open_without_a_keyword_index_does_not_create_one(self, tmp_path: Path) -> None:
        from pipecat_context_hub.services.index.errors import MissingKeywordIndexError

        config = StorageConfig(data_dir=tmp_path / "hub-data")
        store = IndexStore(config, create=True)
        asyncio.run(store.upsert(_make_records(2)))  # vectors present: a reset is needed
        store.close()
        config.sqlite_path.unlink()
        with pytest.raises(MissingKeywordIndexError, match="--reset-index"):
            IndexStore(config, create=False)
        assert not config.sqlite_path.exists()
        with pytest.raises(MissingKeywordIndexError):
            FTSIndex(config.sqlite_path)  # the default is a reader too
        assert not config.sqlite_path.exists()

    def test_reader_open_of_an_uninitialized_keyword_index_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        """Regression (fts.py:101): a 0-byte ``index.db`` passed the reader's
        is_file() guard, and the open then set WAL mode and wrote the schema."""
        from pipecat_context_hub.services.index.errors import MissingKeywordIndexError

        db_path = tmp_path / "index.db"
        db_path.touch()
        with pytest.raises(MissingKeywordIndexError):
            FTSIndex(db_path)
        assert db_path.stat().st_size == 0
        assert not db_path.with_name("index.db-wal").exists()
        FTSIndex(db_path, create=True).close()  # a writer still initializes it
        FTSIndex(db_path).close()

    def test_reader_open_of_an_initialized_keyword_index_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        """Regression (fts.py:115): ``create`` gated only existence, so every
        reader open still ran the WAL pragma, the schema DDL and a commit."""
        import sqlite3

        db_path = tmp_path / "index.db"
        FTSIndex(db_path, create=True).close()
        with sqlite3.connect(db_path) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()

        FTSIndex(db_path).close()
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        conn.close()

    def test_partially_initialized_keyword_index(self, tmp_path: Path) -> None:
        """Regression (fts.py:103): a database with ``chunks`` rows but no FTS
        table passed the reader's check, and the open then created an empty
        FTS table, so keyword search silently found nothing. A reader now
        refuses it; refresh completes the schema and rebuilds the FTS table."""
        import sqlite3

        from pipecat_context_hub.services.index.errors import MissingKeywordIndexError

        db_path = tmp_path / "index.db"
        fts = FTSIndex(db_path, create=True)
        records = _make_records(3)
        fts.upsert(records)
        fts.close()
        with sqlite3.connect(db_path) as conn:
            conn.execute("DROP TABLE chunks_fts")
        conn.close()

        with pytest.raises(MissingKeywordIndexError):
            FTSIndex(db_path)
        fts = FTSIndex(db_path, create=True)
        try:
            assert len(fts.search(IndexQuery(query_text="pipecat", limit=10))) == 3
        finally:
            fts.close()

    def test_failed_fts_rebuild_leaves_the_schema_incomplete(self, tmp_path: Path) -> None:
        """Regression (fts.py:123): completing the schema committed before the
        FTS rebuild ran, so a rebuild that failed left every schema object in
        place; the next open skipped the rebuild and readers accepted a
        ``chunks`` table whose FTS index was empty. Both now commit together.
        The rebuild is made to fail by a ``chunks`` table without ``content``."""
        import sqlite3

        db_path = tmp_path / "index.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, body TEXT)")
            conn.execute("INSERT INTO chunks VALUES ('a', 'pipecat')")
        conn.close()

        from pipecat_context_hub.services.index.errors import CorruptKeywordIndexError

        with pytest.raises(CorruptKeywordIndexError, match="content") as exc_info:
            FTSIndex(db_path, create=True)
        assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
        assert "refresh --force --reset-index" in str(exc_info.value)
        with sqlite3.connect(db_path) as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        conn.close()
        assert names == {"chunks", "sqlite_autoindex_chunks_1"}  # nothing half-committed

    def test_not_a_database_is_typed_unreadable(self, tmp_path: Path) -> None:
        """Regression (cli.py:118): the CLI classified raw sqlite3 errors
        itself; the keyword index now raises one typed error for both."""
        from pipecat_context_hub.services.index.errors import CorruptKeywordIndexError

        db_path = tmp_path / "index.db"
        db_path.write_bytes(b"not a database" * 512)
        for create in (False, True):
            with pytest.raises(CorruptKeywordIndexError, match="not a database"):
                FTSIndex(db_path, create=create)

    def test_a_locked_database_is_not_called_unreadable(self, tmp_path: Path) -> None:
        """A failure of the moment (here SQLITE_BUSY) is not told to reset."""
        import sqlite3

        db_path = tmp_path / "index.db"
        FTSIndex(db_path, create=True).close()
        connect = sqlite3.connect
        holder = connect(db_path)
        holder.execute("PRAGMA journal_mode=DELETE")  # so EXCLUSIVE blocks readers
        holder.execute("BEGIN EXCLUSIVE")
        try:
            with (
                patch("sqlite3.connect", lambda path, **_: connect(path, timeout=0)),
                pytest.raises(sqlite3.OperationalError, match="locked"),
            ):
                FTSIndex(db_path)
        finally:
            holder.rollback()
            holder.close()

    @pytest.mark.parametrize("transient", [True, False])
    def test_reader_open_advises_reset_only_for_a_damaged_index(
        self, tmp_path: Path, transient: bool
    ) -> None:
        """Regression (reopening.py:80): every untyped open failure, including
        a locked keyword database, was told to delete the index with
        ``--reset-index``. A failure of the moment now gets a retry hint; an
        unclassified one keeps the reset advice."""
        import sqlite3

        from pipecat_context_hub.services.index.reopening import open_ready_index_store
        from pipecat_context_hub.shared.interfaces import IndexUnavailableError

        if transient:
            exc: Exception = sqlite3.OperationalError("database is locked")
            exc.sqlite_errorcode = sqlite3.SQLITE_BUSY  # type: ignore[attr-defined]
        else:
            exc = RuntimeError("something unexpected")
        config = StorageConfig(data_dir=tmp_path / "hub-data")
        IndexStore(config, create=True).close()  # a built index
        with (
            patch("pipecat_context_hub.services.index.store.FTSIndex", side_effect=exc),
            pytest.raises(IndexUnavailableError) as exc_info,
        ):
            open_ready_index_store(config)
        message = str(exc_info.value)
        assert ("--reset-index" in message) is not transient
        assert ("retry" in message) is transient


def test_schema_objects_list_matches_the_schema_sql() -> None:
    """``_SCHEMA_OBJECTS`` (what an open treats as an initialized database) is
    listed by hand beside ``_SCHEMA_SQL``: an object added to one and not the
    other makes readers reject healthy databases, or writers skip a repair."""
    import sqlite3

    from pipecat_context_hub.services.index import fts

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(fts._SCHEMA_SQL)
        created = {
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger') "
                "AND name NOT LIKE 'chunks_fts\\_%' ESCAPE '\\'"
            )
        }
    finally:
        conn.close()
    assert created == set(fts._SCHEMA_OBJECTS)


class TestResetOfAStoreOpenedWithoutRebuild:
    """Regression (vector.py ``reset``): a reset deletes the Chroma directory and
    reopens it. A store opened with a populated keyword half gets the vector half
    with ``create`` False, so the reopen raised ``MissingVectorCollectionError``
    after the delete and left the store with no vector client."""

    @pytest.mark.asyncio
    async def test_reset_recreates_the_vector_half(self, tmp_path: Path) -> None:
        config = StorageConfig(data_dir=tmp_path / "hub-data")
        first = IndexStore(config, create=True)
        await first.upsert(_make_records(3))
        first.close()

        store = IndexStore(config, create=True)  # keyword records: vector create=False
        try:
            store.reset()
            assert store.vector_count() == 0
            await store.upsert(_make_records(1))
            assert store.vector_count() == 1
        finally:
            store.close()


class TestIndexStore:
    @pytest.fixture()
    def store(self, tmp_path: Path) -> Generator[IndexStore, None, None]:
        config = StorageConfig(data_dir=tmp_path / "hub-data")
        store = IndexStore(config, create=True)
        yield store
        store.close()

    @pytest.mark.asyncio
    async def test_upsert_and_vector_search(self, store: IndexStore):
        records = _make_records(3)
        count = await store.upsert(records)
        assert count == 3

        query = IndexQuery(
            query_text="pipecat",
            query_embedding=records[0].embedding,
            limit=10,
        )
        results = await store.vector_search(query)
        assert len(results) == 3
        assert all(r.match_type == "vector" for r in results)

    @pytest.mark.asyncio
    async def test_upsert_and_keyword_search(self, store: IndexStore):
        records = _make_records(3)
        await store.upsert(records)

        query = IndexQuery(query_text="pipecat voice", limit=10)
        results = await store.keyword_search(query)
        assert len(results) == 3
        assert all(r.match_type == "keyword" for r in results)

    @pytest.mark.asyncio
    async def test_docs_recrawl_delete_spares_readme_fallback_chunks(self, store: IndexStore):
        """Regression (#146): the docs re-crawl delete must remove docs-site
        records only. README-fallback chunks are also ``content_type="doc"``
        but carry a repo and are owned by that repo's ingest, so they must
        survive in BOTH stores, with no vector/FTS divergence."""
        await store.upsert(_docs_site_and_readme_fallback())

        deleted = await store.delete_by_content_type("doc", without_repo=True)
        assert deleted == 1

        vq = IndexQuery(query_text="test", query_embedding=_random_embedding(0), limit=10)
        v_ids = {r.chunk.chunk_id for r in await store.vector_search(vq)}
        k_ids = {
            r.chunk.chunk_id
            for r in await store.keyword_search(IndexQuery(query_text="pipecat", limit=10))
        }
        assert v_ids == k_ids == {"readme1", "c1"}

    @pytest.mark.asyncio
    async def test_delete_by_content_type_default_still_removes_every_record(
        self, store: IndexStore
    ):
        """The generic delete keeps its meaning; only the opt-in narrows it."""
        await store.upsert(_docs_site_and_readme_fallback())

        assert await store.delete_by_content_type("doc") == 2

    @pytest.mark.asyncio
    async def test_delete_by_content_type_both_indexes(self, store: IndexStore):
        records = [
            _make_record(chunk_id="d1", content_type="doc", content="pipecat doc"),
            _make_record(chunk_id="d2", content_type="doc", content="pipecat doc two"),
            _make_record(chunk_id="c1", content_type="code", content="pipecat code"),
        ]
        await store.upsert(records)

        deleted = await store.delete_by_content_type("doc")
        assert deleted == 2

        # Vector search should only find code
        vq = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        v_results = await store.vector_search(vq)
        assert len(v_results) == 1
        assert v_results[0].chunk.content_type == "code"

        # Keyword search should also only find code
        kq = IndexQuery(query_text="pipecat", limit=10)
        k_results = await store.keyword_search(kq)
        assert len(k_results) == 1
        assert k_results[0].chunk.content_type == "code"

    @pytest.mark.asyncio
    async def test_delete_by_source_both_indexes(self, store: IndexStore):
        records = [
            _make_record(chunk_id="a1", source_url="https://a.com", content="pipecat a"),
            _make_record(chunk_id="b1", source_url="https://b.com", content="pipecat b"),
        ]
        await store.upsert(records)

        deleted = await store.delete_by_source("https://a.com")
        assert deleted == 1

        # Vector search should only find b1
        vq = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        v_results = await store.vector_search(vq)
        assert len(v_results) == 1
        assert v_results[0].chunk.chunk_id == "b1"

        # Keyword search should also only find b1
        kq = IndexQuery(query_text="pipecat", limit=10)
        k_results = await store.keyword_search(kq)
        assert len(k_results) == 1
        assert k_results[0].chunk.chunk_id == "b1"

    @pytest.mark.asyncio
    async def test_delete_by_repo_both_indexes(self, store: IndexStore):
        records = [
            _make_record(
                chunk_id="r1",
                repo="pipecat-ai/pipecat",
                content_type="code",
                content="pipecat code",
            ),
            _make_record(
                chunk_id="r2",
                repo="pipecat-ai/pipecat",
                content_type="source",
                content="pipecat source",
            ),
            _make_record(
                chunk_id="r3", repo="pipecat-ai/pipecat-examples", content="pipecat examples"
            ),
        ]
        await store.upsert(records)

        deleted = await store.delete_by_repo("pipecat-ai/pipecat")
        assert deleted == 2

        # Vector search should only find pipecat-examples
        vq = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        v_results = await store.vector_search(vq)
        assert len(v_results) == 1
        assert v_results[0].chunk.repo == "pipecat-ai/pipecat-examples"

        # Keyword search should also only find pipecat-examples
        kq = IndexQuery(query_text="pipecat", limit=10)
        k_results = await store.keyword_search(kq)
        assert len(k_results) == 1
        assert k_results[0].chunk.repo == "pipecat-ai/pipecat-examples"

    @pytest.mark.asyncio
    async def test_upsert_idempotent(self, store: IndexStore):
        record = _make_record(chunk_id="idem-1", content="original pipecat content")
        await store.upsert([record])

        updated = _make_record(chunk_id="idem-1", content="updated pipecat content")
        await store.upsert([updated])

        # Vector should have 1 record
        vq = IndexQuery(
            query_text="test",
            query_embedding=updated.embedding,
            limit=10,
        )
        v_results = await store.vector_search(vq)
        assert len(v_results) == 1
        assert v_results[0].chunk.content == "updated pipecat content"

        # Keyword should have 1 record
        kq = IndexQuery(query_text="pipecat", limit=10)
        k_results = await store.keyword_search(kq)
        assert len(k_results) == 1
        assert k_results[0].chunk.content == "updated pipecat content"

    @pytest.mark.asyncio
    async def test_clear(self, store: IndexStore):
        """clear() should drop all records from both indexes."""
        records = _make_records(5)
        await store.upsert(records)
        store.clear()

        vq = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        assert await store.vector_search(vq) == []

        kq = IndexQuery(query_text="pipecat", limit=10)
        assert await store.keyword_search(kq) == []

    @pytest.mark.asyncio
    async def test_clear_then_upsert(self, store: IndexStore):
        """Index should be usable after clear()."""
        await store.upsert(_make_records(3))
        store.clear()

        new_records = [_make_record(chunk_id="new-1", content="fresh pipecat data")]
        await store.upsert(new_records)

        vq = IndexQuery(
            query_text="test",
            query_embedding=new_records[0].embedding,
            limit=10,
        )
        v_results = await store.vector_search(vq)
        assert len(v_results) == 1
        assert v_results[0].chunk.chunk_id == "new-1"

        kq = IndexQuery(query_text="pipecat", limit=10)
        k_results = await store.keyword_search(kq)
        assert len(k_results) == 1

    @pytest.mark.asyncio
    async def test_reset_clears_records_and_metadata(self, store: IndexStore):
        """reset() should wipe both backends and cached metadata."""
        await store.upsert(_make_records(3))
        store.set_metadata("docs:content_hash", "abc123")

        store.reset()

        vq = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            limit=10,
        )
        assert await store.vector_search(vq) == []
        assert await store.keyword_search(IndexQuery(query_text="pipecat", limit=10)) == []
        assert store.get_all_metadata() == {}

        new_record = _make_record(chunk_id="reset-store-1", content="fresh pipecat data")
        await store.upsert([new_record])
        v_results = await store.vector_search(
            IndexQuery(
                query_text="test",
                query_embedding=new_record.embedding,
                limit=10,
            )
        )
        assert len(v_results) == 1
        assert v_results[0].chunk.chunk_id == "reset-store-1"

    def test_reset_attempts_fts_even_if_vector_reset_fails(self, store: IndexStore, monkeypatch):
        """reset() should still clear FTS state after a vector reset failure."""
        calls: list[str] = []

        def fail_vector_reset() -> None:
            calls.append("vector")
            raise RuntimeError("vector reset failed")

        def run_fts_reset() -> None:
            calls.append("fts")

        monkeypatch.setattr(store._vector, "reset", fail_vector_reset)
        monkeypatch.setattr(store._fts, "reset", run_fts_reset)

        with pytest.raises(RuntimeError, match="vector reset failed"):
            store.reset()

        assert calls == ["vector", "fts"]

    def test_satisfies_writer_protocol(self, store: IndexStore):
        """Verify IndexStore has all IndexWriter methods."""
        assert callable(getattr(store, "upsert", None))
        assert callable(getattr(store, "delete_by_source", None))

    def test_satisfies_reader_protocol(self, store: IndexStore):
        """Verify IndexStore has all IndexReader methods."""
        assert callable(getattr(store, "vector_search", None))
        assert callable(getattr(store, "keyword_search", None))

    @pytest.mark.asyncio
    async def test_persistence(self, tmp_path: Path):
        """Verify data survives creating a new IndexStore on the same path."""
        config = StorageConfig(data_dir=tmp_path / "persist-data")
        store1 = IndexStore(config, create=True)
        records = _make_records(2)
        await store1.upsert(records)
        store1.close()

        store2 = IndexStore(config, create=True)
        vq = IndexQuery(
            query_text="test",
            query_embedding=records[0].embedding,
            limit=10,
        )
        v_results = await store2.vector_search(vq)
        assert len(v_results) == 2

        kq = IndexQuery(query_text="pipecat", limit=10)
        k_results = await store2.keyword_search(kq)
        assert len(k_results) == 2
        store2.close()

    @pytest.mark.asyncio
    async def test_metadata_filters_vector(self, store: IndexStore):
        """Test that metadata filters work in vector search."""
        records = [
            _make_record(
                chunk_id="f1",
                repo="pipecat-ai/pipecat",
                content_type="doc",
                path="/docs/guide.md",
            ),
            _make_record(
                chunk_id="f2",
                repo="pipecat-ai/pipecat-examples",
                content_type="code",
                path="/examples/bot.py",
            ),
        ]
        await store.upsert(records)

        query = IndexQuery(
            query_text="test",
            query_embedding=_random_embedding(0),
            filters={"repo": "pipecat-ai/pipecat", "content_type": "doc"},
            limit=10,
        )
        results = await store.vector_search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "f1"

    @pytest.mark.asyncio
    async def test_metadata_filters_keyword(self, store: IndexStore):
        """Test that metadata filters work in keyword search."""
        records = [
            _make_record(
                chunk_id="f1",
                repo="pipecat-ai/pipecat",
                content_type="doc",
                path="/docs/guide.md",
                content="pipecat guide content",
            ),
            _make_record(
                chunk_id="f2",
                repo="pipecat-ai/pipecat-examples",
                content_type="code",
                path="/examples/bot.py",
                content="pipecat example code",
            ),
        ]
        await store.upsert(records)

        query = IndexQuery(
            query_text="pipecat",
            filters={"repo": "pipecat-ai/pipecat", "content_type": "doc"},
            limit=10,
        )
        results = await store.keyword_search(query)
        assert len(results) == 1
        assert results[0].chunk.chunk_id == "f1"


# ---------------------------------------------------------------------------
# Call-graph metadata filter end-to-end tests
# ---------------------------------------------------------------------------


class TestFTSCallGraphFilters:
    """End-to-end tests for yields/calls filters through FTS search."""

    def test_yields_filter_matches(self, tmp_path: Path):
        """FTS search with yields filter returns matching records."""
        fts = FTSIndex(tmp_path / "fts.db", create=True)
        rec_with = _make_record(
            chunk_id="m1",
            content="run_tts method yields audio frames",
            content_type="source",
            metadata={"yields": ["TTSAudioRawFrame", "TTSStoppedFrame"], "calls": []},
        )
        rec_without = _make_record(
            chunk_id="m2",
            content="process_frame handles pipeline frames",
            content_type="source",
            metadata={"yields": [], "calls": ["push_frame"]},
        )
        fts.upsert([rec_with, rec_without])
        query = IndexQuery(query_text="frames", filters={"yields": "TTSAudioRawFrame"}, limit=10)
        results = fts.search(query)
        ids = {r.chunk.chunk_id for r in results}
        assert "m1" in ids
        assert "m2" not in ids

    def test_calls_filter_matches(self, tmp_path: Path):
        """FTS search with calls filter returns matching records."""
        fts = FTSIndex(tmp_path / "fts.db", create=True)
        rec_with = _make_record(
            chunk_id="m1",
            content="process_frame calls push_frame to forward data",
            content_type="source",
            metadata={"calls": ["push_frame", "transform"], "yields": []},
        )
        rec_without = _make_record(
            chunk_id="m2",
            content="init method sets up the push_frame service",
            content_type="source",
            metadata={"calls": [], "yields": [], "method_name": "push_frame"},
        )
        fts.upsert([rec_with, rec_without])
        query = IndexQuery(query_text="push_frame", filters={"calls": "push_frame"}, limit=10)
        results = fts.search(query)
        ids = {r.chunk.chunk_id for r in results}
        assert "m1" in ids
        # m2 has method_name=push_frame but empty calls — must NOT match
        assert "m2" not in ids

    def test_yields_filter_no_partial_match(self, tmp_path: Path):
        """Yields filter does not match partial substrings."""
        fts = FTSIndex(tmp_path / "fts.db", create=True)
        rec = _make_record(
            chunk_id="m1",
            content="yields TTSAudioRawFrame from method body",
            content_type="source",
            metadata={"yields": ["TTSAudioRawFrame"], "calls": []},
        )
        fts.upsert([rec])
        # "Frame" is a substring of "TTSAudioRawFrame" — should NOT match with quoted pattern
        query = IndexQuery(query_text="yields", filters={"yields": "Frame"}, limit=10)
        results = fts.search(query)
        assert len(results) == 0


class TestVectorCallGraphFilters:
    """End-to-end tests for yields/calls post-filters through vector search."""

    def test_yields_post_filter(self, tmp_path: Path):
        """Vector search with yields filter returns only matching records."""
        vi = VectorIndex(tmp_path / "chroma", create=True)
        embedding = _random_embedding(42)
        rec_with = _make_record(
            chunk_id="v1",
            content="yields TTSAudioRawFrame",
            content_type="source",
            embedding=embedding,
            metadata={"yields": ["TTSAudioRawFrame"], "calls": []},
        )
        rec_without = _make_record(
            chunk_id="v2",
            content="yields nothing here",
            content_type="source",
            embedding=_random_embedding(43),
            metadata={"yields": [], "calls": ["push_frame"]},
        )
        vi.upsert([rec_with, rec_without])
        query = IndexQuery(
            query_text="audio",
            query_embedding=embedding,
            filters={"yields": "TTSAudioRawFrame"},
            limit=10,
        )
        results = vi.search(query)
        ids = {r.chunk.chunk_id for r in results}
        assert "v1" in ids
        assert "v2" not in ids
        vi.close()

    def test_calls_post_filter(self, tmp_path: Path):
        """Vector search with calls filter returns only matching records."""
        vi = VectorIndex(tmp_path / "chroma", create=True)
        embedding = _random_embedding(44)
        rec_with = _make_record(
            chunk_id="v1",
            content="calls push_frame to forward",
            content_type="source",
            embedding=embedding,
            metadata={"calls": ["push_frame"], "yields": []},
        )
        rec_without = _make_record(
            chunk_id="v2",
            content="calls nothing relevant",
            content_type="source",
            embedding=_random_embedding(45),
            metadata={"calls": [], "yields": [], "method_name": "push_frame"},
        )
        vi.upsert([rec_with, rec_without])
        query = IndexQuery(
            query_text="push",
            query_embedding=embedding,
            filters={"calls": "push_frame"},
            limit=10,
        )
        results = vi.search(query)
        ids = {r.chunk.chunk_id for r in results}
        assert "v1" in ids
        assert "v2" not in ids
        vi.close()
