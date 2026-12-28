"""Opt-in benchmark of the text that the reranker scores for each chunk.

Run with ``just benchmark-rerank-window``, or:
  PIPECAT_HUB_ENABLE_RERANK_WINDOW_BENCHMARK=1 \
    uv run pytest tests/benchmarks/test_rerank_window.py -m benchmark -v -s

Needs a built index in the default location and cached model weights, and fails
without them. The default repositories alone hold too few long chunks for the
sampled sets: add more with ``pipecat-context-hub repos add`` and run
``refresh``. A set that is too small fails the run and is named.
``PIPECAT_HUB_RERANK_WINDOW_OUTPUT`` names a file for a JSON report with the
ranks of every query and the commit of every indexed repository.

Every query has one known target chunk and runs twice through
``HybridRetriever``: once as shipped, and once with ``best_window`` replaced by
the first 1,000 characters of the chunk. Sampled queries are comments or
sentences copied from the index, so they favour keyword search; the handwritten
ones paraphrase behaviour that appears past character 1,000 of the target. Two
more sets use the names that the label of a later window repeats: a class name
with one word from late in a method, and questions that name a method.

It always measures the default models on the default index: ``tests/conftest.py``
removes the other ``PIPECAT_HUB_*`` settings, and the acceptance limits were set
for the default reranker.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import re
import sqlite3
import statistics
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pipecat_context_hub.services.retrieval.rerank_window import COMMON_WORDS
from pipecat_context_hub.shared.types import ChunkedRecord

_ENABLE_ENV = "PIPECAT_HUB_ENABLE_RERANK_WINDOW_BENCHMARK"
_OUTPUT_ENV = "PIPECAT_HUB_RERANK_WINDOW_OUTPUT"
_FIXTURE = Path(__file__).parent / "fixtures" / "rerank_window_queries.json"

_CUT = 1000
_SEED = 11
_SAMPLE = 100
_MIN_WORDS = 6
# Example chunks are cut near 1,000 characters except for long single functions,
# so few TypeScript or JavaScript ones hold a comment past the cut.
_SMALLER_SETS = {"code ts/js, past": 40}
# More queries and longer chunks than the other sets. When "and" alone could choose
# a window, about 5% of these questions lost first place, and fewer near the cut.
_QUESTIONS = 300
_MIN_QUESTION_CHUNK = 1500
_MAX_WORD_CHUNKS = 150  # a word in more chunks than this says little about its target
_LIMIT = 10
_TOPS = (1, 5, 10)
_LARGEST_CANDIDATES = 20
_LARGEST_QUERY_WORDS = 60
_COST_QUERIES_PER_SET = 5

# Acceptance limits from docs/dev_plans/20261227-feature-rerank-best-window.md. Its
# Findings give the one for questions, which was set after the plan was signed.
_MIN_PAST_TOP5 = 0.80
_MAX_DOCS_PAST_LOSS = 0.02
_MAX_BEFORE_LOSS = {1: 0.03, 5: 0.02}
_MAX_QUESTION_LOSS = {1: 0.02, 5: 0.02}
_MAX_HANDWRITTEN_NET_LOSS = 2
_MIN_HANDWRITTEN = 24
_MIN_NO_ANSWER = 10
_SIGNIFICANCE = 0.05
_MAX_WINDOW_MS = 50.0

_PY_COMMENT = re.compile(r"(?m)^[ \t]*# ([A-Z][^\n]{30,120})$")
_JS_COMMENT = re.compile(r"(?m)^[ \t]*// ([A-Z][^\n]{30,120})$")
_SENTENCE = re.compile(r"(?:(?<=\n)|(?<=\. ))([A-Z][^.\n|<>{}`\[\]]{40,160}\.)(?=\s|$)")

_WORD = re.compile(r"[A-Za-z0-9]{3,}")

_LATE_WORD_SET = "class name + late word, past"
_QUESTION_SET = "question naming a method"
_QUESTION_FORMS = (
    "how does {owner} {method} work and what does it call",
    "what does {owner} {method} do and when is it called",
    "where is {method} in {owner} used and why does it need this",
)

_JS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx")

# name -> (content type, path suffixes, pattern)
_SOURCES: dict[str, tuple[str, tuple[str, ...], re.Pattern[str]]] = {
    "source python": ("source", (".py",), _PY_COMMENT),
    "code python": ("code", (".py",), _PY_COMMENT),
    "source ts/js": ("source", _JS_SUFFIXES, _JS_COMMENT),
    "code ts/js": ("code", _JS_SUFFIXES, _JS_COMMENT),
    "docs": ("doc", ("",), _SENTENCE),
}

_Pairs = list[tuple[str, str]]
_Choose = Callable[[ChunkedRecord, str], str]


@dataclass
class _Row:
    query: str
    target: str | None
    target_name: str
    ranks: dict[str, int | None] = field(default_factory=dict)
    low_confidence: dict[str, bool] = field(default_factory=dict)
    candidates: int = 0
    moved: int = 0
    moved_by_common_words: int = 0
    window_ms: float = 0.0


def _load_chunks(sqlite_path: Path) -> dict[str, list[ChunkedRecord]]:
    chunks: dict[str, list[ChunkedRecord]] = {}
    connection = sqlite3.connect(f"{sqlite_path.as_uri()}?mode=ro", uri=True)
    try:
        for row in connection.execute(
            "SELECT chunk_id, content, content_type, source_url, repo, path, indexed_at, "
            "metadata_json FROM chunks ORDER BY chunk_id"
        ):
            chunks.setdefault(row[2], []).append(
                ChunkedRecord(
                    chunk_id=row[0],
                    content=row[1],
                    content_type=row[2],
                    source_url=row[3],
                    repo=row[4],
                    path=row[5],
                    indexed_at=datetime.fromisoformat(row[6]),
                    metadata=json.loads(row[7]),
                )
            )
    finally:
        connection.close()
    return chunks


def _name(chunk: ChunkedRecord) -> str:
    parts = (chunk.metadata.get("class_name"), chunk.metadata.get("method_name"))
    symbol = ".".join(part for part in parts if isinstance(part, str) and part)
    return f"{chunk.path}:{symbol}" if symbol else chunk.path


def _sample(
    chunks: list[ChunkedRecord], suffixes: tuple[str, ...], pattern: re.Pattern[str], past: bool
) -> list[_Row]:
    """Pick texts that occur once in one chunk, on one side of the cut."""
    from pipecat_context_hub.services.retrieval.decompose import decompose_query

    rng = random.Random(_SEED)
    order = [c for c in chunks if len(c.content) > _CUT and c.path.endswith(suffixes)]
    rng.shuffle(order)
    everything = "\0".join(chunk.content for chunk in chunks)
    rows: list[_Row] = []
    for chunk in order:
        texts = [
            match.group(1).strip()
            for match in pattern.finditer(chunk.content)
            if (match.start(1) >= _CUT if past else match.end(1) <= _CUT)
        ]
        rng.shuffle(texts)
        for text in texts:
            if decompose_query(text) is not None:
                continue  # it would run as several searches, not as this text
            # A dash or an arrow on its own is not a word.
            words = sum(any(char.isalnum() for char in part) for part in text.split())
            if words >= _MIN_WORDS and everything.count(text) == 1:
                rows.append(_Row(text, chunk.chunk_id, _name(chunk)))
                break
        if len(rows) == _SAMPLE:
            break
    return rows


def _long_methods(chunks: list[ChunkedRecord]) -> list[tuple[ChunkedRecord, str, str]]:
    """Python methods longer than the cut that no other chunk shares a name with."""

    def names(chunk: ChunkedRecord) -> tuple[str, str]:
        meta = chunk.metadata
        return meta.get("class_name") or "", meta.get("method_name") or ""

    count = Counter(names(chunk) for chunk in chunks)
    methods = [
        (chunk, *names(chunk))
        for chunk in chunks
        if len(chunk.content) > _CUT
        and chunk.path.endswith(".py")
        and all(names(chunk))
        and count[names(chunk)] == 1
    ]
    random.Random(_SEED).shuffle(methods)
    return methods


def _late_words(chunks: list[ChunkedRecord]) -> list[_Row]:
    """A class name and a word that only one chunk of the class has, past the cut."""
    words = [{word.lower() for word in _WORD.findall(chunk.content)} for chunk in chunks]
    everywhere = Counter(word for found in words for word in found)
    in_class: dict[str, Counter[str]] = {}
    for chunk, found in zip(chunks, words, strict=True):
        in_class.setdefault(chunk.metadata.get("class_name") or "", Counter()).update(found)
    rng = random.Random(_SEED)
    rows: list[_Row] = []
    for chunk, owner, method in _long_methods(chunks):
        start = {match.group().lower() for match in _WORD.finditer(chunk.content[:_CUT])}
        label = {word.lower() for word in _WORD.findall(f"{chunk.path} {owner} {method}")}
        late = sorted(
            {
                word
                for match in _WORD.finditer(chunk.content, _CUT)
                if (word := match.group().lower()).isalpha()
                and len(word) > 4
                and in_class[owner][word] == 1
                and everywhere[word] <= _MAX_WORD_CHUNKS
            }
            - start
            - label
            - COMMON_WORDS
        )
        if late:
            rows.append(_Row(f"{owner} {rng.choice(late)}", chunk.chunk_id, _name(chunk)))
        if len(rows) == _SAMPLE:
            break
    return rows


def _questions(chunks: list[ChunkedRecord]) -> list[_Row]:
    """One question for each method, with its name written as separate words."""
    methods = [
        found
        for found in _long_methods(chunks)
        if len(found[0].content) > _MIN_QUESTION_CHUNK and not found[2].startswith("__")
    ]
    return [
        _Row(
            _QUESTION_FORMS[number % len(_QUESTION_FORMS)].format(
                owner=owner, method=" ".join(method.replace("_", " ").split())
            ),
            chunk.chunk_id,
            _name(chunk),
        )
        for number, (chunk, owner, method) in enumerate(methods[:_QUESTIONS])
    ]


def _handwritten(chunks: list[ChunkedRecord], cases: list[dict[str, str]]) -> list[_Row]:
    """Resolve targets by name, because chunk ids change with every commit."""
    keys = ("module_path", "class_name", "method_name")
    rows: list[_Row] = []
    for case in cases:
        found = [
            chunk
            for chunk in chunks
            if (chunk.repo, chunk.path) == (case["repo"], case["path"])
            and all((chunk.metadata.get(key) or "") == (case[key] or "") for key in keys)
            and chunk.content.find(case["evidence"]) >= _CUT
        ]
        if len(found) == 1:
            rows.append(_Row(case["query"], found[0].chunk_id, _name(found[0])))
        else:
            print(f"unresolved handwritten query ({len(found)} targets): {case['query']}")
    return rows


def _sign_test(gains: int, losses: int) -> float:
    """Two-sided exact sign test."""
    total = gains + losses
    if not total:
        return 1.0
    tail = sum(math.comb(total, k) for k in range(min(gains, losses) + 1))
    return min(1.0, 2 * tail / 2**total)


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _head(chunk: ChunkedRecord, query: str) -> str:
    """What the reranker scored before it chose a window."""
    return chunk.content[:_CUT]


def _shipped_window() -> _Choose:
    """The function that ``cross_encoder`` really calls.

    Read from the caller, not from ``rerank_window``, so that the benchmark
    measures what ships even if ``cross_encoder`` stops using that function.
    """
    from pipecat_context_hub.services.retrieval import cross_encoder

    choose: _Choose = vars(cross_encoder)["best_window"]
    return choose


class _Arms:
    """Runs searches with either window choice and records what the model got."""

    def __init__(self, retriever: Any, model: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from pipecat_context_hub.services.retrieval import cross_encoder

        self._shipped = _shipped_window()
        self._patch = lambda choose: monkeypatch.setattr(cross_encoder, "best_window", choose)
        self._retriever = retriever
        self._predict = model.predict
        self._lock = threading.Lock()  # concepts are reranked on several threads
        self.pairs: _Pairs = []
        self.chosen: list[tuple[ChunkedRecord, str, str]] = []
        self.ms = 0.0
        self._running = 0
        self._since = 0.0
        monkeypatch.setattr(model, "predict", self._recording_predict)

    def _recording_predict(self, sentences: _Pairs) -> list[float]:
        with self._lock:
            self.pairs.extend(sentences)
        # Never reuse a score from the other arm: the batch it was padded in
        # changes its last digits, which can break a tie that the server keeps.
        scores: list[float] = self._predict(sentences)
        return scores

    def search(self, query: str, content_type: str, arm: str) -> list[Any]:
        choose = self._shipped if arm == "window" else _head
        self.pairs, self.chosen, self.ms = [], [], 0.0

        def timed(chunk: ChunkedRecord, text: str) -> str:
            with self._lock:  # time that overlapping calls share counts once
                if not self._running:
                    self._since = time.perf_counter()
                self._running += 1
            result = choose(chunk, text)
            with self._lock:
                self._running -= 1
                if not self._running:
                    self.ms += (time.perf_counter() - self._since) * 1000
                self.chosen.append((chunk, text, result))
            return result

        self._patch(timed)
        results, _ = asyncio.run(
            self._retriever._hybrid_search(query, {"content_type": content_type}, _LIMIT)
        )
        return list(results)

    def run(self, row: _Row, content_type: str) -> dict[str, _Pairs]:
        """Fill in ``row`` and return the pairs that each arm sent to the model."""
        from pipecat_context_hub.services.retrieval.evidence import assemble_evidence

        sent: dict[str, _Pairs] = {}
        candidates: list[list[str]] = []
        for arm in ("head", "window"):  # the shipped arm is last: ``row`` keeps its figures
            results = self.search(row.query, content_type, arm)
            sent[arm] = self.pairs
            assert self.pairs == [(text, chosen) for _, text, chosen in self.chosen]
            candidates.append([chunk.chunk_id for chunk, _, _ in self.chosen])
            if arm == "head":
                assert all(chosen == chunk.content[:_CUT] for chunk, _, chosen in self.chosen)
            ids = [result.chunk.chunk_id for result in results]
            row.ranks[arm] = ids.index(row.target) + 1 if row.target in ids else None
            report = assemble_evidence(row.query, results, {"content_type": content_type})
            row.low_confidence[arm] = report.low_confidence
        # Tied scores keep the order of the candidates, so that must match too.
        assert candidates[0] == candidates[1], f"the arms got different candidates: {row.query!r}"
        row.window_ms = self.ms
        row.candidates = len(self.chosen)
        words = re.findall(r"[A-Za-z0-9]+", row.query)
        content_words = " ".join(word for word in words if word.lower() not in COMMON_WORDS)
        for chunk, _, chosen in self.chosen:
            head = chunk.content[:_CUT]
            if chosen != head:
                row.moved += 1
                row.moved_by_common_words += self._shipped(chunk, content_words) == head
        return sent


def _within(row: _Row, arm: str, top: int) -> bool:
    rank = row.ranks[arm]
    return rank is not None and rank <= top


def _changes(rows: list[_Row], top: int) -> tuple[int, int]:
    """How many targets entered and left the first ``top`` results."""
    gains = sum(_within(row, "window", top) and not _within(row, "head", top) for row in rows)
    losses = sum(_within(row, "head", top) and not _within(row, "window", top) for row in rows)
    return gains, losses


def _share(rows: list[_Row], arm: str, top: int) -> float:
    return sum(_within(row, arm, top) for row in rows) / len(rows)


def _check_set(name: str, rows: list[_Row]) -> list[str]:
    """Return the acceptance limits that this query set misses."""
    missed: list[str] = []
    allowed: dict[int, float] = {}  # top -> net loss, in queries
    if name == "handwritten":
        allowed = {10: _MAX_HANDWRITTEN_NET_LOSS}
    elif name == "docs, past":
        allowed = {5: _MAX_DOCS_PAST_LOSS * len(rows)}
    elif name == _QUESTION_SET:
        allowed = {top: share * len(rows) for top, share in _MAX_QUESTION_LOSS.items()}
    elif name.endswith(", before"):
        allowed = {top: share * len(rows) for top, share in _MAX_BEFORE_LOSS.items()}
    elif _share(rows, "window", 5) < _MIN_PAST_TOP5:
        missed.append(f"{name}: top 5 is {_share(rows, 'window', 5):.0%}, not {_MIN_PAST_TOP5:.0%}")
    # The sign test covers the ranks that the plan limits for this set.
    for top in allowed or (5,):
        gains, losses = _changes(rows, top)
        if top in allowed and losses - gains > allowed[top] + 1e-9:
            missed.append(f"{name}: top {top} lost {losses - gains} of {len(rows)} queries")
        if losses > gains and _sign_test(gains, losses) < _SIGNIFICANCE:
            missed.append(f"{name}: significant loss at top {top} (+{gains}/-{losses})")
    return missed


def _print_set(name: str, rows: list[_Row]) -> None:
    cells = [name, str(len(rows))]
    for top in _TOPS:
        gains, losses = _changes(rows, top)
        cells.append(
            f"{_share(rows, 'head', top):.0%} -> {_share(rows, 'window', top):.0%} "
            f"(+{gains}/-{losses}, p={_sign_test(gains, losses):.2g})"
        )
    low = [sum(row.low_confidence[arm] for row in rows) / len(rows) for arm in ("head", "window")]
    cells.append(f"{low[0]:.0%} -> {low[1]:.0%}")
    candidates = sum(row.candidates for row in rows) or 1
    cells.append(f"{sum(row.moved for row in rows) / candidates:.0%}")
    cells.append(f"{sum(row.moved_by_common_words for row in rows) / candidates:.0%}")
    print("| " + " | ".join(cells) + " |")


def _model_cost(model: Any, sent: list[dict[str, _Pairs]]) -> dict[str, dict[str, float]]:
    """Model time and tokens per pair for both arms, on the same candidates."""
    tokenizer = model._backend._tokenizer
    ms = {"head": 0.0, "window": 0.0}
    tokens = {"head": 0, "window": 0}
    count = sum(len(pairs["head"]) for pairs in sent)
    model.predict(sent[0]["head"])  # warm-up
    for number, pairs in enumerate(sent):
        for arm in ("head", "window") if number % 2 else ("window", "head"):
            started = time.perf_counter()
            model.predict(pairs[arm])
            ms[arm] += (time.perf_counter() - started) * 1000
            encodings = tokenizer.encode_batch(pairs[arm])
            tokens[arm] += sum(sum(encoding.attention_mask) for encoding in encodings)
    return {
        arm: {"ms_per_pair": ms[arm] / count, "tokens_per_pair": tokens[arm] / count} for arm in ms
    }


def _largest_chunk_ms(chunks: dict[str, list[ChunkedRecord]]) -> list[float]:
    """Times of ``best_window`` over a full candidate list of the largest indexed chunk.

    The query is that chunk's most common words, because the time grows with the
    number of matches.
    """
    best_window = _shipped_window()
    largest = max((c for group in chunks.values() for c in group), key=lambda c: len(c.content))
    print(f"largest chunk: {len(largest.content)} characters")
    counts = Counter(re.findall(r"[a-z0-9]{3,}", largest.content.lower()))
    query = " ".join(word for word, _ in counts.most_common(_LARGEST_QUERY_WORDS))
    runs: list[float] = []
    for _ in range(20):
        started = time.perf_counter()
        for _ in range(_LARGEST_CANDIDATES):
            best_window(largest, query)
        runs.append((time.perf_counter() - started) * 1000)
    return runs


def _repository_commit() -> str:
    completed = subprocess.run(
        ["git", "describe", "--always", "--dirty", "--abbrev=40", "--exclude=*"],
        cwd=Path(__file__).parent,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.stdout.strip() or "unknown"


@pytest.mark.benchmark
def test_rerank_window(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.environ.get(_ENABLE_ENV, "").strip() not in {"1", "true", "yes"}:
        pytest.skip(f"Set {_ENABLE_ENV}=1 to run the rerank window benchmark.")
    output = os.environ.get(_OUTPUT_ENV, "").strip()

    from pipecat_context_hub.services import onnx_backend
    from pipecat_context_hub.services.embedding import EmbeddingService
    from pipecat_context_hub.services.index.reopening import open_index_for_reading
    from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker
    from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
    from pipecat_context_hub.shared.config import HubConfig
    from pipecat_context_hub.shared.index_lock import refresh_generation
    from pipecat_context_hub.shared.model_loading import quiet_model_loading

    quiet_model_loading()
    config = HubConfig()
    for model_name in (config.embedding.model_name, config.reranker.cross_encoder_model):
        if not onnx_backend.is_model_cached(model_name):
            pytest.fail(f"weights for {model_name} are not cached; run `refresh` first")
    generation = refresh_generation(config.storage.data_dir)
    try:
        store = open_index_for_reading(config.storage)
    except Exception as exc:
        pytest.fail(f"local default index is not usable: {exc}")

    commit = _repository_commit()  # before the run, so that a later edit cannot mislabel it
    try:
        chunks = _load_chunks(config.storage.sqlite_path)
        fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
        assert len(fixture["no_answer"]) >= _MIN_NO_ANSWER
        sets: dict[str, tuple[str, list[_Row]]] = {}
        for name, (content_type, suffixes, pattern) in _SOURCES.items():
            for side in ("past", "before"):
                rows = _sample(chunks.get(content_type, []), suffixes, pattern, side == "past")
                needed = _SMALLER_SETS.get(f"{name}, {side}", _SAMPLE)
                assert len(rows) >= needed, (
                    f"{name}, {side}: only {len(rows)} of {needed} queries found; "
                    "index more repositories (`repos add`, then `refresh`)"
                )
                sets[f"{name}, {side}"] = (content_type, rows)
        for name, rows, needed in (
            (_LATE_WORD_SET, _late_words(chunks["source"]), _SAMPLE),
            (_QUESTION_SET, _questions(chunks["source"]), _QUESTIONS),
        ):
            assert len(rows) >= needed, f"{name}: only {len(rows)} of {needed} queries found"
            sets[name] = ("source", rows)
        handwritten = _handwritten(chunks["source"], fixture["handwritten"])
        assert len(handwritten) >= _MIN_HANDWRITTEN, f"only {len(handwritten)} targets resolve"
        sets["handwritten"] = ("source", handwritten)
        for content_type in ("source", "code", "doc"):
            questions = [_Row(query, None, "") for query in fixture["no_answer"]]
            sets[f"no answer, {content_type}"] = (content_type, questions)

        reranker = CrossEncoderReranker(
            model_name=config.reranker.cross_encoder_model,
            top_n=config.reranker.top_n,
            enabled=True,
        )
        reranker.ensure_model()
        model: Any = reranker._model
        assert reranker.enabled and model is not None
        retriever = HybridRetriever(
            store, EmbeddingService(config.embedding), cross_encoder=reranker
        )
        sent: list[dict[str, _Pairs]] = []
        five_ms: list[float] = []
        with monkeypatch.context() as patch:
            arms = _Arms(retriever, model, patch)
            for name, (content_type, rows) in sets.items():
                pairs = [arms.run(row, content_type) for row in rows]
                assert all(p["head"] and len(p["head"]) == len(p["window"]) for p in pairs), name
                if name.endswith(", past") or name == "handwritten":
                    assert any(p["head"] != p["window"] for p in pairs), f"{name}: arms are equal"
                    sent += pairs[:_COST_QUERIES_PER_SET]
            for first in range(0, len(handwritten) - 4, 5):
                five = [row.query for row in handwritten[first : first + 5]]
                arms.search(" + ".join(five), "source", "window")
                assert {text for _, text, _ in arms.chosen} == set(five)
                five_ms.append(arms.ms)
        assert reranker.enabled, "the reranker switched itself off during the run"

        cost = _model_cost(model, sent)
        largest_ms = _largest_chunk_ms(chunks)
        repos = sorted({chunk.repo for group in chunks.values() for chunk in group if chunk.repo})
        metadata = store.get_all_metadata()
        repo_commits = {repo: metadata.get(f"repo:{repo}:commit_sha") for repo in repos}
        index_commit = repo_commits.get("pipecat-ai/pipecat")
        if refresh_generation(config.storage.data_dir) != generation:
            pytest.fail("a refresh changed the index during the run; run the benchmark again")
    finally:
        store.close()

    print(
        f"\ncommit {commit}; indexed pipecat {index_commit}; "
        f"reranker {config.reranker.cross_encoder_model}; first 1,000 characters -> window\n"
    )
    print("| Set | n | Top 1 | Top 5 | Top 10 | Low confidence | Windows moved | By common words |")
    print("|---|---|---|---|---|---|---|---|")
    missed: list[str] = []
    for name, (_, rows) in sets.items():
        _print_set(name, rows)
        if not name.startswith("no answer"):
            missed += _check_set(name, rows)
    print()
    for name, (_, rows) in sets.items():
        for row in rows:
            changed = [
                top for top in _TOPS if _within(row, "head", top) != _within(row, "window", top)
            ]
            if changed:
                verb = "lost" if _within(row, "head", changed[0]) else "gained"
                print(
                    f"{verb} at top {changed} [{name}] {row.ranks['head']} -> "
                    f"{row.ranks['window']}: {row.query!r} in {row.target_name!r}"
                )

    single = [row.window_ms for _, rows in sets.values() for row in rows]
    timings = {
        f"{case}_{label}_ms": value
        for case, runs in (
            ("single_concept", single),
            ("five_concepts", five_ms),
            ("largest_chunk", largest_ms),
        )
        for label, value in (("median", statistics.median(runs)), ("p95", _percentile(runs, 0.95)))
    }
    print("\nbest_window: " + ", ".join(f"{key} {value:.1f}" for key, value in timings.items()))
    for arm, figures in cost.items():
        print(
            f"model, {arm}: {figures['ms_per_pair']:.2f} ms and "
            f"{figures['tokens_per_pair']:.0f} tokens per pair"
        )
    missed += [
        f"{key} is {value:.1f}, above {_MAX_WINDOW_MS:.0f}"
        for key, value in timings.items()
        if value > _MAX_WINDOW_MS
    ]

    if output:
        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "commit": commit,
            "indexed_pipecat_commit": index_commit,
            "indexed_repositories": repo_commits,
            "reranker_model": config.reranker.cross_encoder_model,
            "timings": timings,
            "model": cost,
            "missed": missed,
            "sets": {name: [vars(row) for row in rows] for name, (_, rows) in sets.items()},
        }
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"wrote {path}")
    assert not missed, "acceptance limits missed:\n" + "\n".join(missed)
