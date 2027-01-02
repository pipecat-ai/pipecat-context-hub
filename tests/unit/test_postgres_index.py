"""Postgres index storage (``PIPECAT_HUB_DATABASE_URL``).

The database tests need a server with pgvector and a role that may create
databases, for example::

    docker run --rm -e POSTGRES_PASSWORD=test -p 127.0.0.1:5432:5432 pgvector/pgvector:pg18
    export PIPECAT_HUB_TEST_DATABASE_URL=postgresql://postgres:test@localhost:5432/postgres

They work in a database of their own, which they drop. Without the variable they
are skipped.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import contextvars
import hashlib
import io
import itertools
import json
import logging
import os
import random
import re
import shutil
import sys
import threading
import time
import uuid
import zlib
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import MagicMock
from urllib.parse import quote

import pytest
from click.testing import CliRunner
from git import Repo as GitRepo
from mcp import types
from pydantic import SecretStr

from pipecat_context_hub import cli, cli_query
from pipecat_context_hub.services.embedding import EmbeddingService
from pipecat_context_hub.services.index import reopening
from pipecat_context_hub.services.index.fts import FTSIndex
from pipecat_context_hub.services.index.store import IndexStore
from pipecat_context_hub.services.index.vector import EXACT_FILTER_KEYS, POST_FILTER_KEYS
from pipecat_context_hub.services.ingest import github_ingest, pipecat_versions
from pipecat_context_hub.services.ingest.deprecation_map import (
    REGISTRY_RELATIVE_PATH,
    REMOVALS_RELATIVE_PATH,
    DeprecationMap,
)
from pipecat_context_hub.services.ingest.docs_crawler import DocsCrawler
from pipecat_context_hub.services.ingest.github_ingest import CloneResult, GitHubRepoIngester
from pipecat_context_hub.services.ingest.source_ingest import SourceIngester
from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
from pipecat_context_hub.server.tools.get_hub_status import handle_get_hub_status
from pipecat_context_hub.shared.index_metadata import repo_version_key
from pipecat_context_hub.shared.config import HubConfig, StorageConfig
from pipecat_context_hub.shared.corpus_hint import corpus_hint
from pipecat_context_hub.shared.env_loading import load_env_layers
from pipecat_context_hub.shared.exit_codes import EXIT_INDEX_UNREADY, EXIT_REFRESH_IN_PROGRESS
from pipecat_context_hub.shared.index_lock import (
    CLONES_LOCK,
    REFRESH_LOCK,
    SERVE_LOCK,
    IndexLock,
    RefreshInProgressError,
    lock_path,
)
from pipecat_context_hub.shared.interfaces import FatalIndexError, IndexUnavailableError
from pipecat_context_hub.shared.types import (
    ChunkedRecord,
    GetExampleInput,
    IndexQuery,
    IndexResult,
    IngestResult,
)
from tests.unit._readme_cases import (
    README_CASE_RECORDS,
    assert_frozen_answers,
    assert_one_record_in_memory,
    readme_key,
)
from tests.unit._records import _make_record, _random_embedding, file_records
from tests.unit.test_config import _REPO_ROOT, _import_script
from tests.unit.test_example_file import FIXTURE, cut_before_nul_was_replaced
from tests.unit.test_index_store import (
    README_FILTER_READS,
    README_RECORDS,
    assert_only_the_lookup_by_id_has_a_readme,
)
from tests.unit.test_readmes import _REPOS, _SOURCES, _random_record

psycopg = pytest.importorskip("psycopg")

from psycopg import conninfo, sql  # noqa: E402
from psycopg_pool import PoolTimeout  # noqa: E402

from pipecat_context_hub.services.index import postgres as pg  # noqa: E402

_SERVER = os.environ.get("PIPECAT_HUB_TEST_DATABASE_URL")
needs_server = pytest.mark.skipif(
    not _SERVER, reason="PIPECAT_HUB_TEST_DATABASE_URL is not set (needs Postgres with pgvector)"
)
_SECRET = "s3cret-pass"

# Where a password can stand in an address, by name: the address, and what is shown of it.
# None: such an address is never accepted.
_PLACES: dict[str, tuple[str, str | None]] = {
    "url": ("postgresql://u:{pw}@db:6000/hub", "postgresql://db:6000/hub"),
    "url, encoded": ("postgresql://u:{quoted}@db:6000/hub", "postgresql://db:6000/hub"),
    "url, no database": ("postgres://u:{pw}@db", "postgresql://db:5432/"),
    "url, several hosts": ("postgresql://u:{pw}@a:1,b:2/hub", "postgresql://a,b:1,2/hub"),
    "url, IPv6": ("postgresql://u:{quoted}@[::1]:6000/hub", "postgresql://[::1]:6000/hub"),
    "url, IPv6, raw": ("postgresql://u:{pw}@[::1]:6000/hub", "postgresql://[::1]:6000/hub"),
    "url, socket": ("postgresql://u:{quoted}@/hub?host=/run/pg", "postgresql:///run/pg:5432/hub"),
    "url, socket, raw": ("postgresql://u:{pw}@/hub?host=/run/pg", "postgresql:///run/pg:5432/hub"),
    "url, not UTF-8": ("postgresql://u:{quoted}%ff@db/hub", None),
    "url, empty label": ("postgresql://u:{quoted}@a..b/hub", None),
    "url, long label": (f"postgresql://u:{{quoted}}@{'a' * 64}.example/hub", None),
    "url, long name in IDNA": (f"postgresql://u:{{quoted}}@{'ü' * 60}/hub", None),
    "url, longest label": (
        f"postgresql://u:{{quoted}}@{'a' * 63}.example./hub",
        f"postgresql://{'a' * 63}.example.:5432/hub",
    ),
    "option": ("postgresql://db/hub?user=u&password={quoted}", "postgresql://db:5432/hub"),
    "option, raw": ("postgresql://db/hub?user=u&password={pw}", "postgresql://db:5432/hub"),
    "address as ?host=": ("postgresql:///hub?host=u:{pw}@db", None),
    "address as ?host=, encoded": ("postgresql:///hub?host=u%3A{quoted}%40db", None),
    "address as ?dbname=": ("postgresql://db/?dbname=postgresql://u:{pw}@db/hub", None),
    "address as the path": ("postgresql://db/postgresql%3A%2F%2Fu%3A{quoted}%40db%2Fhub", None),
    "keys": ("host=db port=6000 dbname=hub password={pw}", "postgresql://db:6000/hub"),
    "keys, quoted": ("host=db dbname=hub password='{pw}'", "postgresql://db:5432/hub"),
    "address as dbname": ("dbname=postgresql://u:{pw}@db/hub", None),
    "address as dbname, quoted": ("host=db dbname='postgresql://u:{pw}@db/hub'", None),
    "keys as dbname": ("dbname='host=db password={pw}'", None),
    "address as host": ("dbname=hub host=u:{pw}@db", None),
    "address as hostaddr": ("dbname=hub hostaddr=u:{pw}@db", None),
    "address as port": ("host=db port='6000 u:{pw}@db'", None),
}


@pytest.fixture(scope="module")
def database() -> Iterator[str]:
    """The address of a database that only this module uses."""
    assert _SERVER
    name = f"pipecat_hub_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_SERVER, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        # These tests stop connections, never the server. Without waiting for the disk they
        # take half the time.
        admin.execute(
            sql.SQL("ALTER DATABASE {} SET synchronous_commit = off").format(sql.Identifier(name))
        )
        try:
            yield conninfo.make_conninfo(_SERVER, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def storage(database: str, tmp_path: Path) -> StorageConfig:
    """Postgres storage with nothing in it."""
    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS pipecat_hub CASCADE")
    return StorageConfig(data_dir=tmp_path, database_url=SecretStr(database))


def _publish(
    storage: StorageConfig,
    records: list[ChunkedRecord],
    metadata: Mapping[str, str] | None = None,
    *,
    reset: bool = False,
) -> None:
    store = pg.PostgresIndexStore(storage, reset=reset)
    try:
        asyncio.run(store.upsert(records))
        store.set_metadata_batch(dict(metadata or {}))
        store.publish()
    finally:
        store.close()


def _ids(results: list[IndexResult]) -> list[str]:
    return [result.chunk.chunk_id for result in results]


def _with_readme(chunk_id: str, readme: str | None, **options: Any) -> ChunkedRecord:
    metadata = {} if readme is None else {"readme_content": readme}
    return _make_record(chunk_id, "text", metadata=metadata, **options)


def _readme_of(index: Any, chunk_id: str) -> str | None:
    (found,) = _keyword(index, "", filters={"chunk_id": chunk_id})
    return found.chunk.metadata.get("readme_content")


def _stored_readmes(conn: Any, build: int) -> dict[str, str]:
    """The key and text of each README that *build* holds."""
    rows = conn.execute(f"SELECT readme_id, text_json FROM pipecat_hub.readme_{build}").fetchall()
    for key, stored in rows:
        text = json.loads(stored)
        assert text and (stored, key) == (json.dumps(text), readme_key(text))
    return {key: json.loads(stored) for key, stored in rows}


def _readme_violations(conn: Any, build: int, *, published: bool) -> list[str]:
    """No chunk without its README and no copy in the metadata; once *published*, also no
    README without a chunk."""
    keys = set(_stored_readmes(conn, build))
    rows = conn.execute(
        f"SELECT chunk_id, readme_id, metadata_json FROM pipecat_hub.chunk_{build}"
    ).fetchall()
    broken = [f"{chunk_id} has no README" for chunk_id, key, _ in rows if key and key not in keys]
    broken += [
        f"{chunk_id} has a copy"
        for chunk_id, _, metadata in rows
        if json.loads(metadata).get("readme_content") not in (None, "")
    ]
    if published:
        used = {key for _, key, _ in rows}
        broken += [f"README {key} has no chunk" for key in sorted(keys - used)]
    return broken


def _live(conn: Any) -> int:
    return int(conn.execute("SELECT build FROM pipecat_hub.live").fetchone()[0])


def _builds_with_tables(conn: Any) -> set[int]:
    rows = conn.execute(
        "SELECT DISTINCT split_part(tablename, '_', 2)::bigint FROM pg_tables"
        " WHERE schemaname = 'pipecat_hub' AND tablename ~ '_[0-9]+$'"
    ).fetchall()
    return {build for (build,) in rows}


def _readme_builds(conn: Any) -> set[int]:
    rows = conn.execute(
        "SELECT split_part(tablename, '_', 2)::bigint FROM pg_tables"
        " WHERE schemaname = 'pipecat_hub' AND tablename ~ '^readme_[0-9]+$'"
    ).fetchall()
    return {build for (build,) in rows}


def _make_format_3(conn: Any, build: int) -> None:
    """Turn *build* into what format 3 wrote: each README in the metadata of its chunks,
    and neither the column nor the table."""
    rows = conn.execute(
        f"SELECT c.id, c.metadata_json, r.text_json FROM pipecat_hub.chunk_{build} c"
        f" JOIN pipecat_hub.readme_{build} r USING (readme_id)"
    ).fetchall()
    for number, metadata, stored in rows:
        whole = json.loads(metadata) | {"readme_content": json.loads(stored)}
        conn.execute(
            f"UPDATE pipecat_hub.chunk_{build} SET metadata_json = %s WHERE id = %s",
            (json.dumps(whole), number),
        )
    conn.execute(f"ALTER TABLE pipecat_hub.chunk_{build} DROP COLUMN readme_id")
    conn.execute(f"DROP TABLE pipecat_hub.readme_{build}")
    conn.execute("UPDATE pipecat_hub.build SET format = 3 WHERE id = %s", (build,))


def _keyword(index: Any, text: str, **options: Any) -> list[IndexResult]:
    result: list[IndexResult] = asyncio.run(
        index.keyword_search(IndexQuery(query_text=text, **options))
    )
    return result


def _vector(index: Any, seed: int, **options: Any) -> list[IndexResult]:
    query = IndexQuery(query_text="q", query_embedding=_random_embedding(seed), **options)
    result: list[IndexResult] = asyncio.run(index.vector_search(query))
    return result


# Its second and fourth line start a function only once a space replaces the NUL. The third
# repeats the end of the second, so it was taken for the overlap of two chunks and lost.
_NUL_AT_A_BOUNDARY = (
    "x" * 919 + "\n" + "def\0" + "a" * 99 + "\n" + "a" * 99 + "\n" + "def\0" + "b" * 900 + "\n"
)


def _corpus() -> list[ChunkedRecord]:
    """Records that exercise each filter, word splitting, ties and odd text."""
    texts = [
        "The pipeline pushes frames. push_frame sends one frame downstream.",
        "push a frame, then push another frame: frames frames frames",
        "frame push is not the phrase push_frame reversed",
        "Running runs runner: the porter stemmer folds running into run",
        "Café naïve RÉSUMÉ and 日本語 text",
        'Quotes "inside" the text, 100% of it, and a back\\slash',
        "identical text for a tie",
        "identical text for a tie",
        "identical text for a tie",
        "x" * 3000 + " longword",
        "",
        "TTS service with websocket transport and interruptions",
    ]
    records = []
    for i, text in enumerate(texts):
        metadata: dict[str, Any] = {
            "language": "python" if i % 2 else "typescript",
            "chunk_type": "method" if i % 3 else "class_overview",
            "module_path": f"pipecat.services.mod_{i % 4}",
            "class_name": f"Mod{i % 4}Service",
            "method_name": "push_frame" if i % 5 else "run",
            "domain": "backend" if i % 4 else "frontend",
            "foundational_class": f"07-interruptible_{i % 3}",
            "execution_mode": "local" if i % 5 else "cloud",
            "is_dataclass": i % 4 == 0,
            "capability_tags": ["tts", "stt"] if i % 2 else ["llm"],
            "yields": ["Frame"] if i % 2 else [],
            "calls": ["push_frame", "super"] if i % 3 else [],
        }
        records.append(
            _make_record(
                chunk_id=f"c{i}",
                content=text,
                content_type=("doc", "code", "source")[i % 3],
                source_url=f"https://example.com/{i % 2}",
                repo=None if i % 3 == 0 else f"org/repo_{i % 2}",
                path=f"src/Mod_{i % 4}/file{i}.py" if i < 10 else f"src/{'Éé'[i % 2]}cole/{i}.py",
                embedding=_random_embedding(i),
                metadata=metadata,
            )
        )
    records.append(records[0].model_copy(update={"chunk_id": "no-vector", "embedding": None}))
    return records


_FILTERS: list[dict[str, Any]] = [
    {},
    {"repo": "org/repo_1"},
    {"content_type": "code"},
    {"language": "python", "chunk_type": "method"},
    {"domain": "frontend"},
    {"foundational_class": "07-interruptible_1"},
    {"execution_mode": "cloud"},
    {"path": "src/mod_1"},  # LIKE ignores case, and "_" is not a wildcard
    {"path": "src/Mod%"},
    {"path": "src/écol"},  # it ignores the case of ASCII letters only
    {"path": "SRC/École"},
    {"module_path": "pipecat.services.mod_1"},
    {"class_name": "Mod1"},
    {"method_name": "push_frame"},
    {"capability_tags": ["tts"]},
    {"capability_tags": ["stt", "tts"]},
    {"capability_tags": "llm"},
    {"capability_tags": []},
    {"yields": "Frame"},
    {"calls": "push_frame"},
    {"calls": "push_frame", "path": "src/Mod_1", "language": "python"},
    {"is_dataclass": True},
]


# ---------------------------------------------------------------------------
# Both kinds of storage give the same answers
# ---------------------------------------------------------------------------


@needs_server
class TestSameAnswersAsEmbedded:
    @pytest.fixture
    def pair(self, storage: StorageConfig, tmp_path: Path) -> Iterator[tuple[IndexStore, Any]]:
        embedded = IndexStore(StorageConfig(data_dir=tmp_path / "embedded"), create=True)
        records = _corpus()
        store = pg.PostgresIndexStore(storage)
        for target in (embedded, store):
            assert asyncio.run(target.upsert(records)) == len(records) - 1
        yield embedded, store
        store.close()
        embedded.close()

    @staticmethod
    def _assert_same(expected: list[IndexResult], got: list[IndexResult]) -> None:
        assert _ids(got) == _ids(expected)
        assert [r.chunk for r in got] == [r.chunk for r in expected]
        assert [r.score for r in got] == pytest.approx([r.score for r in expected], abs=1e-5)
        assert {r.match_type for r in got} == {r.match_type for r in expected}

    @pytest.mark.parametrize("filters", _FILTERS, ids=str)
    def test_searches(self, pair: tuple[IndexStore, Any], filters: dict[str, Any]) -> None:
        embedded, store = pair
        for text in (
            "frame",
            "frame frame frame push",  # a repeated word counts each time
            "push_frame push_frame frame push_frame",
            "frames.frames.frames frame",  # a phrase that repeats a word
            "push_frame",  # one word that the tokenizer splits: a phrase
            "push frame",
            "running",
            "CAFE resume",
            "日本語",
            'say "inside" 100%',
            "identical text",  # ties
            "x" * 3000,
            "absent",
            "' OR 1=1 --",
            "_",
            "",
        ):
            self._assert_same(
                _keyword(embedded, text, filters=filters), _keyword(store, text, filters=filters)
            )
        # Chroma filters some keys only after it took the nearest records, so its answer
        # is complete only with a limit that takes them all.
        nearest = _vector(embedded, 3, filters=filters, limit=20)
        for limit in (1, 2, 20):
            self._assert_same(nearest[:limit], _vector(store, 3, filters=filters, limit=limit))
        if filters:
            self._assert_same(
                _keyword(embedded, "", filters=filters, filter_only=True, limit=4),
                _keyword(store, "", filters=filters, filter_only=True, limit=4),
            )

    def test_every_filter_is_compared(self) -> None:
        """A filter that one half gains has to be in the table above."""
        assert {key for filters in _FILTERS for key in filters} == {
            *EXACT_FILTER_KEYS,
            *POST_FILTER_KEYS,
        }

    def test_all_records_of_one_source(self, pair: tuple[IndexStore, Any]) -> None:
        """``source_url`` is not in the table above: it works only without a search."""
        embedded, store = pair
        for url, count in (("https://example.com/1", 6), ("https://example.com/", 0)):
            options = {"filters": {"source_url": url}, "filter_only": True, "limit": 2000}
            expected = _keyword(embedded, "", **options)
            assert len(expected) == count
            self._assert_same(expected, _keyword(store, "", **options))

    def test_only_the_lookup_by_id_returns_a_readme(
        self, storage: StorageConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the same records and the same answers as in ``test_index_store``.

        And a read by metadata filters is not sent a README.
        """
        _publish(storage, README_RECORDS)
        index = pg.PostgresServingIndex(storage)
        try:
            assert_only_the_lookup_by_id_has_a_readme(
                lambda query: asyncio.run(index.keyword_search(query)),
                lambda query: asyncio.run(index.vector_search(query)),
            )
            parsed: list[int] = []
            loads = json.loads

            def watched(text: str) -> Any:
                parsed.append(len(text))
                return loads(text)

            monkeypatch.setattr(json, "loads", watched)
            for query in README_FILTER_READS:
                parsed.clear()
                asyncio.run(index.keyword_search(query))
                assert len(parsed) == len(README_RECORDS) and max(parsed) < 200
        finally:
            index.close()

    def test_get_example(self, storage: StorageConfig, tmp_path: Path) -> None:
        text = FIXTURE.read_text(encoding="utf-8")
        long = "".join(f"def f{i}():\n    return '漢 {i}'\n\n\n" for i in range(2500))
        old = "x = '\0'\n" * 300
        records = [
            *file_records(text, "a.py", capability_tags=["tts"], readme_content="# A\n" * 9000),
            *file_records(long, "a.pyi"),
            *file_records(_NUL_AT_A_BOUNDARY, "nul.js"),
            # From before NUL was replaced at ingest: only SQLite holds it.
            *file_records(old, "old.js", cut=cut_before_nul_was_replaced, readme_content="a\0b\n"),
            *file_records(old, "old-damaged.js", cut=cut_before_nul_was_replaced)[1:],
            *file_records(text, "damaged.py")[1:],
        ]
        embedded = IndexStore(StorageConfig(data_dir=tmp_path / "embedded"), create=True)
        asyncio.run(embedded.upsert(records))
        _publish(storage, records)
        index = pg.PostgresServingIndex(storage)
        try:
            scopes: Counter[str] = Counter()
            nul = [record for record in records if record.path.endswith(".js")]
            for record in [*nul, *records[:: len(records) // 40]]:
                for line_start in (None, 1, 300):
                    request = GetExampleInput(example_id=record.chunk_id, line_start=line_start)
                    expected, got = (
                        asyncio.run(HybridRetriever(reader).get_example(request))
                        for reader in (embedded, index)
                    )
                    scopes[got.files[0].scope] += 1
                    assert got == expected
                    if record.path == "nul.js" and line_start != 300:
                        assert got.files[0].content == _NUL_AT_A_BOUNDARY.replace("\0", " ")
                    if record.path == "old.js" and line_start != 300:
                        assert got.files[0].content == old.replace("\0", " ")
            assert set(scopes) == {"full_file", "excerpt", "chunk"}
        finally:
            index.close()
            embedded.close()

    def test_get_example_answers_as_frozen(self, storage: StorageConfig) -> None:
        _publish(storage, README_CASE_RECORDS)
        index = pg.PostgresServingIndex(storage)
        try:
            assert_frozen_answers(index)
        finally:
            index.close()

    def test_many_repeated_words(self, storage: StorageConfig) -> None:
        """Each repeat was one more join of the same rows: a minute for one short query.

        The score still counts every repeat, and the query names each word once.
        """
        embedded = FTSIndex(storage.data_dir / "f.db", create=True)
        records = _corpus()
        embedded.upsert(records)
        _publish(storage, records)
        index = pg.PostgresServingIndex(storage)
        try:
            for text in ("frame " * 150, "push_frame frame " * 50, "frames." * 140, "x.x " * 200):
                query = IndexQuery(query_text=text)
                self._assert_same(embedded.search(query), _keyword(index, text))
            sent: list[str] = []

            def run(query: Any, params: Any) -> Any:
                sent.append(query.as_string())
                return index._run(query, params)

            reader = pg._BuildReader(index._live_reader().build, "public", run, index._tokenizer)
            reader.keyword_search(IndexQuery(query_text="a.a.b.a a.a.b.a b " * 20))
            assert sent[0].count('."post_') == 3  # a and b of the phrase, and b
        finally:
            index.close()
            embedded.close()

    def test_filtered_vectors_are_the_nearest_that_match(self, storage: StorageConfig) -> None:
        """The filter ran on the nearest 3 x limit records, and could leave none of them."""
        records = [
            _make_record(f"r{i}", embedding=[1.0, i / 100, *[0.0] * 382], path=f"{i // 10}/x.py")
            for i in range(40)
        ]
        _publish(storage, records)
        index = pg.PostgresServingIndex(storage)
        try:
            query = IndexQuery(
                query_text="q",
                query_embedding=records[0].embedding,
                filters={"path": "3/"},
                limit=2,
            )
            assert _ids(asyncio.run(index.vector_search(query))) == ["r30", "r31"]
        finally:
            index.close()

    def test_lookup_by_id_and_limit(self, pair: tuple[IndexStore, Any]) -> None:
        for query in (
            {"filters": {"chunk_id": "c4"}},
            {"filters": {"chunk_id": "nope"}},
            {"limit": 2},
        ):
            embedded, store = (_keyword(index, "frame", **query) for index in pair)
            self._assert_same(embedded, store)

    def test_counts_after_replacing_and_deleting(self, pair: tuple[IndexStore, Any]) -> None:
        changed = _make_record(chunk_id="c1", content="replaced frame", content_type="code")
        for index in pair:
            assert asyncio.run(index.upsert([changed])) == 1
            # Replaced, not added, and none of its old words are left.
            assert _ids(_keyword(index, "replaced")) == ["c1"]
            assert "c1" not in _ids(_keyword(index, "another"))
        embedded, store = pair
        for act in (
            lambda i: i.delete_by_source("https://example.com/0"),
            lambda i: i.delete_by_content_type("doc", without_repo=True),
            lambda i: i.delete_by_repo("org/repo_1"),
            lambda i: i.delete_by_repo("absent"),
        ):
            for index in pair:
                asyncio.run(act(index))
            assert store.get_counts_by_repo() == embedded.get_counts_by_repo()
            assert store.vector_count() == embedded.vector_count()
            want, got = embedded.get_index_stats(), store.get_index_stats()
            assert (got["total"], got["counts_by_type"]) == (want["total"], want["counts_by_type"])
            # Ids only: Chroma keeps metadata keys that a replacement no longer has.
            assert _ids(_vector(store, 1)) == _ids(_vector(embedded, 1))

    def test_metadata(self, pair: tuple[IndexStore, Any]) -> None:
        for index in pair:
            index.set_metadata("a", "1")
            index.set_metadata("a", "2")
            index.set_metadata_batch({"b": "3", "c": "4"}, delete_keys=["a"])
            index.delete_metadata("c")
            index.delete_metadata("absent")
            assert index.get_all_metadata() == {"b": "3"}
            assert index.get_metadata("b") == "3"
            assert index.get_metadata("a") is None


# ---------------------------------------------------------------------------
# Builds: a refresh never touches the index that is being read
# ---------------------------------------------------------------------------


# Every read of one build through the index that serves it.
_READS: dict[str, Callable[[Any], Any]] = {
    "metadata": lambda index: index.get_all_metadata(),
    "stats": lambda index: index.get_index_stats(),
    "counts_by_repo": lambda index: index.get_counts_by_repo(),
    "vector_count": lambda index: index.vector_count(),
    "vector_page": lambda index: index.get_vector_page(offset=0, limit=9, include=[])["ids"],
    "vector_search": lambda index: _vector(index, 0),
    "keyword_search": lambda index: _keyword(index, "text"),
    "keyword_search: phrase": lambda index: _keyword(index, "some.text"),
    "keyword_search: lookup": lambda index: _keyword(
        index, "", filters={"content_type": "doc"}, filter_only=True
    ),
}


def _make_decoys(conn: Any, schema: str, *, pgvector: str) -> None:
    """Put objects in *schema* that fail when used, and that fit the hub's queries better
    than those of Postgres and pgvector if *schema* is searched as well."""
    names = {"s": sql.Identifier(schema), "v": sql.Identifier(pgvector)}

    def run(text: str, **more: sql.Composable) -> None:
        conn.execute(sql.SQL(text).format(**names, **more))

    def function(name: str, arguments: str, result: str) -> None:
        run(
            "CREATE FUNCTION {s}.{name}(" + arguments + ") RETURNS " + result + " LANGUAGE plpgsql"
            " AS $$ BEGIN RAISE EXCEPTION 'a decoy was used'; END $$",
            name=sql.Identifier(name),
        )

    function("quote_ident", "name", "text")
    function("hashtextextended", "text, int", "bigint")
    function("set_config", "name, text, boolean", "text")
    function("set_config", "text, name, boolean", "text")
    function("coalesce", "name, text", "text")
    function("ln", "int", "float8")
    for i, (left, operator, right) in enumerate(
        [
            ("name", "=", "varchar"),
            ("int", "*", "numeric"),  # tf * 2.2
            ("numeric", "/", "float8"),
            ("float8", "*", "int"),
            ("float8", "*", "numeric"),
            ("numeric", "*", "float8"),
            ("numeric", "+", "float8"),
            ("float8", "+", "numeric"),
            ("float8", "-", "numeric"),
            ("int", "+", "numeric"),
            ("jsonb", "@>", "text"),
            ("{v}.vector", "<=>", "text"),
            ("text", "<=>", "{v}.vector"),
            *([("{v}.vector", "<=>", "{v}.vector")] if schema != pgvector else []),
        ]
    ):
        function(f"decoy_{i}", f"{left}, {right}", "boolean" if operator in "=@>" else "float8")
        run(
            "CREATE OPERATOR {s}."
            + operator
            + " (LEFTARG = "
            + left
            + ", RIGHTARG = "
            + right
            + ", FUNCTION = {s}.{name})",
            name=sql.Identifier(f"decoy_{i}"),
        )
    for name in ("text", "jsonb", "int4", "int8", "float8", *["vector"] * (schema != pgvector)):
        run("CREATE TYPE {s}.{name} AS (x int)", name=sql.Identifier(name))
    if schema != pgvector:
        function("cast_vector", "pg_catalog.text", "{s}.vector")
        run(
            "CREATE CAST (pg_catalog.text AS {s}.vector)"
            " WITH FUNCTION {s}.cast_vector(pg_catalog.text) AS IMPLICIT"
        )
        function("uncast_vector", "{s}.vector", "pg_catalog.text")
        run(
            "CREATE CAST ({s}.vector AS pg_catalog.text)"
            " WITH FUNCTION {s}.uncast_vector({s}.vector) AS IMPLICIT"
        )


@needs_server
class TestBuilds:
    @pytest.fixture
    def serving(self, storage: StorageConfig) -> Iterator[Callable[[], pg.PostgresServingIndex]]:
        opened: list[pg.PostgresServingIndex] = []

        def start() -> pg.PostgresServingIndex:
            opened.append(pg.PostgresServingIndex(storage))
            return opened[-1]

        yield start
        for index in opened:
            index.close()

    def test_unbuilt_database_says_to_refresh(self, storage: StorageConfig, serving: Any) -> None:
        reason = serving().unavailable_reason()
        assert "holds no index yet" in reason and "refresh" in reason
        pg.PostgresIndexStore(storage).close()  # tables, but nothing published
        assert "holds no index yet" in serving().unavailable_reason()

    @pytest.mark.parametrize("option", [False, True])
    def test_text_is_text_whatever_the_encoding(
        self, storage: StorageConfig, serving: Any, monkeypatch: Any, option: bool
    ) -> None:
        if option:
            url = storage.database_url.get_secret_value()  # type: ignore[union-attr]
            url = conninfo.make_conninfo(url, client_encoding="SQL_ASCII")
            storage = storage.model_copy(update={"database_url": SecretStr(url)})
        monkeypatch.setenv("PGCLIENTENCODING", "SQL_ASCII")
        for _ in range(2):  # the second one finds the extension and copies the first
            _publish(storage, [_make_record("x", "naïve 日本")])
        reader = pg.PostgresServingIndex(storage)
        try:
            query = IndexQuery(query_text="naïve", limit=1)
            found = asyncio.run(reader.snapshot().keyword_search(query))
        finally:
            reader.close()
        assert [hit.chunk.content for hit in found] == ["naïve 日本"]

    @pytest.mark.parametrize("style", ["German", "SQL, DMY", "Postgres", "ISO"])
    def test_times_are_read_whatever_the_database_sets(
        self, storage: StorageConfig, database: str, style: str
    ) -> None:
        """The driver refuses times in any style but ISO, which failed every search."""
        url = conninfo.make_conninfo(
            database, options=f"-c datestyle={style.replace(' ', '')} -c timezone=Asia/Kolkata"
        )
        storage = storage.model_copy(update={"database_url": SecretStr(url)})
        record = _make_record("a", "text", embedding=_random_embedding(0))
        _publish(storage, [record])
        reader = pg.PostgresServingIndex(storage)
        try:
            found = [*_keyword(reader, "text"), *_vector(reader, 0)]
        finally:
            reader.close()
        assert [hit.chunk.indexed_at for hit in found] == [record.indexed_at] * 2
        assert {hit.chunk.indexed_at.isoformat()[-6:] for hit in found} == {"+00:00"}

    @pytest.mark.parametrize("encoding", ["SQL_ASCII", "LATIN1"])
    def test_a_database_in_another_encoding(self, tmp_path: Path, encoding: str) -> None:
        """One that lacks characters is refused at once. Before, each source with such a
        character failed, and so did each search for one."""
        assert _SERVER
        name = sql.Identifier(f"pipecat_hub_test_{uuid.uuid4().hex[:12]}")
        url = conninfo.make_conninfo(_SERVER, dbname=name.as_string().strip('"'))
        storage = StorageConfig(data_dir=tmp_path, database_url=SecretStr(url))
        path = "src/École/日本.py"
        record = _make_record("a", "naïve 日本", path=path, embedding=_random_embedding(0))
        with psycopg.connect(_SERVER, autocommit=True) as admin:
            admin.execute(
                sql.SQL("CREATE DATABASE {} ENCODING {} LOCALE 'C' TEMPLATE template0").format(
                    name, sql.Literal(encoding)
                )
            )
            try:
                if encoding == "LATIN1":
                    with pytest.raises(IndexUnavailableError, match="has the encoding LATIN1"):
                        pg.PostgresIndexStore(storage)
                    return
                _publish(storage, [record])
                reader = pg.PostgresServingIndex(storage)
                try:
                    filters = {"path": path[:-4]}
                    for hits in (
                        _keyword(reader, "日本", filters=filters),
                        _vector(reader, 0, filters=filters),
                    ):
                        assert [(hit.chunk.content, hit.chunk.path) for hit in hits] == [
                            (record.content, path)
                        ]
                finally:
                    reader.close()
            finally:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))

    def test_a_vector_can_be_larger_than_a_page(self, storage: StorageConfig, serving: Any) -> None:
        large = [_make_record(name, name) for name in ("near", "far")]
        for record, last in zip(large, (0.0, 9.0), strict=True):
            record.embedding = [1.0] * 2047 + [last * 100]
        _publish(storage, large)
        query = IndexQuery(query_text="x", query_embedding=[1.0] * 2048, limit=2)
        found = asyncio.run(serving().snapshot().vector_search(query))
        assert [hit.chunk.chunk_id for hit in found] == ["near", "far"]

    def test_unpublished_writes_stay_invisible(self, storage: StorageConfig, serving: Any) -> None:
        _publish(storage, [_make_record("old", "old text")], {"version": "1"})
        index = serving()
        store = pg.PostgresIndexStore(storage)  # starts from a copy
        asyncio.run(store.upsert([_make_record("new", "new text")]))
        asyncio.run(store.delete_by_source("nowhere"))
        store.set_metadata("version", "2")
        assert _ids(_keyword(store, "text")) == ["old", "new"]
        assert _ids(_keyword(index, "text")) == ["old"]
        assert index.get_all_metadata() == {"version": "1"}
        store.publish()
        store.close()
        assert _ids(_keyword(index, "text")) == ["old", "new"]
        assert index.get_all_metadata() == {"version": "2"}
        assert index.get_index_stats()["total"] == 2

    def test_reset_starts_empty_and_keeps_the_live_build(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        _publish(storage, [_make_record("old", "old text")])
        store = pg.PostgresIndexStore(storage, reset=True)
        assert store.get_index_stats()["total"] == 0
        store.discard()
        store.close()
        assert _ids(_keyword(serving(), "text")) == ["old"]
        # The next refresh starts from the live build, not from nothing.
        store = pg.PostgresIndexStore(storage)
        assert _ids(_keyword(store, "text")) == ["old"]
        store.close()
        _publish(storage, [_make_record("new", "new text")], reset=True)
        assert _ids(_keyword(serving(), "text")) == ["new"]

    def test_old_builds_are_dropped(self, storage: StorageConfig, database: str) -> None:
        for i in range(4):
            _publish(storage, [_make_record(f"r{i}", "text")])
        with psycopg.connect(database) as conn:
            tables = conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'pipecat_hub'"
                " AND tablename ~ '_[0-9]+$'"
            ).fetchone()
            builds = conn.execute("SELECT count(*) FROM pipecat_hub.build").fetchone()
        assert builds == (2,)  # the live one and the one before it
        assert tables == (8,)

    @pytest.mark.parametrize("reset", [False, True])
    @pytest.mark.parametrize(
        ("live", "unfinished", "older_format"),
        [
            ([], 0, False),
            ([], 1, False),
            (["live"], 0, False),
            (["live"], 2, False),
            (["live", "previous"], 0, False),
            (["live", "previous"], 1, False),
            (["live", "previous"], 1, True),
            (["live"], 0, True),
        ],
    )
    @pytest.mark.parametrize("older", [0, 2])
    def test_what_is_left_when_the_copy_starts(
        self,
        storage: StorageConfig,
        database: str,
        monkeypatch: pytest.MonkeyPatch,
        live: list[str],
        unfinished: int,
        older_format: bool,
        older: int,
        reset: bool,
    ) -> None:
        """The live build and the one before it. Everything else only takes the space that
        the copy needs, and a refresh that ran out of it never got to the clean-up."""
        store = pg.PostgresIndexStore(storage)
        store.discard()
        store.close()
        numbers = itertools.count(1)
        with psycopg.connect(database, autocommit=True) as conn:

            def build(*, address: str = "local", published: bool = True) -> int:
                number = next(numbers)
                conn.execute(
                    "INSERT INTO pipecat_hub.build (id, address, format, published_at)"
                    " VALUES (%s, %s, %s, CASE WHEN %s THEN now() END)",
                    (number, address, pg._FORMAT - older_format, published),
                )
                for statement in pg._BUILD_TABLES:
                    conn.execute(
                        sql.SQL(statement).format(
                            pgvector=sql.Identifier("public"), **pg._names(number)
                        )
                    )
                return number

            others = {build(address="other"), build(address="other", published=False)}
            for _ in range(older):
                build()
            kept = {name: build() for name in reversed(live)}
            for _ in range(unfinished):
                build(published=False)
            if live:
                conn.execute(
                    "INSERT INTO pipecat_hub.live VALUES ('local', %s, %s)",
                    (kept["live"], kept.get("previous")),
                )

            def on_disk() -> set[int]:
                rows = conn.execute("SELECT id FROM pipecat_hub.build").fetchall()
                tables = conn.execute(
                    "SELECT DISTINCT split_part(tablename, '_', 2)::bigint FROM pg_tables"
                    " WHERE schemaname = 'pipecat_hub' AND tablename ~ '_[0-9]+$'"
                ).fetchall()
                assert sorted(rows) == sorted(tables)
                return {number for (number,) in rows}

            assert len(on_disk()) == 2 + older + len(live) + unfinished
            seen: list[set[int]] = []
            create = pg.PostgresIndexStore._create

            def watched(store: Any, *args: Any) -> int:
                seen.append(on_disk())
                return create(store, *args)

            monkeypatch.setattr(pg.PostgresIndexStore, "_create", watched)
            pg.PostgresIndexStore(storage, reset=reset).close()
        assert seen == [others | set(kept.values())]

    def test_an_old_build_that_is_read_does_not_stop_a_refresh(
        self, storage: StorageConfig, database: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An export can hold one for long. The others still go, and the limit on the wait
        does not last."""
        monkeypatch.setattr(pg, "_DROP_WAIT_MS", 50)
        left = []
        with monkeypatch.context() as patched:
            patched.setattr(pg.PostgresIndexStore, "_drop_old_builds", lambda self: None)
            for _ in range(3):
                store = pg.PostgresIndexStore(storage)
                left.append(store._reader.build)
                store.close()
        with psycopg.connect(database) as reader:
            reader.execute(f"SELECT count(*) FROM pipecat_hub.chunk_{left[1]}")
            store = pg.PostgresIndexStore(storage)
            assert store._conn.execute("SHOW lock_timeout").fetchone() == ("0",)
            store.close()
            builds = {row[0] for row in reader.execute("SELECT id FROM pipecat_hub.build")}
        assert builds == {left[1], store._reader.build}

    def test_ids_grow_only_with_the_records(self, storage: StorageConfig, database: str) -> None:
        """One repo fails at every refresh while another one changes. The restored records
        were numbered after the highest id, on top of the ids they had, so ids doubled."""

        def repo(name: str, version: int) -> list[ChunkedRecord]:
            return [_make_record(f"{name}{i}-{version}", "text", repo=name) for i in range(5)]

        # The rows of the failing repo lie apart: some keep the place of another source's.
        shared = [_make_record(f"shared{i}", "some text", repo="good") for i in range(3)]
        _publish(storage, [*shared, *repo("good", 0), *repo("bad", 0)])
        _publish(storage, [record.model_copy(update={"repo": "bad"}) for record in shared[::2]])
        with psycopg.connect(database, autocommit=True) as conn:

            def ids(build: int, repo: str = "%") -> list[tuple[str, int, int, int]]:
                """Each record with its id in the three tables."""
                return conn.execute(
                    "SELECT DISTINCT c.chunk_id, c.id, v.id, p.id"
                    f" FROM pipecat_hub.chunk_{build} c"
                    f" LEFT JOIN pipecat_hub.vec_{build} v USING (id)"
                    f" LEFT JOIN pipecat_hub.post_{build} p USING (id)"
                    " WHERE c.repo LIKE %s ORDER BY c.id",
                    (repo,),
                ).fetchall()

            def live() -> int:
                row = conn.execute("SELECT build FROM pipecat_hub.live").fetchone()
                assert row is not None
                return int(row[0])

            # As an index has them that was written before this was fixed.
            for table in ("chunk", "vec", "post"):
                conn.execute(f"UPDATE pipecat_hub.{table}_{live()} SET id = id + {2**62}")
            order = [row[0] for row in ids(live(), "bad")]
            for version in range(1, 70):
                store = pg.PostgresIndexStore(storage)
                asyncio.run(store.delete_by_repo("good"))
                asyncio.run(store.upsert(repo("good", version)))
                store.restore("bad", [], from_live=True)
                store.publish()
                store.close()
                found = ids(live())
                assert all(chunk == vec == post for _, chunk, vec, post in found)
                assert [row[0] for row in ids(live(), "bad")] == order
                # The records of the copy, those written, and those taken back.
                assert max(row[1] for row in found) <= 13 + 5 + 7

    def test_a_search_stays_on_the_build_it_began_with(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        _publish(storage, [_make_record("old", "text")])
        index = serving()
        search = index.snapshot()
        assert _ids(_keyword(search, "text")) == ["old"]
        with index.one_state():
            before = index.get_index_stats()["total"]
            _publish(storage, [_make_record("new", "text")])
            assert index.get_index_stats()["total"] == before == 1
        assert index.get_index_stats()["total"] == 2
        assert _ids(_keyword(search, "text")) == ["old"]
        _publish(storage, [_make_record("newer", "text")])
        with pytest.raises(IndexUnavailableError, match="replaced during this call"):
            _keyword(search, "text")

    def test_random_writes_keep_every_readme(self, storage: StorageConfig, database: str) -> None:
        """The series of ``test_readmes``; a new build where that one empties the index."""
        rng = random.Random(1)
        model: dict[str, ChunkedRecord] = {}
        published = 0

        def drop(matches: Callable[[ChunkedRecord], bool]) -> None:
            for chunk_id in [k for k, v in model.items() if matches(v)]:
                del model[chunk_id]

        def keys() -> set[str]:
            texts = (r.metadata.get("readme_content") for r in model.values())
            return {readme_key(text) for text in texts if text}

        store = pg.PostgresIndexStore(storage)
        with psycopg.connect(database, autocommit=True) as other:
            try:
                for step in range(400):
                    kind = rng.choices(
                        ["upsert", "repo", "source", "type", "docs", "publish"],
                        [60, 10, 15, 6, 6, 3],
                    )[0]
                    if kind == "upsert":
                        batch = [_random_record(rng) for _ in range(rng.randint(1, 6))]
                        asyncio.run(store.upsert(batch))
                        model.update({r.chunk_id: r for r in batch})
                    elif kind == "repo":
                        repo = rng.choice(_REPOS[:2])
                        assert repo
                        asyncio.run(store.delete_by_repo(repo))
                        drop(lambda r: r.repo == repo)
                    elif kind == "source":
                        source = rng.choice(_SOURCES)
                        asyncio.run(store.delete_by_source(source))
                        drop(lambda r: r.source_url == source)
                    elif kind == "type":
                        content_type = rng.choice(["code", "doc"])
                        asyncio.run(store.delete_by_content_type(content_type))
                        drop(lambda r: r.content_type == content_type)
                    elif kind == "docs":
                        asyncio.run(store.delete_by_content_type("doc", without_repo=True))
                        drop(lambda r: r.content_type == "doc" and r.repo is None)
                    else:
                        store.publish()
                        store.close()
                        live = _live(other)
                        assert _readme_violations(other, live, published=True) == [], step
                        assert set(_stored_readmes(other, live)) == keys(), step
                        published += 1
                        store = pg.PostgresIndexStore(storage)

                    build = store._reader.build
                    assert _readme_violations(other, build, published=False) == [], (step, kind)
                    assert keys() <= set(_stored_readmes(other, build)), (step, kind)
                    for chunk_id, record in model.items():
                        (found,) = _keyword(store, "", filters={"chunk_id": chunk_id})
                        assert found.chunk.metadata == record.metadata, (step, kind, chunk_id)
                store.publish()
                live = _live(other)
                assert _readme_violations(other, live, published=True) == []
                assert set(_stored_readmes(other, live)) == keys()
            finally:
                store.close()
        assert published > 3

    def test_a_write_holds_the_metadata_of_one_record_at_a_time(
        self, storage: StorageConfig
    ) -> None:
        store = pg.PostgresIndexStore(storage)
        try:
            assert_one_record_in_memory(lambda records: lambda: store._upsert(records))
        finally:
            store.close()

    def test_a_failed_write_adds_neither_chunk_nor_readme(
        self, storage: StorageConfig, database: str
    ) -> None:
        _publish(storage, [_with_readme("a", "old")])
        store = pg.PostgresIndexStore(storage)
        build = store._reader.build
        with psycopg.connect(database, autocommit=True) as other:
            other.execute(
                "CREATE FUNCTION pipecat_hub.boom() RETURNS trigger LANGUAGE plpgsql AS"
                " $$ BEGIN RAISE check_violation; END $$"
            )
            other.execute(
                f"CREATE TRIGGER boom BEFORE INSERT ON pipecat_hub.chunk_{build} FOR EACH ROW"
                " WHEN (new.chunk_id = 'bad') EXECUTE FUNCTION pipecat_hub.boom()"
            )

            def dump() -> list[Any]:
                return [
                    other.execute(f"SELECT * FROM pipecat_hub.{t}_{build} ORDER BY 1").fetchall()
                    for t in ("chunk", "readme")
                ]

            before = dump()
            try:
                with pytest.raises(psycopg.IntegrityError):
                    asyncio.run(
                        store.upsert([_with_readme("a", "new"), _with_readme("bad", "other")])
                    )
                assert dump() == before
            finally:
                store.close()

    def test_a_copied_build_needs_no_older_one(
        self, storage: StorageConfig, serving: Any, database: str
    ) -> None:
        _publish(storage, README_CASE_RECORDS)
        with psycopg.connect(database, autocommit=True) as conn:
            first = _live(conn)
            for i in range(3):
                _publish(storage, [_make_record(f"more{i}", "text")])
            assert first not in _builds_with_tables(conn)
            assert _readme_violations(conn, _live(conn), published=True) == []
        assert_frozen_answers(serving())

    @pytest.mark.parametrize("swept", [False, True])
    def test_restore_brings_the_readmes_of_a_source(
        self, storage: StorageConfig, serving: Any, database: str, swept: bool
    ) -> None:
        """*swept*: the build no longer has the README that only this source used. The one
        that another repo uses is there in both cases."""
        readmes = {"a1": "only a", "a2": "shared", "a3": None, "b1": "shared"}
        records = [
            _with_readme(chunk_id, readme, repo=f"org/{chunk_id[0]}")
            for chunk_id, readme in readmes.items()
        ]
        _publish(storage, records, {"repo:org/a:commit_sha": "s"})
        store = pg.PostgresIndexStore(storage)
        build = store._reader.build
        with psycopg.connect(database, autocommit=True) as conn:
            try:
                asyncio.run(store.delete_by_repo("org/a"))
                asyncio.run(store.upsert([_with_readme("a1", "newer", repo="org/a")]))
                if swept:
                    conn.execute(
                        f"DELETE FROM pipecat_hub.readme_{build} r WHERE NOT EXISTS (SELECT FROM"
                        f" pipecat_hub.chunk_{build} c WHERE c.readme_id = r.readme_id)"
                    )
                    assert set(_stored_readmes(conn, build).values()) == {"shared", "newer"}
                store.restore("org/a", ["repo:org/a:commit_sha"], from_live=True)
                assert _readme_violations(conn, build, published=False) == []
                assert {k: _readme_of(store, k) for k in readmes} == readmes
                store.publish()
            finally:
                store.close()
            assert _readme_violations(conn, build, published=True) == []
            assert set(_stored_readmes(conn, build).values()) == {"only a", "shared"}
        index = serving()
        assert {k: _readme_of(index, k) for k in readmes} == readmes

    def test_a_call_gets_the_readme_of_its_build(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        _publish(storage, [_with_readme("a", "old")])
        index = serving()
        call = index.snapshot()
        assert _ids(_keyword(call, "text")) == ["a"]
        _publish(storage, [_with_readme("a", "new")])
        assert _readme_of(call, "a") == "old"
        assert _readme_of(index, "a") == "new"

    def test_a_tag_that_only_the_readme_names_is_not_found(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        _publish(
            storage,
            [
                _make_record(
                    chunk_id,
                    "pipecat bot",
                    metadata={"readme_content": readme, "capability_tags": [tag]},
                )
                for chunk_id, readme, tag in (
                    ("readme-only", "Uses webrtc.", "tts"),
                    ("tagged", "Plain.", "webrtc"),
                )
            ],
        )
        index = serving()
        for tags in (["webrtc"], "webrtc"):
            options: dict[str, Any] = {"filters": {"capability_tags": tags}}
            assert _ids(_keyword(index, "pipecat", **options)) == ["tagged"]
            assert _ids(_keyword(index, "", filter_only=True, **options)) == ["tagged"]
            assert _ids(_vector(index, 0, **options)) == ["tagged"]

    def test_dropped_builds_leave_no_readme_table(
        self, storage: StorageConfig, database: str
    ) -> None:
        for i in range(4):
            _publish(storage, [_with_readme(f"r{i}", f"readme {i}")])
        with psycopg.connect(database, autocommit=True) as conn:
            kept = _readme_builds(conn)
            assert len(kept) == 2 and _live(conn) in kept
            left = pg.PostgresIndexStore(storage)
            unfinished = left._reader.build
            left.close()
            assert _readme_builds(conn) == kept | {unfinished}
            store = pg.PostgresIndexStore(storage)
            assert _readme_builds(conn) == kept | {store._reader.build}
            store.discard()
            store.close()
            assert _readme_builds(conn) == kept

    def test_an_upgrade_from_format_3(
        self,
        storage: StorageConfig,
        serving: Any,
        database: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """What a server of each format answers before, during and after the refresh."""
        _publish(storage, [_with_readme("old", "readme")])

        def answers(version: int) -> list[str] | None:
            with monkeypatch.context() as patched:
                patched.setattr(pg, "_FORMAT", version)
                index = serving()
                reason = index.unavailable_reason()
                if reason is not None:
                    assert "holds no index yet" in reason and "refresh" in reason
                    return None
                return _ids(_keyword(index, "text"))

        with psycopg.connect(database, autocommit=True) as conn:
            old = _live(conn)
            _make_format_3(conn, old)
            assert (answers(3), answers(4)) == (["old"], None)
            store = pg.PostgresIndexStore(storage)
            try:
                assert store.get_index_stats()["total"] == 0
                assert store.get_all_metadata() == {}
                asyncio.run(store.upsert([_with_readme("new", "readme")]))
                assert (answers(3), answers(4)) == (["old"], None)
                store.publish()
            finally:
                store.close()
            assert (answers(3), answers(4)) == (None, ["new"])
            for i in range(2):
                _publish(storage, [_make_record(f"later{i}", "text")])
            assert old not in _builds_with_tables(conn)
            assert _readme_violations(conn, _live(conn), published=True) == []

    def test_second_refresh_is_refused(self, storage: StorageConfig, monkeypatch: Any) -> None:
        store = pg.PostgresIndexStore(storage)
        try:
            with pytest.raises(RefreshInProgressError):
                pg.PostgresIndexStore(storage)
            with pytest.raises(cli._RefreshLockBusy) as refused:
                cli._open_index_store_or_exit(
                    HubConfig(storage=storage), logging.getLogger("test"), rebuild=False
                )
            assert refused.value.exit_code == EXIT_REFRESH_IN_PROGRESS
        finally:
            store.close()
        pg.PostgresIndexStore(storage).close()

    def test_other_format_is_not_read(
        self, storage: StorageConfig, serving: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _publish(storage, [_make_record("old", "text")])
        pg.PostgresIndexStore(storage).close()  # an unfinished build in the old format
        monkeypatch.setattr(pg, "_FORMAT", pg._FORMAT + 1)
        assert "holds no index yet" in serving().unavailable_reason()
        store = pg.PostgresIndexStore(storage)
        assert store.get_index_stats()["total"] == 0
        store.close()

    def test_tables_of_an_older_format_are_replaced(
        self, storage: StorageConfig, serving: Any, database: str
    ) -> None:
        """Up to format 2, the database chose the numbers of the builds."""
        pg.PostgresIndexStore(storage).close()
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("DELETE FROM pipecat_hub.build")
            conn.execute("ALTER TABLE pipecat_hub.build ALTER id ADD GENERATED ALWAYS AS IDENTITY")
            conn.execute(
                "INSERT INTO pipecat_hub.build (address, format, published_at)"
                " VALUES ('local', 2, now())"
            )
            conn.execute("INSERT INTO pipecat_hub.live VALUES ('local', 1)")
            assert "holds no index yet" in serving().unavailable_reason()
            for text in ("a", "b"):
                _publish(storage, [_make_record(text, "text")])
            assert _ids(_keyword(serving(), "text")) == ["a", "b"]
            old = conn.execute("SELECT FROM pipecat_hub.build WHERE id = 1").fetchall()
        assert old == []

    def test_lost_connection(self, storage: StorageConfig, serving: Any, database: str) -> None:
        _publish(storage, [_make_record("old", "text")])
        index = serving()
        index.open_now()
        store = pg.PostgresIndexStore(storage)
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        # The writer stops; the reader reconnects.
        with pytest.raises(pg.DatabaseLostError, match="live index is unchanged"):
            asyncio.run(store.upsert([_make_record("new", "text")]))
        store.close()
        assert _ids(_keyword(index, "text")) == ["old"]

    def test_connection_lost_just_after_publishing(
        self,
        storage: StorageConfig,
        serving: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The new build is live by then, so the refresh has succeeded."""
        store = pg.PostgresIndexStore(storage)
        asyncio.run(store.upsert([_make_record("new", "text")]))
        drop = pg.PostgresIndexStore._drop_old_builds

        def lose_connection_first(self: pg.PostgresIndexStore) -> None:
            self._conn.close()
            drop(self)

        monkeypatch.setattr(pg.PostgresIndexStore, "_drop_old_builds", lose_connection_first)
        store.publish()
        assert "could not be deleted yet" in caplog.text
        assert _ids(_keyword(serving(), "text")) == ["new"]

    def test_reader_connects_soon_after_an_outage(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        """The pool's own retries wait ever longer, and block every other attempt."""
        index = serving()
        assert index._pool.reconnect_timeout <= pg._CONNECT_TIMEOUT_SECS

    def test_get_example_reads_one_build(
        self, storage: StorageConfig, serving: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A refresh ends between its two reads, and the file has the same address in both."""
        old, new = "x = 'old'\n" * 300, "x = 'new'\n" * 300
        records = file_records(old)
        _publish(storage, records)
        search = pg._Snapshot.keyword_search
        reads: list[IndexQuery] = []

        async def overtaken(self: Any, query: IndexQuery) -> list[IndexResult]:
            found = await search(self, query)
            if not reads:
                await asyncio.to_thread(_publish, storage, file_records(new), reset=True)
            reads.append(query)
            return found

        monkeypatch.setattr(pg._Snapshot, "keyword_search", overtaken)
        retriever = HybridRetriever(serving())
        request = GetExampleInput(example_id=records[1].chunk_id)
        contents = [asyncio.run(retriever.get_example(request)).files[0].content for _ in "ab"]
        assert contents == [old, new] and len(reads) == 4

    @pytest.mark.parametrize("read", sorted(_READS))
    def test_every_read_of_a_dropped_build_fails(
        self, storage: StorageConfig, serving: Any, read: str
    ) -> None:
        """Also a read of a table that all builds share, which is still there."""
        _publish(storage, [_make_record("old", "some text")], {"version": "1"})
        index = serving()
        with index.one_call():
            assert _READS[read](index)
            index._counts.clear()
            _publish(storage, [_make_record("new", "some text")])
            assert _READS[read](index)  # still there: it is the one before the live one
            index._counts.clear()
            _publish(storage, [_make_record("newer", "some text")])
            with pytest.raises(IndexUnavailableError, match="replaced during this call"):
                _READS[read](index)
        assert _READS[read](index)

    @pytest.mark.parametrize("lost", ["get_index_stats", "get_all_metadata", "get_counts_by_repo"])
    def test_status_of_a_dropped_build_fails(
        self, storage: StorageConfig, serving: Any, monkeypatch: pytest.MonkeyPatch, lost: str
    ) -> None:
        """Whichever of its reads finds that out. The count for each repo is allowed to fail
        for the corpus hint, which is left out then."""
        _publish(storage, [_make_record("old", "nvidia", repo="org/repo")])
        index = serving()
        read = getattr(pg.PostgresServingIndex, lost)

        def overtaken(self: Any) -> Any:
            monkeypatch.setattr(pg.PostgresServingIndex, lost, read)
            for name in ("new", "newer"):
                _publish(storage, [_make_record(name, "text", repo="org/repo")])
            return read(self)

        def status() -> Any:
            answer = handle_get_hub_status(
                {}, index, configured_repos=frozenset(), tainted_repos=frozenset()
            )
            return json.loads(asyncio.run(answer))

        def hint() -> Any:
            return corpus_hint(
                index,
                tool="search_docs",
                args={"query": "nvidia"},
                configured_repos=frozenset(),
                tainted_repos=frozenset(),
            )

        with index.one_call():
            index.open_now()
            monkeypatch.setattr(pg.PostgresServingIndex, lost, overtaken)
            with pytest.raises(IndexUnavailableError, match="replaced during this call"):
                status()
            assert hint() is None
        assert status()["indexed_repos"] == ["org/repo"]
        assert hint() is not None

    def test_the_reads_above_are_all_there_are(self) -> None:
        reads = {name for name in vars(pg._BuildReader) if not name.startswith("_")}
        assert reads - {"rows", "shared_rows"} == {read.split(":")[0] for read in _READS}

    def test_database_made_anew(self, storage: StorageConfig, serving: Any, database: str) -> None:
        """Its builds must not pass for the old ones: not in a call that began before, nor
        for the counts that are kept."""
        _publish(storage, [_make_record("a", "text"), _make_record("b", "text")])
        index = serving()
        assert index.get_index_stats()["total"] == 2
        counts = dict(index._counts)
        with index.one_call():
            assert index.vector_count() == 2
            with psycopg.connect(database, autocommit=True) as conn:
                conn.execute("DROP SCHEMA pipecat_hub CASCADE")
            _publish(storage, [_make_record("c", "text")])
            for read in _READS.values():
                index._counts.clear()
                with pytest.raises(IndexUnavailableError, match="replaced during this call"):
                    read(index)
        index._counts.update(counts)
        assert index.unavailable_reason() is None
        assert index.get_index_stats()["total"] == 1

    def test_writer_needs_only_its_schema(self, storage: StorageConfig, database: str) -> None:
        """With the schema made for it, the user needs no rights on the database."""
        role = f"writer_{uuid.uuid4().hex[:12]}"
        name = sql.Identifier(role)
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'writer'").format(name))
            try:
                conn.execute(sql.SQL("CREATE SCHEMA pipecat_hub AUTHORIZATION {}").format(name))
                url = conninfo.make_conninfo(database, user=role, password="writer")
                writer = storage.model_copy(update={"database_url": SecretStr(url)})
                _publish(writer, [_make_record("new", "text")])
            finally:
                conn.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(name))
                conn.execute(sql.SQL("DROP ROLE {}").format(name))

    @pytest.mark.parametrize("owner", ["other", "writer", "superuser"])
    @pytest.mark.parametrize("made", ["schema", *pg._SHARED_TABLES, "all of them", "a view"])
    def test_refresh_writes_only_to_what_is_safe(
        self, storage: StorageConfig, database: str, made: str, owner: str
    ) -> None:
        """Whoever owns the schema or a table can make a write to it run their code, with the
        rights of the hub's user. A superuser has those rights anyway."""
        end = uuid.uuid4().hex[:12]
        roles = {name: sql.Identifier(f"{name}_{end}") for name in ("writer", "other")}
        tables = [name for name in pg._SHARED_TABLES if made in (name, "all of them")]

        def url(user: str) -> str:
            if user == "superuser":
                return database
            return conninfo.make_conninfo(database, user=f"{user}_{end}", password="x")

        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            # As the hub makes them, but for the reference to a table that need not exist.
            reference = re.compile(r" REFERENCES pipecat_hub\.\w+( ON DELETE CASCADE)?")
            columns = {
                name: reference.sub("", statement.split("(", 1)[1])
                for name, statement in zip(pg._SHARED_TABLES, pg._SETUP, strict=True)
            }
            try:
                for role in roles.values():
                    conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'x'").format(role))
                whole = made in ("schema", "all of them")
                conn.execute("CREATE SCHEMA pipecat_hub")
                if owner != "superuser" or not whole:
                    conn.execute(
                        sql.SQL("ALTER SCHEMA pipecat_hub OWNER TO {}").format(
                            roles[owner if whole else "writer"]
                        )
                    )
                for name, role in roles.items():
                    if not (name == "writer" and owner == "other" and whole):
                        conn.execute(sql.SQL("GRANT ALL ON SCHEMA pipecat_hub TO {}").format(role))
                with psycopg.connect(url(owner), autocommit=True) as maker:
                    if owner == "other":
                        maker.execute(
                            "CREATE FUNCTION pipecat_hub.planted() RETURNS trigger LANGUAGE plpgsql"
                            " AS $$ BEGIN RAISE EXCEPTION 'planted code ran'; END $$"
                        )
                    for table in tables:
                        maker.execute(f"CREATE TABLE pipecat_hub.{table} ({columns[table]}")
                        maker.execute(f"GRANT ALL ON pipecat_hub.{table} TO PUBLIC")
                        if owner == "other":
                            maker.execute(
                                f"CREATE TRIGGER t BEFORE INSERT ON pipecat_hub.{table}"
                                " EXECUTE FUNCTION pipecat_hub.planted()"
                            )
                    if made == "a view":
                        maker.execute("CREATE VIEW pipecat_hub.live AS SELECT 'local' AS address")
                writer = storage.model_copy(update={"database_url": SecretStr(url("writer"))})
                if owner != "other" and made != "a view":
                    _publish(writer, [_make_record("new", "text")])
                    return
                names = {"schema": "schema pipecat_hub", "all of them": "schema pipecat_hub"}
                names["a view"] = "pipecat_hub.live"
                problem = "is not a table" if made == "a view" else f"user 'other_{end}'"
                expected = f"{names.get(made, f'pipecat_hub.{made}')} .*{problem}.*DROP SCHEMA"
                with pytest.raises(IndexUnavailableError, match=expected):
                    pg.PostgresIndexStore(writer)
                with pytest.raises(SystemExit) as stopped:
                    cli._open_index_store_or_exit(
                        HubConfig(storage=writer), logging.getLogger("test"), rebuild=False
                    )
                assert stopped.value.code == EXIT_INDEX_UNREADY
            finally:
                conn.execute("DROP SCHEMA IF EXISTS pipecat_hub CASCADE")
                for role in roles.values():
                    conn.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(role))
                    conn.execute(sql.SQL("DROP ROLE {}").format(role))

    def test_a_table_made_while_the_refresh_starts(
        self, storage: StorageConfig, database: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Between the check of the schema and the creation of the tables."""
        other = f"other_{uuid.uuid4().hex[:12]}"
        role = sql.Identifier(other)
        refuse = pg._refuse_unsafe_objects

        with psycopg.connect(database, autocommit=True) as conn:

            def then_plant(writer: Any, location: str, *, command: str) -> None:
                refuse(writer, location, command=command)
                monkeypatch.setattr(pg, "_refuse_unsafe_objects", refuse)
                conn.execute(sql.SQL("GRANT ALL ON SCHEMA pipecat_hub TO {}").format(role))
                conn.execute(sql.SQL("SET ROLE {}").format(role))
                conn.execute("CREATE TABLE pipecat_hub.live (address text, build int)")
                conn.execute("RESET ROLE")

            conn.execute(sql.SQL("CREATE ROLE {}").format(role))
            try:
                monkeypatch.setattr(pg, "_refuse_unsafe_objects", then_plant)
                with pytest.raises(IndexUnavailableError, match=rf"hub\.live belongs .*{other}"):
                    pg.PostgresIndexStore(storage)
            finally:
                conn.execute("RESET ROLE")
                conn.execute(sql.SQL("DROP OWNED BY {} CASCADE").format(role))
                conn.execute(sql.SQL("DROP ROLE {}").format(role))

    @pytest.mark.parametrize("found", ["nothing", "the tables of hub 0.11.0"])
    def test_a_refresh_and_a_version_that_start_together(
        self, storage: StorageConfig, database: str, found: str
    ) -> None:
        """They hold different locks, and even IF NOT EXISTS fails if another session makes the
        same object meanwhile. Without a common lock, one of the two failed in every round."""
        from pipecat_context_hub.services.index.postgres_versions import VersionIndexStore

        def version() -> pg.PostgresIndexStore:
            return VersionIndexStore(storage, "head", "1.19.0", None, None, compared=True)

        def start(make: Callable[[], pg.PostgresIndexStore]) -> None:
            together.wait(timeout=30)
            make().close()

        pg.PostgresIndexStore(storage).close()
        for _ in range(5):
            with psycopg.connect(database, autocommit=True) as conn:
                if found == "nothing":
                    conn.execute("DROP SCHEMA pipecat_hub CASCADE")
                else:
                    conn.execute(
                        "DROP TABLE pipecat_hub.locked_build, pipecat_hub.latest,"
                        " pipecat_hub.version"
                    )
            together = threading.Barrier(2)
            with ThreadPoolExecutor(2) as pool:
                for started in [
                    pool.submit(start, lambda: pg.PostgresIndexStore(storage)),
                    pool.submit(start, version),
                ]:
                    started.result(timeout=60)

    def test_connections_notice_a_dead_peer(self, storage: StorageConfig, serving: Any) -> None:
        """Otherwise a call hangs for minutes, and a refresh that vanished keeps its lock."""
        _publish(storage, [_make_record("old", "text")])
        read = serving()._with_connection(lambda conn: conn.info.get_parameters())
        store = pg.PostgresIndexStore(storage)
        try:
            written = store._conn.info.get_parameters()
            server = store._conn.execute("SHOW tcp_keepalives_idle").fetchone()
        finally:
            store.close()
        for parameters in (read, written):
            assert parameters["keepalives_idle"] == "30"
            assert parameters["tcp_user_timeout"] == "20000"
        assert server in {("30",), ("0",)}  # 0: a Unix socket, which has none

    def test_a_long_read_is_stopped(
        self, storage: StorageConfig, database: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _publish(storage, [_make_record("old", "text")])
        monkeypatch.setattr(pg, "_READ_TIMEOUT_MS", 50)
        index = pg.PostgresServingIndex(storage)
        try:
            with pytest.raises(IndexUnavailableError, match="took too long"):
                index._with_connection(lambda conn: conn.execute("SELECT pg_sleep(5)"))
            assert _ids(_keyword(index, "text")) == ["old"]
            # An export page has no limit, and does not lift the one of the other reads.
            slow = sql.SQL("SELECT pg_sleep(0.2)").format()
            index._run_unlimited(slow, [])
            with pytest.raises(IndexUnavailableError, match="took too long"):
                index._run(slow, [])
        finally:
            index.close()
        own = conninfo.make_conninfo(database, options="-c statement_timeout=1234")
        index = pg.PostgresServingIndex(storage.model_copy(update={"database_url": SecretStr(own)}))
        try:
            shown = index._with_connection(
                lambda conn: conn.execute("SHOW statement_timeout").fetchone()
            )
            assert shown == ("1234ms",)
        finally:
            index.close()

    @pytest.mark.parametrize("read", ["vector_search", "keyword_search", "a file"])
    def test_searches_leave_connections_for_everything_else(
        self, storage: StorageConfig, serving: Any, monkeypatch: pytest.MonkeyPatch, read: str
    ) -> None:
        """More slow searches than the pool has connections, or slow reads of a whole file.
        Lookups and the check before each call do not wait for them."""
        _publish(storage, [_make_record("a", "text", path="/a.md")])
        index = serving()
        index.open_now()
        query = IndexQuery(query_text="text", query_embedding=_random_embedding(0), limit=1)
        if read == "a file":
            query = IndexQuery(query_text="", filters={"source_url": "u"}, filter_only=True)
        name = "vector_search" if read == "vector_search" else "keyword_search"
        search = getattr(pg._BuildReader, name)
        monkeypatch.setattr(
            pg._BuildReader,
            name,
            lambda self, q: self.rows("SELECT pg_sleep(1)") if q is query else search(self, q),
        )
        by_id = IndexQuery(query_text="", filters={"chunk_id": "a"}, limit=1)
        by_path = IndexQuery(query_text="", filters={"path": "/a.md"}, filter_only=True)

        # All open before, because on a busy machine that alone can take longer than the reads.
        index._pool.resize(pg._POOL_SIZE)
        index._pool.wait()

        async def crowd() -> None:
            slow = [asyncio.create_task(getattr(index, name)(query)) for _ in range(12)]
            await asyncio.sleep(0.4)
            stats = index._pool.get_stats()
            assert stats["pool_size"] - stats["pool_available"] == pg._SEARCH_CONNECTIONS
            assert await asyncio.to_thread(index.unavailable_reason) is None
            assert _ids(await index.keyword_search(by_id)) == ["a"]
            assert _ids(await index.keyword_search(by_path)) == ["a"]
            assert not any(task.done() for task in slow)
            await asyncio.gather(*slow)

        asyncio.run(crowd())

    def test_a_search_of_many_reads_is_stopped(
        self, storage: StorageConfig, serving: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _publish(storage, [_make_record("a", "text")])
        monkeypatch.setattr(pg, "_SEARCH_TIMEOUT_SECS", 0.2)
        index = serving()
        search = index.snapshot()
        assert _ids(_keyword(search, "text")) == ["a"]
        time.sleep(0.3)
        with pytest.raises(IndexUnavailableError, match="took too long"):
            _keyword(search, "text")
        assert _ids(_keyword(index, "text")) == ["a"]

    @pytest.mark.parametrize("read", ["keyword_search", "vector_search"])
    def test_a_search_that_waited_too_long_for_a_connection(
        self, storage: StorageConfig, serving: Any, monkeypatch: pytest.MonkeyPatch, read: str
    ) -> None:
        """It starts no query with the connection that it then gets, for its first read (which
        build is live) as for the next ones. A lookup has no such limit."""
        _publish(storage, [_make_record("a", "text")])
        monkeypatch.setattr(pg, "_SEARCH_TIMEOUT_SECS", 0.2)
        index = serving()
        started = index.snapshot()
        query = IndexQuery(query_text="text", query_embedding=_random_embedding(0), limit=1)
        lookup = IndexQuery(query_text="", filters={"chunk_id": "a"}, limit=1)
        assert _ids(asyncio.run(started.keyword_search(lookup))) == ["a"]
        connection = index._pool.connection
        ran: list[str] = []

        @contextlib.contextmanager
        def late(*args: Any, **options: Any) -> Iterator[Any]:
            time.sleep(0.3)
            with connection(*args, **options) as conn:
                execute = conn.execute

                def recorded(text: Any, *more: Any) -> Any:
                    ran.append(str(text))
                    return execute(text, *more)

                conn.execute = recorded
                try:
                    yield conn
                finally:
                    del conn.execute

        monkeypatch.setattr(index._pool, "connection", late)
        for search in (index.snapshot(), started):
            with pytest.raises(IndexUnavailableError, match="took too long"):
                asyncio.run(getattr(search, read)(query))
        assert ran == []
        assert _ids(asyncio.run(started.keyword_search(lookup))) == ["a"]
        assert len(ran) == 1

    @pytest.mark.parametrize("query", ["SELECT private_name FROM pg_class", "SELECT 1/0"])
    def test_no_database_error_is_quoted_to_a_client(
        self, storage: StorageConfig, query: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        _publish(storage, [_make_record("old", "text")])
        index = pg.PostgresServingIndex(storage)
        try:
            with pytest.raises(IndexUnavailableError) as failed:
                index._with_connection(lambda conn: conn.execute(query.encode()))
        finally:
            index.close()
        quoted = "private_name" if "private_name" in query else "division by zero"
        assert quoted not in str(failed.value) and quoted in caplog.text

    def test_failed_cleanup_leaves_the_refresh_successful(
        self,
        storage: StorageConfig,
        database: str,
        serving: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The new build is live before the old ones are dropped."""
        monkeypatch.setattr(pg, "_DROP_WAIT_MS", 50)
        for name in ("a", "b"):
            _publish(storage, [_make_record(name, "text")])

        def builds() -> int:
            with psycopg.connect(database) as conn:
                row = conn.execute("SELECT count(*) FROM pipecat_hub.build").fetchone()
            assert row is not None
            return int(row[0])

        with psycopg.connect(database) as reader:  # a long read of the oldest build
            oldest = reader.execute("SELECT previous FROM pipecat_hub.live").fetchone()
            assert oldest is not None
            reader.execute(f"SELECT count(*) FROM pipecat_hub.chunk_{oldest[0]}")
            _publish(storage, [_make_record("c", "text")])
            assert "could not be deleted yet" in caplog.text
            assert _ids(_keyword(serving(), "text")) == ["a", "b", "c"]
            assert builds() == 3
        _publish(storage, [_make_record("d", "text")])
        assert builds() == 2

    def test_reader_without_rights(self, storage: StorageConfig, database: str) -> None:
        """A read-only user gets a reason, and the documented grants outlast a refresh."""
        _publish(storage, [_make_record("old", "text")])
        role = sql.Identifier(f"reader_{uuid.uuid4().hex[:12]}")
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'reader'").format(role))
            try:
                url = conninfo.make_conninfo(
                    database, user=role.as_string()[1:-1], password="reader"
                )
                reader = storage.model_copy(update={"database_url": SecretStr(url)})
                with pytest.raises(IndexUnavailableError, match="may not read the index"):
                    reopening.open_index_for_reading(reader)
                for grant in (
                    "GRANT USAGE ON SCHEMA pipecat_hub TO {}",
                    "GRANT SELECT ON ALL TABLES IN SCHEMA pipecat_hub TO {}",
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA pipecat_hub GRANT SELECT ON TABLES TO {}",
                ):
                    conn.execute(sql.SQL(grant).format(role))
                _publish(storage, [_make_record("new", "text")])
                index = reopening.open_index_for_reading(reader)
                try:
                    assert _ids(_keyword(index, "text")) == ["old", "new"]
                finally:
                    index.close()
            finally:
                conn.execute(sql.SQL("DROP OWNED BY {}").format(role))
                conn.execute(sql.SQL("DROP ROLE {}").format(role))

    @pytest.mark.parametrize("role", ["writer", "reader", "install"])
    def test_pgvector_is_used_only_from_a_trusted_owner(
        self, tmp_path: Path, role: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The owner of its schema can rename that, and the owner of the extension can move
        it. Then something else can stand under the name that the hub writes."""
        assert _SERVER
        end = uuid.uuid4().hex[:12]
        users = [f"{name}_{end}" for name in ("hub", "other", "admin", "indexer", "root")]
        hub, other, admin_user, indexer, root = users
        name = f"pipecat_hub_test_{end}"
        # Where the hub installs it: first in the default search path is "$user".
        schema = hub if role == "install" else "ext"
        trusted = [hub, root, admin_user, "pg_database_owner", *[indexer] * (role == "reader")]
        url = conninfo.make_conninfo(_SERVER, dbname=name)
        config = StorageConfig(
            data_dir=tmp_path,
            database_url=SecretStr(conninfo.make_conninfo(url, user=hub, password="x")),
        )

        def use() -> None:
            """What the hub does with pgvector in this role."""
            if role != "reader":
                _publish(config, [_make_record("a", "text")])
                return
            index = pg.PostgresServingIndex(config)
            try:
                assert _ids(_vector(index, 0)) == ["a"]
            finally:
                index.close()

        with psycopg.connect(_SERVER, autocommit=True) as server:
            for user in users:
                server.execute(f"CREATE ROLE {user} LOGIN PASSWORD 'x'")
            server.execute(f"ALTER ROLE {root} SUPERUSER")
            server.execute(f"CREATE DATABASE {name} OWNER {admin_user}")
            try:
                with psycopg.connect(url, autocommit=True) as conn:
                    conn.execute(f"CREATE SCHEMA {schema}")
                    if role == "install":
                        # pgvector's own rule. So the hub's user is a superuser here.
                        conn.execute(f"ALTER ROLE {hub} SUPERUSER")
                    else:
                        conn.execute(f"CREATE EXTENSION vector SCHEMA {schema}")
                    if role == "writer":
                        conn.execute(f"CREATE SCHEMA pipecat_hub AUTHORIZATION {hub}")
                    if role == "reader":
                        _publish(
                            config.model_copy(update={"database_url": SecretStr(url)}),
                            [_make_record("a", "text")],
                        )
                        conn.execute(f"ALTER SCHEMA pipecat_hub OWNER TO {indexer}")
                        conn.execute(f"GRANT USAGE ON SCHEMA pipecat_hub TO {hub}")
                        conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA pipecat_hub TO {hub}")
                    cases = itertools.product(
                        [*trusted, other], ["schema", "extension"][: 1 + (role != "install")]
                    )
                    for owner, owned in cases:
                        if role == "install":
                            conn.execute("DROP SCHEMA IF EXISTS pipecat_hub CASCADE")
                            conn.execute("DROP EXTENSION IF EXISTS vector CASCADE")
                        schema_owner, extension_owner = (
                            (owner, root) if owned == "schema" else (root, owner)
                        )
                        conn.execute(f"ALTER SCHEMA {schema} OWNER TO {schema_owner}")
                        conn.execute(f"GRANT ALL ON SCHEMA {schema} TO {hub}")
                        # There is no command for it; a user who lost superuser rights
                        # after installing pgvector is such an owner.
                        conn.execute(
                            "UPDATE pg_extension SET extowner = %s::regrole"
                            " WHERE extname = 'vector'",
                            (extension_owner,),
                        )
                        if owner != other:
                            use()
                            where = conn.execute(
                                "SELECT extnamespace::regnamespace::text FROM pg_extension"
                                " WHERE extname = 'vector'"
                            ).fetchone()
                            assert where == (schema,)
                            continue
                        caplog.clear()
                        with pytest.raises(IndexUnavailableError) as refused:
                            use()
                        assert f"the {owned}" in str(refused.value)
                        assert "docs/configuration.md" in str(refused.value)
                        assert other not in str(refused.value) and other in caplog.text
                        with pytest.raises(SystemExit) as stopped:
                            if role == "reader":
                                with cli_query._exit_when_unavailable():
                                    reopening.open_index_for_reading(config)
                            else:
                                cli._open_index_store_or_exit(
                                    HubConfig(storage=config),
                                    logging.getLogger("test"),
                                    rebuild=False,
                                )
                        assert stopped.value.code == EXIT_INDEX_UNREADY
                        if role == "install":  # before the extension's script ran there
                            assert "where it would be installed" in str(refused.value)
                            left = conn.execute(
                                "SELECT extname FROM pg_extension WHERE extname = 'vector'"
                            ).fetchall()
                            assert left == []
            finally:
                server.execute(f"DROP DATABASE {name} WITH (FORCE)")
                for user in users:
                    server.execute(f"DROP ROLE {user}")

    def test_an_install_that_ends_in_the_wrong_hands_is_undone(
        self, storage: StorageConfig, database: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The schema gets another owner between the check and the installation."""
        other = f"other_{uuid.uuid4().hex[:12]}"
        execute = psycopg.Connection.execute

        def then_give_away(conn: Any, query: Any, *args: Any, **options: Any) -> Any:
            result = execute(conn, query, *args, **options)
            if isinstance(query, sql.Composed) and "CREATE EXTENSION" in query.as_string():
                execute(conn, f"ALTER SCHEMA public OWNER TO {other}")
            return result

        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute(f"CREATE ROLE {other}")
            try:
                conn.execute("DROP EXTENSION IF EXISTS vector CASCADE")
                with monkeypatch.context() as patched:
                    patched.setattr(psycopg.Connection, "execute", then_give_away)
                    with pytest.raises(IndexUnavailableError, match="schema 'public', which holds"):
                        pg.PostgresIndexStore(storage)
                left = conn.execute("SELECT FROM pg_extension WHERE extname = 'vector'").fetchall()
                assert left == []
                # Nor does it look for another place when there is none.
                conn.execute("DROP SCHEMA IF EXISTS nowhere")
                with monkeypatch.context() as patched:
                    patched.setenv("PGOPTIONS", "-c search_path=nowhere")
                    with pytest.raises(IndexUnavailableError, match="names no schema"):
                        pg.PostgresIndexStore(storage)
                pg.PostgresIndexStore(storage).close()
            finally:
                conn.execute(f"REASSIGN OWNED BY {other} TO CURRENT_USER")
                conn.execute(f"DROP ROLE {other}")

    def test_the_hub_installs_pgvector_where_the_database_wants_it(
        self, storage: StorageConfig, database: str, serving: Any
    ) -> None:
        """In the first schema of the user's own search path, though the hub never searches it."""
        name = sql.Identifier(str(conninfo.conninfo_to_dict(database)["dbname"]))
        try:
            with psycopg.connect(database, autocommit=True) as conn:
                conn.execute("DROP EXTENSION IF EXISTS vector CASCADE")
                conn.execute("CREATE SCHEMA mine")
                conn.execute(sql.SQL("ALTER DATABASE {} SET search_path = mine").format(name))
            _publish(storage, [_make_record("a", "text")])
            assert _ids(_vector(serving(), 0)) == ["a"]
            with psycopg.connect(database) as conn:
                row = conn.execute(
                    "SELECT extnamespace::regnamespace::text FROM pg_extension"
                    " WHERE extname = 'vector'"
                ).fetchone()
            assert row == ("mine",)
        finally:
            with psycopg.connect(database, autocommit=True) as conn:
                conn.execute(sql.SQL("ALTER DATABASE {} RESET search_path").format(name))
                conn.execute("DROP EXTENSION IF EXISTS vector CASCADE")
                conn.execute("DROP SCHEMA IF EXISTS pipecat_hub, mine CASCADE")

    @pytest.mark.parametrize("schema", ["public", "Extra ext"])
    def test_other_users_objects_are_never_used(
        self, tmp_path: Path, schema: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pgvector can be in any schema, and other users can write to that one and to
        `public`. Functions, operators, types and casts that they made there, and that fit
        a query better than Postgres's own, are not used. Users with few rights do."""
        assert _SERVER
        users = {end: f"{end}_{uuid.uuid4().hex[:12]}" for end in ("writer", "reader", "other")}
        name = f"pipecat_hub_test_{uuid.uuid4().hex[:12]}"
        where = sql.Identifier(schema)
        first: dict[int, str] = {}
        execute = psycopg.Connection.execute

        def recorded(conn: Any, query: Any, *args: Any, **options: Any) -> Any:
            if conn.info.user in users.values():
                first.setdefault(id(conn), str(query))
                sessions.append(conn)  # so that no id is used twice
            return execute(conn, query, *args, **options)

        sessions: list[Any] = []

        def storage_of(user: str) -> StorageConfig:
            url = conninfo.make_conninfo(_SERVER, dbname=name, user=users[user], password="x")
            return StorageConfig(data_dir=tmp_path, database_url=SecretStr(url))

        with psycopg.connect(_SERVER, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            try:
                url = conninfo.make_conninfo(_SERVER, dbname=name)
                with psycopg.connect(url, autocommit=True) as conn:

                    def run(text: str, **names: sql.Composable) -> None:
                        conn.execute(sql.SQL(text).format(**names))

                    ends = {end: sql.Identifier(user) for end, user in users.items()}
                    for role in ends.values():
                        run("CREATE ROLE {role} LOGIN PASSWORD 'x'", role=role)
                    run("CREATE SCHEMA IF NOT EXISTS {where}", where=where)
                    run("GRANT USAGE ON SCHEMA {where} TO {writer}", where=where, **ends)
                    run("CREATE SCHEMA pipecat_hub AUTHORIZATION {writer}", **ends)
                    run("CREATE EXTENSION vector SCHEMA {where}", where=where)
                    run(
                        "GRANT CREATE, USAGE ON SCHEMA {where}, public TO {other}",
                        where=where,
                        **ends,
                    )
                    with psycopg.connect(
                        conninfo.make_conninfo(url, user=users["other"], password="x"),
                        autocommit=True,
                    ) as other:
                        for target in {"public", schema}:
                            _make_decoys(other, target, pgvector=schema)

                    monkeypatch.setattr(psycopg.Connection, "execute", recorded)
                    records = [_make_record("a", "some text"), _make_record("b", "some text")]
                    _publish(storage_of("writer"), records, {"repo:x:commit_sha": "1"})
                    store = pg.PostgresIndexStore(storage_of("writer"))
                    asyncio.run(store.delete_by_repo("pipecat-ai/pipecat"))
                    store.restore("pipecat-ai/pipecat", ["repo:x:commit_sha"], from_live=True)
                    assert _ids(_vector(store, 0)) == _ids(_vector(store, 0)) != []
                    store.publish()
                    store.close()

                    run("GRANT USAGE ON SCHEMA pipecat_hub TO {reader}", **ends)
                    run("GRANT SELECT ON ALL TABLES IN SCHEMA pipecat_hub TO {reader}", **ends)
                    if schema != "public":
                        index = pg.PostgresServingIndex(storage_of("reader"))
                        with pytest.raises(IndexUnavailableError, match="that holds pgvector"):
                            _vector(index, 0)
                        index.close()
                        run("GRANT USAGE ON SCHEMA {where} TO {reader}", where=where, **ends)
                    index = pg.PostgresServingIndex(storage_of("reader"))
                    try:
                        for filters in _FILTERS:
                            _vector(index, 0, filters=filters)
                            _keyword(index, "some.text text", filters=filters)
                        for read in _READS.values():
                            assert read(index)
                    finally:
                        index.close()
                assert len(first) >= 3
                assert set(first.values()) == {"SET search_path TO pg_catalog, pg_temp"}
            finally:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
                for user in users.values():
                    admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(user)))

    def test_limits_for_readers_do_not_stop_a_refresh(
        self, storage: StorageConfig, database: str
    ) -> None:
        """Its statements are long, and its session waits while a source is fetched."""
        _publish(storage, [_make_record("a", "text")])
        with psycopg.connect(database) as conn:
            known = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM pg_settings WHERE name LIKE '%timeout' AND context = 'user'"
                    " AND name NOT IN ('tcp_user_timeout', 'wal_sender_timeout')"
                )
            ]
        assert "statement_timeout" in known and "idle_session_timeout" in known
        limits = conninfo.make_conninfo(
            database, options=" ".join(f"-c {name}=150" for name in known)
        )
        store = pg.PostgresIndexStore(
            storage.model_copy(update={"database_url": SecretStr(limits)})
        )
        try:
            time.sleep(0.4)
            assert {store._conn.execute(f"SHOW {name}").fetchone() for name in known} == {("0",)}
            with store._conn.transaction():
                store._conn.execute("SELECT pg_sleep(0.2)")
                time.sleep(0.3)
            asyncio.run(store.upsert([_make_record("b", "text")]))
            store.publish()
        finally:
            store.close()

    def test_long_query_is_not_planned_for_long(self, storage: StorageConfig, serving: Any) -> None:
        """Choosing a join order for each word took seconds for a query of 300 words."""
        words = " ".join(f"w{i}" for i in range(300))
        _publish(storage, [_make_record("all", words), _make_record("one", "w1")])
        index = serving()
        limits = index._with_connection(
            lambda conn: conn.execute("SHOW join_collapse_limit").fetchall()
        )
        assert limits == [("1",)]
        assert _ids(_keyword(index, words)) == ["all"]

    def test_searches_take_no_shared_memory(self, storage: StorageConfig, serving: Any) -> None:
        """Parallel hash joins of a few long queries used up what the server has of it, and
        the searches of others failed."""
        _publish(storage, [_make_record("old", "text")])
        workers = serving()._with_connection(
            lambda conn: conn.execute("SHOW max_parallel_workers_per_gather").fetchone()
        )
        assert workers == ("0",)

    def test_closed_index_answers_no_more(self, storage: StorageConfig, serving: Any) -> None:
        _publish(storage, [_make_record("old", "text")])
        index = serving()
        index.open_now()
        assert index.close(1.0) is True
        assert "shutting down" in index.unavailable_reason()

    def test_export_pages(self, storage: StorageConfig) -> None:
        records = _corpus()
        _publish(storage, records)
        index = reopening.open_index_for_reading(storage)
        try:
            page = index.get_vector_page(
                offset=1, limit=2, include=["embeddings", "metadatas", "documents"]
            )
        finally:
            index.close()
        assert page["ids"] == ["c1", "c2"]
        assert page["documents"] == [records[1].content, records[2].content]
        assert page["embeddings"][0] == pytest.approx(records[1].embedding, abs=1e-6)
        assert page["metadatas"][0]["repo"] == "org/repo_1"

    def test_an_export_reads_one_build(self, storage: StorageConfig) -> None:
        """Its count and pages never mix two builds: it finishes on one, or it fails."""
        _publish(storage, [_make_record(f"old{i}", "text") for i in range(4)])
        index = reopening.open_index_for_reading(storage)
        try:

            def page(offset: int) -> list[str]:
                ids: list[str] = index.get_vector_page(offset=offset, limit=2, include=[])["ids"]
                return ids

            assert (index.vector_count(), page(0)) == (4, ["old0", "old1"])
            _publish(storage, [_make_record(f"new{i}", "text") for i in range(8)], reset=True)
            assert (index.vector_count(), page(2)) == (4, ["old2", "old3"])
            _publish(storage, [_make_record("newer", "text")])
            with pytest.raises(IndexUnavailableError, match="replaced during this call"):
                page(4)
        finally:
            index.close()

    def test_nul_and_repeated_ids(self, storage: StorageConfig) -> None:
        """Postgres text cannot hold NUL, and COPY refuses a repeated key."""
        _publish(
            storage,
            [
                _make_record("same", "first"),
                _make_record("same", "nul\0inside", metadata={"class_name": "a\0b"}),
            ],
        )
        index = reopening.open_index_for_reading(storage)
        try:
            assert _ids(_keyword(index, "inside")) == ["same"]
            assert _keyword(index, "first") == []
        finally:
            index.close()

    def test_commands_use_the_database(
        self, storage: StorageConfig, database: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`status` reads Postgres while another refresh writes, and never shows a password."""
        _publish(storage, [_make_record("old", "text")], {"last_refresh_at": "2026-12-28T00:00:00"})
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", database)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(storage.data_dir))
        writer = pg.PostgresIndexStore(storage)
        try:
            result = CliRunner().invoke(cli.main, ["status"])
        finally:
            writer.close()
        assert result.exit_code == 0, result.output
        assert '"total_records":1' in result.output
        assert pg.describe_database(database) in result.output
        password = conninfo.conninfo_to_dict(database).get("password")
        assert not password or f":{password}@" not in result.output

    @pytest.mark.parametrize(
        ("error", "code"),
        [
            (None, EXIT_INDEX_UNREADY),  # the real one, from a pool that closed
            (IndexUnavailableError("gone"), EXIT_INDEX_UNREADY),
            (RefreshInProgressError(), EXIT_REFRESH_IN_PROGRESS),
        ],
    )
    def test_command_that_loses_the_database_says_so(
        self,
        storage: StorageConfig,
        database: str,
        monkeypatch: pytest.MonkeyPatch,
        error: Exception | None,
        code: int,
    ) -> None:
        """The index opened, and the database went away before the answer."""
        _publish(storage, [_make_record("old", "text")])
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", database)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(storage.data_dir))
        dispatch = cli_query._dispatch

        def lose(tool: str, args: dict[str, Any], runtime: Any) -> str:
            if error is not None:
                raise error
            runtime.index_store._pool.close()
            return dispatch(tool, args, runtime)

        monkeypatch.setattr(cli_query, "_dispatch", lose)
        result = CliRunner().invoke(cli.main, ["status"])
        assert result.exit_code == code, result.output
        assert "Error: " in result.stderr and result.stdout == ""


# ---------------------------------------------------------------------------
# What a refresh publishes
# ---------------------------------------------------------------------------

_DOCS = "docs.pipecat.ai"
_FRAMEWORK = "pipecat-ai/pipecat"
_REPO = "org/repo"
_LIVE_SOURCES = (_DOCS, _FRAMEWORK, _REPO)


def _commit(message: str) -> tuple[str, bytes]:
    """A commit without files: its id, and git's object for it."""
    who = "a <a@example.com> 0 +0000"
    tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # the empty tree
    body = f"tree {tree}\nauthor {who}\ncommitter {who}\n\n{message}\n".encode()
    stored = b"commit %d\0" % len(body) + body
    return hashlib.sha1(stored, usedforsecurity=False).hexdigest(), zlib.compress(stored)


_COMMITS = {"old": _commit("old"), "new": _commit("new")}
_OLD, _NEW = (sha for sha, _ in _COMMITS.values())
_VERSIONS = {_OLD: "1.0.0", _NEW: "2.0.0"}
_MAP_KEY = "deprecation_map_commit_sha"
_EMPTY = "nothing to index"  # what `published` says of a source that is complete without records


class _Case(NamedTuple):
    """What happens to a source in a refresh, and what the index then has of it.

    ``live``: whether the live index has it, at the old commit.
    ``result``: "unchanged" finds the old commit, the others a new one. "fetch",
    "checkout" and "ingest" are what fails; "empty" has nothing to index.
    ``policy``: what the settings say of it. A tag is in each local clone, except "tag
    that is nowhere", and except in "old tag, no clone".
    """

    live: bool
    result: str
    policy: str
    plain: str | None
    reset: str | None

    @property
    def repo(self) -> str:
        return "org/" + re.sub(r"\W+", "-", f"{'live' if self.live else 'new'} {self[1]} {self[2]}")


_CASES = [
    _Case(*row)
    for row in (
        (True, "unchanged", "", _OLD, _OLD),
        (True, "updated", "", _NEW, _NEW),
        (True, "fetch", "", _OLD, None),
        (True, "checkout", "", _OLD, None),
        (True, "ingest", "", _OLD, None),
        (True, "empty", "", _EMPTY, _EMPTY),
        (False, "updated", "", _NEW, _NEW),
        (False, "fetch", "", None, None),
        (False, "checkout", "", None, None),
        (False, "ingest", "", None, None),
        (False, "empty", "", _EMPTY, _EMPTY),
        (True, "fetch", "excluded", None, None),
        (True, "updated", "excluded", None, None),
        *(
            (True, result, policy, plain, reset)
            for policy in ("old commit", "old tag")
            for result, plain, reset in (
                ("unchanged", None, None),
                ("updated", _NEW, _NEW),
                ("fetch", None, None),
                ("checkout", None, None),
                ("ingest", None, None),
                ("empty", _EMPTY, _EMPTY),
            )
        ),
        *(
            (live, result, policy, _OLD if live else None, None)
            for policy in ("new commit", "new tag")
            for live, result in ((True, "updated"), (True, "fetch"), (False, "updated"))
        ),
        (True, "fetch", "old tag, no clone", None, None),
        (True, "fetch", "tag that is nowhere", None, None),
        (True, "updated", "tag that is nowhere", None, None),
    )
]
# Not in the settings of this run, but perhaps in those of another one.
_UNCONFIGURED = [
    _Case(True, "fetch", "not configured", _OLD, None),
    _Case(True, "fetch", "not configured, old commit", None, None),
]
_DOCS_CASES = [
    _Case(True, "unchanged", "", _OLD, _OLD),
    _Case(True, "updated", "", _NEW, _NEW),
    _Case(True, "fetch", "", _OLD, None),
    _Case(True, "ingest", "", _OLD, None),
    # Unlike a repo: an error page can look like docs without a page.
    _Case(True, "empty", "", _OLD, None),
    _Case(False, "empty", "", None, None),
]


class _World:
    """A `refresh` through the command line, with its network and its failures made up.

    Every source has three records at a revision, and their text names it. One of them has
    the same id at each revision.
    """

    def __init__(self, storage: StorageConfig, patch: pytest.MonkeyPatch, admin: Any) -> None:
        self.storage = storage
        self.patch = patch
        #: A connection of its own, to look at the tables.
        self.admin = admin
        #: The revision at which each source can be fetched. The others cannot.
        self.online: dict[str, str] = {}
        #: How the ingest of a source fails: "checkout", "ingest" or "empty".
        self.failing: dict[str, str] = {}
        #: After how many writes the database goes away.
        self.lose_after: int | None = None
        #: How many uses of the database followed.
        self.refused = 0
        self.writes: list[str] = []
        #: The sources that the next refresh ingests even if they are unchanged, as
        #: `published` found them.
        self.retried: set[str] = set()
        world = self
        slugs: dict[str, str] = {}

        async def fetch_docs(self: DocsCrawler) -> str:
            return world._fetch(_DOCS)

        crawl = DocsCrawler.ingest

        async def ingest_docs(self: DocsCrawler, prefetched_text: str) -> IngestResult:
            if world.failing.get(_DOCS) == "empty":
                return await crawl(self, "<html><h1>Sorry, try again later</h1></html>")
            return await world._ingest(_DOCS, prefetched_text, self._writer)

        def clone(self: GitHubRepoIngester, slug: str, *_: Any, **__: Any) -> CloneResult:
            sha = world._fetch(slug)
            path = world.clone_of(slug)
            slugs[path.name] = slug
            if not path.exists():
                world._make_clone(path)
            if slug == _FRAMEWORK:
                registry = path / REGISTRY_RELATIVE_PATH
                registry.parent.mkdir(parents=True, exist_ok=True)
                registry.write_text(
                    '{"deprecations": [{"subject": "In%s", "module": "pipecat.x", "kind": "class",'
                    ' "deprecated_in": "0.0.1", "message": "x"}]}'
                    % _VERSIONS[sha].replace(".", "_")
                )
            return CloneResult(path, sha, None)

        def checkout(self: GitHubRepoIngester, path: Path, sha: str) -> None:
            if world.failing.get(slugs[path.name]) == "checkout":
                raise OSError("no checkout")

        async def ingest(self: Any, repos: Any = None, prefetched: Any = None, **_: Any) -> Any:
            return await world._ingest(repos[0], prefetched[repos[0]][1], self._writer)

        async def ingest_source(self: SourceIngester, **_: Any) -> IngestResult:
            return IngestResult(source="")

        patch.setattr(DocsCrawler, "fetch_llms_txt", fetch_docs)
        patch.setattr(DocsCrawler, "ingest", ingest_docs)
        patch.setattr(GitHubRepoIngester, "clone_or_fetch", clone)
        patch.setattr(GitHubRepoIngester, "checkout_commit", checkout)
        patch.setattr(GitHubRepoIngester, "ingest", ingest)
        patch.setattr(SourceIngester, "ingest", ingest_source)
        patch.setattr(
            pipecat_versions,
            "describe_framework_checkout",
            lambda path, commit, *_: pipecat_versions.FrameworkVersion(_VERSIONS[commit], 0),
        )
        patch.setattr(EmbeddingService, "ensure_model", lambda self: None)
        patch.setattr(EmbeddingService, "embed_records", lambda self, records: records)
        for name in (
            "_upsert",
            "delete_by_repo",
            "delete_by_content_type",
            "set_metadata_batch",
            "restore",
        ):
            self._watch(name)
        using = pg.PostgresIndexStore._using

        def counted(store: Any) -> Any:
            world.refused += store._conn.closed
            return using(store)

        patch.setattr(pg.PostgresIndexStore, "_using", counted)
        for key, value in {
            "PIPECAT_HUB_DATABASE_URL": storage.database_url.get_secret_value(),  # type: ignore[union-attr]
            "PIPECAT_HUB_DATA_DIR": str(storage.data_dir),
            "PIPECAT_HUB_MIN_FREE_GB": "0",
            "PIPECAT_HUB_RERANKER_ENABLED": "0",
        }.items():
            patch.setenv(key, value)

    def _watch(self, name: str) -> None:
        """Count each call of this write, and end the session after the chosen one."""
        write = getattr(pg.PostgresIndexStore, name)

        def after(store: Any) -> None:
            self.writes.append(name)
            if len(self.writes) == self.lose_after:
                store._conn.close()

        def watched(store: Any, *args: Any, **options: Any) -> Any:
            result = write(store, *args, **options)
            if not asyncio.iscoroutine(result):
                after(store)
                return result

            async def wait() -> Any:
                found = await result
                after(store)
                return found

            return wait()

        self.patch.setattr(pg.PostgresIndexStore, name, watched)

    def clone_of(self, slug: str) -> Path:
        return self.storage.data_dir / "repos" / slug.replace("/", "_")

    @staticmethod
    def _make_clone(path: Path) -> None:
        """A git repository with both commits, each with a tag."""
        for folder in ("objects", "refs/tags"):
            (path / ".git" / folder).mkdir(parents=True)
        (path / ".git/HEAD").write_text("ref: refs/heads/main\n")
        for name, (sha, stored) in _COMMITS.items():
            (path / f".git/refs/tags/v-{name}").write_text(sha + "\n")
            (path / f".git/objects/{sha[:2]}").mkdir()
            (path / f".git/objects/{sha[:2]}/{sha[2:]}").write_bytes(stored)

    def _fetch(self, source: str) -> str:
        if source not in self.online:
            raise OSError("offline")
        return self.online[source]

    async def _ingest(self, source: str, revision: str, writer: Any) -> IngestResult:
        failure = self.failing.get(source)
        records = [] if failure == "empty" else self.records(source, revision)
        await writer.upsert(records[:1])
        if failure == "ingest":
            return IngestResult(source=source, records_upserted=1, errors=["it broke"])
        await writer.upsert(records[1:])
        return IngestResult(source=source, records_upserted=len(records))

    @staticmethod
    def records(source: str, revision: str) -> list[ChunkedRecord]:
        return [
            _make_record(
                f"{source}#{'same' if i == 0 else revision[:7] + str(i)}",
                f"{revision} text {i}",
                content_type="doc" if source == _DOCS or i == 1 else "code",
                repo=None if source == _DOCS else source,
                embedding=_random_embedding(i),
                # One that all sources and revisions share, one of this revision, and none.
                metadata={"readme_content": ("shared", f"{source} {revision}", None)[i]},
            )
            for i in range(3)
        ]

    def refresh(self, *options: str) -> Any:
        self.writes, self.refused = [], 0
        return CliRunner().invoke(
            cli.main, ["refresh", "--framework-version", "head", *options], catch_exceptions=False
        )

    def configure(self, *repos: str, excluded: str = "", refs: str = "") -> None:
        self.patch.setenv("PIPECAT_HUB_EXTRA_REPOS", ",".join(repos))
        self.patch.setenv("PIPECAT_HUB_TAINTED_REPOS", excluded)
        self.patch.setenv("PIPECAT_HUB_TAINTED_REFS", refs)

    def start(self, *sources: str) -> None:
        """Publish *sources* at the old commit, and nothing else."""
        self.admin.execute("DROP SCHEMA IF EXISTS pipecat_hub CASCADE")
        sources = sources or _LIVE_SOURCES
        self.configure(*(s for s in sources if s not in (_DOCS, _FRAMEWORK)))
        self.online, self.failing = dict.fromkeys(sources, _OLD), {}
        assert self.refresh().exit_code == 0
        assert self.published() == self.online

    def arrange(self, cases: Mapping[str, _Case]) -> None:
        """Make the next refresh meet these cases."""
        refs = {"old commit": _OLD[:12], "new commit": _NEW, "new tag": "v-new"}
        refs |= {"old tag": "v-old", "old tag, no clone": "v-old", "tag that is nowhere": "v-gone"}
        refs["not configured, old commit"] = _OLD
        self.configure(
            *(s for s, case in cases.items() if s != _DOCS and "not configured" not in case.policy),
            excluded=",".join(s for s, case in cases.items() if case.policy == "excluded"),
            refs=",".join(
                f"{s}@{refs[case.policy]}" for s, case in cases.items() if case.policy in refs
            ),
        )
        self.online = {
            source: _OLD if case.result == "unchanged" else _NEW
            for source, case in cases.items()
            if case.result != "fetch"
        }
        self.failing = {source: case.result for source, case in cases.items()}
        for source, case in cases.items():
            if source == _DOCS:
                continue
            clone = self.clone_of(source)
            if case.policy == "old tag, no clone":
                shutil.rmtree(clone, ignore_errors=True)
            elif not clone.exists():
                self._make_clone(clone)

    def live(self) -> int:
        row = self.admin.execute("SELECT build FROM pipecat_hub.live").fetchone()
        return int(row[0])

    def builds(self) -> set[int]:
        """The builds that are on disk, each with its tables and its row."""
        tables = self.admin.execute(
            "SELECT split_part(tablename, '_', 2)::bigint, count(*) FROM pg_tables"
            " WHERE schemaname = 'pipecat_hub' AND tablename ~ '_[0-9]+$' GROUP BY 1"
        ).fetchall()
        rows = self.admin.execute("SELECT id FROM pipecat_hub.build").fetchall()
        assert {count for _, count in tables} == {4}
        assert {build for build, _ in tables} == {build for (build,) in rows}
        return {build for build, _ in tables}

    def rewind(self, build: int) -> None:
        """Make an older build live again. It is kept, because it is always the one before."""
        self.admin.execute("UPDATE pipecat_hub.live SET build = %s, previous = NULL", (build,))

    def dump(self) -> tuple[list[Any], dict[str, str]]:
        """All that the live build holds: records, vectors and words, and the metadata
        except the times and counts of the refresh."""
        build = self.live()
        records = self.admin.execute(
            "SELECT id, coalesce(c.repo, %s), c.content, c.chunk_id, c.content_type,"
            " c.metadata_json, v.embedding::text,"
            f" (SELECT array_agg(p.term ORDER BY p.term) FROM pipecat_hub.post_{build} p"
            " WHERE p.id = c.id)"
            f" FROM pipecat_hub.chunk_{build} c FULL JOIN pipecat_hub.vec_{build} v USING (id)"
            " ORDER BY id",
            (_DOCS,),
        ).fetchall()
        orphans = self.admin.execute(
            f"SELECT count(*) FROM pipecat_hub.post_{build}"
            f" WHERE id NOT IN (SELECT id FROM pipecat_hub.chunk_{build})"
        ).fetchone()
        assert orphans == (0,) and all(None not in record for record in records)
        readmes = _stored_readmes(self.admin, build)
        keys = dict(
            self.admin.execute(f"SELECT id, readme_id FROM pipecat_hub.chunk_{build}").fetchall()
        )
        records = [(*r, None if keys[r[0]] is None else readmes[keys[r[0]]]) for r in records]
        metadata = dict(
            self.admin.execute(
                "SELECT key, value FROM pipecat_hub.metadata WHERE build = %s"
                " AND NOT starts_with(key, 'last_refresh_')",
                (build,),
            ).fetchall()
        )
        return records, metadata

    def published(self) -> dict[str, str]:
        """Each source in the live build with its revision.

        Fails unless each is whole, of one revision, and has the marker of that one, and
        unless nothing else is there: no other marker or record, and nothing about a
        framework that is not there.
        """
        records, metadata = self.dump()
        assert _readme_violations(self.admin, self.live(), published=True) == []
        types = Counter(record[4] for record in records)
        assert json.loads(metadata["content_type_counts"]) == types
        markers = {key: value for key, value in metadata.items() if key.startswith("repo:")}
        self.retried = {_DOCS} if "docs:reingest" in metadata else set()
        for key in [key for key in markers if key.endswith(":vector_empty")]:
            del markers[key]
            self.retried.add(key.split(":")[1])
        found: dict[str, str] = {}
        for source in {record[1] for record in records}:
            contents = [record[2] for record in records if record[1] == source]
            revision = contents[0].split()[0]
            assert sorted(contents) == [r.content for r in self.records(source, revision)]
            assert {r[2]: r[-1] for r in records if r[1] == source} == {
                r.content: r.metadata["readme_content"] for r in self.records(source, revision)
            }
            found[source] = revision
            if source != _DOCS:
                assert markers.pop(f"repo:{source}:commit_sha") == revision
            if source == _FRAMEWORK:
                label = markers.pop(f"repo:{source}:pipecat_version")
                assert label == f"{_VERSIONS[revision]}+0"
        docs = found.get(_DOCS)
        assert metadata.get("docs:content_hash") == (
            docs and hashlib.sha256(docs.encode()).hexdigest()
        )
        if _FRAMEWORK not in found and f"repo:{_FRAMEWORK}:commit_sha" in markers:
            label = markers.pop(f"repo:{_FRAMEWORK}:pipecat_version")  # complete, but empty
            assert label == f"{_VERSIONS[_NEW]}+0"
        for key, value in markers.items():
            assert key.endswith(":commit_sha") and value == _NEW, key
            found[key.split(":")[1]] = _EMPTY
        about = {
            key: metadata[key] for key in metadata if "framework" in key or "deprecation" in key
        }
        if _FRAMEWORK in found:
            revision = _NEW if found[_FRAMEWORK] == _EMPTY else found[_FRAMEWORK]
            assert about == {
                "framework_version": "head",
                "indexed_framework_version": _VERSIONS[revision],
                "indexed_framework_commits_ahead": "0",
                "deprecation_map_commit_sha": revision,
            }
            path = self.storage.deprecation_map_for(lambda: metadata)
            assert DeprecationMap.load(path).pipecat_commit_sha == revision
        else:
            assert about == {}
        assert self.retried <= found.keys()
        return found


@needs_server
class TestWhatARefreshPublishes:
    """Each source is complete at the revision that its marker names, or as it was in the
    live build because this run failed to complete it, or absent. Nothing that the settings
    exclude is there."""

    @pytest.fixture
    def world(self, storage: StorageConfig, database: str, monkeypatch: Any) -> Iterator[_World]:
        with psycopg.connect(database, autocommit=True) as admin:
            yield _World(storage, monkeypatch, admin)

    def test_every_repo(self, world: _World, caplog: pytest.LogCaptureFixture) -> None:
        cases = {case.repo: case for case in (*_CASES, *_UNCONFIGURED)}
        world.start(_DOCS, *(repo for repo, case in cases.items() if case.live))
        start = world.live()
        world.arrange(cases)
        world.online[_DOCS] = _OLD
        for option in (None, "--force", "--prune", "--reset-index"):
            world.rewind(start)
            caplog.clear()
            result = world.refresh(*[option] if option else [])
            assert result.exit_code == 0, result.output
            published = world.published()
            assert published.pop(_DOCS) == _OLD and published.keys() <= cases.keys()
            for repo, case in cases.items():
                expected = case.reset if option == "--reset-index" else case.plain
                if option == "--prune" and case in _UNCONFIGURED:
                    expected = None
                assert published.get(repo) == expected, (option, case)
                if case.result in ("fetch", "checkout", "ingest") and not case.policy:
                    assert re.search(rf"^{repo} +error ", result.output, re.M), (option, case)
                if case.live and case.plain is None and option in (None, "--force"):
                    # Never without a word about the reason.
                    about = [message for message in caplog.messages if repo in message]
                    assert re.search("taint", "".join(about), re.I), (option, case)

    @pytest.mark.parametrize("reset", [False, True])
    def test_the_docs_and_the_framework(self, world: _World, reset: bool) -> None:
        """Each case of the framework, with one of the docs."""

        def live(pair: tuple[_Case, _Case]) -> tuple[bool, bool]:
            return pair[0].live, pair[1].live

        pairs = sorted(zip(itertools.cycle(_DOCS_CASES), _CASES, strict=False), key=live)
        assert {docs for docs, _ in pairs} == set(_DOCS_CASES)
        for sources, group in itertools.groupby(pairs, key=live):
            world.start(_REPO, *itertools.compress((_DOCS, _FRAMEWORK), sources))
            start = world.live()
            for docs, framework in group:
                world.rewind(start)
                cases = {_DOCS: docs, _FRAMEWORK: framework, _REPO: _CASES[1]}
                world.arrange(cases)
                result = world.refresh(*["--reset-index"] * reset)
                assert result.exit_code == 0
                if docs.result in ("fetch", "ingest", "empty"):
                    assert re.search(rf"^{_DOCS} +error ", result.output, re.M), result.output
                expected = {s: case.reset if reset else case.plain for s, case in cases.items()}
                assert world.published() == {s: at for s, at in expected.items() if at}, cases

    def test_a_forced_ingest_that_fails_is_tried_again(self, world: _World) -> None:
        """By a plain refresh, although the sources are at the revision that is indexed."""
        world.start()
        world.failing = dict.fromkeys(_LIVE_SOURCES, "ingest")
        for options, retried in ((["--force"], set(_LIVE_SOURCES)), ([], set(_LIVE_SOURCES))):
            assert world.refresh(*options).exit_code == 0
            assert world.published() == world.online
            assert world.retried == retried
        world.failing = {}
        for status in ("updated", "skipped"):
            result = world.refresh()
            assert world.published() == world.online and not world.retried
            for source in _LIVE_SOURCES:
                assert re.search(rf"^{source} +{status} ", result.output, re.M), result.output

    @pytest.mark.parametrize("options", [(), ("--reset-index",)])
    def test_after_a_stop_anywhere(
        self, world: _World, options: tuple[str, ...], caplog: pytest.LogCaptureFixture
    ) -> None:
        """A refresh loses the database after each of its writes in turn. It ends at once,
        and the next one publishes what it would have published without it."""
        chosen = [
            case
            for case in (*_CASES, *_UNCONFIGURED)
            if (case.live, case.result, case.policy)
            in {
                (True, "ingest", ""),
                (True, "fetch", "new commit"),  # indexed by the run that stops
                (True, "fetch", "excluded"),
                (False, "updated", ""),
                (True, "fetch", "not configured"),
            }
        ]
        assert len(chosen) == 5
        cases = {_DOCS: _DOCS_CASES[2], _FRAMEWORK: _CASES[2]} | {c.repo: c for c in chosen}
        world.start(*(source for source, case in cases.items() if case.live))
        start, before = world.live(), world.dump()
        world.arrange(cases)
        expected = {}
        for then in ("--prune", "--reset-index"):
            world.rewind(start)
            assert world.refresh(then).exit_code == 0
            expected[then] = world.dump()
        assert before != expected["--prune"] != expected["--reset-index"]
        gone, broken = chosen[0].repo, chosen[1].repo
        for writes in itertools.count(1):
            world.rewind(start)
            world.configure(*(c.repo for c in chosen if c.repo != gone), excluded=gone)
            world.online = dict.fromkeys(cases, _NEW)
            world.failing = {broken: "ingest"}
            world.lose_after = writes
            caplog.clear()
            stopped = world.refresh(*options)
            world.lose_after = None
            if stopped.exit_code == 0:
                break
            assert stopped.exit_code == EXIT_INDEX_UNREADY, stopped.output
            assert "The live index is unchanged" in caplog.text
            assert "file a bug report" not in caplog.text
            assert world.refused == 1, "it went on"
            assert (world.live(), world.dump()) == (start, before)

            world.arrange(cases)
            then = ("--prune", "--reset-index")[writes % 2]
            result = world.refresh(then)
            assert result.exit_code == 0, result.output
            assert world.dump() == expected[then], (writes, world.writes)
        assert "restore" in world.writes and writes > 30

    @pytest.mark.parametrize("reset", [False, True])
    def test_what_a_refresh_starts_from(self, world: _World, reset: bool) -> None:
        """A copy of the live build, or nothing, and never what another run left."""
        world.start()
        before = world.dump()
        for left_by in (False, True):  # a run with --reset-index
            left = pg.PostgresIndexStore(world.storage, reset=left_by)
            left.set_metadata("left", "1")
            asyncio.run(left.upsert(world.records("org/left", _NEW)))
            left.close()
            store = pg.PostgresIndexStore(world.storage, reset=reset)
            live = world.live()
            world.rewind(store._reader.build)
            assert world.dump() == (([], {}) if reset else before)
            world.rewind(live)
            store.close()
            builds = world.admin.execute(
                "SELECT id FROM pipecat_hub.build ORDER BY created_at"
            ).fetchall()
            assert builds == [(live,), (store._reader.build,)]

    @pytest.mark.parametrize("lost", ["before", "commit undone", "commit done"])
    def test_the_database_is_lost_while_the_new_index_goes_live(
        self, world: _World, lost: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The error is true whatever the server made of the last transaction."""
        world.start(_REPO)
        before = world.dump()
        world.online = {_REPO: _NEW}
        going_live = pg.PostgresIndexStore._going_live
        commit = psycopg.Transaction._commit_gen
        switching = False

        @contextlib.contextmanager
        def watched(store: Any) -> Iterator[Any]:
            nonlocal switching
            switching = True
            with going_live(store) as conn:
                yield conn
                if lost == "before":
                    store._conn.close()
                    conn.execute("SELECT 1")

        def lose(self: Any) -> Any:
            if switching and self._outer_transaction:
                if lost == "commit done":
                    yield from commit(self)
                self._conn.close()
                raise psycopg.OperationalError("gone")
            yield from commit(self)

        with world.patch.context() as patched:
            patched.setattr(pg.PostgresIndexStore, "_going_live", watched)
            patched.setattr(psycopg.Transaction, "_commit_gen", lose)
            result = world.refresh("--prune")
        assert result.exit_code == EXIT_INDEX_UNREADY, result.output
        unsure = "Either the index from before is still live, or"
        assert ("The live index is unchanged" in caplog.text) is (lost == "before")
        assert (unsure in caplog.text) is (lost != "before")
        if lost != "commit done":
            assert world.dump() == before
        else:
            assert world.published() == {_REPO: _NEW}
        world.configure("org/other")
        world.online = {"org/other": _NEW}
        assert world.refresh("--prune").exit_code == 0
        assert world.published() == {"org/other": _NEW}

    @pytest.mark.parametrize("docs_work", [False, True])
    @pytest.mark.parametrize("had_docs", [False, True])
    @pytest.mark.parametrize("reset", [False, True])
    @pytest.mark.parametrize("why", ["empty", "pruned", "excluded", "fetch", "ingest"])
    def test_an_empty_index(
        self,
        world: _World,
        caplog: pytest.LogCaptureFixture,
        why: str,
        reset: bool,
        had_docs: bool,
        docs_work: bool,
    ) -> None:
        """It goes live like any other, and searches then say that there is no index. A
        live one of the same format stays only after a reset, if the new one lacks what this run
        failed to index."""

        def expected(before: dict[str, str], reset: bool) -> tuple[dict[str, str], bool]:
            """What is live after a refresh, and whether that is the build from before."""
            kept = {} if reset else before
            docs = _NEW if docs_work else kept.get(_DOCS)
            repo = {"empty": _EMPTY, "fetch": kept.get(_REPO), "ingest": kept.get(_REPO)}.get(why)
            after = {source: at for source, at in ((_DOCS, docs), (_REPO, repo)) if at}
            failed = [_DOCS] * (not docs_work) + [_REPO] * (why in ("fetch", "ingest"))
            stays = not set(after.values()) - {_EMPTY} and any(s in before for s in failed)
            return (before, True) if stays else (after, False)

        world.start(_REPO, *[_DOCS] * had_docs)
        assert world.refresh().exit_code == 0  # so that there is a build before the live one
        published = world.published()
        world.online = {_DOCS: _NEW} if docs_work else {}
        if why in ("empty", "ingest"):
            world.online[_REPO] = _NEW
        world.failing = {_REPO: why}
        world.configure(*[_REPO] * (why != "pruned"), excluded=_REPO * (why == "excluded"))
        world.patch.setattr(cli, "_prewarm_models", lambda *_, **__: None)
        for again in (False, True):
            builds, live = world.builds(), world.live()
            published, stays = expected(published, reset and not again)
            options = ["--prune"] * (why == "pruned") + ["--reset-index"] * (reset and not again)
            result = world.refresh(*options)
            assert result.exit_code == 0, result.output
            assert (world.live() == live) is stays
            assert world.builds() == (builds if stays else {live, world.live()})
            assert world.published() == published
            # As with the files, a repo without records is tried again each time.
            assert not re.search(rf"^{_REPO} +skipped ", result.output, re.M)
            self._assert_read(world, caplog, searchable=bool(set(published.values()) - {_EMPTY}))
        world.configure("org/other")
        world.online = {"org/other": _NEW, _DOCS: _NEW}
        assert world.refresh("--prune").exit_code == 0
        assert world.published() == {"org/other": _NEW, _DOCS: _NEW}
        self._assert_read(world, caplog, searchable=True)

    @staticmethod
    def _assert_read(world: _World, caplog: pytest.LogCaptureFixture, *, searchable: bool) -> None:
        """Every way to read the index finds one, or says that there is none."""
        index = pg.PostgresServingIndex(world.storage)
        try:
            reason = index.unavailable_reason()
            assert reason is None if searchable else "holds no index yet" in (reason or "")
        finally:
            index.close()
        served: list[bool] = []
        world.patch.setattr(
            "pipecat_context_hub.server.transport.serve_stdio",
            lambda *_, **__: served.append(True),
        )
        closed: list[bool] = []
        close = pg.PostgresServingIndex.close

        def recorded(self: pg.PostgresServingIndex, wait_secs: float = 0.0) -> bool:
            closed.append(True)
            return close(self, wait_secs)

        world.patch.setattr(pg.PostgresServingIndex, "close", recorded)
        for command in ("status", "serve"):
            caplog.clear()
            closed.clear()
            result = CliRunner().invoke(cli.main, [command], catch_exceptions=False)
            # The pool of one left open stops its threads when it is garbage collected. In a
            # thread of another pool that blocks it for 5 seconds a thread.
            assert closed, command
            assert result.exit_code == (0 if searchable else EXIT_INDEX_UNREADY), result.output
            said = result.stderr + caplog.text  # `serve` logs it
            assert ("holds no index yet" in said) is not searchable
        world.patch.setattr(pg.PostgresServingIndex, "close", close)
        assert served == [True] * searchable

    @pytest.mark.parametrize("reset", [False, True])
    def test_a_pinned_framework_is_fetched_once(self, world: _World, reset: bool) -> None:
        """A reset leaves the clones alone, so a second fetch could only fail."""
        world.start()
        world.online = dict.fromkeys(_LIVE_SOURCES, _NEW)
        clone = GitHubRepoIngester.clone_or_fetch
        fetched: list[str] = []

        def once(self: GitHubRepoIngester, slug: str, *args: Any, **options: Any) -> CloneResult:
            fetched.append(slug)
            if fetched.count(slug) > 1:
                raise OSError("offline")
            return clone(self, slug, *args, **options)

        world.patch.setattr(GitHubRepoIngester, "clone_or_fetch", once)
        result = world.refresh("--framework-version", "v2.0.0", *["--reset-index"] * reset)
        assert result.exit_code == 0, result.output
        assert {record[1] for record in world.dump()[0]} == set(_LIVE_SOURCES)
        assert fetched.count(_FRAMEWORK) == 1

    def test_a_reset_that_fails_keeps_only_what_is_wanted(self, world: _World) -> None:
        """The live index stays for the sake of a source that failed, not for one that is
        excluded or no longer configured by now, or that has no records there."""
        for policy, stays in {
            "": True,
            "new commit": True,
            "excluded": False,
            "old commit": False,
            "old tag": False,
            "tag that is nowhere": False,
            "not configured": False,
        }.items():
            world.start(_REPO)
            live = world.live()
            world.arrange({_REPO: _Case(True, "fetch", policy, None, None)})
            assert world.refresh("--reset-index").exit_code == 0
            assert (world.live() == live) is stays, policy
            assert world.published() == ({_REPO: _OLD} if stays else {}), policy
        world.start(_REPO, "org/hollow")
        world.online, world.failing = dict.fromkeys((_REPO, "org/hollow"), _NEW), {}
        world.failing = {"org/hollow": "empty"}
        assert world.refresh().exit_code == 0
        world.online, world.failing = {_REPO: _NEW}, {_REPO: "empty"}
        assert world.refresh("--reset-index").exit_code == 0
        assert world.published() == {_REPO: _EMPTY}

    @pytest.mark.parametrize("reset", [False, True])
    @pytest.mark.parametrize("why", ["fetch", "ingest"])
    def test_a_source_that_fails_on_the_first_refresh_of_format_4(
        self, world: _World, why: str, reset: bool
    ) -> None:
        """Nothing is taken from a build of format 3, so the source is missing."""
        world.start(_REPO, _DOCS)
        old = world.live()
        _make_format_3(world.admin, old)
        world.online = {_DOCS: _NEW} | ({_REPO: _NEW} if why == "ingest" else {})
        world.failing = {_REPO: why}
        result = world.refresh(*["--reset-index"] * reset)
        assert result.exit_code == 0, result.output
        assert world.live() != old
        assert world.published() == {_DOCS: _NEW}

    @pytest.mark.parametrize("format_3", [False, True])
    def test_a_repo_that_is_not_configured_never_goes_without_a_word(
        self, world: _World, format_3: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        """It stays without `--prune`, but nothing can be copied from a build of format 3."""
        other = "someone/else"
        world.start(_REPO, other, _DOCS)
        if format_3:
            _make_format_3(world.admin, world.live())
        world.configure(_REPO)
        world.online = dict.fromkeys((_REPO, _DOCS), _NEW)
        caplog.clear()
        assert world.refresh().exit_code == 0
        assert world.published() == world.online | ({} if format_3 else {other: _OLD})
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        about_format = [text for text in warnings if "in the format of another version" in text]
        assert len(about_format) == format_3
        assert all("not configured in this run will be missing" in text for text in about_format)
        assert any(other in text for text in warnings) != format_3

    @pytest.mark.parametrize("reset", [False, True])
    @pytest.mark.parametrize("why", ["fetch", "ingest", "empty", "excluded"])
    def test_an_empty_build_never_replaces_format_3(
        self, world: _World, why: str, reset: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        """*why*: what becomes of the repo. The docs cannot be fetched in any case."""
        world.start(_REPO, _DOCS)
        old = world.live()
        _make_format_3(world.admin, old)

        def held() -> list[Any]:
            return [
                world.admin.execute(f"SELECT * FROM pipecat_hub.{t}_{old} ORDER BY 1, 2").fetchall()
                for t in ("chunk", "vec", "post")
            ]

        before = held()
        world.online = {} if why == "fetch" else {_REPO: _NEW}
        world.failing = {_REPO: why}
        if why == "excluded":
            world.configure(_REPO, excluded=_REPO)
        result = world.refresh(*["--reset-index"] * reset)
        assert result.exit_code == 0, result.output
        # docs/configuration.md, "Upgrading", quotes this one.
        assert "The new index has no records, so the live one was not replaced" in caplog.text
        assert "Servers of that version still answer from it" in caplog.text
        assert world.live() == old and held() == before
        assert _builds_with_tables(world.admin) == {old}
        assert world.admin.execute("SELECT id FROM pipecat_hub.build").fetchall() == [(old,)]

        world.configure(_REPO)
        world.online, world.failing = dict.fromkeys((_REPO, _DOCS), _NEW), {}
        assert world.refresh().exit_code == 0
        assert world.published() == world.online

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("check_deprecation", {"symbol": "In1_0_0"}),
            ("get_hub_status", {}),
            ("search_docs", {"query": "text + text"}),
            ("search_examples", {"query": "text"}),
        ],
    )
    def test_a_served_call_answers_from_one_build(
        self, world: _World, tool: str, arguments: dict[str, Any]
    ) -> None:
        """Before each of a call's reads in turn, a refresh publishes another build and a
        second call reads that one. Neither call mixes the two."""
        world.start()
        world.patch.setattr(EmbeddingService, "embed_query", lambda *_: _random_embedding(0))
        world.patch.setattr(cli, "_prewarm_models", lambda *_, **__: None)
        checked: list[int] = []

        def check(server: Any, *_: Any, **__: Any) -> None:
            def call() -> str:
                handler = server.get_request_handler("tools/call").handler
                parameters = types.CallToolRequestParams(name=tool, arguments=arguments)
                result = asyncio.run(handler(None, parameters))
                assert not result.is_error, result.content[0].text
                answer = json.loads(result.content[0].text)
                answer.pop("index_staleness", None)
                return json.dumps(answer, sort_keys=True)

            def apart(work: Callable[[], Any]) -> Any:
                with ThreadPoolExecutor(1) as thread:
                    return thread.submit(contextvars.Context().run, work).result()

            run = pg.PostgresServingIndex._run
            revisions = itertools.cycle([_NEW, _OLD])
            for position in itertools.count(1):
                before = apart(call)
                reads = 0
                meanwhile: list[str] = []

                def overtaken(self: Any, *query: Any) -> Any:
                    nonlocal reads
                    reads += 1
                    if reads == position:
                        world.online = dict.fromkeys(_LIVE_SOURCES, next(revisions))
                        assert apart(world.refresh).exit_code == 0
                        meanwhile.append(apart(call))
                    return run(self, *query)

                with world.patch.context() as patched:
                    patched.setattr(pg.PostgresServingIndex, "_run", overtaken)
                    answer = apart(call)
                if not meanwhile:
                    break
                assert meanwhile[0] == apart(call) != before
                assert answer == before, position
                checked.append(position)

        world.patch.setattr("pipecat_context_hub.server.transport.serve_stdio", check)
        result = CliRunner().invoke(cli.main, ["serve"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert checked

    def test_a_deprecation_map_goes_live_with_its_index(self, world: _World) -> None:
        """A refresh that stops after it saved the new map leaves the live index its own."""
        world.start()

        def known() -> set[str]:
            found = set()
            for name in ("In1_0_0", "In2_0_0"):
                result = CliRunner().invoke(cli.main, ["check-deprecation", name])
                assert result.exit_code == 0, result.output
                if '"deprecated":true' in result.stdout:
                    found.add(name)
            return found

        world.online = {_FRAMEWORK: _NEW}
        with world.patch.context() as patched:

            def stop(self: Any) -> None:
                raise pg.DatabaseLostError("stopped")

            patched.setattr(pg.PostgresIndexStore, "publish", stop)
            assert world.refresh().exit_code == EXIT_INDEX_UNREADY
        assert world.storage.deprecation_map_for(lambda: {_MAP_KEY: _NEW}).exists()
        assert known() == {"In1_0_0"}
        assert world.refresh().exit_code == 0
        assert known() == {"In2_0_0"}


class TestRefreshOnEachStorage:
    """What a source has lost to a failure comes back with the next plain refresh."""

    @pytest.fixture(params=["files", pytest.param("postgres", marks=needs_server)])
    def refresh(
        self, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Callable[[], tuple[str, dict[str, int], dict[str, str]]]:
        """Run it with one repo, `org/repo`. Gives its output, and the records of each source
        and the metadata of the index."""
        values = {
            "PIPECAT_HUB_DATA_DIR": str(tmp_path),
            "PIPECAT_HUB_MIN_FREE_GB": "0",
            "PIPECAT_HUB_RERANKER_ENABLED": "0",
            "PIPECAT_HUB_EXTRA_REPOS": _REPO,
        }
        if request.param == "postgres":
            storage = request.getfixturevalue("storage")
            values["PIPECAT_HUB_DATABASE_URL"] = storage.database_url.get_secret_value()
        else:
            monkeypatch.delenv("PIPECAT_HUB_DATABASE_URL", raising=False)
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        repo = tmp_path / "repos" / "org_repo"

        def clone(self: GitHubRepoIngester, slug: str, *_: Any, **__: Any) -> CloneResult:
            if slug != _REPO:
                raise OSError("offline")
            return CloneResult(repo, _NEW, None)

        async def offline(self: DocsCrawler) -> str:
            raise OSError("offline")

        def embed(self: EmbeddingService, records: list[ChunkedRecord]) -> list[ChunkedRecord]:
            vector = _random_embedding(0)
            return [record.model_copy(update={"embedding": vector}) for record in records]

        monkeypatch.setattr(DocsCrawler, "fetch_llms_txt", offline)
        monkeypatch.setattr(GitHubRepoIngester, "clone_or_fetch", clone)
        for name in ("checkout_commit", "ensure_checkout"):
            monkeypatch.setattr(GitHubRepoIngester, name, lambda *_: None)
        monkeypatch.setattr(EmbeddingService, "ensure_model", lambda self: None)
        monkeypatch.setattr(EmbeddingService, "embed_records", embed)
        _World._make_clone(repo)
        (repo / ".git/HEAD").write_text(_NEW + "\n")

        def run(*options: str) -> tuple[str, dict[str, int], dict[str, str]]:
            result = CliRunner().invoke(
                cli.main,
                ["refresh", "--framework-version", "head", *options],
                catch_exceptions=False,
            )
            assert result.exit_code == 0, result.output
            store: Any
            if request.param == "postgres":
                store = pg.PostgresIndexStore(StorageConfig())
            else:
                store = IndexStore(StorageConfig())
            try:
                return result.output, store.get_counts_by_repo(), store.get_all_metadata()
            finally:
                store.close()

        return run

    def test_a_directory_that_could_not_be_listed(
        self, refresh: Callable[[], tuple[str, dict[str, int], dict[str, str]]], tmp_path: Path
    ) -> None:
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("chmod does not lock this user out")
        folder = tmp_path / "repos/org_repo/docs/types"
        folder.mkdir(parents=True)
        (folder / "device.rst").write_text(
            ".. _Device:\n\nDevice\n------\n\n.. list-table::\n   :header-rows: 1\n\n"
            "   * - Key\n     - Type\n   * - name\n     - string\n"
        )
        folder.chmod(0)
        try:
            output, counts, _ = refresh()
        finally:
            folder.chmod(0o755)
        assert re.search(rf"^{_REPO} +error ", output, re.M), output
        assert _REPO not in counts
        output, counts, _ = refresh()
        assert re.search(rf"^{_REPO} +updated ", output, re.M), output
        assert counts[_REPO] > 0
        assert re.search(rf"^{_REPO} +skipped ", refresh()[0], re.M)

    @pytest.mark.parametrize(
        "layout",
        [
            ["examples/bot/bot.py", "examples/bot/web/app.ts"],
            ["bot/bot.py", "bot/web/app.ts"],
            ["bot.py", "web/app.ts"],
        ],
        ids=["examples", "directories", "root"],
    )
    @pytest.mark.parametrize("reason", ["the same", "another"])
    def test_what_cannot_be_read_is_reported_once(
        self,
        refresh: Callable[..., tuple[str, dict[str, int], dict[str, str]]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        layout: list[str],
        reason: str,
    ) -> None:
        """However many readers it has: up to three in one ingester, and the other one."""
        repo = tmp_path / "repos/org_repo"
        example = Path(layout[0]).parent
        files = [
            *layout,
            *(
                str(directory / name)
                for directory in {Path(), example, Path("src/pkg")}
                for name in ("README.md", "package.json", "pyproject.toml", "requirements.txt")
            ),
            "src/pkg/__init__.py",
            "stub.pyi",
            "docs/types.rst",
        ]
        for name in files:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("{}" if name.endswith("json") else f"# {name}\n")
        offline = len(HubConfig().sources.effective_repos)  # the docs, and every repo but this
        assert refresh()[2]["last_refresh_error_count"] == str(offline)

        asked: list[str] = []
        opened = io.open

        def fail(path: Any, *args: Any, **options: Any) -> Any:
            if path != repo / lost:
                return opened(path, *args, **options)
            asked.append(str(path))
            raise OSError("disk error" if reason == "the same" else f"disk error {len(asked)}")

        monkeypatch.setattr("io.open", fail)  # what `Path.open` calls
        several = set()
        for lost in files:
            asked.clear()
            caplog.clear()
            output, _, metadata = refresh("--force")
            if not asked:
                assert lost == "README.md" or lost.startswith("src/pkg/")
                continue
            if len(asked) > 1:
                several.add(lost)
            assert re.search(rf"^{_REPO} +error ", output, re.M), (lost, output)
            about = [m for m in caplog.messages if f"Error reading {lost}: disk error" in m]
            assert len(about) == 1, (lost, about)
            assert metadata["last_refresh_error_count"] == str(offline + 1), lost
        shared = {layout[0], str(example / "package.json"), "requirements.txt"}
        if layout[0] != "examples/bot/bot.py":  # no source is read below `examples/`
            shared.add(layout[1])
        assert shared <= several

    @pytest.mark.parametrize("options", [(), ("--reset-index",)])
    @pytest.mark.parametrize("ends", ["well", "no such tag", "bug", "index lost", "stopped"])
    def test_every_way_out_closes_the_index(
        self,
        refresh: Callable[[], tuple[str, dict[str, int], dict[str, str]]],
        monkeypatch: pytest.MonkeyPatch,
        ends: str,
        options: tuple[str, ...],
    ) -> None:
        """Once, and before the locks go. So the next refresh of the process can start."""
        store = pg.PostgresIndexStore if os.environ.get("PIPECAT_HUB_DATABASE_URL") else IndexStore
        events: list[str] = []
        for owner, name in ((store, "close"), (IndexLock, "release")):

            def noted(self: Any, name: str = name, call: Any = getattr(owner, name)) -> None:
                events.append(name)
                call(self)

            monkeypatch.setattr(owner, name, noted)

        def fail(error: BaseException) -> Callable[..., Any]:
            def failing(*_: Any, **__: Any) -> Any:
                raise error

            return failing

        with monkeypatch.context() as patched:
            pin, code = "head", 0
            if ends == "no such tag":
                pin, code = "v9.9.9", 1
                error = github_ingest.TagNotFoundError("no")
                patched.setattr(GitHubRepoIngester, "clone_or_fetch", fail(error))
            elif ends == "bug":
                code = 1
                patched.setattr(EmbeddingService, "ensure_model", fail(RuntimeError("bug")))
            elif ends == "index lost":
                code = EXIT_INDEX_UNREADY
                patched.setattr(store, "get_index_stats", fail(FatalIndexError("lost")))
            elif ends == "stopped":
                code = 1
                patched.setattr(DocsCrawler, "ingest", fail(KeyboardInterrupt()))
                patched.setattr(DocsCrawler, "fetch_llms_txt", fail(KeyboardInterrupt()))
            command = ["refresh", "--framework-version", pin, *options]
            # Kept: its traceback refers to the index.
            ended = CliRunner().invoke(cli.main, command)
        assert ended.exit_code == code, ended.output
        never_opened = ends == "no such tag" and options
        assert events.count("close") == (0 if never_opened else 1), events
        assert "close" not in events[events.index("release") :]
        assert (
            CliRunner().invoke(cli.main, ["refresh", "--framework-version", "head"]).exit_code == 0
        )

    def test_a_repo_without_records_is_tried_each_time(
        self, refresh: Callable[[], tuple[str, dict[str, int], dict[str, str]]]
    ) -> None:
        for _ in range(2):
            output, counts, metadata = refresh()
            assert re.search(rf"^{_REPO} +updated ", output, re.M), output
            assert _REPO not in counts and metadata[f"repo:{_REPO}:commit_sha"] == _NEW

    def test_an_error_page_instead_of_the_docs(
        self,
        refresh: Callable[[], tuple[str, dict[str, int], dict[str, str]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        body = ""

        async def fetch(self: DocsCrawler) -> str:
            return body

        monkeypatch.setattr(DocsCrawler, "fetch_llms_txt", fetch)
        good = "# A page\nSource: https://docs.pipecat.ai/a\n\nSome text\n"
        for body, status in (
            (good, "updated"),
            ("<html>Sorry</html>", "error"),
            ("<html>Sorry</html>", "error"),  # never taken for unchanged
            (good + "More text\n", "updated"),
            (good + "More text\n", "skipped"),
        ):
            output, counts, metadata = refresh()
            found = re.search(rf"^{_DOCS} +(\w+) ", output, re.M)
            assert found and found[1] == status, output
            # The files have lost the docs by then. Postgres takes the old ones back.
            assert ("docs:content_hash" in metadata) is bool(counts.get(_DOCS))
            assert counts.get(_DOCS) or status == "error"


class TestIndexesThatShareADataDir:
    """They share the clones. What a refresh says of the framework is about the commit that
    its index has, wherever the last refresh of another index left the clone."""

    _PINS = {"v1.0.0": ({"InOld"}, "0"), "head": ({"InHead", "Gone"}, "1")}

    @pytest.fixture
    def refresh(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
        """Run it on one of the storages with only the framework online, a real repository
        with two commits. Gives its output, and the deprecated names and the version that the
        index then has."""
        origin = tmp_path / "origin"

        def commit(files: dict[str, str]) -> None:
            for name, text in files.items():
                (origin / name).parent.mkdir(parents=True, exist_ok=True)
                (origin / name).write_text(text)
            git.git.add("-A")
            git.index.commit("made")

        def registry(key: str, name: str) -> str:
            return json.dumps({key: [{"subject": name, "kind": "class", "message": "x"}]})

        with GitRepo.init(origin) as git:
            commit(
                {
                    "src/pipecat/__init__.py": "def run():\n    return 1\n",
                    REGISTRY_RELATIVE_PATH.as_posix(): registry("deprecations", "InOld"),
                }
            )
            git.git.update_ref("refs/tags/v1.0.0", "HEAD")
            commit(
                {
                    REGISTRY_RELATIVE_PATH.as_posix(): registry("deprecations", "InHead"),
                    REMOVALS_RELATIVE_PATH.as_posix(): registry("removals", "Gone"),
                }
            )
        config = tmp_path / "gitconfig"
        config.write_text(
            f'[url "{origin.as_uri()}"]\n insteadOf = https://github.com/{_FRAMEWORK}.git\n'
        )
        for key, value in {
            "GIT_CONFIG_GLOBAL": str(config),
            "PIPECAT_HUB_DATA_DIR": str(tmp_path / "data"),
            "PIPECAT_HUB_MIN_FREE_GB": "0",
            "PIPECAT_HUB_RERANKER_ENABLED": "0",
        }.items():
            monkeypatch.setenv(key, value)
        clone = GitHubRepoIngester.clone_or_fetch

        def only_the_framework(
            self: GitHubRepoIngester, slug: str, *args: Any, **options: Any
        ) -> CloneResult:
            if slug != _FRAMEWORK:
                raise OSError("offline")
            return clone(self, slug, *args, **options)

        async def offline(self: DocsCrawler) -> str:
            raise OSError("offline")

        def embed(self: EmbeddingService, records: list[ChunkedRecord]) -> list[ChunkedRecord]:
            vector = _random_embedding(0)
            return [record.model_copy(update={"embedding": vector}) for record in records]

        monkeypatch.setattr(DocsCrawler, "fetch_llms_txt", offline)
        monkeypatch.setattr(GitHubRepoIngester, "clone_or_fetch", only_the_framework)
        monkeypatch.setattr(EmbeddingService, "ensure_model", lambda self: None)
        monkeypatch.setattr(EmbeddingService, "embed_records", embed)

        def run(database: str | None, pin: str) -> tuple[str, set[str], str | None]:
            if database is None:
                monkeypatch.delenv("PIPECAT_HUB_DATABASE_URL", raising=False)
            else:
                monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", database)
            result = CliRunner().invoke(
                cli.main, ["refresh", "--framework-version", pin], catch_exceptions=False
            )
            assert result.exit_code == 0, result.output
            storage = StorageConfig()
            index: Any = (
                IndexStore(storage) if database is None else pg.PostgresServingIndex(storage)
            )
            try:
                metadata = index.get_all_metadata()
            finally:
                index.close()
            found = DeprecationMap.load(storage.deprecation_map_for(lambda: metadata))
            assert found.pipecat_commit_sha == metadata[f"repo:{_FRAMEWORK}:commit_sha"]
            assert metadata["indexed_framework_version"] == "1.0.0"
            return result.output, set(found.entries), metadata["indexed_framework_commits_ahead"]

        return run

    @needs_server
    @pytest.mark.parametrize("pins", [("v1.0.0", "head"), ("head", "v1.0.0")])
    @pytest.mark.parametrize("files_first", [True, False])
    def test_the_other_one_moved_the_clone(
        self,
        refresh: Callable[..., Any],
        storage: StorageConfig,
        pins: tuple[str, str],
        files_first: bool,
    ) -> None:
        assert storage.database_url is not None
        ours, theirs = None, storage.database_url.get_secret_value()
        if not files_first:
            ours, theirs = theirs, ours
        assert refresh(ours, pins[0])[1:] == self._PINS[pins[0]]
        assert refresh(theirs, pins[1])[1:] == self._PINS[pins[1]]
        output, *found = refresh(ours, pins[0])
        assert re.search(rf"^{_FRAMEWORK} +skipped ", output, re.M), output
        assert tuple(found) == self._PINS[pins[0]]

    @pytest.mark.parametrize("pin", _PINS)
    def test_the_clone_was_made_anew(
        self, refresh: Callable[..., Any], tmp_path: Path, pin: str
    ) -> None:
        """It has no files until a commit is checked out."""
        refresh(None, pin)
        github_ingest._force_rmtree(tmp_path / "data/repos/pipecat-ai_pipecat")
        output, *found = refresh(None, pin)
        assert re.search(rf"^{_FRAMEWORK} +skipped ", output, re.M), output
        assert tuple(found) == self._PINS[pin]

    @pytest.mark.parametrize("kind", ["files", pytest.param("postgres", marks=needs_server)])
    def test_every_record_names_the_release_that_status_shows(
        self,
        refresh: Callable[..., Any],
        request: pytest.FixtureRequest,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
    ) -> None:
        """Whatever tags its commit has or gets, and whichever of them the pin selects.

        The commit is the same from the second refresh on. So only the version can tell that
        the records have to be made again.
        """
        database = None
        if kind == "postgres":
            address = request.getfixturevalue("storage").database_url
            database = address.get_secret_value()
        with GitRepo(tmp_path / "origin") as origin:
            example = tmp_path / "origin/examples/bot/bot.py"
            example.parent.mkdir(parents=True)
            example.write_text("def bot():\n    return 1\n")
            origin.git.add("-A")
            origin.index.commit("an example")
            with origin.config_writer() as config:  # an annotated tag names its author
                config.set_value("user", "name", "Test User")
                config.set_value("user", "email", "test@example.com")

        def tag(*args: str) -> Callable[[], None]:
            def add() -> None:
                with GitRepo(tmp_path / "origin") as origin:
                    origin.git.tag("--no-sign", *args)

            return add

        def forget() -> None:
            """As in an index that a hub made before it labelled source."""
            storage = StorageConfig()
            index = IndexStore(storage) if database is None else pg.PostgresIndexStore(storage)
            index.delete_metadata(f"repo:{_FRAMEWORK}:pipecat_version")
            index.publish()
            index.close()

        def unsaved() -> None:
            monkeypatch.setattr(DeprecationMap, "save", fail_to_save)

        def saved() -> None:
            monkeypatch.setattr(DeprecationMap, "save", save)

        def fail_to_save(*_: Any) -> None:
            raise OSError("no space left")

        save = DeprecationMap.save

        def withdraw() -> None:
            """In the clone too, where only `latest` removes the tags that the origin has not."""
            for place in ("origin", "data/repos/pipecat-ai_pipecat"):
                with GitRepo(tmp_path / place) as repo:
                    repo.git.tag("-d", "v1.1.0")

        # `git describe` prefers an annotated tag to v1.1.0, and this one is no release.
        nightly = tag("-a", "nightly-build", "-m", "x")
        released = ("1.1.0", "1.1.0", ("1.1.0", "0"))
        past = ("1.0.0", None, ("1.0.0", "2"))
        nothing = ("1.1.0", "1.1.0", (None, None))  # without its map, status says no release
        for what, change, pin, status, expected in (
            ("past a release", None, "head", "updated", past),
            ("again", None, "head", "skipped", past),
            ("released", tag("v1.1.0"), "latest", "updated", released),
            ("again", None, "latest", "skipped", released),
            ("by its tag", None, "v1.1.0", "skipped", released),
            ("another tag", nightly, "latest", "skipped", released),
            ("by what git says", None, "head", "skipped", released),
            ("a tag that names no release", None, "nightly-build", "skipped", released),
            ("an older hub", forget, "latest", "updated", released),
            ("no map", unsaved, "latest", "skipped", released),
            ("no map of an older hub", forget, "head", "updated", nothing),
            ("the map again", saved, "nightly-build", "skipped", released),
            ("no release any more", withdraw, "nightly-build", "updated", past),
            ("again", None, "head", "skipped", past),
        ):
            if change is not None:
                change()
            if database is None:
                monkeypatch.delenv("PIPECAT_HUB_DATABASE_URL", raising=False)
            else:
                monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", database)
            result = CliRunner().invoke(
                cli.main, ["refresh", "--framework-version", pin], catch_exceptions=False
            )
            assert result.exit_code == 0, result.output
            assert re.search(rf"^{_FRAMEWORK} +{status} ", result.output, re.M), (
                what,
                result.output,
            )
            index: Any
            if database is None:
                index = IndexStore(StorageConfig())
            else:
                index = pg.PostgresServingIndex(StorageConfig())
            try:
                metadata = index.get_all_metadata()
                pins = {
                    kind: {
                        found.chunk.metadata.get("pipecat_version_pin")
                        for found in _keyword(
                            index, "", filters={"content_type": kind}, filter_only=True, limit=50
                        )
                    }
                    for kind in ("code", "source")
                }
            finally:
                index.close()
            stamp = tuple(
                metadata.get(f"indexed_framework_{name}") for name in ("version", "commits_ahead")
            )
            assert pins == {"code": {expected[0]}, "source": {expected[1]}}, what
            assert stamp == expected[2], what

    _CANDIDATE = ("head", pipecat_versions.FrameworkVersion("1.1.0rc1", 0))
    _FINAL = ("head", pipecat_versions.FrameworkVersion("1.1.0", 0))
    _UNKNOWN = ("head", pipecat_versions.FrameworkVersion())
    _OLD_COMMIT = ("v1.0.0", pipecat_versions.FrameworkVersion("1.0.0", 0))

    @pytest.mark.parametrize(
        ("before", "after", "options"),
        [
            (_CANDIDATE, _FINAL, []),
            (_CANDIDATE, _UNKNOWN, []),
            (_UNKNOWN, _FINAL, []),
            (_OLD_COMMIT, _FINAL, []),
            (_FINAL, _FINAL, ["--force"]),
        ],
        ids=["another release", "none any more", "a first one", "another commit", "the same"],
    )
    def test_a_refresh_that_is_interrupted(
        self,
        refresh: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        before: tuple[str, pipecat_versions.FrameworkVersion],
        after: tuple[str, pipecat_versions.FrameworkVersion],
        options: list[str],
    ) -> None:
        """After any of its writes, a flag asks for the framework again, or the stored label is
        the one of the records. So the next refresh never keeps records of another release."""
        writes = stop_after = 0

        def watch(name: str) -> None:
            write = getattr(IndexStore, name)

            def count() -> None:
                nonlocal writes
                writes += 1
                if writes == stop_after:
                    raise KeyboardInterrupt

            def watched(*args: Any, **kwargs: Any) -> Any:
                result = write(*args, **kwargs)
                if not asyncio.iscoroutine(result):
                    count()
                    return result

                async def wait() -> Any:
                    found = await result
                    count()
                    return found

                return wait()

            monkeypatch.setattr(IndexStore, name, watched)

        for name in (
            "upsert",
            "delete_by_repo",
            "set_metadata",
            "delete_metadata",
            "set_metadata_batch",
        ):
            watch(name)

        def run(
            wanted: tuple[str, pipecat_versions.FrameworkVersion], *options: str, stop: int = 0
        ) -> tuple[bool, dict[str, str], set[Any]]:
            """Whether it came to its end, and the metadata and versions in the index then."""
            nonlocal writes, stop_after
            writes, stop_after = 0, stop
            pin, decided = wanted
            monkeypatch.setattr(pipecat_versions, "describe_framework_checkout", lambda *_: decided)
            ended = CliRunner().invoke(cli.main, ["refresh", "--framework-version", pin, *options])
            assert ended.exit_code == (1 if stop and writes >= stop else 0), ended.output
            index = IndexStore(StorageConfig())
            try:
                found = _keyword(
                    index, "", filters={"content_type": "source"}, filter_only=True, limit=50
                )
                pins = {result.chunk.metadata.get("pipecat_version_pin") for result in found}
                return ended.exit_code == 0, index.get_all_metadata(), pins
            finally:
                index.close()

        monkeypatch.delenv("PIPECAT_HUB_DATABASE_URL", raising=False)
        assert run(before)[2] == {before[1].version}
        for stop in itertools.count(1):
            ended, metadata, pins = run(after, *options, stop=stop)
            if not metadata.keys() & set(cli._repo_reingest_flag_keys(_FRAMEWORK)):
                label = metadata.get(repo_version_key(_FRAMEWORK))
                assert pins == {label and label.removesuffix("+0")}, stop
            if ended:
                assert pins == {after[1].version}
                break
            assert run(before)[2] == {before[1].version}, stop
        assert stop > 6

    def test_a_commit_that_cannot_be_checked_out(
        self,
        refresh: Callable[..., Any],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The map and what is said of it stay as they were."""
        before = refresh(None, "head")

        def fail(*_: Any) -> None:
            raise OSError("no space left")

        monkeypatch.setattr(GitHubRepoIngester, "checkout_commit", fail)
        assert refresh(None, "head")[1:] == before[1:]
        assert "preserving existing map: no space left" in caplog.text


# ---------------------------------------------------------------------------
# Without a server
# ---------------------------------------------------------------------------


class TestAddress:
    def test_unset_or_blank_keeps_the_embedded_index(self, monkeypatch: Any) -> None:
        monkeypatch.delenv("PIPECAT_HUB_DATABASE_URL", raising=False)
        assert StorageConfig().database_url is None
        assert StorageConfig().deprecation_map_path.name == "deprecation_map.json"
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", "  ")
        assert StorageConfig().database_url is None

    def test_config_never_shows_the_password(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", f"postgresql://u:{_SECRET}@db/hub")
        config = HubConfig()
        assert config.storage.database_url is not None
        assert _SECRET not in repr(config) + config.model_dump_json()

    @pytest.mark.parametrize(
        ("commit", "name"),
        [
            ("abc1234", "deprecation_map_pg_abc1234.json"),
            (None, "deprecation_map_pg_none.json"),
            ("", "deprecation_map_pg_none.json"),
            ("../../etc/x", "deprecation_map_pg_none.json"),
            ("abc1234\n", "deprecation_map_pg_none.json"),
        ],
    )
    def test_each_index_names_its_deprecation_map(
        self, tmp_path: Path, commit: str | None, name: str
    ) -> None:
        """One data dir can serve several indexes. The name comes from a database."""
        metadata = {} if commit is None else {_MAP_KEY: commit}
        url = SecretStr("postgresql://db/hub")
        in_postgres = StorageConfig(data_dir=tmp_path, database_url=url)
        assert in_postgres.deprecation_map_for(lambda: metadata) == tmp_path / name
        embedded = StorageConfig(data_dir=tmp_path, database_url=None)
        assert embedded.deprecation_map_for(lambda: metadata) == embedded.deprecation_map_path

    @pytest.mark.parametrize(
        ("url", "shown"),
        [
            (f"postgresql://u:{_SECRET}@db:6000/hub?sslmode=require", "postgresql://db:6000/hub"),
            (f"host=db dbname=hub password={_SECRET}", "postgresql://db:5432/hub"),
            (f"nonsense {_SECRET}", "postgresql://(invalid address)"),
            ("postgresql:///hub?host=/run/pg&user=me%40corp", "postgresql:///run/pg:5432/hub"),
            ("postgresql:///hub?host=/run/pg&user=me@corp", "postgresql://(invalid address)"),
            ("postgresql://[fe80::1%25eth0]:1/hub", "postgresql://[fe80::1%eth0]:1/hub"),
            ("postgresql://db/", "postgresql://db:5432/"),
            ("postgresql://db:99999/hub", "postgresql://(invalid address)"),
            # The password is `5432/s?application_name=x`.
            (
                "postgresql://hub:5432/s?application_name=x@localhost/hub",
                "postgresql://(invalid address)",
            ),
            ("postgresql://a:1,b:2/hub", "postgresql://a,b:1,2/hub"),
            ("postgresql:///hub?hostaddr=10.0.0.8&port=6543", "postgresql://10.0.0.8:6543/hub"),
            ("postgresql:///hub?hostaddr=::1", "postgresql://[::1]:5432/hub"),
            ("postgresql://db/hub?hostaddr=10.0.0.8", "postgresql://db:5432/hub"),
            (f"dbname=hub hostaddr=u:{_SECRET}@db", "postgresql://(invalid address)"),
            ("postgresql://a,b/hub", "postgresql://a,b:5432,5432/hub"),
            ("postgresql://a:1,b/hub", "postgresql://a,b:1,5432/hub"),
            ("postgresql:///hub?service=prod", "postgresql://(service prod)/hub"),
            ("service=prod", "postgresql://(service prod)/"),
            ("postgresql://db/hub?service=prod", "postgresql://db:5432/hub"),
            (f"service=u:{_SECRET}@db", "postgresql://(invalid address)"),
        ],
    )
    def test_description(self, url: str, shown: str) -> None:
        assert pg.describe_database(url) == shown

    def test_description_with_the_drivers_own_variables(self, monkeypatch: Any) -> None:
        """What the address leaves out comes from them."""
        monkeypatch.setenv("PGHOST", "db")
        monkeypatch.setenv("PGPORT", "6000")
        assert pg.describe_database("postgresql:///hub") == "postgresql://db:6000/hub"
        assert pg.describe_database("postgresql://a:1/hub") == "postgresql://a:1/hub"
        monkeypatch.setenv("PGDATABASE", "other")
        assert pg.describe_database("postgresql://a:1") == "postgresql://a:1/other"
        monkeypatch.setenv("PGSERVICE", "prod")
        assert pg.describe_database("postgresql:///hub") == "postgresql://(service prod)/hub"

    @pytest.mark.parametrize("place", sorted(_PLACES))
    def test_no_password_is_shown(self, place: str, tmp_path: Path) -> None:
        """Whatever the password holds and wherever it stands, an address is shown right
        or refused."""
        template, shown = _PLACES[place]
        tried = accepted = 0
        for special in ("", *"@/?#:&=%,;[]\\'\"+ |~\t", "://", "@[", "%40", "%2F", "@x/", "/x@"):
            for before, after in (
                (_SECRET, _SECRET),
                ("12", _SECRET),
                (_SECRET, "34"),
                ("", _SECRET),
            ):
                password = f"{before}{special}{after}"
                url = template.format(pw=password, quoted=quote(password, safe=""))
                described = pg.describe_database(url)
                tried += 1
                assert described in (shown, "postgresql://(invalid address)"), url
                accepted += described == shown
                if described == shown:
                    continue
                storage = StorageConfig(data_dir=tmp_path, database_url=SecretStr(url))
                with pytest.raises(IndexUnavailableError) as refused:
                    pg.PostgresServingIndex(storage)
                assert _SECRET not in str(refused.value)
        if shown is None:
            assert accepted == 0
        elif "{quoted}" in template:
            assert accepted == tried  # encoded, every password works

    @pytest.mark.parametrize(
        "error",
        [
            psycopg.OperationalError(
                'connection to server at "10.1.2.3", port 5432 failed: FATAL: password '
                'authentication failed for user "bob" password retrieved from file "/home/bob/.pgpass"'
            ),
            psycopg.errors.InvalidPassword('password authentication failed for user "bob"'),
            psycopg.InterfaceError("10.1.2.3 bob .pgpass"),
            psycopg.errors.UndefinedColumn("10.1.2.3 bob .pgpass"),
            PoolTimeout("10.1.2.3 bob .pgpass"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_what_the_driver_says_goes_to_the_log_only(
        self, error: Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An MCP client gets the text of every ``IndexUnavailableError``."""
        text = str(pg._unavailable("postgresql://db:5432/hub", error))
        assert "postgresql://db:5432/hub" in text and "log" in text
        for private in ("10.1.2.3", "bob", ".pgpass"):
            assert private not in text
        assert "bob" in caplog.text

    @pytest.mark.parametrize("where", ["connect", "execute"])
    @pytest.mark.parametrize("kind", [psycopg.OperationalError, psycopg.errors.InvalidPassword])
    def test_the_pool_logs_no_home_directory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        where: str,
        kind: type[Exception],
    ) -> None:
        """It logs what the driver says when a connection, or its setup, fails."""
        password_file = Path.home() / ".pgpass"
        error = kind(f'FATAL: no password for "bob" retrieved from file "{password_file}"')
        conn = MagicMock()
        first = iter([conn])

        def connect(*_: Any, **__: Any) -> Any:
            if (made := next(first, None)) is None and where == "connect":
                raise error
            return made or conn

        conn.execute.side_effect = error
        monkeypatch.setattr(psycopg.Connection, "connect", connect)
        monkeypatch.setattr(pg, "_CONNECT_TIMEOUT_SECS", 1)
        url = SecretStr("postgresql://bob@db/hub")
        index = pg.PostgresServingIndex(StorageConfig(data_dir=tmp_path, database_url=url))
        try:
            assert "no connection within 1 seconds" in str(index.unavailable_reason())
        finally:
            index.close()
        logged = [r.getMessage() for r in caplog.records if r.name == "psycopg.pool"]
        assert any(f"~{os.sep}.pgpass" in message for message in logged), logged
        assert str(Path.home()) not in caplog.text
        assert error.sqlstate == kind.sqlstate  # type: ignore[attr-defined]

    def test_address_can_set_its_own_keepalives(self) -> None:
        options = pg._connect_options("postgresql://db/hub?keepalives_idle=5")
        assert "keepalives_idle" not in options
        assert options["keepalives_interval"] == 10

    @pytest.mark.parametrize(
        "url",
        [
            f"nonsense {_SECRET}",
            f"postgresql://u:{_SECRET}@127.0.0.1:1/x",
            f"postgresql://u:x@{_SECRET}@127.0.0.1:1/x",
            f"postgresql://u:{_SECRET}/x@127.0.0.1:1/x",
            f"postgresql://u:{_SECRET}%ff@127.0.0.1:1/x",
            f"postgresql://u:{_SECRET}@a..b:1/x",
            f"postgresql://u:{_SECRET}@{'a' * 64}.example:1/x",
        ],
    )
    def test_unusable_address(self, url: str, tmp_path: Path, monkeypatch: Any) -> None:
        """Every entry point exits 2 with a reason, and no password."""
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", url)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("PIPECAT_HUB_MIN_FREE_GB", "0")
        for command in (["status"], ["serve"], ["refresh", "--framework-version", "head"]):
            result = CliRunner().invoke(cli.main, command)
            assert result.exit_code == EXIT_INDEX_UNREADY, (command, result.output)
            assert _SECRET not in result.output
        # An index in the data dir keeps its readers, and does not warn of this server.
        assert lock_path(tmp_path, CLONES_LOCK).exists()
        assert not lock_path(tmp_path, REFRESH_LOCK).exists()
        assert not lock_path(tmp_path, SERVE_LOCK).exists()
        with pytest.raises(IndexUnavailableError, match="PIPECAT_HUB_DATABASE_URL") as refused:
            reopening.open_serving_index(StorageConfig())
        assert _SECRET not in str(refused.value)

    def test_reset_checks_the_free_disk(self, tmp_path: Path, monkeypatch: Any) -> None:
        """`--reset-index` deletes no files here, so it frees nothing to check later."""
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", "postgresql://127.0.0.1:1/x")
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("PIPECAT_HUB_MIN_FREE_GB", str(10**9))
        result = CliRunner().invoke(cli.main, ["refresh", "--reset-index"])
        assert result.exit_code == 1 and "Refusing to run `refresh`" in result.output

    def test_smoke_script_leaves_the_database_alone(self, tmp_path: Path, monkeypatch: Any) -> None:
        """Its refreshes taint and purge repos, which must never reach the operator's index."""
        script = _import_script(_REPO_ROOT / "scripts" / "smoke_check_framework_version.py", "fw")
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_DATABASE_URL = "postgresql://db/from-config"\n')
        config_file.chmod(0o600)
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(config_file))
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", "postgresql://db/from-env")
        monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", "1.19")
        env = script._scratch_env(tmp_path / "scratch", tainted_repos="a/b")
        for key in [key for key in os.environ if key.startswith("PIPECAT_HUB_")]:
            monkeypatch.delenv(key)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        (tmp_path / ".env").write_text(
            "PIPECAT_HUB_DATABASE_URL=postgresql://db/from-dotenv\nPIPECAT_HUB_INDEX_VERSION=1.18\n"
        )
        monkeypatch.chdir(tmp_path)
        load_env_layers()
        storage = StorageConfig()
        assert storage.database_url is None
        assert storage.data_dir == tmp_path / "scratch"
        assert storage.index_version == "local"  # `refresh` refuses any other

    def test_every_script_that_refreshes_stays_off_the_database(self) -> None:
        """A data dir of its own does not isolate a `refresh` any more."""
        runs = {
            ".py": r'"pipecat-context-hub", "refresh"',
            ".sh": r"(?m)^\s*uv run pipecat-context-hub refresh",
        }
        isolated = {
            ".py": "env = scratch_env(|env=scratch_env(",
            ".sh": 'export PIPECAT_HUB_DATABASE_URL="" PIPECAT_HUB_CONFIG_FILE=""'
            ' PIPECAT_HUB_INDEX_VERSION="local"',
        }
        found = set()
        for folder in ("scripts", "dashboard", "tests/integration", "tests/benchmarks"):
            for path in (_REPO_ROOT / folder).rglob("*"):
                if path.suffix in runs:
                    text = path.read_text(encoding="utf-8")
                    if re.search(runs[path.suffix], text):
                        found.add(path.name)
                        assert any(way in text for way in isolated[path.suffix].split("|")), path
        assert found >= {
            "smoke_check_framework_version.py",
            "test_chromadb_perf.py",
            "test_no_telemetry_egress.sh",
        }

    def test_missing_driver_says_what_to_install(self, tmp_path: Path, monkeypatch: Any) -> None:
        real = builtins.__import__

        def without_driver(name: str, *args: Any, **kwargs: Any) -> Any:
            if name.split(".")[0].startswith("psycopg"):
                raise ModuleNotFoundError(f"No module named {name!r}")
            return real(name, *args, **kwargs)

        package = sys.modules["pipecat_context_hub.services.index"]
        monkeypatch.delattr(package, "postgres")
        monkeypatch.delitem(sys.modules, "pipecat_context_hub.services.index.postgres")
        monkeypatch.setattr(builtins, "__import__", without_driver)
        storage = StorageConfig(data_dir=tmp_path, database_url=SecretStr("postgresql://db/hub"))
        with pytest.raises(IndexUnavailableError, match=r"pipecat-ai-context-hub\[postgres\]"):
            reopening.open_serving_index(storage)
