"""``get_example``: the whole file of a hit, or an answer that says what it holds instead."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
import threading
from collections import Counter
from collections.abc import Callable, Iterator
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
from pipecat_context_hub.shared.code_chunks import chunk_code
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


def _cut(text: str) -> list[str]:
    return _cut_code(text, ChunkingConfig())


def cut_before_nul_was_replaced(text: str) -> list[str]:
    """As in an index from before ``_cut_code`` did that."""
    return chunk_code(text, max_tokens=256, overlap_tokens=25, prefer_boundaries=True)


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


def _answer(records: list[ChunkedRecord], known: bool, **options: Any) -> GetExampleOutput:
    """The answer for the first record. If not *known*, the file cannot be rebuilt."""
    request = GetExampleInput(example_id=records[0].chunk_id, **options)
    read = records if known else [*records, records[0]]
    return hybrid._example_answer(
        request, IndexResult(chunk=records[0], score=1.0, match_type="keyword"), read
    )


def _length(output: GetExampleOutput) -> int:
    return len(finish_response(output.model_dump_json(), _NOTES))


def test_long_names_give_way_to_the_limit() -> None:
    path = "/".join(["😀" * 60] * 10) + "/bot.py"
    key_files = [f"{'😀' * 60}/{i}.py" for i in range(10)]
    (first, *rest) = file_records("x = 1\n" * 20_000, path, key_files=key_files)
    output = _answer([first.model_copy(update={"chunk_id": "a"}), *rest], True)
    assert 49_000 < _length(output) <= MAX_RESPONSE_CHARS  # once 53,407
    assert output.metadata.path == path and output.metadata.key_files == []
    assert output.files[0].line_end and output.files[0].line_end > 300


def test_a_readme_that_cannot_be_shown_takes_no_space() -> None:
    records = file_records("x = 1\n" * 6000, readme_content="r" * 65_000)
    output = _answer(records, True)
    assert (output.files[0].scope, output.files[0].total_lines) == ("full_file", 6000)
    assert (output.metadata.readme_content, output.readme_truncated) == ("", True)


_LISTS = ("key_files", "capability_tags", "detected_symbols")


def _lists(output: GetExampleOutput) -> list[list[str]]:
    return [output.metadata.key_files, output.capability_tags, output.detected_symbols]


def test_every_answer_shares_its_space_in_the_same_order() -> None:
    """The path, then 5,000 for the file, 8,000 for the README, and the lists of names."""
    line, readme_line, name = "x" * 98 + "\n", "# 12345\n", "n" * 75  # 100, 9 and 79 characters
    readmes = {"none": None, "short": readme_line, "long": readme_line * 1100, "line": "r" * 65_000}
    # Each path is in the answer six times. The last ones leave no space, or hardly any.
    paths = [20, 2000, 4500, 5500, 6000, 7000, 7500, *range(7700, 7860, 8), 8200]
    cells: Counter[str] = Counter()
    for path, count, (kind, readme), names, known in itertools.product(
        paths, [0, 1, 50, 405, 600], readmes.items(), [0, 5, 200], [True, False]
    ):
        if not known and count == 0:
            continue
        text = line * count
        metadata: dict[str, Any] = dict.fromkeys(_LISTS, [name] * names)
        cut = _cut if known else (lambda text: [text])
        records = file_records(text, "p" * path, cut=cut, readme_content=readme, **metadata)
        records[0] = records[0].model_copy(update={"chunk_id": "a"})
        output = _answer(records, known)
        (file,) = output.files
        shown, lists = output.metadata.readme_content, _lists(output)

        # What cannot be cut, counted in the answer itself.
        bare = output.model_copy(deep=True)
        bare.files[0].content, bare.metadata.readme_content = "", ""
        bare.metadata.key_files = bare.capability_tags = bare.detected_symbols = []
        room = 48_000 - len(json.dumps(bare.model_dump(mode="json")))
        if room >= 12:
            assert _length(output) <= MAX_RESPONSE_CHARS
        assert output.metadata.path == file.path == "p" * path and bool(file.content) == bool(text)
        if room < 12:
            assert not any(lists) and not shown and escaped_size(file.content) <= 12
            cells["no room"] += 1

        content = escaped_size(file.content)
        readme_size = escaped_size(shown or "")
        cut_names = any(len(some) < min(names, 100) for some in lists)
        # In lines of 100 and 9 characters; the README can take what is less than one of the file.
        assert not shown or content > min(5_000, escaped_size(text), room) - 100
        if any(lists):
            assert content > min(5_000, escaped_size(text)) - 100
            if kind in ("short", "long"):
                assert readme_size > min(8_000, escaped_size(readme or "")) - 9
        if cut_names or (file.content != text and room > 5_000):
            # Nothing is given up while there is space: at most one name or line would fit, and
            # the file and the README have at most 45,000.
            used = content + readme_size + sum(len(json.dumps(some)) - 2 for some in lists)
            assert room - used < 200 or content + readme_size > 45_000 - 100
        if not shown:  # then it has cost nothing
            without = _answer(records, known, include_readme=False)
            assert (without.files, _lists(without)) == (output.files, lists)
            cells["README without effect"] += kind != "none"
        cells["names cut"] += cut_names and any(lists)
        cells["all names gone"] += bool(names) and not any(lists) and room >= 12
        cells["below the minimum"] += 12 <= room < 5_000 and file.content != text
        cells["README below its part"] += kind == "long" and 0 < readme_size < 7_900
        cells["whole"] += file.content == text and not cut_names and not output.readme_truncated
    assert len(cells) == 7 and min(cells.values()) > 20, cells


def test_a_later_page_keeps_space_only_for_its_own_lines() -> None:
    path = "/".join(["😀" * 60] * 10) + "/bot.py"
    text = ("x" * 98 + "\n") * 1000 + "end\n"
    (first, *rest) = file_records(text, path, key_files=["bot.py"], capability_tags=["tts"])
    output = _answer([first.model_copy(update={"chunk_id": "a"}), *rest], True, line_start=1001)
    assert output.files[0].content == "end\n"
    assert (output.metadata.key_files, output.capability_tags) == (["bot.py"], ["tts"])


def test_the_file_never_gets_less_than_its_minimum() -> None:
    """With hardly more than the 3,950 characters that 5,000 give it, one line before the match
    would no longer be in the first quarter, and a shorter one after it would take its place."""
    before, match, after = "b" * 1238 + "\n", "m" * 8 + "\n", "a" * 2698 + "\n"
    pieces = [before, match, after, "c" * 1053 + "\n"]
    for names in ([], [["n" * 16] * 100]):
        fitted = fit_example(pieces, 1, "", line_start=None, readme=None, space=5000, names=names)
        assert fitted.file.content == before + match + after
        assert (fitted.file.line_start, fitted.file.line_end) == (1, 3)


_PART = "line 001\n"  # every line of the next test takes 10 characters when escaped


@pytest.mark.parametrize("known", [True, False], ids=["pieces", "chunk"])
@pytest.mark.parametrize("readme_lines", [0, 30, 1200])
@pytest.mark.parametrize(
    ("match", "line_start"),
    [(1, None), (300, None), (600, None), (300, 1), (1, 2), (1, 301), (1, 600), (1, 9999)],
)
def test_the_minimum_is_what_the_file_can_use(
    match: int, line_start: int | None, readme_lines: int, known: bool
) -> None:
    def fitting(size: int, space: int) -> int:
        return min(size, max(space, 0) // 10 * 10)

    first = min(line_start or 1, 600) if known else 1
    usable = (601 - first) * 10
    readme = _PART * readme_lines or None
    readme_size = 0 if line_start and line_start > 1 else readme_lines * 10
    names = ["n" * 16] * 100  # 20 characters each, with quotes, comma and space
    for space in (20, 300, 2000, 3400, 5000, 5400, 7000, 9000, 14_000, 20_000, 48_000):
        # The order that the module gives, in numbers.
        file_min = fitting(usable, min(5000, space))
        readme_min = fitting(readme_size, min(8000, space - file_min))
        left, counts = space, []
        for _ in range(2):
            counts.append(min(100, max(0, min(8000, left - file_min - readme_min)) // 20))
            left -= max(0, counts[-1] * 20 - 2)
        left = min(left, 45_000)
        size = fitting(usable, left - readme_min)

        fitted = fit_example(
            [_PART] * 600 if known else None,
            match - 1,
            _PART * 600,
            line_start=line_start,
            readme=readme,
            space=space,
            names=[names, names],
        )
        assert [len(some) for some in fitted.names] == counts, space
        assert fitted.file.content == _PART * (size // 10), space
        if known and line_start:
            assert fitted.file.line_start == first
        shown = _PART * (fitting(readme_size, left - size) // 10)
        assert fitted.readme == (shown if readme_size else None), space


@pytest.mark.parametrize(
    ("pieces", "matched", "line_start", "content"),
    [
        (["x" * 60_000, "end"], 1, None, "end"),  # the line is too long, its rest is not
        (["x" * 60_000, "a", "b\n", "end"], 1, None, "ab\nend"),
        (["a\n", "x" * 60_000], 0, 1, "a\n"),  # the next line does not fit
        (["a\n", "x" * 60_000], 0, None, "a\n"),
    ],
)
def test_nothing_is_kept_for_a_line_that_cannot_be_shown(
    pieces: list[str], matched: int, line_start: int | None, content: str
) -> None:
    names = [["bot.py"], ["tts"]]
    readme = "# Bot\n"
    fitted = fit_example(
        pieces, matched, "", line_start=line_start, readme=readme, space=5000, names=names
    )
    assert (fitted.file.content, fitted.names, fitted.readme) == (content, names, readme)


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("x = 1\0\n", "full_file"),
        ("def\0f():\n    return '\0'\n\n" * 100, "full_file"),  # with spaces, cut elsewhere
        ("\0" * 700 + "\n", "full_file"),
        ("x = '\0'\n" * 9000, "excerpt"),
    ],
)
@pytest.mark.parametrize("kind", ["file", "fallback", "doc"])
async def test_a_nul_in_an_older_index_is_a_space(
    reader: _Reader, text: str, scope: str, kind: str
) -> None:
    """The index was made before NUL was replaced at ingest, and is not made again."""
    stored = file_records(text, cut=cut_before_nul_was_replaced)
    assert any("\0" in record.content for record in stored)
    if kind == "fallback":
        stored = [stored[0].model_copy(update={"metadata": {"chunk_index": 1}})]
    elif kind == "doc":
        stored = [stored[0].model_copy(update={"content_type": "doc"})]
    reader.index.upsert(stored)
    for record in {stored[0].chunk_id: stored[0], stored[-1].chunk_id: stored[-1]}.values():
        output = await _get(reader, record.chunk_id)
        (file,) = output.files
        whole = text.replace("\0", " ") if kind == "file" else record.content.replace("\0", " ")
        assert file.scope == (scope if kind == "file" else "chunk")
        if file.scope == "excerpt":
            whole = _shown(whole, file)
        assert file.content.split("\n") == whole.split("\n")  # pytest is slow to compare long texts
        assert output.metadata.summary == record.content[:200].replace("\0", " ")
        assert "\\u0000" not in output.model_dump_json()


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
            for cut in (
                output.citation.section,
                output.metadata.foundational_class,
                output.files[0].language,
            ):
                assert cut and cut.endswith("😀…") and huge.startswith(cut[:-1])
                assert 480 < escaped_size(cut) <= 500
            assert output.evidence.known[0].citations == [output.citation]


def test_a_short_text_is_not_cut() -> None:
    assert fit_text("a" * 500) == "a" * 500
    assert fit_text("a" * 501) == "a" * 494 + "…"
    assert fit_text("界" * 83) == "界" * 83
    assert fit_text("界" * 84) == "界" * 82 + "…"  # six characters each when escaped
    cut = "of more than 500 characters, counted as escaped in JSON, is cut and ends with '…'."
    names = "at most the first 100, in 8,000 characters counted as escaped in JSON."
    for field, says in (
        (GetExampleOutput.model_fields["citation"], cut),
        (TaxonomyEntry.model_fields["foundational_class"], cut),
        (ExampleFile.model_fields["language"], cut),
        (GetExampleOutput.model_fields["capability_tags"], names),
        (TaxonomyEntry.model_fields["key_files"], names),
    ):
        assert field.description and says in field.description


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
        space = rng.randint(12, 400)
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
        ("ab\n" * 12 + "b" * 60, "ab\n" * 12 + "bb", True),
        ("abc\n" * 10 + "b" * 60, "abc\n" * 10, False),  # the lines before it fill the space
        ("abc\n" * 9 + "é" * 60, "abc\n" * 9, False),  # 5 are left, too few for one character
    ],
)
def test_a_chunk_is_cut_at_a_line_end_unless_a_line_is_too_long(
    chunk: str, content: str, line_truncated: bool
) -> None:
    file = fit_example(None, 0, chunk, line_start=None, readme=None, space=50).file
    assert (file.content, file.line_truncated, file.chunk_cut) == (content, line_truncated, True)


def test_every_cut_chunk_keeps_the_contract() -> None:
    rng = random.Random(5)
    cells: Counter[tuple[bool, bool]] = Counter()
    for _ in range(20_000):
        chunk = "".join(rng.choice('ab\né😀"') for _ in range(rng.randint(1, 60)))
        space = rng.randint(12, 120)
        file = fit_example(None, 0, chunk, line_start=None, readme=None, space=space).file
        content = file.content
        assert content and chunk.startswith(content) and escaped_size(content) <= space
        assert file.chunk_cut == (content != chunk)
        assert file.line_truncated == (content != chunk and content[-1] != "\n")
        if not file.chunk_cut:
            continue
        rest = chunk[len(content) :]
        line = rest[: rest.find("\n") + 1] or rest  # what follows, up to the end of its line
        if file.line_truncated:
            assert escaped_size(content + rest[0]) > space
        else:
            assert escaped_size(content + line) > space
            # A line that alone is too long is left out only if not one character fits.
            assert escaped_size(line) <= space or escaped_size(content + rest[0]) > space
        cells[file.line_truncated, escaped_size(line) > space] += 1
    # Not cut inside a line: the next one fits alone, or it does not and there is no room.
    assert min(cells[False, False], cells[False, True], cells[True, True]) > 50, cells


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
