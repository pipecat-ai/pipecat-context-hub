"""Embedding service for the Pipecat Context Hub.

Provides ``EmbeddingService`` (lazy-loaded ONNX Runtime encoder) and
``EmbeddingIndexWriter`` (decorator that auto-computes embeddings before upsert).
``download_models`` fetches this model and the reranking one.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import TYPE_CHECKING, Any

from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker
from pipecat_context_hub.shared.config import EmbeddingConfig, HubConfig
from pipecat_context_hub.shared.model_loading import download_command
from pipecat_context_hub.shared.types import ChunkedRecord

if TYPE_CHECKING:
    from pipecat_context_hub.services.onnx_backend import OnnxTextEncoder

logger = logging.getLogger(__name__)


class EmbeddingService:
    """Compute embeddings using a local ONNX model.

    The model is loaded lazily on first use to avoid slow import at startup
    (important for ``serve`` where the model may not be needed immediately).
    """

    def __init__(self, config: EmbeddingConfig | None = None) -> None:
        cfg = config or EmbeddingConfig()
        self._model_name = cfg.model_name
        self._dimension = cfg.dimension
        self._model: OnnxTextEncoder | None = None
        self._model_lock = threading.RLock()

    def _get_model(self) -> OnnxTextEncoder:
        with self._model_lock:
            if self._model is None:
                from pipecat_context_hub.services.onnx_backend import OnnxTextEncoder

                logger.info("Loading embedding model %s", self._model_name)
                try:
                    self._model = OnnxTextEncoder(self._model_name)
                except Exception:
                    logger.error(
                        "The embedding model cannot be loaded. If it is not on this machine, "
                        "run '%s'",
                        download_command(),
                    )
                    raise
            return self._model

    def ensure_model(self) -> None:
        """Pre-download the model weights (called by :func:`download_models`).

        A missing model is then a clear failure of the command that downloads
        rather than an opaque one on the first query, where ``HF_HUB_OFFLINE``
        forbids the fetch.
        """
        from pipecat_context_hub.services.onnx_backend import ensure_downloaded

        ensure_downloaded(self._model_name)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Compute embeddings for a batch of texts."""
        if not texts:
            return []
        with self._model_lock:
            model = self._get_model()
            embeddings: Any = model.encode(texts)
            return embeddings.tolist()  # type: ignore[no-any-return]

    def embed_query(self, query: str) -> list[float]:
        """Compute embedding for a single query string."""
        return self.embed_texts([query])[0]

    def embed_records(self, records: list[ChunkedRecord]) -> list[ChunkedRecord]:
        """Compute and attach embeddings to records that lack them.

        Mutates the records in-place and returns the same list.
        """
        needs_embedding = [r for r in records if r.embedding is None]
        if not needs_embedding:
            return records
        texts = [r.content for r in needs_embedding]
        vectors = self.embed_texts(texts)
        for record, vector in zip(needs_embedding, vectors):
            record.embedding = vector
        logger.debug("Computed embeddings for %d / %d records", len(needs_embedding), len(records))
        return records


class EmbeddingIndexWriter:
    """Wraps an IndexWriter to auto-compute embeddings before upsert.

    This keeps ingesters unchanged and centralises embedding logic.
    """

    def __init__(
        self,
        inner: Any,  # IndexStore (satisfies IndexWriter protocol)
        embedding_service: EmbeddingService,
    ) -> None:
        self._inner = inner
        self._embedding = embedding_service

    async def upsert(self, records: list[ChunkedRecord]) -> int:
        """Compute embeddings, then delegate to the inner writer."""
        enriched = await asyncio.to_thread(self._embedding.embed_records, records)
        return await self._inner.upsert(enriched)  # type: ignore[no-any-return]

    async def delete_by_source(self, source_url: str) -> int:
        """Delegate to the inner writer."""
        return await self._inner.delete_by_source(source_url)  # type: ignore[no-any-return]


def download_models(config: HubConfig) -> bool:
    """Download the models that searches need, unless they are cached.

    Raises if the embedding model cannot be had. Without the reranker searches still work, so a
    failure there is only logged. Gives whether everything that the settings ask for is ready.
    """
    EmbeddingService(config.embedding).ensure_model()
    if not config.reranker.effective_enabled:
        return True
    reranker = CrossEncoderReranker(model_name=config.reranker.effective_model, enabled=True)
    reranker.ensure_model()
    return reranker.enabled
