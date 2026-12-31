"""Example READMEs in the SQLite index."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from pipecat_context_hub.services.index.errors import CorruptKeywordIndexError
from pipecat_context_hub.services.index.fts import (
    _ROWS_WITH_README_SQL,
    _SWEEP_READMES_SQL,
    _UPDATE_TRIGGER_SQL,
    FTSIndex,
)
from pipecat_context_hub.services.index.readmes import different_readmes, split_readme
from pipecat_context_hub.services.index.store import IndexStore
from pipecat_context_hub.services.index.vector import VectorIndex
from pipecat_context_hub.shared.config import StorageConfig
from pipecat_context_hub.shared.types import ChunkedRecord, IndexQuery
from tests.unit._readme_cases import (
    README_CASE_RECORDS,
    assert_frozen_answers,
    assert_one_record_in_memory,
    assert_readme_invariant,
    dump_index,
    old_hub_upsert,
    readme_copies,
    readme_key,
    readme_violations,
    write_old_index,
)
from tests.unit.test_example_file import _Reader
from tests.unit._records import _make_record


def test_get_example_answers_as_frozen(tmp_path: Path) -> None:
    store = IndexStore(StorageConfig(data_dir=tmp_path), create=True)
    try:
        asyncio.run(store.upsert(README_CASE_RECORDS))
        assert_frozen_answers(store)
    finally:
        store.close()
    path = StorageConfig(data_dir=tmp_path).sqlite_path
    assert_readme_invariant(path)
    assert readme_copies(path) == []


@pytest.fixture
def index(tmp_path: Path) -> Iterator[FTSIndex]:
    index = FTSIndex(tmp_path / "index.db", create=True)
    yield index
    index.close()


def _chunk(chunk_id: str, readme: str | None = None, **metadata: Any) -> ChunkedRecord:
    if readme is not None:
        metadata["readme_content"] = readme
    return _make_record(chunk_id, content="pipecat bot", content_type="code", metadata=metadata)


def _lookup(index: FTSIndex, chunk_id: str) -> dict[str, Any]:
    (found,) = index.search(IndexQuery(query_text="", filters={"chunk_id": chunk_id}))
    return found.chunk.metadata


def _rows(path: Path, sql: str) -> list[Any]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def _stored(path: Path) -> set[str]:
    return {key for (key,) in _rows(path, "SELECT readme_id FROM readmes")}


# --- writes and the sweep ---

_REPOS = ["org/a", "org/b", None]
_SOURCES = ["https://x/1", "https://x/2", "https://x/3", "https://x/4"]
_TEXTS: list[str | None] = [
    "# A\n",
    "# B\n",
    "# C\n" * 2000,
    'odd \0 \ud800 "q" \\',
    "",
    None,
]


def _random_record(rng: random.Random) -> ChunkedRecord:
    metadata: dict[str, Any] = {"n": rng.randrange(5)}
    if rng.random() < 0.85:
        metadata["readme_content"] = rng.choice(_TEXTS)
    repo = rng.choice(_REPOS)
    return _make_record(
        f"c{rng.randrange(24)}",
        content="pipecat bot",
        content_type="doc" if repo is None else rng.choice(["code", "doc"]),
        repo=repo,
        source_url=rng.choice(_SOURCES),
        embedding=[0.0],
        metadata=metadata,
    )


def test_random_writes_keep_the_invariant_at_every_commit(index: FTSIndex, tmp_path: Path) -> None:
    rng = random.Random(1)
    model: dict[str, ChunkedRecord] = {}
    violations: list[str] = []

    def drop(matches: Callable[[ChunkedRecord], bool]) -> None:
        for chunk_id in [k for k, v in model.items() if matches(v)]:
            del model[chunk_id]

    with closing(sqlite3.connect(tmp_path / "index.db")) as other:
        # Before each statement of the writer, what another connection sees is committed.
        index._conn.set_trace_callback(lambda _: violations.extend(readme_violations(other)))
        for step in range(400):
            kind = rng.choices(
                ["upsert", "repo", "source", "type", "docs", "clear"], [60, 10, 15, 6, 6, 3]
            )[0]
            if kind == "upsert":
                batch = [_random_record(rng) for _ in range(rng.randint(1, 6))]
                index.upsert(batch)
                model.update({r.chunk_id: r for r in batch})
            elif kind == "repo":
                repo = rng.choice(["org/a", "org/b"])
                index.delete_by_repo(repo)
                drop(lambda r: r.repo == repo)
            elif kind == "source":
                source = rng.choice(_SOURCES)
                index.delete_by_source(source)
                drop(lambda r: r.source_url == source)
            elif kind == "type":
                content_type = rng.choice(["code", "doc"])
                index.delete_by_content_type(content_type)
                drop(lambda r: r.content_type == content_type)
            elif kind == "docs":
                index.delete_by_content_type("doc", without_repo=True)
                drop(lambda r: r.content_type == "doc" and r.repo is None)
            else:
                index.clear()
                model.clear()

            assert violations == [], (step, kind)
            assert readme_violations(other) == [], (step, kind)
            expected = {
                readme_key(text)
                for r in model.values()
                if (text := r.metadata.get("readme_content"))
            }
            keys = {k for (k,) in other.execute("SELECT readme_id FROM readmes")}
            assert keys == expected, (step, kind)
            for chunk_id, record in model.items():
                assert _lookup(index, chunk_id) == record.metadata, (step, kind, chunk_id)
        index._conn.set_trace_callback(None)
    assert_readme_invariant(tmp_path / "index.db")
    assert readme_copies(tmp_path / "index.db") == []


def test_a_readme_that_another_repo_uses_survives(index: FTSIndex, tmp_path: Path) -> None:
    index.upsert(
        [
            _make_record("a", repo="org/a", metadata={"readme_content": "shared"}),
            _make_record("b", repo="org/b", metadata={"readme_content": "shared"}),
        ]
    )
    assert _stored(tmp_path / "index.db") == {readme_key("shared")}
    index.delete_by_repo("org/a")
    assert _lookup(index, "b")["readme_content"] == "shared"
    index.delete_by_repo("org/b")
    assert _stored(tmp_path / "index.db") == set()


def test_a_failed_upsert_writes_neither_chunk_nor_readme(index: FTSIndex, tmp_path: Path) -> None:
    index.upsert([_chunk("a", "old")])
    index._conn.execute(
        "CREATE TEMP TRIGGER boom BEFORE INSERT ON main.chunks WHEN new.chunk_id = 'bad'"
        " BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    before = dump_index(tmp_path / "index.db")
    with pytest.raises(sqlite3.Error, match="boom"):
        index.upsert([_chunk("a", "new"), _chunk("bad", "other")])
    assert dump_index(tmp_path / "index.db") == before


def _sweeps(index: FTSIndex, records: list[ChunkedRecord]) -> int:
    """Upsert *records*. Returns how many sweeps that ran."""
    statements: list[str] = []
    index._conn.set_trace_callback(statements.append)
    try:
        index.upsert(records)
    finally:
        index._conn.set_trace_callback(None)
    return statements.count(_SWEEP_READMES_SQL)


def test_an_upsert_that_only_adds_rows_runs_no_sweep(index: FTSIndex, tmp_path: Path) -> None:
    assert _sweeps(index, [_chunk("a", "one"), _chunk("b", "one"), _chunk("c")]) == 0
    assert _sweeps(index, [_chunk("d", "two"), _chunk("e", "one"), _chunk("f", "")]) == 0
    assert_readme_invariant(tmp_path / "index.db")


# The row that an upsert meets: its README, whether that is still in the metadata (an older hub
# wrote the row), the README that its `readme_id` names, and whether another row uses that one.
_OLD_ROWS: dict[str, tuple[str | None, bool, str | None, bool] | None] = {
    "absent": None,
    "null": (None, False, None, False),
    "null, inline": ("inline", True, None, False),
    "null, new one inline": ("new", True, None, False),
    "same": ("new", False, "new", False),
    "same, used elsewhere": ("new", False, "new", True),
    "other, used elsewhere": ("old", False, "old", True),
    "other, used by nothing else": ("old", False, "old", False),
    # An older hub replaced the row in place, so it kept its key.
    "other, inline": ("inline", True, "old", False),
    "other, used elsewhere, inline": ("inline", True, "old", True),
}


@pytest.mark.parametrize("again", [False, True], ids=["once", "twice in the batch"])
@pytest.mark.parametrize("new", ["new", "", None])
@pytest.mark.parametrize("old", _OLD_ROWS)
def test_an_upsert_leaves_no_readme_that_nothing_uses(
    index: FTSIndex, tmp_path: Path, old: str, new: str | None, again: bool
) -> None:
    path = tmp_path / "index.db"
    row = _OLD_ROWS[old]
    expected: dict[str, str | None] = {"bystander": "kept", "row": new}
    index.upsert([_chunk("bystander", "kept")])
    if row is not None:
        text, inline, key, elsewhere = row
        index.upsert([_chunk("row", key)])
        if elsewhere:
            index.upsert([_chunk("elsewhere", key)])
            expected["elsewhere"] = key
        if inline:
            old_hub_upsert(path, [_chunk("row", text)])
        assert _lookup(index, "row").get("readme_content") == text
        assert_readme_invariant(path)

    # The first of two is gone when the second one is written.
    batch = [_chunk("row", "passing"), _chunk("row", new)] if again else [_chunk("row", new)]
    sweeps = _sweeps(index, batch)

    assert_readme_invariant(path)
    assert _stored(path) == {readme_key(text) for text in expected.values() if text}
    assert {k: _lookup(index, k).get("readme_content") for k in expected} == expected
    assert readme_copies(path) == []
    replaced = row is not None and row[2] is not None and row[2] != (new or None)
    assert sweeps == (replaced or again)


def test_the_sweep_looks_each_readme_up_in_the_index(index: FTSIndex) -> None:
    plan = index._conn.execute(f"EXPLAIN QUERY PLAN {_SWEEP_READMES_SQL}").fetchall()
    assert any("chunks_readme_id" in row[-1] for row in plan), plan


def test_an_open_for_writing_of_a_complete_index_writes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    first = FTSIndex(path, create=True)
    first.upsert([_chunk("a", "readme")])
    first.close()
    before = path.read_bytes()
    with closing(sqlite3.connect(path)) as other:
        version = other.execute("PRAGMA data_version").fetchone()
        index = FTSIndex(path, create=True)
        try:
            assert index.convert_readmes() == 0
            assert other.execute("PRAGMA data_version").fetchone() == version
        finally:
            index.close()
    assert path.read_bytes() == before


def test_a_lookup_leaves_no_transaction_open(index: FTSIndex) -> None:
    index.upsert([_chunk("a", "readme", n=1)])
    index._conn.execute("DELETE FROM readmes")
    index._conn.commit()
    assert _lookup(index, "a") == {"n": 1}
    assert not index._conn.in_transaction

    index._conn.set_authorizer(
        lambda action, table, *_: (
            sqlite3.SQLITE_DENY
            if (action, table) == (sqlite3.SQLITE_READ, "readmes")
            else sqlite3.SQLITE_OK
        )
    )
    with pytest.raises(sqlite3.Error):
        _lookup(index, "a")
    assert not index._conn.in_transaction


# --- an index of an older hub ---

# Every metadata filter but ``capability_tags``, with a value that only ``f1`` and ``f2`` have.
_FILTERS: dict[str, Any] = {
    "foundational_class": "07-x",
    "language": "python",
    "domain": "backend",
    "execution_mode": "local",
    "chunk_type": "method",
    "method_name": "run",
    "class_name": "Daily",
    "module_path": "pipecat.services",
    "is_dataclass": True,
    "yields": "TextFrame",
    "calls": "push_frame",
}
_FILTERABLE: dict[str, Any] = {
    **{k: v for k, v in _FILTERS.items() if k not in ("yields", "calls")},
    "yields": ["TextFrame"],
    "calls": ["push_frame"],
}
# The README first, between the other keys, and last: all three must stay findable.
_FILTER_RECORDS = [
    _make_record("f1", content="pipecat bot", metadata={"readme_content": "# F\n", **_FILTERABLE}),
    _make_record(
        "f2",
        content="pipecat pipecat bot",
        metadata={
            **dict(list(_FILTERABLE.items())[:4]),
            "readme_content": "# F\n",
            **dict(list(_FILTERABLE.items())[4:]),
        },
    ),
    _make_record(
        "f3", content="pipecat other", metadata={"language": "rust", "readme_content": ""}
    ),
    _make_record("f4", content="pipecat last", metadata={**_FILTERABLE, "readme_content": "# G\n"}),
]
_OLD_RECORDS = [*README_CASE_RECORDS, *_FILTER_RECORDS]


def _searches(index: FTSIndex) -> list[list[Any]]:
    """Hits, scores and metadata (without README) of searches that use no tag."""
    queries = [IndexQuery(query_text=text, limit=100) for text in ("pipecat", "print hi", "def")]
    for name, value in _FILTERS.items():
        queries.append(IndexQuery(query_text="pipecat", filters={name: value}, limit=100))
        queries.append(
            IndexQuery(query_text="", filters={name: value}, filter_only=True, limit=100)
        )
    for filters in ({"repo": "org/repo"}, {"content_type": "code"}, {"path": "folder_"}):
        queries.append(IndexQuery(query_text="", filters=filters, filter_only=True, limit=1000))
    got = []
    for query in queries:
        results = index.search(query)
        assert results, query
        got.append([(r.chunk.chunk_id, r.score, r.chunk.metadata) for r in results])
    return got


def test_a_reader_of_an_old_index_answers_and_writes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    write_old_index(path, README_CASE_RECORDS)
    before = path.read_bytes()
    index = FTSIndex(path)
    try:
        assert_frozen_answers(_Reader(index))
    finally:
        index.close()
    assert path.read_bytes() == before


def test_opening_for_writing_converts_an_old_index_and_reading_does_not(tmp_path: Path) -> None:
    config = StorageConfig(data_dir=tmp_path)
    vector = VectorIndex(config.chroma_path, create=True)
    vector.upsert(_OLD_RECORDS)
    vector.close()
    write_old_index(config.sqlite_path, _OLD_RECORDS)
    before = dump_index(config.sqlite_path)

    store = IndexStore(config)
    try:
        assert_frozen_answers(store)
    finally:
        store.close()
    assert dump_index(config.sqlite_path) == before

    store = IndexStore(config, create=True)
    try:
        assert readme_copies(config.sqlite_path) == []
        assert_readme_invariant(config.sqlite_path)
        assert_frozen_answers(store)
    finally:
        store.close()


def test_conversion_keeps_answers_searches_and_the_keyword_index(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    write_old_index(path, _OLD_RECORDS)
    index = FTSIndex(path)
    before = _searches(index)
    index.close()
    with_copy = len(readme_copies(path))
    assert with_copy > 3

    index = FTSIndex(path, create=True)
    try:
        # The schema step alone moves nothing, and the rows stay readable.
        assert len(readme_copies(path)) == with_copy
        assert_frozen_answers(_Reader(index))

        assert index.convert_readmes() == with_copy
        assert readme_copies(path) == []
        assert_readme_invariant(path)
        assert_frozen_answers(_Reader(index))
        assert _searches(index) == before
        _check_keyword_index(index)

        converted = dump_index(path)
        assert index.convert_readmes() == 0
        assert dump_index(path) == converted
    finally:
        index.close()


def test_a_tag_that_only_the_readme_names_is_not_found(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    records = [
        _chunk("readme-only", "Uses webrtc.", capability_tags=["tts"]),
        _chunk("tagged", "Plain.", capability_tags=["webrtc"]),
    ]
    queries = [
        IndexQuery(query_text=text, filters={"capability_tags": tags}, filter_only=not text)
        for text in ("pipecat", "")
        for tags in (["webrtc"], "webrtc")
    ]

    def found(index: FTSIndex) -> set[tuple[str, ...]]:
        return {tuple(sorted(r.chunk.chunk_id for r in index.search(q))) for q in queries}

    write_old_index(path, records)
    index = FTSIndex(path, create=True)
    try:
        assert found(index) == {("readme-only", "tagged")}
        index.convert_readmes()
        assert found(index) == {("tagged",)}
        index.upsert(records)
        assert found(index) == {("tagged",)}
    finally:
        index.close()


def test_rows_of_an_older_hub_in_a_converted_index_are_converted(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    index = FTSIndex(path, create=True)
    try:
        index.upsert(
            [
                _make_record("gone", repo="org/a", metadata={"readme_content": "orphan"}),
                _make_record("kept", repo="org/b", metadata={"readme_content": "before"}),
            ]
        )
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("DELETE FROM chunks WHERE repo = 'org/a'")
        old_hub_upsert(
            path,
            [
                _make_record("new", metadata={"readme_content": "inserted"}),
                # In place: the row keeps the key of the README that it had.
                _make_record("kept", repo="org/b", metadata={"readme_content": "replaced"}),
            ],
        )
        expected = {"new": "inserted", "kept": "replaced"}
        assert {k: _lookup(index, k)["readme_content"] for k in expected} == expected

        assert index.convert_readmes() == 2
        assert {k: _lookup(index, k)["readme_content"] for k in expected} == expected
        assert readme_copies(path) == []
        assert_readme_invariant(path)
        assert _stored(path) == {readme_key(text) for text in expected.values()}
    finally:
        index.close()


def test_a_row_that_only_looks_like_it_has_a_readme_is_untouched(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    metadata: list[dict[str, Any]] = [
        {"a": '"readme_content": "x"'},
        {"nested": {"readme_content": "x"}},
        {"a": ["readme_content"]},
        {"readme_contents": "x"},
        {"readme_content": ""},
        {"readme_content": None},
        {},
    ]
    write_old_index(path, [_make_record(str(i), metadata=m) for i, m in enumerate(metadata)])
    index = FTSIndex(path, create=True)
    try:
        before = dump_index(path)
        assert index.convert_readmes() == 0
        assert dump_index(path) == before
    finally:
        index.close()


def test_the_filter_of_the_conversion_finds_every_row_that_it_would_change(
    tmp_path: Path,
) -> None:
    """The two sides are ``_ROWS_WITH_README_SQL`` and ``split_readme``. Every combination of a
    README at the top, one further down, a text that looks like one, and their order."""
    absent = object()
    # A text can start with anything, also with what a pattern could take for its own.
    starts = ["x", '"', '""', "\\", "\n", "\0", "\ud800", "é", "]", "^", "*", "%", "_", " "]
    tops = [
        absent,
        None,
        "",
        0,
        ["x"],
        {"readme_content": "x"},
        *(f"{s}y" for s in starts),
        *starts,
    ]
    nested = [absent, None, "", "x"]
    others = [absent, '"readme_content": "x"', '"readme_content": ""', "readme_content"]

    def value(items: list[tuple[str, Any]]) -> dict[str, Any]:
        return {key: item for key, item in items if item is not absent}

    metadata = [
        value(list(order))
        for top, inner, other in itertools.product(tops, nested, others)
        for order in itertools.permutations(
            [
                ("readme_content", top),
                ("extra", inner if inner is absent else {"readme_content": inner}),
                ("note", other),
            ]
        )
    ]
    path = tmp_path / "index.db"
    write_old_index(
        path,
        [_make_record(str(i), embedding=[0.0], metadata=m) for i, m in enumerate(metadata)],
    )
    index = FTSIndex(path, create=True)
    try:

        def sides() -> tuple[set[str], set[str], set[str]]:
            """The rows that the filter finds, that a conversion changes, and that have a
            README that is not empty anywhere."""
            rows = {k: (c, json.loads(m)) for k, c, m in _rows(path, sql)}
            found = {rows[rowid][0] for (rowid,) in _rows(path, _ROWS_WITH_README_SQL)}
            changed = {c for c, m in rows.values() if split_readme(m)[1] is not None}
            inner = {
                c
                for c, m in rows.values()
                if any(isinstance(v, dict) and v.get("readme_content") for v in m.values())
            }
            return found, changed, changed | inner

        sql = "SELECT rowid, chunk_id, metadata_json FROM chunks"
        found, changed, somewhere = sides()
        assert changed and changed <= found
        assert found == somewhere

        assert index.convert_readmes() == len(changed)
        found, changed, somewhere = sides()
        assert changed == set()
        assert found == somewhere
        assert_readme_invariant(path)
        for i, expected in enumerate(metadata):
            assert _lookup(index, str(i)) == expected
    finally:
        index.close()


def test_the_readmes_to_store_are_those_that_the_rows_refer_to() -> None:
    """Postgres stores what ``different_readmes`` gives, and a row has the key that
    ``split_readme`` gives. The last two texts differ, but have one stored form."""
    values: list[Any] = [None, "", 0, ["x"], "x", "x", "\0", "\ud800", "é", "\ud83d\ude00", "😀"]
    metadata = [{}, *({"readme_content": value, "other": "x"} for value in values)]
    rows = [split_readme(one)[1:] for one in metadata]
    stored = list(different_readmes(metadata))
    assert set(stored) == {row for row in rows if row[0] is not None}
    assert len(dict(stored)) == 5
    assert list(different_readmes(metadata * 2)) == stored


def test_a_write_holds_the_metadata_of_one_record_at_a_time(tmp_path: Path) -> None:
    count = itertools.count()

    def upsert(records: list[ChunkedRecord]) -> Callable[[], object]:
        index = FTSIndex(tmp_path / f"{next(count)}.db", create=True)
        return lambda: index.upsert(records)

    def convert(records: list[ChunkedRecord]) -> Callable[[], object]:
        path = tmp_path / f"{next(count)}.db"
        write_old_index(path, records)
        return FTSIndex(path, create=True).convert_readmes

    assert_one_record_in_memory(upsert)
    assert_one_record_in_memory(convert)


def _keyword_index(path: Path) -> list[Any]:
    """The stored form of the keyword index: it changes with every write to it."""
    return _rows(path, "SELECT id, block FROM chunks_fts_data ORDER BY id")


def _check_keyword_index(index: FTSIndex) -> None:
    """Its words are those of ``chunks.content``."""
    index._conn.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES('integrity-check', 1)")
    index._conn.rollback()


def _trigger(path: Path) -> list[Any]:
    return _rows(path, "SELECT sql FROM sqlite_master WHERE name = 'chunks_au'")


@pytest.mark.parametrize("writer", ["this hub", "an older hub"])
@pytest.mark.parametrize("outcome", ["done", "fails at a row", "disk full", "nothing to convert"])
def test_the_keyword_index_changes_only_with_the_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, writer: str
) -> None:
    """A conversion changes no text, so it leaves the keyword index alone, whatever becomes of
    it. Every later write still reaches it."""
    path = tmp_path / "index.db"
    readme = None if outcome == "nothing to convert" else "x" * 40_000
    records = [
        _make_record(str(i), f"before{i}", metadata={"readme_content": readme and f"{i}{readme}"})
        for i in range(5)
    ]
    write_old_index(path, records)
    index = FTSIndex(path, create=True)

    def found(word: str) -> list[str]:
        return [r.chunk.chunk_id for r in index.search(IndexQuery(query_text=word))]

    try:
        keywords, trigger = _keyword_index(path), _trigger(path)
        assert len(trigger) == 1
        if outcome == "fails at a row":
            index._conn.execute(
                "CREATE TEMP TRIGGER boom BEFORE UPDATE ON main.chunks WHEN old.chunk_id = '3'"
                " BEGIN SELECT RAISE(ABORT, 'boom'); END"
            )
            with pytest.raises(CorruptKeywordIndexError, match="boom"):
                index.convert_readmes()
            index._conn.execute("DROP TRIGGER boom")
        elif outcome == "disk full":
            with monkeypatch.context() as patch:
                fail_conversion_with_a_full_disk(patch)
                with pytest.raises(sqlite3.OperationalError, match="full"):
                    index.convert_readmes()
        else:
            assert index.convert_readmes() == (5 if outcome == "done" else 0)
        assert _keyword_index(path) == keywords
        assert _trigger(path) == trigger
        _check_keyword_index(index)

        changed = [_make_record("1", "after1"), _make_record("9", "added")]
        if writer == "this hub":
            index.upsert(changed)
        else:
            old_hub_upsert(path, changed)
        _check_keyword_index(index)
        assert [found(w) for w in ("before1", "after1", "added", "before2")] == [
            [],
            ["1"],
            ["9"],
            ["2"],
        ]
        index.delete_by_source(changed[0].source_url)
        _check_keyword_index(index)
        assert found("before2") == []
    finally:
        index.close()


def test_a_reader_searches_an_index_while_it_is_converted(tmp_path: Path) -> None:
    """Its connection was open before, and sees the trigger before, during and after."""
    path = tmp_path / "index.db"
    write_old_index(path, _OLD_RECORDS)
    trigger = _trigger(path)
    writer, reader = FTSIndex(path, create=True), FTSIndex(path)
    during: list[object] = []

    def look(statement: str) -> None:
        if statement.startswith(("DROP TRIGGER", "UPDATE chunks", "DELETE FROM readmes")):
            during.append((_searches(reader), reader._conn.execute(_UPDATE_TRIGGER_SQL).fetchall()))

    try:
        before = (_searches(reader), trigger)
        writer._conn.set_trace_callback(look)
        assert writer.convert_readmes() > 0
        writer._conn.set_trace_callback(None)
        assert len(during) > 3
        assert all(seen == before for seen in during)
        assert (_searches(reader), _trigger(path)) == before
    finally:
        writer.close()
        reader.close()


def test_a_conversion_that_stops_half_way_changes_no_row(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    write_old_index(path, [_chunk(str(i), f"readme {i}") for i in range(5)])
    index = FTSIndex(path, create=True)
    try:
        index._conn.execute(
            "CREATE TEMP TRIGGER boom BEFORE UPDATE ON main.chunks WHEN old.chunk_id = '3'"
            " BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        before = dump_index(path)
        with pytest.raises(Exception, match="boom"):
            index.convert_readmes()
        assert dump_index(path) == before
        assert not index._conn.in_transaction
    finally:
        index.close()


def test_a_schema_step_that_fails_leaves_the_old_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "index.db"
    write_old_index(path, README_CASE_RECORDS)
    before = dump_index(path)
    deny_readme_index(monkeypatch)
    with pytest.raises(CorruptKeywordIndexError, match="not authorized"):
        FTSIndex(path, create=True)
    assert dump_index(path) == before


def test_a_schema_step_that_another_refresh_overtakes_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where files cannot be locked, two refreshes can open one old index at once."""
    path = tmp_path / "index.db"
    write_old_index(path, README_CASE_RECORDS)
    connect = sqlite3.connect
    overtaken: list[bool] = []

    def overtake(statement: str) -> None:
        if statement == "BEGIN IMMEDIATE" and not overtaken:
            overtaken.append(True)
            FTSIndex(path, create=True).close()

    def traced(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn: sqlite3.Connection = connect(database, *args, **kwargs)
        conn.set_trace_callback(overtake)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    index = FTSIndex(path, create=True)
    try:
        assert overtaken
        assert index.convert_readmes() > 0
        assert_readme_invariant(path)
        assert_frozen_answers(_Reader(index))
    finally:
        index.close()


def deny_readme_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the last statement of the schema step fail on every keyword database."""
    connect = sqlite3.connect

    def refusing(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn: sqlite3.Connection = connect(database, *args, **kwargs)
        conn.set_authorizer(
            lambda action, name, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_CREATE_INDEX and name == "chunks_readme_id"
                else sqlite3.SQLITE_OK
            )
        )
        return conn

    monkeypatch.setattr(sqlite3, "connect", refusing)


def damage_page_of(path: Path, marker: str) -> None:
    """Overwrite the head of the one page of *path* that holds *marker*."""
    data = bytearray(path.read_bytes())
    size = int.from_bytes(data[16:18], "big")
    assert data.count(marker.encode()) == 1
    page = data.index(marker.encode()) // size
    assert page > 0
    data[page * size : page * size + 100] = b"\xff" * 100
    path.write_bytes(bytes(data))


def write_damaged_index(config: StorageConfig) -> None:
    """Both halves; a later page of ``chunks`` is unreadable, the first row is not."""
    records = [_chunk(str(i), "x" * 500) for i in range(60)]
    records.append(_chunk("last", "DAMAGE-HERE"))
    vector = VectorIndex(config.chroma_path, create=True)
    vector.upsert(records)
    vector.close()
    write_old_index(config.sqlite_path, records)
    # The schema step is done, so only a read of every row meets the damage.
    FTSIndex(config.sqlite_path, create=True).close()
    damage_page_of(config.sqlite_path, "DAMAGE-HERE")


def test_a_damaged_database_stops_the_open_for_writing(tmp_path: Path) -> None:
    config = StorageConfig(data_dir=tmp_path)
    write_damaged_index(config)
    with pytest.raises(CorruptKeywordIndexError):
        IndexStore(config, create=True)


def fail_conversion_with_a_full_disk(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The database cannot grow during a conversion. Returns one item for each call."""
    convert = FTSIndex.convert_readmes
    calls: list[int] = []

    def full(self: FTSIndex) -> int:
        calls.append(1)
        conn = self._conn
        limit = conn.execute("PRAGMA max_page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {conn.execute('PRAGMA page_count').fetchone()[0]}")
        try:
            return convert(self)
        finally:
            conn.execute(f"PRAGMA max_page_count = {limit}")

    monkeypatch.setattr(FTSIndex, "convert_readmes", full)
    return calls


def test_a_full_disk_leaves_old_rows_and_the_store_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = StorageConfig(data_dir=tmp_path)
    records = [_chunk(str(i), str(i) * 40_000) for i in range(3)]
    vector = VectorIndex(config.chroma_path, create=True)
    vector.upsert(records)
    vector.close()
    write_old_index(config.sqlite_path, records)
    calls = fail_conversion_with_a_full_disk(monkeypatch)

    with caplog.at_level(logging.WARNING):
        store = IndexStore(config, create=True)
    try:
        assert calls
        assert any(r.levelno == logging.WARNING for r in caplog.records)
        assert len(readme_copies(config.sqlite_path)) == 3
        assert_readme_invariant(config.sqlite_path)
        asyncio.run(store.upsert([_chunk("0", "new")]))
        assert _lookup(store._fts, "0")["readme_content"] == "new"
        assert _lookup(store._fts, "1")["readme_content"] == "1" * 40_000
        assert_readme_invariant(config.sqlite_path)
    finally:
        store.close()


# --- a lookup while another process writes ---


def _converting(path: Path) -> None:
    writer = FTSIndex(path, create=True)
    writer.convert_readmes()
    writer.close()


def _replacing(path: Path) -> None:
    writer = FTSIndex(path, create=True)
    writer.upsert([_chunk("a", "new")])
    writer.close()


@pytest.mark.parametrize(
    ("converted", "write", "allowed"),
    [(False, _converting, {"old"}), (True, _replacing, {"old", "new"})],
    ids=["conversion", "replacement"],
)
def test_a_lookup_has_the_readme_whatever_commits_during_it(
    tmp_path: Path, converted: bool, write: Callable[[Path], None], allowed: set[str]
) -> None:
    start = tmp_path / "start.db"
    write_old_index(start, [_chunk("a", "old")])
    if converted:
        _converting(start)
    statement = 0
    while True:
        statement += 1
        path = tmp_path / f"{statement}.db"
        shutil.copy(start, path)
        reader = FTSIndex(path)
        seen: list[str] = []
        failures: list[BaseException] = []

        def commit_before(sql: str) -> None:
            seen.append(sql)
            if len(seen) == statement:
                try:
                    write(path)
                except BaseException as exc:  # sqlite3 would swallow it
                    failures.append(exc)

        reader._conn.set_trace_callback(commit_before)
        try:
            got = _lookup(reader, "a").get("readme_content")
            assert not reader._conn.in_transaction
        finally:
            reader.close()
        assert failures == []
        assert got in allowed, (statement, seen)
        if len(seen) < statement:
            break
    assert statement > 2


def test_a_converted_row_keeps_the_rest_of_its_metadata(tmp_path: Path) -> None:
    path = tmp_path / "index.db"
    rest = {"a": "é\0\ud800", "language": "python", "z": [1.5, None, True]}
    write_old_index(path, [_make_record("a", metadata={**rest, "readme_content": "r"})])
    _converting(path)
    ((metadata_json,),) = _rows(path, "SELECT metadata_json FROM chunks")
    assert metadata_json == json.dumps(rest)
