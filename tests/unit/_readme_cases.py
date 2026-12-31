"""The answers of ``get_example`` as they were before a README was stored once, frozen.

Both storages run the same cases. Every expected value is a literal: none may be taken from
the code that is under test.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import tracemalloc
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
from pipecat_context_hub.shared.interfaces import IndexReader
from pipecat_context_hub.shared.types import ChunkedRecord, GetExampleInput
from tests.unit._records import _make_record, file_records

# It is part of the answer, so it must not be the time of the run.
_INDEXED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

_SHORT = "# Bot\n\nRun it with `python bot.py`.\n"
_SHARED = "# Shared\n\nOne README for several examples.\n"
# NUL, control characters, lone surrogates, quotes, backslashes and non-ASCII.
_ODD = 'a\0b\x01\x1f\x7f\r\n\t"q" \\ \\n é漢😀 \ud800 x \udfff\n'
_LOOK_ALIKE = '"readme_content": "in" \\\n, "readme_content": "\n{"readme_content": null}\n'
_LONG = "".join(f"{i:05d} a line of a long README\n" for i in range(2_000))
# The ingester keeps the first 65,536 characters.
_AT_INGEST_CUT = ("y" * 63 + "\n") * 1024
_ONE_LINE = "z" * 60_000

_MANY_CHUNKS = "".join(f"x_{i} = {i}\n" for i in range(600))
_LARGE = "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(2_000))


def _file(
    path: str, text: str = "print('hi')\n", *, repo: str = "org/repo", **metadata: Any
) -> list[ChunkedRecord]:
    records = file_records(text, path, capability_tags=["tts"], **metadata)
    update: dict[str, Any] = {"indexed_at": _INDEXED_AT, "repo": repo}
    if repo != "org/repo":
        update["source_url"] = f"https://github.com/{repo}/blob/sha/{path}"
    return [record.model_copy(update=update) for record in records]


README_CASE_RECORDS: list[ChunkedRecord] = [
    *_file("short.py", readme_content=_SHORT),
    *_file("long.py", readme_content=_LONG),
    *_file("long_large.py", _LARGE, readme_content=_LONG),
    *_file("ingest_cut.py", readme_content=_AT_INGEST_CUT),
    *_file("one_line.py", readme_content=_ONE_LINE),
    *_file("absent.py"),
    *_file("none.py", readme_content=None),
    *_file("empty.py", readme_content=""),
    *_file("odd.py", readme_content=_ODD),
    *_file("look_alike.py", readme_content=_LOOK_ALIKE),
    *_file("folder_a/bot.py", readme_content=_SHARED),
    *_file("folder_b/bot.py", readme_content=_SHARED),
    *_file("other/bot.py", repo="other/repo", readme_content=_SHARED),
    *_file("differs.py", readme_content=_SHARED.replace("One", "Une")),
    *_file("many.py", _MANY_CHUNKS, readme_content=_SHORT),
    _make_record(
        "doc#0",
        content="A page.",
        content_type="doc",
        metadata={"readme_content": _SHORT},
    ).model_copy(update={"indexed_at": _INDEXED_AT}),
]


class _Answer(NamedTuple):
    request: dict[str, Any]
    # The text, or the length and SHA-256 of a long one.
    readme: str | tuple[int, str] | None
    truncated: bool
    size: int
    digest: str


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


CASES: list[_Answer] = [
    _Answer(
        {"example_id": "short.py#0"},
        "# Bot\n\nRun it with `python bot.py`.\n",
        False,
        1268,
        "99ac2ac575169a60fea7c8630e1dc7905e0226863c65c47e051fdb0158aec23d",
    ),
    _Answer(
        {"example_id": "long.py#0"},
        (43530, "2b10caa2665aef4dfba19a9d9c2840c6abac4f72f548d5772a52deae83f6eb07"),
        True,
        46199,
        "52c3de1208bac27eb7e5e852f6cf3daa5e89af3e30d055f0e5fcd54381a328f2",
    ),
    _Answer(
        {"example_id": "long_large.py#0"},
        (7740, "376d8760f5afa63d3f6d9acfc38d8a22b4b0fda0f72f566700917868a54ecff3"),
        True,
        46484,
        "59cd6f1860d5073a1cb8187be794ec46bddba87e59bd6ac98957ea493b753046",
    ),
    _Answer(
        {"example_id": "ingest_cut.py#0"},
        (44288, "394c07d01b48cffa866b117f3a149dd2c8d430ef0d28f38979724f7dda5ba74a"),
        True,
        46258,
        "883f89f18fb8031ff4ded932fa7ef945218502db3aac65884d7340909b479373",
    ),
    _Answer(
        {"example_id": "one_line.py#0"},
        "",
        True,
        1258,
        "270fc31c4cf17dea16fc0d90cea49d5bf1e06009b709d4fde90db85fb5d7be64",
    ),
    _Answer(
        {"example_id": "absent.py#0"},
        None,
        False,
        1241,
        "673085719c871aabbbe83f2b0f4461e43dbc02ff79323c926ba3d0a34d54df56",
    ),
    _Answer(
        {"example_id": "none.py#0"},
        None,
        False,
        1221,
        "2f2175d06d681ba8ba22903eca31f60e4627410108100dce5c8602225b4f61ab",
    ),
    _Answer(
        {"example_id": "empty.py#0"},
        "",
        False,
        1229,
        "3265e044d9748cbb6db82be571d02e7d6673677747151cc734f479db0aa19902",
    ),
    _Answer(
        {"example_id": "odd.py#0"},
        'a\x00b\x01\x1f\x7f\r\n\t"q" \\ \\n é漢😀 \ud800 x \udfff\n',
        False,
        1296,
        "3d591dec0b94d6d7c2d4853fa49720b1b6eedfb77899bae2e09de545493ed751",
    ),
    _Answer(
        {"example_id": "look_alike.py#0"},
        '"readme_content": "in" \\\n, "readme_content": "\n{"readme_content": null}\n',
        False,
        1364,
        "e9448d962063d722efe9d9d87fd8e2200b302a9bde2d7207e0cb6dde245e2cae",
    ),
    _Answer(
        {"example_id": "folder_a/bot.py#0"},
        "# Shared\n\nOne README for several examples.\n",
        False,
        1345,
        "ee551ac9a354d1e10de04d5e197a73ed6d6bb727002d81f7fd74b1fc5009ecb0",
    ),
    _Answer(
        {"example_id": "folder_b/bot.py#0"},
        "# Shared\n\nOne README for several examples.\n",
        False,
        1345,
        "5d858a7eaf272528904267fdade6b53853684704c7a561ce04626998a47a7acd",
    ),
    _Answer(
        {"example_id": "other/bot.py#0"},
        "# Shared\n\nOne README for several examples.\n",
        False,
        1325,
        "b02d6a447debe2f63ecd968383328b851d124a46d33ca9f5f5fa0f5d111abb93",
    ),
    _Answer(
        {"example_id": "differs.py#0"},
        "# Shared\n\nUne README for several examples.\n",
        False,
        1295,
        "f98a5dd774c242898c3345d8a5bd8da09af4b78a5a629f2b020c717fa40d9cf2",
    ),
    _Answer(
        {"example_id": "short.py#0", "include_readme": False},
        None,
        False,
        1231,
        "d07250211eab7c9c7232de8116dfd0776daeee068f6abd02d3decd9aa3be352e",
    ),
    _Answer(
        {"example_id": "short.py#0", "line_start": 1},
        "# Bot\n\nRun it with `python bot.py`.\n",
        False,
        1268,
        "99ac2ac575169a60fea7c8630e1dc7905e0226863c65c47e051fdb0158aec23d",
    ),
    _Answer(
        {"example_id": "long.py#0", "line_start": 2},
        None,
        False,
        1221,
        "a9757551a7f56b396eed7a7399e615b6cac8b36d3190775685fa5a62aa12f118",
    ),
    _Answer(
        {"example_id": "short.py#0", "line_start": 2},
        None,
        False,
        1231,
        "d07250211eab7c9c7232de8116dfd0776daeee068f6abd02d3decd9aa3be352e",
    ),
    _Answer(
        {"example_id": "long_large.py#0", "line_start": 1},
        (7740, "376d8760f5afa63d3f6d9acfc38d8a22b4b0fda0f72f566700917868a54ecff3"),
        True,
        46484,
        "59cd6f1860d5073a1cb8187be794ec46bddba87e59bd6ac98957ea493b753046",
    ),
    _Answer(
        {"example_id": "long_large.py#0", "line_start": 200},
        None,
        False,
        46483,
        "613c23b4ba37cb380a34f8b9812d2af61f127a488e0a2e4fefde1cf2357a6788",
    ),
    _Answer(
        {"example_id": "long.py#0", "include_readme": False},
        None,
        False,
        1221,
        "a9757551a7f56b396eed7a7399e615b6cac8b36d3190775685fa5a62aa12f118",
    ),
    _Answer(
        {"example_id": "many.py#4"},
        "# Bot\n\nRun it with `python bot.py`.\n",
        False,
        9040,
        "046e8cb74c6a537e2aeaf5a4d793dc6abc00f0f2af27d38d5d46dece500f9efb",
    ),
    _Answer(
        {"example_id": "doc#0"},
        "# Bot\n\nRun it with `python bot.py`.\n",
        False,
        1405,
        "c94c384991c1dd5277b8fb5deb3e79e252255a81b5b89abc79b116f2aff38a53",
    ),
]


def assert_frozen_answers(index: IndexReader) -> None:
    """Every request of ``CASES`` against *index*, which holds ``README_CASE_RECORDS``."""
    retriever = HybridRetriever(index)

    async def answers() -> list[_Answer]:
        got = []
        for case in CASES:
            output = await retriever.get_example(GetExampleInput(**case.request))
            readme = output.metadata.readme_content
            if readme is not None and len(readme) > 200:
                shown: str | tuple[int, str] | None = (len(readme), _sha256(readme))
            else:
                shown = readme
            whole = json.dumps(output.model_dump(mode="json"), sort_keys=True)
            got.append(
                _Answer(case.request, shown, output.readme_truncated, len(whole), _sha256(whole))
            )
        return got

    for got, expected in zip(asyncio.run(answers()), CASES, strict=True):
        assert got == expected


def readme_key(text: str) -> str:
    return hashlib.sha256(json.dumps(text).encode()).hexdigest()


def readme_violations(conn: sqlite3.Connection) -> list[str]:
    """What breaks "no chunk without its README, no README without a chunk" in *conn*."""
    missing = conn.execute(
        "SELECT chunk_id FROM chunks WHERE readme_id IS NOT NULL"
        " AND readme_id NOT IN (SELECT readme_id FROM readmes)"
    )
    broken = [f"{chunk_id} has no README" for (chunk_id,) in missing]
    orphans = conn.execute(
        "SELECT readme_id FROM readmes WHERE readme_id NOT IN"
        " (SELECT readme_id FROM chunks WHERE readme_id IS NOT NULL)"
    )
    return broken + [f"README {key} has no chunk" for (key,) in orphans]


def assert_readme_invariant(path: Path) -> None:
    """``readme_violations`` and the keys of the SQLite file at *path*."""
    with closing(sqlite3.connect(path)) as conn:
        assert readme_violations(conn) == []
        for key, text_json in conn.execute("SELECT readme_id, text_json FROM readmes"):
            text = json.loads(text_json)
            assert isinstance(text, str) and text
            assert (text_json, key) == (json.dumps(text), readme_key(text))


def readme_copies(path: Path) -> list[str]:
    """The chunks whose metadata still holds a README that is not empty."""
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT chunk_id, metadata_json FROM chunks")
        return [
            chunk_id
            for chunk_id, metadata in rows
            if json.loads(metadata).get("readme_content") not in (None, "")
        ]


def assert_one_record_in_memory(
    prepare: Callable[[list[ChunkedRecord]], Callable[[], object]],
) -> None:
    """The write that *prepare* returns holds what it makes of one record's metadata at a time,
    whatever the batch: neither the stored READMEs nor the other metadata of all of them.

    The records differ only in the metadata, so the difference of the peaks is what it costs.
    """
    count = 200
    # Outside the Basic Multilingual Plane: twelve characters in the stored form for each.
    shared = "😀" * 20_000

    def files(i: int) -> list[str]:
        """What the taxonomy gives every chunk of a folder with many files."""
        return [f"{i}/{name:0200}.py" for name in range(1000)]

    batches: dict[str, list[dict[str, Any]]] = {
        "one shared README": [{"readme_content": shared}] * count,
        "all different": [{"readme_content": f"{i}{shared}"} for i in range(count)],
        "some without": [
            {"readme_content": (None, "", shared, f"{i}{shared}")[i % 4]} for i in range(count)
        ],
        "long lists": [{"key_files": files(i)} for i in range(count)],
        "long lists and READMEs": [
            {"key_files": files(i), "readme_content": f"{i}{shared}"} for i in range(count)
        ],
    }

    def peak(metadata: list[dict[str, Any]]) -> int:
        write = prepare([_make_record(f"c{i}", metadata=one) for i, one in enumerate(metadata)])
        tracemalloc.start()
        try:
            write()
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    peak([{"readme_content": shared}])  # what only the first write needs
    without = peak([{}] * count)
    costs = {
        name: (peak(metadata) - without) / max(len(json.dumps(one)) for one in metadata)
        for name, metadata in batches.items()
    }
    # Copies while one record is written: at most 5, never one for each record.
    assert max(costs.values()) < 5, costs


def dump_index(path: Path) -> list[Any]:
    """The schema and every row of the chunks and the READMEs."""
    with closing(sqlite3.connect(path)) as conn:
        schema = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        rows = conn.execute("SELECT rowid, * FROM chunks ORDER BY rowid").fetchall()
        readmes = []
        if any(name == "readmes" for _, name, _ in schema):
            readmes = conn.execute("SELECT * FROM readmes ORDER BY readme_id").fetchall()
        return [schema, rows, readmes]


# ``_SCHEMA_SQL`` of fts.py at v0.10.2, as it was: it must not follow today's schema.
V0_10_2_SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id     TEXT PRIMARY KEY,
    content      TEXT NOT NULL,
    content_type TEXT NOT NULL,
    source_url   TEXT NOT NULL,
    repo         TEXT,
    path         TEXT NOT NULL,
    commit_sha   TEXT,
    indexed_at   TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    content,
    content='chunks',
    content_rowid='rowid',
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS index_metadata (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Triggers to keep FTS in sync with the chunks table.
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, content) VALUES (new.rowid, new.content);
END;

CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, content) VALUES('delete', old.rowid, old.content);
END;

CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, content) VALUES('delete', old.rowid, old.content);
    INSERT INTO chunks_fts(rowid, content) VALUES (new.rowid, new.content);
END;
"""


def old_hub_upsert(path: Path, records: Iterable[ChunkedRecord]) -> None:
    """Write as a hub of v0.10.2 did: the README in the metadata, no ``readme_id``."""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            """
            INSERT INTO chunks (chunk_id, content, content_type, source_url,
                                repo, path, commit_sha, indexed_at, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chunk_id) DO UPDATE SET
                content = excluded.content,
                content_type = excluded.content_type,
                source_url = excluded.source_url,
                repo = excluded.repo,
                path = excluded.path,
                commit_sha = excluded.commit_sha,
                indexed_at = excluded.indexed_at,
                metadata_json = excluded.metadata_json
            """,
            [
                (
                    r.chunk_id,
                    r.content,
                    r.content_type,
                    r.source_url,
                    r.repo,
                    r.path,
                    r.commit_sha,
                    r.indexed_at.isoformat(),
                    json.dumps(r.metadata),
                )
                for r in records
            ],
        )


def write_old_index(path: Path, records: Iterable[ChunkedRecord]) -> None:
    """A keyword database as v0.10.2 left it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(V0_10_2_SCHEMA)
    old_hub_upsert(path, records)
