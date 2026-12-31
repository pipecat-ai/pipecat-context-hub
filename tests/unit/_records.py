"""Builders of the records that several test modules put into an index."""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pipecat_context_hub.services.ingest.github_ingest import _cut_code
from pipecat_context_hub.shared.config import ChunkingConfig
from pipecat_context_hub.shared.types import ChunkedRecord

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


def _cut(text: str) -> list[str]:
    return _cut_code(text, ChunkingConfig())


def file_records(
    text: str,
    path: str = "examples/bot.py",
    *,
    cut: Callable[[str], list[str]] = _cut,
    **metadata: Any,
) -> list[ChunkedRecord]:
    """The records that the ingester makes of one example file; their ids are path#index."""
    return [
        _make_record(
            chunk_id=f"{path}#{i}",
            content=chunk,
            content_type="code",
            source_url=f"https://github.com/org/repo/blob/sha/{path}",
            repo="org/repo",
            path=path,
            metadata={"chunk_index": i, "language": "python", **metadata},
        )
        for i, chunk in enumerate(cut(text))
    ]
