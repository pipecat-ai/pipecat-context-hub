"""Optional cross-encoder reranking service.

Wraps an ONNX Runtime cross-encoder model for query-result pair scoring.
Runs inference in a thread to avoid blocking the event loop.  Lazy-loads the
model on first use; disabled gracefully if the model is not cached and the
system is offline.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Protocol, cast

from pipecat_context_hub.shared.config import _ALLOWED_RERANKER_MODELS
from pipecat_context_hub.shared.types import IndexResult

logger = logging.getLogger(__name__)

# Re-export for backwards compatibility with any internal callers that
# previously imported the allowlist from this module. The canonical
# definition lives in ``shared/config.py`` (single source of truth).
_ALLOWED_MODELS = _ALLOWED_RERANKER_MODELS


class _CrossEncoderModel(Protocol):
    def predict(self, sentences: list[tuple[str, str]]) -> list[float] | tuple[float, ...]: ...


class CrossEncoderReranker:
    """Optional async cross-encoder reranking stage.

    Instantiate with a ``RerankerConfig`` and inject into ``HybridRetriever``.
    If the model is not available (disabled, uncached, import error), all
    methods gracefully degrade — ``rerank()`` returns candidates unchanged.
    """

    def __init__(
        self,
        model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2",
        top_n: int = 20,
        enabled: bool = False,
        max_concurrent: int | None = None,
    ) -> None:
        if model_name not in _ALLOWED_MODELS:
            logger.warning(
                "Cross-encoder model '%s' not in allowlist — disabling. Allowed models: %s",
                model_name,
                ", ".join(sorted(_ALLOWED_MODELS)),
            )
            enabled = False
        self._model_name = model_name
        self._top_n = top_n
        self._enabled = enabled
        self._model: _CrossEncoderModel | None = None  # Lazy-loaded CrossEncoder instance
        self._available = enabled  # False if model fails to load
        self._lock = threading.Lock()
        self._permits: asyncio.Semaphore | None = None
        self._threads: ThreadPoolExecutor | None = None
        if max_concurrent is not None:
            self._permits = asyncio.Semaphore(max_concurrent)
            # ONNX Runtime keeps working memory for every thread that has run
            # the model: 8 reranks at once took 4.1 GB spread over the event
            # loop's 88 threads and 1.9 GB on 8 threads of their own.
            self._threads = ThreadPoolExecutor(max_concurrent, thread_name_prefix="rerank")

    @property
    def enabled(self) -> bool:
        """Whether cross-encoder reranking is active."""
        return self._enabled and self._available

    def _load_model(self) -> None:
        """Load the cross-encoder model (synchronous, called from thread).

        Guarded by a lock to prevent double-loading under concurrency.
        """
        with self._lock:
            if self._model is not None:
                return
            try:
                from pipecat_context_hub.services.onnx_backend import OnnxCrossEncoder

                self._model = cast(_CrossEncoderModel, OnnxCrossEncoder(self._model_name))
                logger.info("Cross-encoder loaded: %s", self._model_name)
            except Exception:
                logger.warning(
                    "Cross-encoder model '%s' not available — disabling. "
                    "Run 'pipecat-context-hub refresh' to pre-download.",
                    self._model_name,
                )
                self._available = False

    def _score(self, candidates: list[IndexResult], query: str) -> list[IndexResult]:
        """Score candidates against query using the cross-encoder (sync)."""
        self._load_model()
        if self._model is None:
            return candidates

        # Build query-document pairs for the cross-encoder
        top = candidates[: self._top_n]
        rest = candidates[self._top_n :]

        pairs = [(query, r.chunk.content[:1000]) for r in top]
        scores = self._model.predict(pairs)

        # Rebuild results with sigmoid-normalized cross-encoder scores.
        # ms-marco models output unbounded logits (~-11 to +11); sigmoid
        # maps them to (0, 1) while preserving ordering.
        scored = sorted(
            zip(scores, top),
            key=lambda x: float(x[0]),
            reverse=True,
        )
        reranked = [
            IndexResult(
                chunk=result.chunk,
                score=1.0 / (1.0 + math.exp(-float(ce_score))),
                match_type=result.match_type,
            )
            for ce_score, result in scored
        ]
        # Append un-scored tail (beyond top_n) at original order
        reranked.extend(rest)
        return reranked

    async def rerank(self, candidates: list[IndexResult], query: str) -> list[IndexResult]:
        """Async cross-encoder reranking. Returns candidates unchanged if disabled."""
        if not self.enabled or not candidates:
            return candidates
        if self._permits is None:
            return await asyncio.to_thread(self._score, candidates, query)
        permits = self._permits
        await permits.acquire()
        try:
            scoring = asyncio.get_running_loop().run_in_executor(
                self._threads, contextvars.copy_context().run, self._score, candidates, query
            )
        except BaseException:
            permits.release()
            raise

        def finished(done: asyncio.Future[list[IndexResult]]) -> None:
            permits.release()
            if not done.cancelled():
                done.exception()  # retrieved even if the caller is gone

        scoring.add_done_callback(finished)
        # asyncio.wait leaves the future running if the caller is cancelled, so
        # the permit is held until the thread ends.
        await asyncio.wait({scoring})
        return scoring.result()

    def ensure_model(self) -> None:
        """Pre-download the model (called during ``refresh`` CLI command).

        Safe to call even if the model is already cached — ``CrossEncoder``
        will use the cached version. Runs synchronously.
        """
        if not self._enabled:
            return
        self._load_model()

    @staticmethod
    def resolve_hf_cache_dir() -> Path:
        """Return the HuggingFace hub cache directory that would be probed.

        Used for operator diagnostics so a failed ``is_model_cached`` check
        can name the exact path the server looked at. Respects ``HF_HOME``
        and ``HUGGINGFACE_HUB_CACHE`` when ``huggingface_hub`` is installed;
        falls back to the legacy ``~/.cache/huggingface/hub`` path otherwise.
        """
        from pipecat_context_hub.services.onnx_backend import resolve_hf_cache_dir

        return resolve_hf_cache_dir()

    @staticmethod
    def is_model_cached(model_name: str) -> bool:
        """Check if a model's ONNX weights are cached in the HuggingFace cache.

        Probes ``onnx/model.onnx`` rather than ``config.json``: a cache
        populated by the previous sentence-transformers backend holds
        ``config.json`` and ``model.safetensors`` but no ONNX export, so the
        old probe would report a cached model that cannot actually load
        offline. See ``onnx_backend.is_model_cached``.
        """
        from pipecat_context_hub.services.onnx_backend import is_model_cached

        return is_model_cached(model_name)
