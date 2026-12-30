"""``get_example``: the whole file of a hit, or an answer that says what it holds instead."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import threading
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from mcp.types import CallToolRequestParams

from pipecat_context_hub.cli import main
from pipecat_context_hub.server.main import create_server
from pipecat_context_hub.services.index.fts import FTSIndex
from pipecat_context_hub.services.index.store import IndexStore
from pipecat_context_hub.services.ingest.github_ingest import _cut_code
from pipecat_context_hub.services.retrieval import hybrid
from pipecat_context_hub.services.retrieval.example_file import (
    MAX_RESPONSE_CHARS,
    escaped_size,
    fit_example,
    fit_names,
    fit_text,
)
from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
from pipecat_context_hub.shared.config import ChunkingConfig, StorageConfig
from pipecat_context_hub.shared.exit_codes import EXIT_REFRESH_IN_PROGRESS
from pipecat_context_hub.shared.index_lock import RefreshInProgressError
from pipecat_context_hub.shared.response_finish import IndexNotes, finish_response
from pipecat_context_hub.shared.types import (
    ChunkedRecord,
    ExampleFile,
    GetExampleInput,
    GetExampleOutput,
    IndexQuery,
    IndexResult,
    TaxonomyEntry,
)
from tests.unit.test_index_store import _make_record

FIXTURE = (
    Path(__file__).parents[1] / "fixtures/get_example/turn-management-detect-user-waiting.py.txt"
)
_NOTES = IndexNotes(
    staleness={"last_refresh_at": "2026-01-01T00:00:00+00:00", "age_days": 300.0, "hint": "h" * 90},
    hint={"matched_groups": ["g"] * 20, "repos_not_indexed": ["owner/repo"] * 60},
)


def file_records(text: str, path: str = "examples/bot.py", **metadata: Any) -> list[ChunkedRecord]:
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
        for i, chunk in enumerate(_cut_code(text, ChunkingConfig()))
    ]


def _lines(text: str) -> list[str]:
    return [line + "\n" for line in text.split("\n")[:-1]] + [text.split("\n")[-1]]


def _shown(text: str, file: ExampleFile) -> str:
    """What *file* has to hold, taken from the source by its line numbers."""
    assert file.line_start is not None and file.line_end is not None
    return "".join(_lines(text)[file.line_start - 1 : file.line_end])


class _Reader:
    """A ``FTSIndex`` as an ``IndexReader``, which counts its reads."""

    def __init__(self, index: FTSIndex) -> None:
        self.index = index
        self.reads: list[IndexQuery] = []

    def snapshot(self) -> _Reader:
        return self

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        self.reads.append(query)
        return self.index.search(query)

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        raise AssertionError("a lookup needs no vectors")


@pytest.fixture
def reader(tmp_path: Path) -> Iterator[_Reader]:
    index = FTSIndex(tmp_path / "metadata.db", create=True)
    yield _Reader(index)
    index.close()


async def _get(reader: _Reader, example_id: str, **options: Any) -> GetExampleOutput:
    return await HybridRetriever(reader).get_example(
        GetExampleInput(example_id=example_id, **options)
    )


# ---------------------------------------------------------------------------
# From the index
# ---------------------------------------------------------------------------


async def test_every_chunk_of_the_file_gives_the_whole_file(reader: _Reader) -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    records = file_records(text, capability_tags=["turn-management"], key_files=["bot.py"])
    # Written out of order, and beside a file whose path starts the same.
    reader.index.upsert([*records[::-1], *file_records(text + "\n# other\n", "examples/bot.pyi")])
    ranges = []
    for record in records:
        output = await _get(reader, record.chunk_id)
        (file,) = output.files
        assert (file.content, file.scope) == (text, "full_file")
        assert (file.line_start, file.line_end, file.total_lines) == (1, 185, 185)
        assert not file.line_truncated and not output.evidence.unknown
        assert output.capability_tags == ["turn-management"]
        assert output.metadata.capabilities == [] and output.metadata.key_files == ["bot.py"]
        assert output.evidence.known[0].citations == [output.citation]
        assert output.citation.line_range is not None
        first, last = output.citation.line_range
        assert record.content.endswith("".join(_lines(text)[first - 1 : last]))
        ranges.append((first, last))
    # The matched ranges follow each other: the overlap belongs to the chunk before.
    assert ranges[0][0] == 1 and ranges[-1][1] == 185
    assert [first for first, _ in ranges[1:]] == [last + 1 for _, last in ranges[:-1]]
    assert len(reader.reads) == 2 * len(records)


@pytest.mark.parametrize("content_type", ["source", "doc"])
async def test_a_record_that_is_not_example_code_stays_a_chunk(
    reader: _Reader, content_type: Any
) -> None:
    reader.index.upsert([_make_record("a", "text", content_type, metadata={"line_range": [3, 4]})])
    for options in ({}, {"line_start": 2}):
        output = await _get(reader, "a", **options)
        (file,) = output.files
        assert (file.content, file.scope) == ("text", "chunk")
        assert (file.line_start, file.line_end, file.total_lines) == (None, None, None)
        assert output.citation.line_range is None
        (gap,) = output.evidence.unknown
        assert "not example code" in gap.reason
        assert ("line_start was ignored" in gap.reason) == bool(options)


def _without_middle(records: list[ChunkedRecord]) -> list[ChunkedRecord]:
    return records[:2] + records[3:]


def _renumbered(records: list[ChunkedRecord]) -> list[ChunkedRecord]:
    """The middle one lost, and no gap in the numbers."""
    kept = _without_middle(records)
    return [r.model_copy(update={"metadata": {"chunk_index": i}}) for i, r in enumerate(kept)]


def _same_number(records: list[ChunkedRecord]) -> list[ChunkedRecord]:
    return [r.model_copy(update={"metadata": {"chunk_index": 0}}) for r in records]


def _no_number(records: list[ChunkedRecord]) -> list[ChunkedRecord]:
    return [r.model_copy(update={"metadata": {}}) for r in records]


@pytest.mark.parametrize("damage", [_without_middle, _renumbered, _same_number, _no_number])
async def test_a_file_that_cannot_be_proved_is_not_called_the_file(
    reader: _Reader, damage: Any, caplog: pytest.LogCaptureFixture
) -> None:
    records = file_records(FIXTURE.read_text(encoding="utf-8"))
    reader.index.upsert(damage(records))
    with caplog.at_level(logging.WARNING):
        output = await _get(reader, records[1].chunk_id, line_start=5)
    (file,) = output.files
    assert (file.content, file.scope, file.line_start) == (records[1].content, "chunk", None)
    (gap,) = output.evidence.unknown
    assert "could not be rebuilt" in gap.reason and "line_start was ignored" in gap.reason
    assert "could not rebuild" in caplog.text


async def test_a_read_that_fills_the_limit_is_incomplete(
    reader: _Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is missing at the end cannot be seen in the text: here the first two of three
    chunks are themselves a whole file."""
    records = file_records("x = 1\n" * 400)
    assert len(records) == 3
    reader.index.upsert(records)
    for limit, scope in ((2, "chunk"), (3, "chunk"), (4, "full_file")):
        monkeypatch.setattr(hybrid, "_MAX_FILE_CHUNKS", limit)
        assert (await _get(reader, records[0].chunk_id)).files[0].scope == scope


async def test_a_file_without_its_first_chunk_is_incomplete(reader: _Reader) -> None:
    """The rest cuts into the same chunks, so only their numbers tell."""
    records = file_records("x = 1\n" * 400)[1:]
    reader.index.upsert(records)
    assert (await _get(reader, records[0].chunk_id)).files[0].scope == "chunk"


async def test_the_limit_is_the_largest_that_a_query_allows() -> None:
    IndexQuery(query_text="", limit=hybrid._MAX_FILE_CHUNKS)
    with pytest.raises(ValueError):
        IndexQuery(query_text="", limit=hybrid._MAX_FILE_CHUNKS + 1)


async def test_an_error_of_the_second_read_reaches_the_caller(
    reader: _Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = file_records("x = 1\n")
    reader.index.upsert(records)
    search = reader.index.search

    def fail(query: IndexQuery) -> list[IndexResult]:
        if query.filter_only:
            raise RuntimeError("lost")
        return search(query)

    monkeypatch.setattr(reader.index, "search", fail)
    with pytest.raises(RuntimeError, match="lost"):
        await _get(reader, records[0].chunk_id)


_LATER = {"indexed_at": datetime(2030, 1, 1, tzinfo=UTC)}


@pytest.mark.parametrize(
    ("kept", "change", "limit", "scope"),
    [
        ([], {}, 2000, None),  # the refresh has deleted the file
        ([0, 2], {}, 2000, None),  # or holds another state of it
        ([1], {}, 2000, "chunk"),  # the same record is there: no refresh, but a damaged index
        ([0, 1, 2], {}, 2000, "full_file"),
        ([0, 2], {}, 2, "chunk"),  # not all were read, so nothing follows from its absence
        ([0, 1], {}, 2, "chunk"),
        # A forced refresh at the same commit gives the same IDs.
        ([0, 1, 2], _LATER, 2000, None),
        ([0, 1, 2], {"content": "y"}, 2000, None),
        ([0, 1], _LATER, 2, None),
    ],
)
async def test_an_index_that_changes_between_the_reads_asks_to_retry(
    reader: _Reader,
    monkeypatch: pytest.MonkeyPatch,
    kept: list[int],
    change: dict[str, Any],
    limit: int,
    scope: str | None,
) -> None:
    records = file_records("x = 1\n" * 400)
    monkeypatch.setattr(hybrid, "_MAX_FILE_CHUNKS", limit)
    reader.index.upsert(records)
    search = reader.index.search

    def overtaken(query: IndexQuery) -> list[IndexResult]:
        found = search(query)
        if not query.filter_only:
            reader.index.clear()
            reader.index.upsert([records[i].model_copy(update=change) for i in kept])
        return found

    monkeypatch.setattr(reader.index, "search", overtaken)
    if scope is None:
        with pytest.raises(RefreshInProgressError, match="Retry in 60-120 seconds"):
            await _get(reader, records[1].chunk_id)
    else:
        assert (await _get(reader, records[1].chunk_id)).files[0].scope == scope


def test_both_doors_ask_to_retry_when_a_refresh_overtakes_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (record,) = file_records("x = 1\n")
    store = IndexStore(StorageConfig(data_dir=tmp_path), create=True)
    search = FTSIndex.search

    def overtaken(self: FTSIndex, query: IndexQuery) -> list[IndexResult]:
        found = search(self, query)
        if "chunk_id" in query.filters:
            store._fts.delete_by_repo("org/repo")
        return found

    monkeypatch.setattr(FTSIndex, "search", overtaken)
    arguments = {"example_id": record.chunk_id}
    try:
        asyncio.run(store.upsert([record]))
        server = create_server(
            HybridRetriever(store), configured_repos=frozenset(), tainted_repos=frozenset()
        )
        call: Any = server.get_request_handler("tools/call")
        params = CallToolRequestParams(name="get_example", arguments=arguments)
        answer = asyncio.run(call.handler(None, params))
        assert answer.is_error and "Retry in 60-120 seconds" in answer.content[0].text

        asyncio.run(store.upsert([record]))
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(tmp_path))
        result = CliRunner().invoke(main, ["get-example", record.chunk_id])
        assert result.exit_code == EXIT_REFRESH_IN_PROGRESS, result.output
        assert "Retry in 60-120 seconds" in result.stderr and not result.stdout
    finally:
        store.close()


async def test_the_file_is_rebuilt_off_the_event_loop(
    reader: _Reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads = []

    def noting(function: Any) -> Any:
        def call(*args: Any, **options: Any) -> Any:
            threads.append(threading.get_ident())
            return function(*args, **options)

        return call

    for name in ("join_chunks", "fit_example"):
        monkeypatch.setattr(hybrid, name, noting(getattr(hybrid, name)))
    (record,) = file_records("x = 1\n")
    reader.index.upsert([record])
    assert (await _get(reader, record.chunk_id)).files[0].scope == "full_file"
    assert len(threads) == 2 and threading.get_ident() not in threads


async def test_a_long_file_can_be_read_in_steps(reader: _Reader) -> None:
    text = "".join(f"def function_{i}():\n    return {i}  # é\n\n\n" for i in range(3000)) + "end"
    records = file_records(text, readme_content="# Read me\n")
    reader.index.upsert(records)

    around = await _get(reader, records[60].chunk_id)
    (file,) = around.files
    assert file.scope == "excerpt" and file.content == _shown(text, file)
    assert around.citation.line_range is not None and file.line_start is not None
    assert 1 < file.line_start < around.citation.line_range[0]
    assert around.metadata.readme_content == "# Read me\n"

    parts, line = [], 1
    while line <= 12_001:
        output = await _get(reader, records[60].chunk_id, line_start=line)
        (file,) = output.files
        assert (file.scope, file.line_start, file.total_lines) == ("excerpt", line, 12_001)
        assert output.citation == around.citation  # still what the search matched
        assert output.metadata.readme_content == ("# Read me\n" if line == 1 else None)
        parts.append(file.content)
        assert file.line_end is not None
        line = file.line_end + 1
    assert "".join(parts) == text and len(parts) > 2
    past = (await _get(reader, records[0].chunk_id, line_start=10**9)).files[0]
    assert (past.content, past.line_start, past.line_end) == ("end", 12_001, 12_001)


async def test_a_chunk_that_begins_far_into_a_long_line_is_shown(reader: _Reader) -> None:
    records = file_records("#" + "a" * 50_000 + "\x0cMATCH\n")  # a form feed ends a chunk only
    reader.index.upsert(records)
    (file,) = (await _get(reader, records[1].chunk_id)).files
    assert (file.content, file.line_start, file.line_truncated) == ("MATCH\n", 1, True)
    (file,) = (await _get(reader, records[1].chunk_id, line_start=1)).files
    assert file.content.startswith("#aaa") and file.line_truncated


async def test_a_chunk_that_begins_with_the_end_of_a_long_line_is_shown(reader: _Reader) -> None:
    records = file_records("#" + "a" * 50_000 + "\x0c\nMATCH\n")
    reader.index.upsert(records)
    output = await _get(reader, records[1].chunk_id)
    (file,) = output.files
    assert (file.content, file.line_truncated) == ("\nMATCH\n", True)
    assert output.citation.line_range == (file.line_start, file.line_end) == (1, 2)


_WORST = {
    "plain": "x = 1\n",
    "quotes": '"\\"\\\\"\n',
    "CJK": "漢字かな\n",
    "emoji": "😀😀\n",
    "control characters": "\x01\x02\x0c\n",
    "one line": "漢",
}


@pytest.mark.parametrize("line", _WORST.values(), ids=list(_WORST))
@pytest.mark.parametrize("known", [True, False], ids=["file", "fallback"])
async def test_no_answer_is_longer_than_the_limit(reader: _Reader, line: str, known: bool) -> None:
    text = line * (120_000 // len(line))
    records = file_records(
        text,
        "examples/" + "é" * 200 + "/bot.py",
        key_files=[f"{'é' * 60}/{i}.py" for i in range(400)],
        capability_tags=["tag"] * 300,
        readme_content=("# " + line.strip() + "\n") * 9000,
    )
    if not known:  # a chunk of 100,000 characters that is no file
        big = {"content": text[:100_000], "metadata": {**records[0].metadata, "chunk_index": 7}}
        records = [records[0].model_copy(update=big)]
    reader.index.upsert(records)
    for options in ({}, {"line_start": 1}, {"line_start": 500}, {"include_readme": False}):
        output = await _get(reader, records[len(records) // 2].chunk_id, **options)
        finished = finish_response(output.model_dump_json(), _NOTES)
        assert finished != output.model_dump_json()
        assert len(finished) <= MAX_RESPONSE_CHARS
        assert len(finished) > MAX_RESPONSE_CHARS * 0.6  # the space is used
        (file,) = output.files
        assert file.scope == ("excerpt" if known else "chunk")
        assert file.content and file.line_truncated == (line == "漢")
        readme = output.metadata.readme_content
        assert output.readme_truncated == (readme is not None)
        if not known:
            assert "The chunk was cut to fit" in output.evidence.unknown[0].reason
        assert len(output.metadata.key_files) < 100


def _texts(value: Any, name: str = "") -> Iterator[tuple[str, str]]:
    """Every string in *value*, with the name of the field that holds it."""
    if isinstance(value, str):
        yield name, value
    elif isinstance(value, dict):
        for key, part in value.items():
            yield from _texts(part, key)
    elif isinstance(value, list):
        for part in value:
            yield from _texts(part, name)


@pytest.mark.parametrize("kind", ["file", "fallback", "doc", "not found"])
async def test_no_field_is_too_long(reader: _Reader, kind: str) -> None:
    """Everything that can be long is, in one record; only its path and URL are ordinary."""
    huge, names = "😀" * 2100, ["😀" * 60] * 400
    metadata: dict[str, Any] = {
        **dict.fromkeys(("section", "foundational_class", "language"), huge),
        **dict.fromkeys(("key_files", "capability_tags", "detected_symbols"), names),
    }
    (first, *rest) = file_records("😀😀\n" * 40_000, readme_content="# 😀\n" * 9000, **metadata)
    change: dict[str, Any] = {"chunk_id": "😀" * 256}
    if kind == "doc":
        change["content_type"] = "doc"
    first = first.model_copy(update=change)
    if kind != "not found":
        reader.index.upsert([first, *rest] if kind == "file" else [first])
    for options in ({}, {"line_start": 2}, {"include_readme": False}):
        output = await _get(reader, "😀" * 256, **options)
        assert len(output.files) == (kind != "not found")
        finished = finish_response(output.model_dump_json(), _NOTES)
        assert len(finished) <= MAX_RESPONSE_CHARS
        # The ID may have 256 characters, in evidence with a few words beside it.
        longest = 256 * 12 + 100
        for name, text in _texts(output.model_dump(mode="json")):
            assert escaped_size(text) <= longest or name in {"content", "readme_content"}, name
        if output.files:
            assert output.files[0].content and output.files[0].path == first.path
            for cut in (output.citation.section, output.metadata.foundational_class):
                assert cut and cut.endswith("😀…") and huge.startswith(cut[:-1])
                assert 480 < escaped_size(cut) <= 500
            assert output.evidence.known[0].citations == [output.citation]


def test_a_short_text_is_not_cut() -> None:
    assert fit_text("a" * 500) == "a" * 500
    assert fit_text("a" * 501) == "a" * 494 + "…"
    description = GetExampleOutput.model_fields["citation"].description
    assert description and "more than 500 characters is cut" in description


# ---------------------------------------------------------------------------
# The parts of an answer
# ---------------------------------------------------------------------------


def _fit(text: str, space: int, **options: Any) -> Any:
    """*text* with every line as a piece; ``match`` is the line that was matched."""
    pieces = [line for line in _lines(text) if line]
    match = options.pop("match", 1)
    arguments = {"line_start": None, "readme": None, **options}
    return fit_example(pieces, match - 1, "", space=space, **arguments)


_TEN = "".join(f"line {i:03}\n" for i in range(1, 101))  # 10 characters a line when escaped


@pytest.mark.parametrize(
    ("match", "lines"),
    [
        (1, (1, 20)),
        (3, (1, 20)),  # what the lines before do not use goes to those after
        (50, (45, 64)),  # a quarter before
        (95, (81, 100)),  # and the other way round
        (100, (81, 100)),
    ],
)
def test_an_excerpt_is_placed_around_the_match(match: int, lines: tuple[int, int]) -> None:
    fitted = _fit(_TEN, 200, match=match)
    file = fitted.file
    assert (file.line_start, file.line_end) == lines and file.total_lines == 100
    assert file.content == "".join(_lines(_TEN)[lines[0] - 1 : lines[1]])
    assert file.scope == "excerpt" and fitted.matched_lines == (match, match)


def test_the_match_is_shown_even_if_it_needs_the_space_of_the_lines_before() -> None:
    text = "a\n" * 50 + "x" * 95 + "\n" + "b\n" * 50
    file = _fit(text, 100, match=51).file
    assert file.content == "a\n" + "x" * 95 + "\n"
    assert (file.line_start, file.line_end, file.line_truncated) == (50, 51, False)


@pytest.mark.parametrize("line_start", [None, 51])
def test_a_line_that_is_too_long_is_cut(line_start: int | None) -> None:
    text = "a\n" * 50 + "é" * 95 + "\n" + "b\n" * 50
    file = _fit(text, 100, match=51, line_start=line_start).file
    assert (file.content, file.line_truncated) == ("é" * 16, True)  # six characters each
    assert (file.line_start, file.line_end) == (51, 51)


_LONG = "é" * 40 + "MATCH" + "b" * 200 + "\n"  # the match is 40 characters into its line


@pytest.mark.parametrize(
    ("pieces", "line_start", "space", "content"),
    [
        (["é" * 40, _LONG[40:]], None, 120, _LONG[40:160]),  # beyond the 20 that fit
        (["é" * 40, _LONG[40:]], None, 240, _LONG[40:]),  # to the end of the line
        (["é" * 40, _LONG[40:]], None, 241, _LONG[40:]),  # not only its first character
        (["é" * 40, _LONG[40:]], 1, 120, "é" * 20),  # asked for the line, not for the match
        (["a\n", "é" * 40, _LONG[40:] + "c\n"], None, 120, _LONG[40:160]),
        (["a\n", "é" * 40, _LONG[40:] + "c\n"], 2, 120, "é" * 20),
        (["a\n" + "é" * 40, _LONG[40:]], None, 120, _LONG[40:160]),
        (["é" * 40 + "a\n", _LONG], None, 120, "é" * 20),  # the match is the line
    ],
)
def test_a_match_inside_a_line_that_is_too_long_is_shown(
    pieces: list[str], line_start: int | None, space: int, content: str
) -> None:
    matched = next(i for i, piece in enumerate(pieces) if "MATCH" in piece)
    fitted = fit_example(pieces, matched, "", line_start=line_start, readme=None, space=space)
    file = fitted.file
    assert (file.content, file.line_truncated, file.scope) == (content, True, "excerpt")
    line = "".join(pieces).count("\n", 0, "".join(pieces).index("MATCH")) + 1
    assert file.line_start == file.line_end == line
    assert fitted.matched_lines is not None and fitted.matched_lines[0] == line


_A = "a" * 100  # does not fit in the 50 characters below


@pytest.mark.parametrize(
    ("pieces", "content", "lines", "truncated"),
    [
        ([_A, "\nMATCH\n"], "\nMATCH\n", (1, 2), True),  # once only the newline
        ([_A, "MATCH\n", "b\n" * 30], "MATCH\n" + "b\n" * 14, (1, 15), True),
        ([_A, "MATCH\n" + _A], "MATCH\n", (1, 1), True),  # the next one can be read whole
        ([_A, "\n" + _A], "a" * 50, (2, 2), True),  # no text of the match beside its newline
        ([_A, "\n\n" + "b" * 47], "\n" + "b" * 47, (2, 3), False),
        (["a" * 40, "\n" + "b" * 20], "b" * 20, (2, 2), False),
        (["a" * 20, "\n" + "b" * 25, "\nccc"], "a" * 20 + "\n" + "b" * 25 + "\n", (1, 2), False),
        ([_A, "\n", "b\n"], "\nb\n", (1, 2), True),  # the match is only a newline
        ([_A, "\n"], "\n", (1, 1), True),
        ([_A, "MATCH"], "MATCH", (1, 1), True),
    ],
)
def test_what_follows_a_match_inside_a_long_line_is_shown(
    pieces: list[str], content: str, lines: tuple[int, int], truncated: bool
) -> None:
    file = fit_example(pieces, 1, "", line_start=None, readme=None, space=50).file
    assert (file.content, file.line_truncated, file.scope) == (content, truncated, "excerpt")
    assert (file.line_start, file.line_end) == lines


def _check_excerpt(
    text: str, start: int, match: str, line_start: int | None, space: int, file: Any
) -> None:
    """The contract of an excerpt, from offsets into *text* alone."""

    def size(part: str) -> int:
        return len(json.dumps(part)) - 2

    begins = [0, *(i + 1 for i, char in enumerate(text[:-1]) if char == "\n")]
    ends = [*begins[1:], len(text)]

    def line_of(place: int) -> int:
        return sum(begin <= place for begin in begins)

    def span(first: int, last: int) -> str:
        return text[begins[first - 1] : ends[last - 1]]

    first, last, total = file.line_start, file.line_end, len(begins)
    shown = next((start + i for i, char in enumerate(match) if char != "\n"), start)
    assert file.total_lines == total and size(file.content) <= space
    # It begins at the start of a line; at the match in it only if the line is too long.
    begin = begins[first - 1]
    assert file.line_truncated == (size(span(first, first)) > space)
    if line_start is not None:
        assert first == min(line_start, total)
    elif file.line_truncated:
        begin = max(begin, start)
    assert file.content and text.startswith(file.content, begin)
    # It ends with a line, and the next one does not fit. Or that first line does not.
    end = begin + len(file.content)
    if end == ends[last - 1]:
        assert last == total or size(file.content + span(last + 1, last + 1)) > space
    else:
        assert file.line_truncated and first == last and size(text[begin : end + 1]) > space
    assert file.scope == ("full_file" if file.content == text else "excerpt")
    if line_start is not None:
        return
    # The match is there, with the line ends before its text unless they leave no room for it.
    assert begin <= shown < end
    match_line = line_of(start)
    if begin > start:
        head = span(match_line, line_of(shown))
        if size(span(match_line, match_line)) > space:
            head = head[start - begins[match_line - 1] :]
        assert size(head) > space
        match_line = line_of(shown)
    if not file.line_truncated:  # no space is left over, and three quarters are for the match on
        assert first == 1 or size(span(first - 1, last)) > space
        assert last == total or size(span(match_line, last + 1)) > space - space // 4


def test_every_excerpt_keeps_the_contract() -> None:
    rng = random.Random(3)
    cells: Counter[tuple[bool, ...]] = Counter()
    left_out = 0
    for _ in range(20_000):
        # Every other character is there once, so that its place is known.
        text = "".join(chr(0x4E00 + i) for i in range(rng.randint(2, 60)))
        for _ in range(rng.randint(0, 12)):
            i = rng.randrange(len(text))
            text = text[:i] + "\n" * rng.randint(1, 3) + text[i + 1 :]
        cuts = sorted(rng.sample(range(1, len(text)), rng.randint(0, min(5, len(text) - 1))))
        pieces = [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)], strict=True)]
        matched = rng.randrange(len(pieces))
        start = sum(map(len, pieces[:matched]))
        space = rng.randint(6, 400)
        line_start = rng.choice([None, None, rng.randint(1, 20)])
        file = fit_example(
            pieces, matched, "", line_start=line_start, readme=None, space=space
        ).file
        _check_excerpt(text, start, pieces[matched], line_start, space, file)

        lines = _lines(text)
        number = text.count("\n", 0, start) if line_start is None else line_start - 1
        line = lines[min(number, len([line for line in lines if line]) - 1)]
        column = 0 if line_start else start - (text.rfind("\n", 0, start) + 1)
        cells[
            line_start is None,
            escaped_size(line) <= space,
            column > 0,
            escaped_size(line[column:]) <= space,
            line_start is None and pieces[matched][0] == "\n",
        ] += 1
        left_out += line_start is None and number + 1 < file.line_start  # type: ignore[operator]
    # Asked for: the line fits or not. The match: it fits, in all four ways; or not, and the
    # match begins it, or is inside it and the rest fits (a newline or text), or does not.
    assert len(cells) == 2 + 4 + 1 + 3 and min(cells.values()) > 20, cells
    assert left_out > 50


@pytest.mark.parametrize(
    ("line_start", "scope", "lines"),
    [(1, "full_file", (1, 100)), (2, "excerpt", (2, 100)), (101, "excerpt", (100, 100))],
)
def test_line_start_in_a_file_that_fits(
    line_start: int, scope: str, lines: tuple[int, int]
) -> None:
    file = _fit(_TEN, 1000, line_start=line_start, match=70).file
    assert (file.scope, file.line_start, file.line_end) == (scope, *lines)


def test_only_a_newline_ends_a_line() -> None:
    text = "a\x0cb\u2028c\x85d\re\nlast"
    fitted = fit_example(
        ["a\x0c", "b\u2028c", "\x85d\re\nla", "st"], 2, "", line_start=None, readme=None, space=999
    )
    assert fitted.file.content == text and fitted.file.total_lines == 2
    assert fitted.matched_lines == (1, 2)


@pytest.mark.parametrize(
    ("chunk", "content", "line_truncated"),
    [
        ("a\n" * 20, "a\n" * 16, False),
        ("a\n\n" + "é" * 60, "a\n\n" + "é" * 7, True),  # once only the lines before it
        ("é" * 60, "é" * 8, True),
        ("a\n" + "b" * 48, "a\n", False),  # fits alone, so it is not cut
    ],
)
def test_a_chunk_is_cut_at_a_line_end_unless_a_line_is_too_long(
    chunk: str, content: str, line_truncated: bool
) -> None:
    file = fit_example(None, 0, chunk, line_start=None, readme=None, space=50).file
    assert (file.content, file.line_truncated, file.chunk_cut) == (content, line_truncated, True)


def test_an_empty_file_has_one_line() -> None:
    file = fit_example([""], 0, "", line_start=None, readme=None, space=100).file
    assert (file.content, file.scope, file.line_start, file.line_end) == ("", "full_file", 1, 1)


def test_the_readme_gets_what_the_file_leaves() -> None:
    readme = "123456789\n" * 2000  # 11 characters a line when escaped
    small = _fit("x\n", 1003, readme=readme)
    assert small.file.scope == "full_file"
    assert (len(small.readme), small.readme_truncated) == (90 * 10, True)
    # A long file leaves 8,000 for it.
    long = _fit(_TEN * 100, 20_000, readme=readme)
    assert len(long.file.content) == 12_000 // 10 * 9
    assert long.readme_truncated and long.readme == "123456789\n" * (8_000 // 11)
    short = _fit(_TEN * 100, 20_000, readme="short\n")
    assert (short.readme, short.readme_truncated) == ("short\n", False)
    assert len(short.file.content) == 19_990 // 10 * 9
    step = _fit(_TEN * 100, 20_000, readme=readme, line_start=2)
    assert (step.readme, step.readme_truncated) == (None, False)


def test_sizes_are_those_of_an_escaped_response() -> None:
    for text in _WORST.values():
        assert escaped_size(text) == len(json.dumps({"a": text})) - len(json.dumps({"a": ""}))


def test_names_are_limited_in_number_and_size() -> None:
    assert fit_names(["a"] * 200) == ["a"] * 100
    assert fit_names(["é" * 100] * 50, chars=1300) == ["é" * 100] * 2
    assert fit_names([]) == []
    for model, field in ((TaxonomyEntry, "key_files"), (GetExampleOutput, "capability_tags")):
        description = model.model_fields[field].description
        assert description and "at most the first 100, in 8,000 characters" in description


def test_a_file_has_to_say_what_it_holds() -> None:
    with pytest.raises(ValueError, match="scope"):
        ExampleFile.model_validate({"path": "a", "content": "b"})
