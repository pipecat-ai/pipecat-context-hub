"""Postgres index storage (``PIPECAT_HUB_DATABASE_URL``).

The database tests need a server with pgvector and a role that may create
databases, for example::

    docker run --rm -e POSTGRES_PASSWORD=test -p 5432:5432 pgvector/pgvector:pg18
    export PIPECAT_HUB_TEST_DATABASE_URL=postgresql://postgres:test@localhost:5432/postgres

They work in a database of their own, which they drop. Without the variable they
are skipped.
"""

from __future__ import annotations

import asyncio
import builtins
import logging
import os
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from pipecat_context_hub import cli
from pipecat_context_hub.services.index import reopening
from pipecat_context_hub.services.index.store import IndexStore
from pipecat_context_hub.shared.config import HubConfig, StorageConfig
from pipecat_context_hub.shared.env_loading import load_env_layers
from pipecat_context_hub.shared.exit_codes import EXIT_INDEX_UNREADY, EXIT_REFRESH_IN_PROGRESS
from pipecat_context_hub.shared.index_lock import RefreshInProgressError
from pipecat_context_hub.shared.interfaces import IndexUnavailableError
from pipecat_context_hub.shared.types import ChunkedRecord, IndexQuery, IndexResult
from tests.unit.test_config import _REPO_ROOT, _import_script
from tests.unit.test_index_store import _make_record, _random_embedding

psycopg = pytest.importorskip("psycopg")

from psycopg import conninfo, sql  # noqa: E402

from pipecat_context_hub.services.index import postgres as pg  # noqa: E402

_SERVER = os.environ.get("PIPECAT_HUB_TEST_DATABASE_URL")
needs_server = pytest.mark.skipif(
    not _SERVER, reason="PIPECAT_HUB_TEST_DATABASE_URL is not set (needs Postgres with pgvector)"
)
_SECRET = "s3cret-pass"


@pytest.fixture(scope="module")
def database() -> Iterator[str]:
    """The address of a database that only this module uses."""
    assert _SERVER
    name = f"pipecat_hub_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_SERVER, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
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
    storage: StorageConfig, records: list[ChunkedRecord], *, reset: bool = False, **metadata: str
) -> None:
    store = pg.PostgresIndexStore(storage, reset=reset)
    try:
        asyncio.run(store.upsert(records))
        store.set_metadata_batch(metadata)
        store.publish()
    finally:
        store.close()


def _ids(results: list[IndexResult]) -> list[str]:
    return [result.chunk.chunk_id for result in results]


def _keyword(index: Any, text: str, **options: Any) -> list[IndexResult]:
    result: list[IndexResult] = asyncio.run(
        index.keyword_search(IndexQuery(query_text=text, **options))
    )
    return result


def _vector(index: Any, seed: int, **options: Any) -> list[IndexResult]:
    query = IndexQuery(query_text="q", query_embedding=_random_embedding(seed), **options)
    result: list[IndexResult] = asyncio.run(index.vector_search(query))
    return result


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
            "domain": "backend",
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
                path=f"src/Mod_{i % 4}/file{i}.py",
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
    {"path": "src/mod_1"},  # LIKE ignores case, and "_" is not a wildcard
    {"path": "src/Mod%"},
    {"module_path": "pipecat.services.mod_1"},
    {"class_name": "Mod1"},
    {"method_name": "push_frame"},
    {"capability_tags": ["tts"]},
    {"yields": "Frame"},
    {"calls": "push_frame"},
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
        for limit in (2, 20):
            self._assert_same(
                _vector(embedded, 3, filters=filters, limit=limit),
                _vector(store, 3, filters=filters, limit=limit),
            )
        if filters:
            self._assert_same(
                _keyword(embedded, "", filters=filters, filter_only=True, limit=4),
                _keyword(store, "", filters=filters, filter_only=True, limit=4),
            )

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

    def test_unpublished_writes_stay_invisible(self, storage: StorageConfig, serving: Any) -> None:
        _publish(storage, [_make_record("old", "old text")], version="1")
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

    def test_interrupted_refresh_is_continued(self, storage: StorageConfig, serving: Any) -> None:
        _publish(storage, [_make_record("old", "old text")])
        store = pg.PostgresIndexStore(storage)
        asyncio.run(store.upsert([_make_record("new", "new text")]))
        store.set_metadata("done", "yes")
        store.close()  # as a crash would leave it
        assert _ids(_keyword(serving(), "text")) == ["old"]
        store = pg.PostgresIndexStore(storage)
        assert store.get_metadata("done") == "yes"
        assert _ids(_keyword(store, "text")) == ["old", "new"]
        # Ids go on from the ones in use.
        asyncio.run(store.upsert([_make_record("newer", "newer text")]))
        store.close()

    def test_reset_starts_empty_and_keeps_the_live_build(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        _publish(storage, [_make_record("old", "old text")])
        store = pg.PostgresIndexStore(storage, reset=True)
        assert store.vector_empty and store.get_index_stats()["total"] == 0
        store.publish()  # nothing was indexed: refused
        store.close()
        assert _ids(_keyword(serving(), "text")) == ["old"]
        # Dropped as well: the next refresh continues from the live build, not from nothing.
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
        assert tables == (6,)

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

    def test_listeners_run_once_for_each_new_build(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        _publish(storage, [_make_record("a", "text")])
        index = serving()
        calls: list[int] = []
        index.open_now()
        index.add_open_listener(lambda: calls.append(1))
        assert index.unavailable_reason() is None and calls == []
        _publish(storage, [_make_record("b", "text")])
        assert index.unavailable_reason() is None and calls == [1]
        assert index.unavailable_reason() is None and calls == [1]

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
        monkeypatch.setattr(pg, "_FORMAT", 2)
        assert "holds no index yet" in serving().unavailable_reason()
        store = pg.PostgresIndexStore(storage)
        assert store.vector_empty
        store.close()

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

    def test_reader_connects_soon_after_an_outage(
        self, storage: StorageConfig, serving: Any
    ) -> None:
        """The pool's own retries wait ever longer, and block every other attempt."""
        index = serving()
        assert index._pool.reconnect_timeout <= pg._CONNECT_TIMEOUT_SECS

    def test_database_made_anew(self, storage: StorageConfig, serving: Any, database: str) -> None:
        """Its builds are numbered from 1 again, which must not pass for the old ones."""
        _publish(storage, [_make_record("a", "text"), _make_record("b", "text")])
        index = serving()
        calls: list[int] = []
        index.open_now()
        index.add_open_listener(lambda: calls.append(1))
        assert index.get_index_stats()["total"] == 2
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("DROP SCHEMA pipecat_hub CASCADE")
        _publish(storage, [_make_record("c", "text")])
        assert index.unavailable_reason() is None and calls == [1]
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
        _publish(storage, [_make_record("old", "text")], last_refresh_at="2026-12-28T00:00:00")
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
        # Its own map: one data dir can serve both kinds of storage.
        assert config.storage.deprecation_map_path.name == "deprecation_map_pg.json"

    @pytest.mark.parametrize(
        ("url", "shown"),
        [
            (f"postgresql://u:{_SECRET}@db:6000/hub?sslmode=require", "postgresql://db:6000/hub"),
            (f"host=db dbname=hub password={_SECRET}", "postgresql://db:5432/hub"),
            (f"nonsense {_SECRET}", "postgresql://(invalid address)"),
            # Not percent-encoded, so that libpq reads the rest of the password as the
            # host, the port or the database name.
            (f"postgresql://u:x@{_SECRET}@db/hub", "postgresql://(invalid address)"),
            (f"postgresql://u:x/{_SECRET}@db/hub", "postgresql://(invalid address)"),
            (f"postgresql://u:12/{_SECRET}@db/hub", "postgresql://(invalid address)"),
            (f"postgresql://u:{_SECRET}/x@db/hub", "postgresql://(invalid address)"),
            # Encoded, or not in the password: fine.
            (f"postgresql://u:%40%2F{_SECRET}@db/hub", "postgresql://db:5432/hub"),
            ("postgresql:///hub?host=/run/pg&user=me@corp", "postgresql:///run/pg:5432/hub"),
            ("postgresql://a:1,b:2/hub", "postgresql://a,b:1,2/hub"),
        ],
    )
    def test_description(self, url: str, shown: str) -> None:
        assert pg.describe_database(url) == shown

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
        with pytest.raises(IndexUnavailableError, match="PIPECAT_HUB_DATABASE_URL") as refused:
            reopening.open_serving_index(StorageConfig())
        assert _SECRET not in str(refused.value)

    def test_reset_checks_the_free_disk(self, tmp_path: Path, monkeypatch: Any) -> None:
        """`--reset-index` deletes no files here, so it frees nothing to check later."""
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", "postgresql://127.0.0.1:1/x")
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("PIPECAT_HUB_MIN_FREE_GB", str(10**9))
        result = CliRunner().invoke(cli.main, ["refresh", "--reset-index"])
        assert result.exit_code == 1 and "Refusing to refresh" in result.output

    def test_smoke_script_leaves_the_database_alone(self, tmp_path: Path, monkeypatch: Any) -> None:
        """Its refreshes taint and purge repos, which must never reach the operator's index."""
        script = _import_script(_REPO_ROOT / "scripts" / "smoke_check_framework_version.py", "fw")
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_DATABASE_URL = "postgresql://db/from-config"\n')
        config_file.chmod(0o600)
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(config_file))
        monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", "postgresql://db/from-env")
        env = script._scratch_env(tmp_path / "scratch", tainted_repos="a/b")
        for key in [key for key in os.environ if key.startswith("PIPECAT_HUB_")]:
            monkeypatch.delenv(key)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        (tmp_path / ".env").write_text("PIPECAT_HUB_DATABASE_URL=postgresql://db/from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        load_env_layers()
        storage = StorageConfig()
        assert storage.database_url is None
        assert storage.data_dir == tmp_path / "scratch"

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
