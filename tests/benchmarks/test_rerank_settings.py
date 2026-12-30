"""Opt-in benchmark of the reranker's batch size and thread count.

Run with ``just benchmark-rerank``, or:
  PIPECAT_HUB_ENABLE_RERANK_BENCHMARK=1 \
    uv run pytest tests/benchmarks/test_rerank_settings.py -m benchmark -v -s

Needs a built default index and cached model weights, and fails without them.
Run it on an otherwise idle machine. ``PIPECAT_HUB_RERANK_BENCHMARK_SECS``
changes how long each process measures. At concurrency 1 a process always finishes whole passes over
the queries, so that every setting is timed on the same ones.

The parent collects the candidates that the reranker would be given, then runs
one fresh child process per settings combination (this file, run as a script),
so that each peak memory figure is independent. Queries and index content only
ever go to a temporary directory.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

_ENABLE_ENV = "PIPECAT_HUB_ENABLE_RERANK_BENCHMARK"
_SECS_ENV = "PIPECAT_HUB_RERANK_BENCHMARK_SECS"
_DEFAULT_SECS = 3.0

_CANDIDATES = 20
_MIN_QUERIES = 10
_MAX_QUERIES = 10
_SEARCH_PASSES = 5
_CHILD_TIMEOUT_SECONDS = 300
_SCORE_TOLERANCE = 1e-5
_MAX_SEARCH_P50_RISE = 0.10

# (batch size, intra-op threads); ``None`` is the session's default thread count.
_OLD_SETTINGS: tuple[int, int | None] = (32, None)
_SETTINGS: tuple[tuple[int, int | None], ...] = (_OLD_SETTINGS, (32, 1), (4, None), (4, 1))
_CONCURRENCY = (1, 8)


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _peak_rss_bytes() -> int:
    """This process's own peak resident memory.

    Linux keeps ``ru_maxrss`` across ``exec``, so a child would start from its
    parent's peak there; ``VmHWM`` starts again with the new program.
    """
    if sys.platform == "linux":
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
        raise RuntimeError("/proc/self/status has no VmHWM line")
    import resource

    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def _child(input_path: str, output_path: str) -> None:
    """Load only the cross-encoder, warm up, then rerank for a fixed time."""
    from pipecat_context_hub.services.onnx_backend import OnnxCrossEncoder

    job = json.loads(Path(input_path).read_text(encoding="utf-8"))
    model = OnnxCrossEncoder(
        job["model"], batch_size=job["batch_size"], intra_op_threads=job["threads"]
    )
    pairs = [[(query, content) for content in contents] for query, contents in job["queries"]]

    model.predict(pairs[0])

    whole_passes = job["concurrency"] == 1
    scores: dict[int, list[float]] = {}

    latencies: list[float] = []
    errors: list[BaseException] = []
    deadline = 0.0

    def worker(offset: int) -> None:
        index = offset
        done = 0
        try:
            while True:
                started = time.perf_counter()
                result = model.predict(pairs[index % len(pairs)])
                finished = time.perf_counter()
                latencies.append(finished - started)
                scores[index % len(pairs)] = result
                index += 1
                done += 1
                if finished >= deadline and not (whole_passes and done % len(pairs)):
                    return
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            errors.append(exc)

    workers = [threading.Thread(target=worker, args=(n,)) for n in range(job["concurrency"])]
    begun = time.perf_counter()
    deadline = begun + job["seconds"]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join()
    elapsed = time.perf_counter() - begun
    if errors:
        raise errors[0]

    Path(output_path).write_text(
        json.dumps(
            {
                "scores": [scores[n] for n in sorted(scores)],
                "latencies": latencies,
                "elapsed": elapsed,
                "peak_rss_bytes": _peak_rss_bytes(),
            }
        ),
        encoding="utf-8",
    )


def _queries() -> list[str]:
    """Single concepts taken from the retrieval-quality benchmark's queries."""
    from tests.benchmarks.test_retrieval_quality import _QUALITY_CASES

    texts: list[str] = []
    for case in _QUALITY_CASES:
        for field in ("query", "intent", "symbol"):
            texts.extend((getattr(case.input, field, None) or "").split(" + "))
    return list(dict.fromkeys(text.strip() for text in texts if text.strip()))


class _PairRecorder:
    """Stands in for the model, so candidates are collected without reranking."""

    def __init__(self) -> None:
        self.pairs: list[tuple[str, str]] = []

    def predict(self, sentences: list[tuple[str, str]]) -> list[float]:
        self.pairs = list(sentences)
        return [float(-rank) for rank in range(len(sentences))]


async def _collect(config: Any, store: Any) -> tuple[list[list[Any]], float]:
    """Return ``[query, contents]`` items and the p50 of a search without reranking."""
    from pipecat_context_hub.services.embedding import EmbeddingService
    from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker
    from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
    from pipecat_context_hub.shared.types import (
        SearchApiInput,
        SearchDocsInput,
        SearchExamplesInput,
    )

    embedding = EmbeddingService(config.embedding)
    recorder = _PairRecorder()
    reranker = CrossEncoderReranker(model_name=config.reranker.cross_encoder_model, enabled=True)
    reranker._model = recorder
    recording = HybridRetriever(store, embedding, cross_encoder=reranker)
    plain = HybridRetriever(store, embedding)
    tools = (
        ("search_docs", SearchDocsInput),
        ("search_api", SearchApiInput),
        ("search_examples", SearchExamplesInput),
    )

    queries: list[list[Any]] = []
    searches: list[tuple[str, Any]] = []
    for number, query in enumerate(_queries()):
        for shift in range(len(tools)):
            name, input_type = tools[(number + shift) % len(tools)]
            recorder.pairs = []
            await getattr(recording, name)(input_type(query=query))
            if len(recorder.pairs) == _CANDIDATES:
                queries.append([query, [content for _, content in recorder.pairs]])
                searches.append((name, input_type(query=query)))
                break
        if len(queries) == _MAX_QUERIES:
            break

    latencies: list[float] = []
    for round_number in range(_SEARCH_PASSES + 1):
        for name, search_input in searches:
            started = time.perf_counter()
            await getattr(plain, name)(search_input)
            if round_number:  # the first pass is warm-up
                latencies.append(time.perf_counter() - started)
    return queries, _percentile(latencies, 0.5) if latencies else 0.0


def _run_child(work_dir: Path, job: dict[str, Any]) -> dict[str, Any]:
    input_path = work_dir / "job.json"
    output_path = work_dir / "result.json"
    input_path.write_text(json.dumps(job), encoding="utf-8")
    output_path.unlink(missing_ok=True)
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(input_path), str(output_path)],
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECONDS,
        check=False,
    )
    label = f"batch={job['batch_size']} threads={job['threads']} c={job['concurrency']}"
    assert completed.returncode == 0, f"child {label} failed:\n{completed.stderr[-4000:]}"
    result: dict[str, Any] = json.loads(output_path.read_text(encoding="utf-8"))
    return result


def _assert_same_ranking(
    reference: list[list[float]], scores: list[list[float]], label: str
) -> None:
    assert [len(row) for row in scores] == [len(row) for row in reference], label
    for expected, actual in zip(reference, scores, strict=True):
        assert all(math.isfinite(score) for score in actual), f"{label}: non-finite score"
        for i, first in enumerate(expected):
            for j, second in enumerate(expected):
                if first - second > _SCORE_TOLERANCE:
                    assert actual[i] > actual[j], f"{label}: candidates {i} and {j} swapped"


def _threads_label(threads: int | None) -> str:
    return f"default ({min(4, os.cpu_count() or 1)})" if threads is None else str(threads)


@pytest.mark.benchmark
def test_rerank_settings() -> None:
    if os.environ.get(_ENABLE_ENV, "").strip() not in {"1", "true", "yes"}:
        pytest.skip(f"Set {_ENABLE_ENV}=1 to run the reranker settings benchmark.")
    if sys.platform == "win32":
        pytest.skip("peak RSS needs the POSIX resource module")

    from pipecat_context_hub.services import onnx_backend
    from pipecat_context_hub.services.index.reopening import open_index_for_reading
    from pipecat_context_hub.shared.config import HubConfig
    from pipecat_context_hub.shared.model_loading import quiet_model_loading

    seconds = float(os.environ.get(_SECS_ENV, "") or _DEFAULT_SECS)
    quiet_model_loading()
    config = HubConfig()
    for model_name in (config.embedding.model_name, config.reranker.cross_encoder_model):
        if not onnx_backend.is_model_cached(model_name):
            pytest.fail(f"weights for {model_name} are not cached; run `refresh` first")
    try:
        store = open_index_for_reading(config.storage)
    except Exception as exc:
        pytest.fail(f"local default index is not usable: {exc}")
    try:
        queries, search_p50 = asyncio.run(_collect(config, store))
    finally:
        store.close()
    if len(queries) < _MIN_QUERIES:
        pytest.fail(
            f"only {len(queries)} queries found {_CANDIDATES} candidates; "
            f"need {_MIN_QUERIES}. Run `refresh` first."
        )

    # Concurrency 1 decides the latency figures, so it runs forwards and then
    # backwards: steady drift on a busy machine then affects every pair alike.
    single = [(batch, threads, 1) for batch, threads in _SETTINGS]
    concurrent = [(batch, threads, _CONCURRENCY[1]) for batch, threads in _SETTINGS]
    runs = single + single[::-1] + concurrent

    results: dict[tuple[int, int | None, int], list[dict[str, Any]]] = {}
    reference: list[list[float]] | None = None
    with tempfile.TemporaryDirectory(prefix="rerank-bench-") as tmp:
        for batch, threads, concurrency in runs:
            result = _run_child(
                Path(tmp),
                {
                    "model": config.reranker.cross_encoder_model,
                    "queries": queries,
                    "batch_size": batch,
                    "threads": threads,
                    "concurrency": concurrency,
                    "seconds": seconds,
                },
            )
            # Only a whole pass has a score for every query.
            if concurrency == 1:
                if reference is None:
                    assert (batch, threads) == _OLD_SETTINGS
                    reference = result["scores"]
                _assert_same_ranking(
                    reference, result["scores"], f"batch={batch} threads={threads}"
                )
            else:
                assert all(math.isfinite(x) for row in result["scores"] for x in row)
            results.setdefault((batch, threads, concurrency), []).append(result)

    def pooled_p(key: tuple[int, int | None, int], fraction: float) -> float:
        return _percentile([x for run in results[key] for x in run["latencies"]], fraction)

    estimates = {pair: search_p50 + pooled_p((*pair, 1), 0.5) for pair in _SETTINGS}
    old_estimate = estimates[_OLD_SETTINGS]

    print(
        f"\n{len(queries)} queries, {_CANDIDATES} candidates each, at least {seconds:g} s per process, "
        f"{os.cpu_count()} CPUs; search without rerank p50 {search_p50 * 1000:.0f} ms\n"
    )
    print(
        "| Batch | Threads | Concurrency | p50 ms | p95 ms | Reranks/s | Peak RSS MB "
        "| Est. search p50 ms | Change |"
    )
    print("|---|---|---|---|---|---|---|---|---|")
    for concurrency in _CONCURRENCY:
        for batch, threads in _SETTINGS:
            key = (batch, threads, concurrency)
            runs_for_key = results[key]
            rate = sum(len(r["latencies"]) for r in runs_for_key) / sum(
                r["elapsed"] for r in runs_for_key
            )
            rss = max(r["peak_rss_bytes"] for r in runs_for_key) / 1024**2
            estimate, change = "-", "-"
            if concurrency == 1:
                value = estimates[(batch, threads)]
                estimate = f"{value * 1000:.0f}"
                change = f"{(value / old_estimate - 1) * 100:+.1f}%"
            print(
                f"| {batch} | {_threads_label(threads)} | {concurrency} "
                f"| {pooled_p(key, 0.5) * 1000:.0f} | {pooled_p(key, 0.95) * 1000:.0f} "
                f"| {rate:.1f} | {rss:.0f} | {estimate} | {change} |"
            )

    shipped = (onnx_backend._CROSS_ENCODER_BATCH_SIZE, onnx_backend._CROSS_ENCODER_THREADS)
    assert shipped in estimates, f"shipped settings {shipped} are not in the measured matrix"
    assert estimates[shipped] <= old_estimate * (1 + _MAX_SEARCH_P50_RISE), (
        f"shipped settings {shipped} raise the estimated single-search p50 from "
        f"{old_estimate * 1000:.0f} ms to {estimates[shipped] * 1000:.0f} ms"
    )


if __name__ == "__main__":
    _child(sys.argv[1], sys.argv[2])
