"""Unit tests for the code chunker and its inverse, ``join_chunks``."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from pipecat_context_hub.services.ingest.github_ingest import _MAX_FILE_BYTES
from pipecat_context_hub.shared import code_chunks
from pipecat_context_hub.shared.code_chunks import chunk_code, join_chunks
from pipecat_context_hub.shared.config import ChunkingConfig
from pipecat_context_hub.shared.types import IndexQuery

_FIXTURE = (
    Path(__file__).parents[1] / "fixtures/get_example/turn-management-detect-user-waiting.py.txt"
)


def _cut(text: str, *, overlap: int = 25, boundaries: bool = True) -> list[str]:
    return chunk_code(text, max_tokens=256, overlap_tokens=overlap, prefer_boundaries=boundaries)


def _join(chunks: list[str], *, overlap: int = 25, boundaries: bool = True) -> list[str] | None:
    return join_chunks(chunks, max_tokens=256, overlap_tokens=overlap, prefer_boundaries=boundaries)


def _random_text(rng: random.Random) -> str:
    """Repetitive text, where one overlap is easily mistaken for another."""
    lines = [
        "0,\n", "\n", "a\n", "def f():\n", "    x\n", "class A:\n", "  0, 0,\n", "async def g():\n",
        "y" * 150 + "\n", "\u2028", "\x0c", "\x85", "z", "x" * 99 + "\n", "\t\n", "é\n", "function q() {\n",
    ]  # fmt: skip
    pool = rng.sample(lines, rng.randint(1, 4))
    return "".join(rng.choice(pool) for _ in range(rng.randint(0, 1500)))


def test_the_file_that_was_returned_as_a_fragment() -> None:
    text = _FIXTURE.read_text(encoding="utf-8")
    chunks = _cut(text)
    assert len(chunks) == 5  # as in the index in which this was found
    pieces = _join(chunks)
    assert pieces is not None and len(pieces) == len(chunks)
    assert "".join(pieces) == text
    assert "".join(chunks) != text


@pytest.mark.parametrize(
    "options",
    [{}, {"boundaries": False}, {"overlap": 0}, {"overlap": 60}, {"overlap": 1}],
    ids=str,
)
def test_random_texts_come_back_exactly(options: dict[str, int | bool]) -> None:
    rng = random.Random(7)
    several = 0
    for _ in range(300):
        text = _random_text(rng)
        chunks = _cut(text, **options)  # type: ignore[arg-type]
        pieces = _join(chunks, **options)  # type: ignore[arg-type]
        assert pieces is not None, repr(text)
        assert "".join(pieces) == text
        assert all(c.endswith(p) for c, p in zip(chunks, pieces, strict=True))
        several += len(chunks) > 1
    assert several > 150


@pytest.mark.parametrize("text", ["", "x", "\n", "x" * 5000, "def f(): ...\n" + "x" * 5000])
def test_small_and_odd_texts(text: str) -> None:
    pieces = _join(_cut(text))
    assert pieces is not None and "".join(pieces) == text


def _changed(chunks: list[str]) -> list[str]:
    return [*chunks[:2], chunks[2].replace("e", "E"), *chunks[3:]]


@pytest.mark.parametrize("boundaries", [True, False])
def test_what_the_chunker_did_not_cut_is_refused(boundaries: bool) -> None:
    text = "".join(f"def function_{i}():\n    return {i} * {i}\n\n\n" for i in range(200))
    chunks = _cut(text, boundaries=boundaries)
    assert len(chunks) > 5
    assert _join([], boundaries=boundaries) is None
    assert _join(["x" * 600, *chunks], boundaries=boundaries) is None
    assert _join(_changed(chunks), boundaries=boundaries) is None
    assert _join(chunks[:2] + chunks[3:], boundaries=boundaries) is None  # one is missing
    assert _join([text], boundaries=boundaries) is None  # too long for one chunk
    assert _join(_cut(text, overlap=10, boundaries=boundaries), boundaries=boundaries) is None


def test_two_possible_sources_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real text is known for which this happens, so the chunker is made to agree."""
    chunks = ["a\n", "a\ndef b():\n"]
    monkeypatch.setattr(code_chunks, "chunk_code", lambda text, **options: chunks)
    monkeypatch.setattr(code_chunks, "_overlap_by_boundaries", lambda piece, chars: "")
    assert _join(chunks) == chunks
    monkeypatch.setattr(code_chunks, "_overlap_by_lines", lambda chunk, chars: "a\ndef ")
    assert _join(chunks) is None


@pytest.mark.parametrize(
    "line", ["x" * 924 + "\n", "x" * 101 + "\n", "def f(): " + "x" * 916 + "\n", "def f(): pass\n"]
)
def test_the_query_limit_holds_every_chunk_of_the_largest_file(line: str) -> None:
    chunks = _cut(line * (_MAX_FILE_BYTES // len(line)))
    limit = next(m.le for m in IndexQuery.model_fields["limit"].metadata if hasattr(m, "le"))
    assert 300 < len(chunks) < limit


def test_the_defaults_are_those_of_the_ingester() -> None:
    config = ChunkingConfig()
    text = _FIXTURE.read_text(encoding="utf-8")
    assert chunk_code(text) == chunk_code(
        text,
        max_tokens=config.code_max_tokens,
        overlap_tokens=config.code_overlap_tokens,
        prefer_boundaries=config.code_prefer_function_boundaries,
    )
