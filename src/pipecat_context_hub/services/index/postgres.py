"""Postgres index storage, used instead of Chroma and SQLite when
``PIPECAT_HUB_DATABASE_URL`` is set.

Each ``refresh`` writes a *build*: a complete copy of the index in four tables
of its own (``chunk_<n>``, ``vec_<n>``, ``post_<n>``, ``readme_<n>``). It starts
from a copy of the live build, and becomes live in one transaction when the refresh succeeds
(:meth:`PostgresIndexStore.publish`). Readers therefore keep answering from the
old build during a refresh and never see a half-written one. A refresh that is
interrupted leaves its build unpublished, and the next one drops it.

Search results match the embedded backend's: the keyword half reuses FTS5's own
tokenizer and repeats its BM25 formula in SQL, and the vector half compares every
vector (no approximate index, which loses matches when a search is filtered).

Import this module only when Postgres is configured: ``psycopg`` is the optional
``postgres`` extra.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import Any, Self, TypeVar

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool, PoolTimeout

from pipecat_context_hub.services.index.fts import FTSIndex
from pipecat_context_hub.services.index.readmes import (
    different_readmes,
    restore_readme,
    split_readme,
)
from pipecat_context_hub.services.index.vector import (
    EXACT_FILTER_KEYS,
    POST_FILTER_KEYS,
    _metadata_to_record_fields,
    _record_to_metadata,
)
from pipecat_context_hub.shared.config import StorageConfig
from pipecat_context_hub.shared.index_lock import RefreshInProgressError
from pipecat_context_hub.shared.index_metadata import ServedVersion
from pipecat_context_hub.shared.interfaces import (
    DOCS_COUNT_KEY,
    FatalIndexError,
    IndexUnavailableError,
    NoVersion,
)
from pipecat_context_hub.shared.paths import redact_home_in_text
from pipecat_context_hub.shared.terminal import shown
from pipecat_context_hub.shared.types import ChunkedRecord, IndexQuery, IndexResult
from pipecat_context_hub.shared.versioning import (
    HEAD_SENTINEL,
    LATEST_SENTINEL,
    LOCAL_INDEX,
    is_version_name,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_V = TypeVar("_V")
_Conn = psycopg.Connection[tuple[Any, ...]]

# Bump when the tables of a build change shape: a build with another number is
# not read, and the next `refresh` replaces it.
_FORMAT = 4
_CONNECT_TIMEOUT_SECS = 10
# Notice within about a minute that the other end is gone. The system's defaults take
# minutes to hours, for a firewall that forgets idle connections or a changed network.
_KEEPALIVE = {
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 20_000,  # milliseconds; for a query that is under way (Linux only)
}
_POOL_SIZE = 8
# How many of them searches, and reads of a whole file, may hold together. The others are for
# the check before each call and for lookups, which are fast, so those never wait for slow ones.
_SEARCH_CONNECTIONS = 6
# The longest that one read may run, unless the address, the role or the database sets
# a limit of its own.
_READ_TIMEOUT_MS = 8000
# A search of several concepts makes up to ten reads, and they wait for each other. This
# long after the first one it starts no more.
_SEARCH_TIMEOUT_SECS = 15.0
# How long the clean-up after a refresh waits for someone who still reads an old build.
_DROP_WAIT_MS = 5000
# A longer term cannot be a btree key (2,704 bytes at most), so it is hashed.
_MAX_TERM_BYTES = 1000
_BATCH = 1000
# The encodings of a database that can hold any text. The second stores the bytes it is given.
_ENCODINGS = ("UTF8", "SQL_ASCII")
# Every time limit that Postgres can put on a session. Before 17 there is no
# transaction_timeout.
_LIMITS = (
    "statement_timeout",
    "lock_timeout",
    "transaction_timeout",
    "idle_in_transaction_session_timeout",
    "idle_session_timeout",
)

_SETUP = (
    """CREATE TABLE IF NOT EXISTS pipecat_hub.build (
        id bigint PRIMARY KEY,
        address text NOT NULL,
        format int NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        published_at timestamptz)""",
    """CREATE TABLE IF NOT EXISTS pipecat_hub.metadata (
        build bigint NOT NULL REFERENCES pipecat_hub.build ON DELETE CASCADE,
        key text NOT NULL,
        value text NOT NULL,
        PRIMARY KEY (build, key))""",
    """CREATE TABLE IF NOT EXISTS pipecat_hub.live (
        address text PRIMARY KEY,
        build bigint NOT NULL REFERENCES pipecat_hub.build,
        previous bigint)""",
    # The three below are for versioned builds only (`postgres_versions.py`).
    """CREATE TABLE IF NOT EXISTS pipecat_hub.version (
        name text PRIMARY KEY,
        pipecat_version text NOT NULL,
        commits_ahead int NOT NULL,
        state text NOT NULL CHECK (state IN ('active', 'frozen')),
        frozen_at timestamptz,
        superseded_by text,
        hold boolean NOT NULL DEFAULT false,
        checked_at timestamptz)""",
    """CREATE TABLE IF NOT EXISTS pipecat_hub.latest (
        only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
        version text NOT NULL REFERENCES pipecat_hub.version)""",
    """CREATE TABLE IF NOT EXISTS pipecat_hub.locked_build (
        build bigint PRIMARY KEY REFERENCES pipecat_hub.build ON DELETE CASCADE,
        name text NOT NULL,
        lock_json text NOT NULL,
        lock_digest text NOT NULL,
        report_json text NOT NULL,
        deprecation_map_json text NOT NULL)""",
)
# Every table that builds share. The writer checks who owns them (`_UNSAFE_OBJECTS`).
_SHARED_TABLES = ("build", "metadata", "live", "version", "latest", "locked_build")

_CHUNK_COLUMNS = (
    "id, chunk_id, content, content_type, source_url, repo, path, commit_sha, "
    "indexed_at, metadata_json, readme_id, len"
)
_BUILD_TABLES = (
    """CREATE TABLE {chunk} (
        id bigint PRIMARY KEY,
        chunk_id text NOT NULL UNIQUE,
        content text NOT NULL,
        content_type text NOT NULL,
        source_url text NOT NULL,
        repo text,
        path text NOT NULL,
        commit_sha text,
        indexed_at timestamptz NOT NULL,
        metadata_json text NOT NULL,
        readme_id text,
        len int NOT NULL)""",
    """CREATE TABLE {vec} (
        id bigint PRIMARY KEY,
        filters jsonb NOT NULL,
        embedding {pgvector}.vector NOT NULL)""",
    # Inline if it fits in a page (MAIN): fetching each vector out of line made a scan
    # of them two to three times slower. A model with more than about 2,000 dimensions
    # needs the other place. CREATE TABLE takes STORAGE only since Postgres 16.
    "ALTER TABLE {vec} ALTER COLUMN embedding SET STORAGE MAIN",
    """CREATE TABLE {post} (
        term text NOT NULL,
        id bigint NOT NULL,
        tf int NOT NULL,
        positions int[] NOT NULL,
        PRIMARY KEY (term, id) INCLUDE (tf))""",
    """CREATE TABLE {readme} (
        readme_id text PRIMARY KEY,
        text_json text NOT NULL)""",
)
# What a copy of records takes from each numbered table. The id comes first, because it is given
# anew. READMEs have no number: the chunks refer to them by `readme_id`.
_COPIED = {
    "chunk": _CHUNK_COLUMNS,
    "vec": "id, filters, embedding",
    "post": "id, term, tf, positions",
}
_TABLES = (*_COPIED, "readme")
# How the vector half's post-filters match (`_apply_post_filters`): these are prefixes,
# the others are members of a list.
_PREFIX_FILTER_KEYS = ("path", "class_name", "module_path")
_RECORD = sql.SQL(
    "c.chunk_id, c.content, c.content_type, c.source_url, c.repo, c.path, c.commit_sha, "
    "c.indexed_at, c.metadata_json"
)


# An address as a URL. Stricter than libpq, which accepts a password that is not
# percent-encoded, stops reading it at its first special character, and takes the rest for
# the host, the port, the database name or an option. Here the only "@" is the one that
# ends the password, and nothing before it can end the password earlier.
_URL = re.compile(
    r"postgres(?:ql)?://"
    r"(?:[^@/?#\[\]\s]*@)?"  # user and password
    r"[^@/?#\s]*"  # hosts and ports
    r"(?:/[^@/?#\s]*)?"  # database name
    r"(?:\?[^@#\s]*)?"  # options
)
# The decoded values that are shown. The other form of an address, `key=value`, and the
# options of a URL can set them to anything, a whole second address included.
_HOST_NAME = re.compile(r"[\w.-]+")
_SOCKET_DIR = re.compile(r"/[\w./+~-]*")
_PORT = re.compile(r"[0-9]{1,5}")
_DATABASE = re.compile(r"[\w.$ -]+")


def _is_host(value: str) -> bool:
    if _SOCKET_DIR.fullmatch(value):
        return True
    try:
        # As the driver does to look the name up: an empty or too long label fails.
        value.encode("idna")
    except UnicodeError:
        return False
    if ":" not in value:
        return bool(_HOST_NAME.fullmatch(value))
    address, _, zone = value.partition("%")
    try:
        ipaddress.IPv6Address(address)
    except ValueError:
        return False
    return not zone or bool(_HOST_NAME.fullmatch(zone))


def _location(url: str) -> str | None:
    """The host, port and database name of *url*, or None if it is refused.

    The one place that decides whether an address is used at all, and the one source
    of what is shown of it.
    """
    is_url = url.startswith(("postgresql://", "postgres://"))
    if is_url and not _URL.fullmatch(url):
        return None
    try:
        info = conninfo_to_dict(url)
    except (psycopg.Error, UnicodeError):  # UnicodeError: percent-encoding that is not UTF-8
        return None

    def given(key: str, variable: str) -> list[str]:
        return str(info.get(key) or os.environ.get(variable) or "").split(",")

    name = str(info.get("dbname") or os.environ.get("PGDATABASE") or "")
    service = str(info.get("service") or os.environ.get("PGSERVICE") or "")
    if service and not (info.get("host") or info.get("hostaddr")):
        # The driver reads the rest from its service file, which comes before the variables.
        name = str(info.get("dbname") or "")
        if not all(_DATABASE.fullmatch(part) for part in (service, name) if part):
            return None
        return f"postgresql://(service {service})/{name}"
    names, addresses = given("host", "PGHOST"), given("hostaddr", "PGHOSTADDR")
    ports = given("port", "PGPORT")
    if not all(_is_host(host) for host in (*names, *addresses) if host):
        return None
    hosts = names if any(names) else addresses
    if not all(_PORT.fullmatch(port) and int(port) < 65536 for port in ports if port):
        return None
    if name and not _DATABASE.fullmatch(name):
        return None
    shown = ",".join(f"[{host}]" if ":" in host else host for host in hosts)
    return f"postgresql://{shown or 'localhost'}:{','.join(p or '5432' for p in ports)}/{name}"


def _connect_options(url: str) -> dict[str, Any]:
    """How every connection to *url* is made. The address can set its own keepalives."""
    given = conninfo_to_dict(url)
    return {
        "autocommit": True,
        "prepare_threshold": None,
        "connect_timeout": _CONNECT_TIMEOUT_SECS,
        # Else the driver gives text as bytes if the database or PGCLIENTENCODING says SQL_ASCII.
        "client_encoding": "utf8",
        **{key: value for key, value in _KEEPALIVE.items() if key not in given},
    }


@contextlib.contextmanager
def _home_shortened() -> Iterator[None]:
    """Shorten the home directory in the text of a driver error. It stays the same error.

    The pool logs such errors itself, and one can name the user's password file.
    """
    try:
        yield
    except psycopg.Error as exc:
        exc.args = (redact_home_in_text(str(exc)),)
        raise


class _Connection(psycopg.Connection[tuple[Any, ...]]):
    """The class of every connection of the hub."""

    @classmethod
    def connect(cls, *args: Any, **options: Any) -> Self:
        with _home_shortened():
            return super().connect(*args, **options)


def describe_database(url: str) -> str:
    """*url* without the user name, password or options, for logs and status."""
    return _location(url) or "postgresql://(invalid address)"


class DatabaseLostError(FatalIndexError):
    """The database stopped working while ``refresh`` was using it.

    Fatal, so that a refresh stops rather than recording one error for each
    remaining source. The message says what is live afterwards.
    """


def _log_reason(location: str, exc: Exception) -> None:
    """Log what the database said. Only there: it can name the user, the server's IP
    address and the password file, and an MCP client gets every message that is raised."""
    logger.warning(
        "The index database at %s reported: %s", location, redact_home_in_text(str(exc).strip())
    )


def _unavailable(location: str, exc: Exception) -> IndexUnavailableError:
    _log_reason(location, exc)
    if isinstance(exc, PoolTimeout):
        reason = f"no connection within {_CONNECT_TIMEOUT_SECS} seconds"
    elif getattr(exc, "sqlstate", None):
        reason = f"it answered with {type(exc).__name__}"
    else:
        reason = "the connection failed"
    return IndexUnavailableError(
        f"The index database at {location} cannot be used right now: {reason}. "
        "The log of the hub has the details. "
        "Check that it is running and that PIPECAT_HUB_DATABASE_URL is right, then retry."
    )


def _not_built(location: str, address: str) -> IndexUnavailableError:
    if address == LOCAL_INDEX:
        return IndexUnavailableError(
            f"The database at {location} holds no index yet. "
            "Build it with: pipecat-context-hub refresh"
        )
    what = "version" if address == LATEST_SENTINEL else f"build of {address}"
    return IndexUnavailableError(
        f"The database at {location} holds no {what} that this hub can read. "
        "PIPECAT_HUB_INDEX_VERSION names it, and `pipecat-context-hub builds show` lists "
        "what is there."
    )


_CLOSED = "The Pipecat context hub is shutting down."
_TOO_SLOW = (
    "The index database took too long to answer, so this call was stopped. "
    "Retry it, a search with fewer or less common words."
)


def _parse_url(storage: StorageConfig) -> tuple[str, str]:
    """The configured address and its printable form; refuses one that does not parse."""
    if storage.database_url is None:
        raise ValueError("no database URL is configured")
    url = storage.database_url.get_secret_value()
    location = _location(url)
    if location is None:
        # Without the reason: the parser's message can quote the value.
        raise IndexUnavailableError(
            "PIPECAT_HUB_DATABASE_URL is not a valid Postgres address. "
            "Expected postgresql://user:password@host:5432/database, with special characters "
            "percent-encoded (@ as %40, / as %2F), and in the database name only letters, "
            "digits, spaces and . _ - $"
        )
    return url, location


def _index_address(storage: StorageConfig) -> str:
    """The index in the database that this hub reads."""
    name = storage.index_version
    if name in (LOCAL_INDEX, LATEST_SENTINEL) or is_version_name(name):
        return name
    raise IndexUnavailableError(
        f"PIPECAT_HUB_INDEX_VERSION is {shown(name)}. It names a version such as 1.19, or is "
        f"{HEAD_SENTINEL}, {LATEST_SENTINEL} or {LOCAL_INDEX}."
    )


class _Tokenizer:
    """FTS5's own tokenizer, run in memory, so both backends split text alike."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.executescript(
            "CREATE VIRTUAL TABLE t USING fts5(x, tokenize='porter unicode61');"
            "CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance');"
        )

    def positions(self, texts: Sequence[str]) -> list[dict[str, list[int]]]:
        """For each text, every term with its positions."""
        found: list[dict[str, list[int]]] = [defaultdict(list) for _ in texts]
        with self._lock:
            self._db.execute("DELETE FROM t")
            self._db.executemany("INSERT INTO t(rowid, x) VALUES (?, ?)", list(enumerate(texts)))
            for term, doc, offset in self._db.execute(
                "SELECT term, doc, offset FROM v ORDER BY doc, offset"
            ):
                found[doc][_key(term)].append(offset)
        return found

    def words(self, text: str) -> list[str]:
        """The terms of *text* in order."""
        found = self.positions([text])[0]
        return [term for _, term in sorted((o, t) for t, offsets in found.items() for o in offsets)]


def _key(term: str) -> str:
    raw = term.encode("utf-8")
    if len(raw) <= _MAX_TERM_BYTES:
        return term
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _text(value: str) -> str:
    """Postgres text cannot hold NUL. A space keeps the words around one apart."""
    return value.replace("\0", " ")


def _vector_literal(embedding: Sequence[float]) -> str:
    return "[" + ",".join(map(repr, map(float, embedding))) + "]"


def _names(build: int) -> dict[str, sql.Identifier]:
    """The build's own tables."""
    return {name: sql.Identifier("pipecat_hub", f"{name}_{build:d}") for name in _TABLES}


def _record(row: Sequence[Any], *, keep_readme: bool = False) -> ChunkedRecord:
    """The record of *row*. Only the lookup by id keeps ``readme_content``."""
    metadata = json.loads(row[8])
    if not keep_readme:
        metadata.pop("readme_content", None)
    return ChunkedRecord(
        chunk_id=row[0],
        content=row[1],
        content_type=row[2],
        source_url=row[3],
        repo=row[4],
        path=row[5],
        commit_sha=row[6],
        indexed_at=row[7],
        metadata=metadata,
    )


def _filter_sql(filters: dict[str, Any]) -> tuple[list[sql.SQL], list[Any]]:
    """The keyword half's filters: FTS5's clauses in Postgres spelling.

    SQLite's LIKE ignores the case of ASCII letters only, as Postgres does under the "C"
    collation, and a backslash is Postgres's default escape.
    """
    clauses, params = FTSIndex._build_filter_sql(filters)
    # The clauses are fixed templates; every value stays in *params*.
    return [
        sql.SQL(c.replace("LIKE ? ESCAPE '\\'", 'COLLATE "C" ILIKE %s').replace("?", "%s"))
        for c in clauses
    ], params


def _filter_values(record: ChunkedRecord) -> dict[str, Any]:
    """What the vector half can filter *record* on, with the values Chroma's half compares."""
    meta = _record_to_metadata(record)
    returned = _metadata_to_record_fields(record.chunk_id, "", meta).metadata
    values = {key: meta.get(key) for key in EXACT_FILTER_KEYS}
    values |= {key: returned.get(key) for key in POST_FILTER_KEYS}
    values["path"] = record.path
    return {key: _json_text(value) for key, value in values.items() if value is not None}


def _jsonb(values: dict[str, Any]) -> str:
    """*values* for a ``jsonb``, which takes ``\\u`` escapes only if the database is in UTF-8."""
    return json.dumps(values, ensure_ascii=False)


def _json_text(value: Any) -> Any:
    if isinstance(value, list):
        return [_json_text(item) for item in value]
    return _text(value) if isinstance(value, str) else value


def _vector_filter_sql(filters: dict[str, Any]) -> tuple[sql.Composed, list[Any]]:
    """The vector half's filters as a condition on ``filters`` (see :func:`_filter_values`).

    All of them are in SQL, so that the nearest records are chosen among those that match.
    """
    equal = {key: _json_text(filters[key]) for key in EXACT_FILTER_KEYS if key in filters}
    clauses, params = ["filters @> %s::jsonb"], []
    for key in POST_FILTER_KEYS:
        if key not in filters:
            continue
        value = filters[key]
        if key in _PREFIX_FILTER_KEYS:
            clauses.append("starts_with(coalesce(filters->>%s, ''), %s)")
            params += [key, value]
        elif members := value if isinstance(value, list) else [str(value)]:
            equal[key] = _json_text(members)
    # The clauses are fixed templates; every value stays in *params*.
    return sql.SQL(" AND ").join(map(sql.SQL, clauses)), [_jsonb(equal), *params]


class _BuildReader:
    """Reads of one build through *run*, which executes a query and returns its rows."""

    def __init__(
        self,
        build: int,
        pgvector: str,
        run: Callable[[sql.Composed, Sequence[Any]], list[tuple[Any, ...]]],
        tokenizer: _Tokenizer,
    ) -> None:
        self.build = build
        self._execute = run
        self._tokenizer = tokenizer
        self._tables = _names(build)
        self.pgvector = pgvector

    def _run(self, query: sql.Composed, params: Sequence[Any]) -> list[tuple[Any, ...]]:
        # A search text or filter can hold NUL, which a stored text never does.
        return self._execute(query, [_text(p) if isinstance(p, str) else p for p in params])

    def rows(self, query: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        """Run *query*, in which ``{chunk}``, ``{vec}``, ``{post}`` and ``{readme}`` are this
        build's tables."""
        return self._run(sql.SQL(query).format(**self._tables), params)

    def shared_rows(self, query: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        """Run *query* on tables that all builds share.

        They stay when this build is dropped, and would then answer that it holds nothing.
        Naming one of its own tables as well makes the query fail like every other read,
        and holds up a drop until the query has ended.
        """
        guarded = sql.SQL("WITH own AS (SELECT FROM {chunk}) {query}")
        return self._run(guarded.format(query=sql.SQL(query), **self._tables), params)

    # -- vector half -------------------------------------------------------

    def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        if query.query_embedding is None:
            logger.warning("vector_search called without query_embedding")
            return []
        where, params = _vector_filter_sql(query.filters)
        vector = _vector_literal(query.query_embedding)
        rows = self._run(
            sql.SQL(
                "WITH hit AS MATERIALIZED ("
                " SELECT id, embedding OPERATOR({pgvector}.<=>) %s::{pgvector}.vector AS distance"
                " FROM {vec}"
                " WHERE {where} ORDER BY distance, id LIMIT %s)"
                " SELECT {record}, hit.distance"
                " FROM hit JOIN {chunk} c USING (id) ORDER BY hit.distance, id"
            ).format(
                where=where,
                record=_RECORD,
                pgvector=sql.Identifier(self.pgvector),
                **self._tables,
            ),
            [vector, *params, query.limit],
        )
        results = []
        for row in rows:
            record = _record(row)
            # The round trip keeps the metadata this half returns the same as Chroma's.
            record = _metadata_to_record_fields(
                record.chunk_id, record.content, _record_to_metadata(record)
            )
            results.append(IndexResult(chunk=record, score=1.0 - row[9] / 2.0, match_type="vector"))
        return results

    # -- keyword half ------------------------------------------------------

    def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        if "chunk_id" in query.filters:
            return self._lookup(query.filters["chunk_id"])
        if query.filter_only:
            clauses, params = _filter_sql(query.filters)
            where = sql.SQL(" AND ").join(clauses)
            rows = self._select(where, params, query.limit) if clauses else []
        else:
            rows = self._ranked(query)
        return [
            IndexResult(
                chunk=_record(row),
                score=float(row[9]) if len(row) > 9 else 1.0,
                match_type="keyword",
            )
            for row in rows
        ]

    def _lookup(self, chunk_id: str) -> list[IndexResult]:
        """The record *chunk_id* with its README, read in one statement."""
        rows = self._run(
            sql.SQL(
                "SELECT {record}, r.text_json FROM {chunk} c"
                " LEFT JOIN {readme} r USING (readme_id) WHERE c.chunk_id = %s"
            ).format(record=_RECORD, **self._tables),
            [chunk_id],
        )
        results = []
        for row in rows:
            record = _record(row, keep_readme=True)
            restore_readme(record.metadata, row[9])
            results.append(IndexResult(chunk=record, score=1.0, match_type="keyword"))
        return results

    def _select(
        self, where: sql.SQL | sql.Composed, params: list[Any], limit: int
    ) -> list[tuple[Any, ...]]:
        return self._run(
            sql.SQL("SELECT {} FROM {} c WHERE {} ORDER BY c.id LIMIT %s").format(
                _RECORD, self._tables["chunk"], where
            ),
            [*params, limit],
        )

    def _ranked(self, query: IndexQuery) -> list[tuple[Any, ...]]:
        """Records with every word of the query, ranked as FTS5's ``bm25()`` does.

        A query word that the tokenizer splits (``push_frame``) is a phrase: its
        parts must follow each other, and it counts as one word.
        """
        words = [self._tokenizer.words(w.replace('"', "")) for w in query.query_text.split()]
        # FTS5 adds the score of a word once for each time that the query has it.
        phrases = Counter(tuple(w) for w in words if w)
        if not phrases:
            return []
        post, chunk = self._tables["post"], self._tables["chunk"]
        ctes: list[sql.Composed] = []
        params: list[Any] = []
        for i, terms in enumerate(phrases):
            hit = sql.Identifier(f"hit{i}")
            if len(terms) == 1:
                ctes.append(
                    sql.SQL("{} AS MATERIALIZED (SELECT id, tf FROM {} WHERE term = %s)").format(
                        hit, post
                    )
                )
                params.append(terms[0])
                continue
            # One join for each different term, however often the phrase repeats it.
            tables = {term: sql.Identifier(f"p{j}") for j, term in enumerate(dict.fromkeys(terms))}
            joins = [
                sql.SQL("JOIN {} {p} ON {p}.id = p0.id AND {p}.term = %s").format(post, p=table)
                for table in list(tables.values())[1:]
            ]
            follows = [
                sql.SQL("start + {} = ANY ({}.positions)").format(sql.Literal(j), tables[term])
                for j, term in enumerate(terms)
                if j
            ]
            ctes.append(
                sql.SQL(
                    "{} AS MATERIALIZED (SELECT p0.id, count(*)::int AS tf FROM {} p0 {},"
                    " unnest(p0.positions) AS start WHERE p0.term = %s AND {} GROUP BY p0.id)"
                ).format(hit, post, sql.SQL(" ").join(joins), sql.SQL(" AND ").join(follows))
            )
            params += [*list(tables)[1:], terms[0]]

        hits = [sql.Identifier(f"hit{i}") for i in range(len(phrases))]
        ctes.append(
            sql.SQL(
                "total AS MATERIALIZED (SELECT count(*)::float8 AS n, avg(len)::float8 AS len FROM {})"
            ).format(chunk)
        )
        ctes.append(
            sql.SQL("weight AS MATERIALIZED (SELECT n, len, {} FROM total)").format(
                sql.SQL(", ").join(
                    sql.SQL(
                        "(SELECT CASE WHEN df * 2 < n THEN ln((n - df + 0.5) / (df + 0.5))"
                        " ELSE 1e-6 END FROM (SELECT count(*)::float8 AS df FROM {}) f) AS {}"
                    ).format(hit, sql.Identifier(f"idf{i}"))
                    for i, hit in enumerate(hits)
                )
            )
        )
        score = sql.SQL(" + ").join(
            sql.SQL(
                "{} * (weight.{} * ({h}.tf * 2.2"
                " / ({h}.tf + 1.2 * (0.25 + 0.75 * c.len / weight.len))))"
            ).format(sql.Literal(count), sql.Identifier(f"idf{i}"), h=hit)
            for i, (hit, count) in enumerate(zip(hits, phrases.values(), strict=True))
        )
        clauses, filter_params = _filter_sql(query.filters)
        ctes.append(
            sql.SQL(
                "best AS MATERIALIZED (SELECT c.id, {} AS score FROM hit0 {} JOIN {} c"
                " ON c.id = hit0.id CROSS JOIN weight WHERE {} ORDER BY score DESC, c.id LIMIT %s)"
            ).format(
                score,
                sql.SQL(" ").join(
                    sql.SQL("JOIN {h} ON {h}.id = hit0.id").format(h=hit) for hit in hits[1:]
                ),
                chunk,
                sql.SQL(" AND ").join([*clauses, sql.SQL("true")]),
            )
        )
        return self._run(
            sql.SQL(
                "WITH {} SELECT {}, best.score FROM best JOIN {} c USING (id)"
                " ORDER BY best.score DESC, id"
            ).format(sql.SQL(", ").join(ctes), _RECORD, chunk),
            [*params, *filter_params, query.limit],
        )

    # -- counts and metadata -----------------------------------------------

    def metadata(self) -> dict[str, str]:
        return dict(
            self.shared_rows(
                "SELECT key, value FROM pipecat_hub.metadata WHERE build = %s", [self.build]
            )
        )

    def counts_by_repo(self) -> dict[str, int]:
        # As in the SQLite half: crawled docs have no repo and get their own key.
        return {
            DOCS_COUNT_KEY if repo is None else repo: count
            for repo, count in self.rows(
                "SELECT repo, count(*) FROM {chunk} WHERE repo IS NOT NULL OR content_type = 'doc'"
                " GROUP BY repo"
            )
        }

    def stats(self) -> dict[str, Any]:
        counts = dict(self.rows("SELECT content_type, count(*) FROM {chunk} GROUP BY content_type"))
        shas = self.rows(
            "SELECT DISTINCT commit_sha FROM {chunk} WHERE commit_sha IS NOT NULL ORDER BY 1"
        )
        return {
            "counts_by_type": counts,
            "total": sum(counts.values()),
            "commit_shas": [row[0] for row in shas],
        }

    def vector_count(self) -> int:
        return int(self.rows("SELECT count(*) FROM {vec}")[0][0])

    def vector_page(self, *, offset: int, limit: int, include: list[Any]) -> dict[str, Any]:
        rows = self.rows(
            "SELECT c.chunk_id, c.content, c.content_type, c.source_url, c.repo, c.path,"
            " c.commit_sha, c.indexed_at, c.metadata_json, v.embedding::text"
            " FROM {vec} v JOIN {chunk} c USING (id) ORDER BY id OFFSET %s LIMIT %s",
            [offset, limit],
        )
        page: dict[str, Any] = {"ids": [row[0] for row in rows]}
        if "documents" in include:
            page["documents"] = [row[1] for row in rows]
        if "metadatas" in include:
            page["metadatas"] = [_record_to_metadata(_record(row)) for row in rows]
        if "embeddings" in include:
            page["embeddings"] = [json.loads(row[9]) for row in rows]
        return page


# Whom the hub trusts with pgvector. `pg_database_owner`, which owns `public` since
# Postgres 15, stands for the owner of the database.
_TRUSTED_OWNERS = sql.SQL(
    "SELECT oid FROM pg_roles"
    " WHERE rolsuper OR rolname IN (current_user, 'pg_database_owner')"
    " UNION ALL SELECT datdba FROM pg_database WHERE datname = current_database()"
)
# Readers trust the owner of the index in any case.
_TRUSTED_BY_READERS = sql.SQL(
    "{} UNION ALL SELECT nspowner FROM pg_namespace WHERE nspname = 'pipecat_hub'"
).format(_TRUSTED_OWNERS)


def _pgvector_query(trusted: sql.SQL | sql.Composed) -> sql.Composed:
    """The schema that holds pgvector, which can be any, and what about it is not *trusted*.

    The owner of the schema can rename it, and the owner of the extension can move that to
    another one. Either could then put a `vector` of their own under the name that the hub
    writes in its statements. Someone who may only create objects in the schema cannot: the
    hub's types match pgvector's exactly, so an overload is never chosen.
    """
    return sql.SQL(
        "SELECT n.nspname, unsafe.what, unsafe.owner"
        " FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace"
        " LEFT JOIN LATERAL ("
        " SELECT o.what, pg_get_userbyid(o.owner) AS owner"
        " FROM (VALUES ('schema', n.nspowner), ('extension', e.extowner)) o (what, owner)"
        " WHERE o.owner NOT IN ({}) ORDER BY o.what DESC LIMIT 1) unsafe ON true"
        " WHERE e.extname = 'vector'"
    ).format(trusted)


def _checked_pgvector(location: str, schema: str, unsafe: str | None, owner: str | None) -> str:
    """*schema*, if its name can be written in a statement. The one place that decides it."""
    if unsafe is None:
        return schema
    if unsafe == "schema":
        problem = f"the schema {schema!r}, which holds it,"
        remedy = "move it to a schema of one of these: `ALTER EXTENSION vector SET SCHEMA <schema>`"
    else:
        problem, remedy = "the extension", "install it again as one of these"
    raise _untrusted(location, problem, owner, remedy)


def _untrusted(
    location: str, problem: str, owner: str | None, remedy: str
) -> IndexUnavailableError:
    # Only in the log: an MCP client gets the message.
    logger.warning("In the database at %s, %s belongs to the user %r", location, problem, owner)
    return IndexUnavailableError(
        f"The hub does not use pgvector in the database at {location}: {problem} belongs to "
        "another database user, who could make the hub run code with the rights of its own. "
        "It trusts its own user, superusers and the owner of the database. Have an "
        f"administrator {remedy} (docs/configuration.md)."
    )


# What `refresh` must not use: the owner of a table, or of the schema, can put code on it
# that runs with the rights of whoever writes to it (a trigger, or a view in its place).
# Superusers have those rights anyway. An owner cannot give such a table away.
_UNSAFE_OBJECTS = (
    "SELECT o.name, o.usable, r.rolname FROM ("
    " SELECT 'the schema pipecat_hub' AS name, nspowner AS owner, true AS usable"
    " FROM pg_namespace WHERE nspname = 'pipecat_hub'"
    " UNION ALL SELECT 'pipecat_hub.' || c.relname, c.relowner, c.relkind = 'r'"
    " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
    " WHERE n.nspname = 'pipecat_hub' AND c.relname = ANY (%s)"
    ") o LEFT JOIN pg_roles r ON r.oid = o.owner"
    " WHERE NOT o.usable OR (r.rolsuper OR r.rolname = current_user) IS NOT TRUE"
    # Only the first is named: the schema, if it is one of them, because whoever owns that
    # can replace every table in it.
    " ORDER BY o.name = 'the schema pipecat_hub' DESC, o.name"
)


def _live_build(conn: _Conn, location: str, address: str) -> tuple[int, str] | None:
    """The live build of *address* and the schema that holds pgvector. None when there is no
    build that this version can read. ``latest`` is the version that the database names."""
    named = "(SELECT version FROM pipecat_hub.latest WHERE %s = 'latest')"
    try:
        row = conn.execute(
            sql.SQL(
                "SELECT b.id, v.* FROM pipecat_hub.live l"
                " JOIN pipecat_hub.build b ON b.id = l.build LEFT JOIN ({}) v ON true"
                " WHERE l.address = {} AND b.format = %s"
            ).format(
                _pgvector_query(_TRUSTED_BY_READERS),
                sql.SQL(named if address == LATEST_SENTINEL else "%s"),
            ),
            (address, _FORMAT),
        ).fetchone()
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        return None  # nothing was ever written here
    if row is None:
        return None
    # Without pgvector, a schema where nobody can put another `vector`.
    return int(row[0]), _checked_pgvector(location, row[1] or "pg_catalog", row[2], row[3])


def _configure(conn: _Conn) -> None:
    # First, and for every session: names without a schema mean Postgres's own objects, and
    # never one that another user made in a schema that both can use. So pgvector's names
    # are always written with its schema. Unless it is listed, pg_temp comes first.
    conn.execute("SET search_path TO pg_catalog, pg_temp")
    # The driver reads times in this style only, and the role or the database can set another.
    # In UTC, as the embedded index gives them.
    conn.execute("SET datestyle TO ISO")
    conn.execute("SET timezone TO 'UTC'")
    # Compiling these short queries costs more than running them.
    conn.execute("SET jit = off")
    # Join in the order written: a keyword search joins one table for each word, and
    # looking for a better order took 0.6 s for 150 words, against 4 ms to run it.
    conn.execute("SET join_collapse_limit = 1")


@_home_shortened()
def _configure_reader(conn: _Conn) -> None:
    _configure(conn)
    # Parallel hash joins take memory that all sessions share, 64 MB in a container by
    # default. A few long queries at once used it up, and then others failed.
    conn.execute("SET max_parallel_workers_per_gather = 0")
    # A limit that the address, the role or the database sets is left as it is.
    conn.execute(
        "SELECT set_config('statement_timeout', %s, false)"
        " WHERE current_setting('statement_timeout') = '0'",
        (str(_READ_TIMEOUT_MS),),
    )


def _take_write_lock(conn: _Conn, location: str, *, versions: bool) -> None:
    """Hold the lock of every build of a version, or that of ``refresh``, for this session."""
    row = conn.execute(
        "SELECT pg_try_advisory_lock(hashtextextended('pipecat_hub:' || %s, 0))",
        ("versions" if versions else LOCAL_INDEX,),
    ).fetchone()
    if row is None or not row[0]:
        what = "build of a version" if versions else "`refresh`"
        raise RefreshInProgressError(
            f"Another {what} is already writing to {location}. Wait for it to finish."
        )


def _refuse_unsafe_objects(conn: _Conn, location: str, *, command: str) -> None:
    unsafe = conn.execute(_UNSAFE_OBJECTS, (list(_SHARED_TABLES),)).fetchone()
    if unsafe is None:
        return
    name, usable, owner = unsafe
    problem = f"belongs to the database user {owner!r}" if usable else "is not a table"
    raise IndexUnavailableError(
        f"`{command}` does not write to the database at {location}: {name} {problem}. "
        "It uses only what its own user or a superuser made there, because the owner could "
        "make it run code with its user's rights. If the index is that user's, run "
        f"`{command}` as that user. If not, have an administrator check who made it and run "
        "`DROP SCHEMA pipecat_hub CASCADE`. That also deletes every version that `builds create` "
        f"made, and the next `{command}` builds only its own index (docs/configuration.md)."
    )


class PostgresIndexStore(NoVersion):
    """The writer that ``refresh`` uses, with ``IndexStore``'s methods.

    Everything goes to one unpublished build over one connection, whose session
    holds an advisory lock, so two machines cannot refresh one database at once.
    All versions share one lock, apart from that of ``refresh``: only one of them is
    built at a time.
    """

    def __init__(
        self,
        storage: StorageConfig,
        *,
        reset: bool = False,
        address: str = LOCAL_INDEX,
    ) -> None:
        """Start a build of *address* to write to, as a copy of the live one.

        After *reset*, or beside a live one of another format, it starts empty. The live one
        stays until :meth:`publish`. What an interrupted refresh left is dropped, never read.
        """
        url, self.location = _parse_url(storage)
        self._address = address
        self._published = False
        self._command = "refresh" if address == LOCAL_INDEX else "builds create"
        self._lock = threading.RLock()
        self._tokenizer = _Tokenizer()
        try:
            self._conn: _Conn = _Connection.connect(url, **_connect_options(url))
        except psycopg.Error as exc:
            raise _unavailable(self.location, exc) from exc
        try:
            self._prepare(reset)
        except psycopg.Error as exc:
            self._conn.close()
            raise _unavailable(self.location, exc) from exc
        except BaseException:
            self._conn.close()
            raise

    def _prepare(self, reset: bool) -> None:
        conn = self._conn
        _configure(conn)
        encoding = conn.info.parameter_status("server_encoding")
        if encoding not in _ENCODINGS:
            raise IndexUnavailableError(
                f"The database at {self.location} has the encoding {encoding}, which lacks "
                "characters that the docs and the code use. Have an administrator run `CREATE "
                "DATABASE <name> ENCODING 'UTF8' LOCALE 'C' TEMPLATE template0`, and name that "
                "one in PIPECAT_HUB_DATABASE_URL (docs/configuration.md)."
            )
        # Limits that the role or the database sets are for readers. A refresh copies whole
        # tables, and its session is idle while it fetches and embeds a source.
        conn.execute(
            "SELECT set_config(name, '0', false) FROM pg_settings WHERE name = ANY (%s)",
            (list(_LIMITS),),
        )
        # The server's side too: it holds the lock until it notices that this machine is gone.
        for name in ("keepalives_idle", "keepalives_interval", "keepalives_count"):
            conn.execute(f"SET tcp_{name} = {_KEEPALIVE[name]:d}")
        _take_write_lock(conn, self.location, versions=self._address != LOCAL_INDEX)
        # A `refresh` and a build of a version hold different locks, so both can get here at
        # once, and even IF NOT EXISTS fails if another session makes the same object meanwhile.
        # If a statement in between fails, the connection is closed, which releases this too.
        conn.execute("SELECT pg_advisory_lock(hashtextextended('pipecat_hub:setup', 0))")
        pgvector = self._find_pgvector()
        # Also looked up first: even with IF NOT EXISTS it needs CREATE on the database.
        if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = 'pipecat_hub'").fetchone():
            conn.execute("CREATE SCHEMA pipecat_hub")
        _refuse_unsafe_objects(conn, self.location, command=self._command)
        for statement in _SETUP:
            conn.execute(statement)
        # Again, because IF NOT EXISTS also accepts what someone else made until then. From
        # here on only the owners just checked can replace a table.
        _refuse_unsafe_objects(conn, self.location, command=self._command)
        conn.execute("SELECT pg_advisory_unlock(hashtextextended('pipecat_hub:setup', 0))")

        # Before the copy, which needs the space.
        self._drop_old_builds()
        live = _live_build(conn, self.location, self._address)
        row = conn.execute(
            "SELECT b.format FROM pipecat_hub.live l JOIN pipecat_hub.build b ON b.id = l.build"
            " WHERE l.address = %s",
            (self._address,),
        ).fetchone()
        #: Whether the live build is in a format that this version does not read.
        self.live_is_other_format = row is not None and row[0] != _FORMAT
        if self.live_is_other_format:
            # Else a repo that this run does not configure would vanish without a word: only a
            # build that was copied from the live one names it.
            logger.warning(
                "The live index in %s is in the format of another version of the hub, so nothing "
                "can be taken from it. This refresh indexes every configured source again. A repo "
                "that is in the live index but not configured in this run will be missing",
                self.location,
            )
        self._live = (
            None if live is None else _BuildReader(live[0], pgvector, self._run, self._tokenizer)
        )
        # What a source goes back to when this refresh does not complete it. After
        # `--reset-index` that is nothing: the new index lacks it.
        self._fallback = None if reset else self._live
        build = self._create(None if self._fallback is None else self._fallback.build, pgvector)
        self._reader = _BuildReader(build, pgvector, self._run, self._tokenizer)
        self._find_next_id()
        logger.info("Writing index build %d in %s", build, self.location)

    def _find_pgvector(self) -> str:
        """The schema that holds pgvector, which is installed if it is missing."""
        # Looked up first, because creating one that exists can still need
        # rights that the role may lack.
        found = self._installed_pgvector()
        if found is None:
            try:
                with self._conn.transaction():
                    found = self._install_pgvector()
            except psycopg.Error as exc:
                raise IndexUnavailableError(
                    f"The database at {self.location} needs the pgvector extension, and it "
                    f"could not be created: {str(exc).strip()}. Install pgvector on the server, "
                    "then run `CREATE EXTENSION vector` in this database as an administrator."
                ) from exc
        return found

    def _installed_pgvector(self) -> str | None:
        row = self._conn.execute(_pgvector_query(_TRUSTED_OWNERS)).fetchone()
        return None if row is None else _checked_pgvector(self.location, *row)

    def _install_pgvector(self) -> str:
        """Install pgvector where this user's new objects go, if that is a safe place."""
        conn = self._conn
        conn.execute("SET LOCAL search_path TO DEFAULT")
        row = conn.execute("SELECT pg_catalog.current_schema()").fetchone()
        conn.execute("SET LOCAL search_path TO pg_catalog, pg_temp")
        schema = "" if row is None or row[0] is None else str(row[0])
        # Before the extension's script runs there.
        owner = conn.execute(
            sql.SQL(
                "SELECT pg_get_userbyid(nspowner), nspowner IN ({}) FROM pg_namespace"
                " WHERE nspname = %s"
            ).format(_TRUSTED_OWNERS),
            (schema,),
        ).fetchone()
        if owner is None:
            raise IndexUnavailableError(
                f"The database at {self.location} needs the pgvector extension, and the search "
                "path of the hub's user names no schema to create it in. Have an administrator "
                "run `CREATE EXTENSION vector SCHEMA public` in this database."
            )
        if not owner[1]:
            raise _untrusted(
                self.location,
                f"the schema {schema!r}, where it would be installed,",
                owner[0],
                "run `CREATE EXTENSION vector SCHEMA public` in this database",
            )
        conn.execute(sql.SQL("CREATE EXTENSION vector SCHEMA {}").format(sql.Identifier(schema)))
        found = self._installed_pgvector()
        assert found is not None  # nosec B101 - it was just created
        return found

    def _find_next_id(self) -> None:
        self._next_id = int(self._reader.rows("SELECT coalesce(max(id), 0) + 1 FROM {chunk}")[0][0])

    def _create(self, source: int | None, pgvector: str) -> int:
        conn = self._conn
        # A number that no other build ever has, not even one of a schema that was dropped or
        # of a restored backup. So a read by number finds that build or nothing.
        build = secrets.randbits(63)
        tables = _names(build)
        with conn.transaction():
            conn.execute(
                # Format 2 and older made `id` an identity column.
                "INSERT INTO pipecat_hub.build (id, address, format) OVERRIDING SYSTEM VALUE"
                " VALUES (%s, %s, %s)",
                (build, self._address, _FORMAT),
            )
            for statement in _BUILD_TABLES:
                conn.execute(sql.SQL(statement).format(pgvector=sql.Identifier(pgvector), **tables))
            if source is not None:
                self._copy(source, build, sql.SQL("true"), [], after=0)
                conn.execute(
                    "INSERT INTO pipecat_hub.metadata (build, key, value)"
                    " SELECT %s, key, value FROM pipecat_hub.metadata WHERE build = %s",
                    (build, source),
                )
        return build

    def _copy(
        self, source: int, build: int, where: sql.SQL, params: list[Any], *, after: int
    ) -> None:
        """Copy the records that match *where* from the build *source* to *build*.

        They keep their order and are numbered *after* + 1, + 2 and so on, whatever gaps
        they had. So the ids of a build never exceed the records it was given, however many
        refreshes came before.
        """
        old, new = _names(source), _names(build)
        # First, so that no chunk is there without its README. Another source may have it already.
        self._conn.execute(
            sql.SQL(
                "INSERT INTO {to} (readme_id, text_json) SELECT readme_id, text_json FROM {readme}"
                " WHERE readme_id IN (SELECT readme_id FROM {chunk} WHERE {where})"
                " ON CONFLICT DO NOTHING"
            ).format(to=new["readme"], readme=old["readme"], chunk=old["chunk"], where=where),
            params,
        )
        for name, columns in _COPIED.items():
            self._conn.execute(
                sql.SQL(
                    "WITH number AS MATERIALIZED ("
                    " SELECT id AS old, %s + row_number() OVER (ORDER BY id) AS new"
                    " FROM {chunk} WHERE {where})"
                    " INSERT INTO {to} ({columns}) SELECT number.new{others}"
                    " FROM {table} t JOIN number ON number.old = t.id"
                ).format(
                    chunk=old["chunk"],
                    where=where,
                    to=new[name],
                    columns=sql.SQL(columns),
                    others=sql.SQL(columns.removeprefix("id")),
                    table=old[name],
                ),
                [after, *params],
            )

    def _drop(self, build: int) -> None:
        with self._conn.transaction():
            for table in _names(build).values():
                self._conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))
            self._conn.execute("DELETE FROM pipecat_hub.build WHERE id = %s", (build,))

    @contextlib.contextmanager
    def _using(self) -> Iterator[_Conn]:
        with self._lock:
            try:
                yield self._conn
            except (psycopg.DataError, psycopg.IntegrityError):
                raise  # about the records of one source
            except psycopg.Error as exc:
                raise DatabaseLostError(
                    f"The index database at {self.location} stopped working during "
                    f"`{self._command}`: {str(exc).strip()}. The live index is unchanged; run "
                    "the command again."
                ) from exc

    @contextlib.contextmanager
    def _going_live(self) -> Iterator[_Conn]:
        """The transaction that changes which build is live.

        When the connection ends during its commit, the server may have done it or not. The
        error then names both outcomes.
        """
        committing = False
        try:
            with self._using() as conn, conn.transaction():
                yield conn
                committing = True
        except DatabaseLostError as exc:
            if not committing:
                raise
            raise DatabaseLostError(
                f"The index database at {self.location} stopped working at the end of "
                f"`{self._command}`: {str(exc.__cause__).strip()}. Either the index from before is "
                "still live, or the new one is. `pipecat-context-hub "
                f"{'status' if self._address == LOCAL_INDEX else 'builds show'}` shows which; run "
                "the command again to be sure."
            ) from exc.__cause__

    def _run(self, query: sql.Composed, params: Sequence[Any]) -> list[tuple[Any, ...]]:
        with self._using() as conn:
            return conn.execute(query, params).fetchall()

    #: For ``IndexStore``'s callers. Here a record and its vector are written together.
    vector_empty = False

    # -- writes ------------------------------------------------------------

    async def upsert(self, records: list[ChunkedRecord]) -> int:
        """Insert or replace records. Returns how many were written with a vector."""
        return await asyncio.to_thread(self._upsert, records)

    def _upsert(self, records: list[ChunkedRecord]) -> int:
        for start in range(0, len(records), _BATCH):
            # A later record with the same id wins, as an upsert one by one would have it.
            batch = {r.chunk_id: r for r in records[start : start + _BATCH]}
            with self._using() as conn, conn.transaction():
                self._write(conn, list(batch.values()))
        missing = sum(record.embedding is None for record in records)
        if missing:
            logger.warning("%d records have no embedding; only keyword search finds them", missing)
        return len(records) - missing

    def _write(self, conn: _Conn, records: list[ChunkedRecord]) -> None:
        tables = _names(self._reader.build)
        # A replaced record keeps its id, which breaks ties between equal scores.
        ids: dict[str, int] = dict(
            self._reader.rows(
                "SELECT chunk_id, id FROM {chunk} WHERE chunk_id = ANY (%s)",
                [[record.chunk_id for record in records]],
            )
        )
        self._delete_ids(conn, list(ids.values()))
        for record in records:
            if record.chunk_id not in ids:
                ids[record.chunk_id] = self._next_id
                self._next_id += 1
        contents = [_text(record.content) for record in records]
        terms = self._tokenizer.positions(contents)
        # Before the chunks that refer to them.
        self._write_readmes(conn, records)

        copy_into = sql.SQL("COPY {} ({}) FROM STDIN")
        columns = sql.SQL(_CHUNK_COLUMNS)
        with conn.cursor().copy(copy_into.format(tables["chunk"], columns)) as out:
            for record, content, found in zip(records, contents, terms, strict=True):
                # Made only when its row is sent: the metadata has no size limit, and a batch
                # must not hold it a second time.
                metadata_json, readme_id, _ = split_readme(record.metadata)
                out.write_row(
                    (
                        ids[record.chunk_id],
                        record.chunk_id,
                        content,
                        record.content_type,
                        record.source_url,
                        record.repo,
                        record.path,
                        record.commit_sha,
                        record.indexed_at,
                        metadata_json,
                        readme_id,
                        sum(map(len, found.values())),
                    )
                )
        columns = sql.SQL("id, filters, embedding")
        with conn.cursor().copy(copy_into.format(tables["vec"], columns)) as out:
            for record in records:
                if record.embedding is None:
                    continue
                out.write_row(
                    (
                        ids[record.chunk_id],
                        _jsonb(_filter_values(record)),
                        _vector_literal(record.embedding),
                    )
                )
        columns = sql.SQL("term, id, tf, positions")
        with conn.cursor().copy(copy_into.format(tables["post"], columns)) as out:
            for record, found in zip(records, terms, strict=True):
                for term, positions in found.items():
                    out.write_row((term, ids[record.chunk_id], len(positions), positions))

    def _write_readmes(self, conn: _Conn, records: list[ChunkedRecord]) -> None:
        """Store each README of *records* once.

        Every record can have another one, of up to 800 kB in its stored form. So that form is
        made only when it is sent, and no list of them is built.
        """
        with conn.cursor() as cursor:
            # It takes the next one only when it has passed on the one before.
            cursor.executemany(
                sql.SQL(
                    "INSERT INTO {} (readme_id, text_json) VALUES (%s, %s) ON CONFLICT DO NOTHING"
                ).format(_names(self._reader.build)["readme"]),
                different_readmes(record.metadata for record in records),
            )

    def _delete_ids(self, conn: _Conn, ids: list[int]) -> None:
        if not ids:
            return
        tables = _names(self._reader.build)
        # The numbered tables. `publish` deletes the READMEs that no chunk refers to any more.
        for name in _COPIED:
            conn.execute(sql.SQL("DELETE FROM {} WHERE id = ANY (%s)").format(tables[name]), (ids,))

    async def _delete_found(self, query: str, value: str) -> int:
        """Delete the records whose ids *query* selects. Returns how many."""

        def delete() -> int:
            with self._using() as conn, conn.transaction():
                ids = [row[0] for row in self._reader.rows(query, [value])]
                self._delete_ids(conn, ids)
                return len(ids)

        return await asyncio.to_thread(delete)

    async def delete_by_content_type(self, content_type: str, *, without_repo: bool = False) -> int:
        """Delete by type; *without_repo* spares records that belong to a repo."""
        query = "SELECT id FROM {chunk} WHERE content_type = %s"
        return await self._delete_found(
            f"{query} AND repo IS NULL" if without_repo else query, content_type
        )

    async def delete_by_repo(self, repo: str) -> int:
        return await self._delete_found("SELECT id FROM {chunk} WHERE repo = %s", repo)

    async def delete_by_source(self, source_url: str) -> int:
        return await self._delete_found("SELECT id FROM {chunk} WHERE source_url = %s", source_url)

    def set_metadata(self, key: str, value: str) -> None:
        self.set_metadata_batch({key: value})

    def delete_metadata(self, key: str) -> None:
        self.set_metadata_batch({}, delete_keys=[key])

    def set_metadata_batch(self, pairs: dict[str, str], *, delete_keys: Iterable[str] = ()) -> None:
        build = self._reader.build
        with self._using() as conn, conn.transaction(), conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO pipecat_hub.metadata (build, key, value) VALUES (%s, %s, %s)"
                " ON CONFLICT (build, key) DO UPDATE SET value = excluded.value",
                [(build, key, _text(value)) for key, value in pairs.items()],
            )
            cursor.execute(
                "DELETE FROM pipecat_hub.metadata WHERE build = %s AND key = ANY (%s)",
                (build, list(delete_keys)),
            )

    def fallback_metadata(self) -> dict[str, str]:
        """The metadata of the build that :meth:`restore` takes sources from."""
        return {} if self._fallback is None else self._fallback.metadata()

    def live_sources(self) -> tuple[dict[str, int], dict[str, str]]:
        """The records of each source in the live build, and its metadata, also after a reset."""
        if self._live is None:
            return {}, {}
        return self._live.counts_by_repo(), self._live.metadata()

    def restore(self, repo: str | None, metadata_keys: Iterable[str], *, from_live: bool) -> None:
        """Delete *repo*'s records (None: the crawled docs) and *metadata_keys*, and put
        the live build's in their place if *from_live*, in one transaction."""
        with self._using() as conn, conn.transaction():
            live = self._fallback if from_live else None
            self._restore(conn, live, repo, list(metadata_keys))
        self._find_next_id()

    def _restore(
        self, conn: _Conn, live: _BuildReader | None, repo: str | None, keys: list[str]
    ) -> None:
        where = sql.SQL("content_type = 'doc' AND repo IS NULL" if repo is None else "repo = %s")
        params: list[Any] = [] if repo is None else [repo]
        build = _names(self._reader.build)
        found = sql.SQL("SELECT id FROM {} WHERE {}").format(build["chunk"], where)
        self._delete_ids(conn, [row[0] for row in conn.execute(found, params)])
        if live is not None:  # also what another source holds under an id of this one
            found = sql.SQL(
                "SELECT id FROM {} WHERE chunk_id IN (SELECT chunk_id FROM {} WHERE {})"
            ).format(build["chunk"], _names(live.build)["chunk"], where)
            self._delete_ids(conn, [row[0] for row in conn.execute(found, params)])
        conn.execute(
            "DELETE FROM pipecat_hub.metadata WHERE build = %s AND key = ANY (%s)",
            (self._reader.build, keys),
        )
        if live is None:
            return
        last = self._reader.rows("SELECT coalesce(max(id), 0) FROM {chunk}")[0][0]
        self._copy(live.build, self._reader.build, where, params, after=last)
        conn.execute(
            "INSERT INTO pipecat_hub.metadata (build, key, value) SELECT %s, key, value"
            " FROM pipecat_hub.metadata WHERE build = %s AND key = ANY (%s)",
            (self._reader.build, live.build, keys),
        )

    def compact_vector(self) -> int:
        """Nothing to compact: there is no graph. Returns the records held."""
        return self.vector_count()

    def discard(self) -> None:
        """Drop this build, so that the live one stays."""
        self.drop()
        logger.warning("The new index has no records, so the live one was not replaced")
        if self.live_is_other_format:
            logger.warning(
                "The live index is in the format of another version of the hub. Servers of that "
                "version still answer from it, also from repos that are excluded by now. This "
                "version has no index until a `refresh` finds something to index"
            )

    def drop(self) -> None:
        """Drop this build, unless it is live. What is live stays."""
        if self._published:
            return
        with self._using():
            self._drop(self._reader.build)

    def publish(self, also: Callable[[_Conn, int], None] | None = None) -> None:
        """Make this build the live one, in one transaction, also if it has no records.

        The build it replaces is kept, because searches may still be reading it;
        older ones are dropped. *also* gets the connection and the number of the build, and
        writes in the same transaction: if it raises, nothing of this happens.
        """
        build = self._reader.build
        if self._reader.stats()["total"] == 0:
            logger.warning(
                "The new index has no records, so searches answer that there is no index"
            )
        tables = _names(build)
        with self._using() as conn:
            # Here and not at each delete: nobody reads a build before it is published.
            conn.execute(
                sql.SQL(
                    "DELETE FROM {readme} r WHERE NOT EXISTS"
                    " (SELECT FROM {chunk} c WHERE c.readme_id = r.readme_id)"
                ).format(**tables)
            )
            for table in tables.values():
                conn.execute(sql.SQL("VACUUM (ANALYZE) {}").format(table))
        with self._going_live() as conn:
            conn.execute(
                "UPDATE pipecat_hub.build SET published_at = now() WHERE id = %s", (build,)
            )
            conn.execute(
                "INSERT INTO pipecat_hub.live (address, build) VALUES (%s, %s)"
                " ON CONFLICT (address) DO UPDATE"
                " SET previous = live.build, build = excluded.build",
                (self._address, build),
            )
            if also is not None:
                also(conn, build)
        self._published = True
        logger.info("Published index build %d in %s", build, self.location)
        self._drop_old_builds()

    def _drop_old_builds(self) -> None:
        """Drop every build but the live one and the one before it, which searches may still
        be reading.

        The others are what an interrupted refresh left, published or not. A failure does
        not stop the refresh, and the next one tries again.

        A build of a version does this for all versions, because nothing may ever build the
        interrupted one again once it is frozen. They share one write lock, so none of them is
        being built now. The builds of ``refresh``, which has another lock, are left alone.
        """

        def failed(exc: psycopg.Error) -> None:
            logger.warning(
                "An old copy of the index could not be deleted yet (%s). "
                "The next refresh tries again",
                redact_home_in_text(str(exc).strip()),
            )

        with self._lock:
            try:
                old = self._conn.execute(
                    "SELECT b.id FROM pipecat_hub.build b"
                    " LEFT JOIN pipecat_hub.live l USING (address)"
                    " WHERE (b.address = %s) = %s AND b.id IS DISTINCT FROM l.build"
                    " AND b.id IS DISTINCT FROM l.previous",
                    (LOCAL_INDEX, self._address == LOCAL_INDEX),
                ).fetchall()
            except psycopg.Error as exc:
                failed(exc)
                return
            for (build,) in old:
                try:
                    with self._conn.transaction():
                        self._conn.execute(f"SET LOCAL lock_timeout = {_DROP_WAIT_MS:d}")
                        self._drop(build)
                except psycopg.Error as exc:
                    failed(exc)

    # -- reads of the build being written ----------------------------------

    def snapshot(self) -> PostgresIndexStore:
        return self

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        return await asyncio.to_thread(self._reader.vector_search, query)

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        return await asyncio.to_thread(self._reader.keyword_search, query)

    def get_metadata(self, key: str) -> str | None:
        return self.get_all_metadata().get(key)

    def get_all_metadata(self) -> dict[str, str]:
        return self._reader.metadata()

    def get_counts_by_repo(self) -> dict[str, int]:
        return self._reader.counts_by_repo()

    def get_index_stats(self) -> dict[str, Any]:
        return self._reader.stats()

    def record_digest(self) -> str:
        """A SHA-256 over every record: its text, README and metadata, in the order of the
        ids that the ingesters gave. Not the time of indexing, nor anything derived. The id of
        a README is a hash of its text."""
        digest = hashlib.sha256()
        last = ""
        while True:
            page = self._reader.rows(
                "SELECT c.chunk_id, c.content, c.content_type, c.source_url, c.repo, c.path,"
                " c.commit_sha, c.metadata_json, c.readme_id FROM {chunk} c"
                ' WHERE c.chunk_id COLLATE "C" > %s ORDER BY c.chunk_id COLLATE "C" LIMIT 1000',
                [last],
            )
            if not page:
                return digest.hexdigest()
            for row in page:
                digest.update(json.dumps(row).encode() + b"\n")
            last = page[-1][0]

    def get_commits_by_repo(self) -> dict[str, list[str | None]]:
        """Every commit that the records of a repo name."""
        found: dict[str, list[str | None]] = {}
        for repo, commit in self._reader.rows(
            "SELECT DISTINCT repo, commit_sha FROM {chunk} WHERE repo IS NOT NULL ORDER BY 1, 2"
        ):
            found.setdefault(repo, []).append(commit)
        return found

    def vector_count(self) -> int:
        return self._reader.vector_count()

    def close(self) -> None:
        """End the session, which also releases the advisory lock."""
        with self._lock:
            self._conn.close()


class _Snapshot:
    """Reads that all come from the build that was live at the first one."""

    def __init__(self, index: PostgresServingIndex) -> None:
        self.index = index
        self._lock = threading.Lock()
        self._reader: _BuildReader | None = None
        self._deadline: float | None = None
        #: The last refusal of a read, which a caller may have swallowed.
        self.refused: IndexUnavailableError | None = None

    def snapshot(self) -> _Snapshot:
        return self

    def reader(self) -> _BuildReader:
        with self._lock:
            if self._reader is None:
                self._reader = self.index._latest_reader()
            return self._reader

    def served_version(self) -> ServedVersion | None:
        if self.index._address == LOCAL_INDEX:
            return None
        reader = self.reader()
        found = reader.shared_rows(
            "SELECT v.name, v.state = 'frozen', v.checked_at, b.published_at"
            " FROM pipecat_hub.build b JOIN pipecat_hub.version v ON v.name = b.address"
            " WHERE b.id = %s",
            [reader.build],
        )
        return ServedVersion(*found[0]) if found else None

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        return await self._search(lambda: self.reader().vector_search(query))

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        def read() -> list[IndexResult]:
            return self.reader().keyword_search(query)

        # A lookup is one record or a page of the docs. All chunks of a file can take as long
        # as a search.
        if "chunk_id" in query.filters or (query.filter_only and "source_url" not in query.filters):
            return await asyncio.to_thread(read)
        return await self._search(read)

    async def _search(self, read: Callable[[], list[IndexResult]]) -> list[IndexResult]:
        """Run *read* on one of the threads for slow reads. It starts no query once this search
        took too long."""
        if self._deadline is None:
            self._deadline = time.monotonic() + _SEARCH_TIMEOUT_SECS
        deadline = self._deadline

        def in_time() -> list[IndexResult]:
            token = _DEADLINE.set(deadline)
            try:
                return read()
            finally:
                _DEADLINE.reset(token)

        try:
            running = asyncio.get_running_loop().run_in_executor(self.index._searches, in_time)
        except RuntimeError as exc:  # the threads are gone: close() was called
            raise IndexUnavailableError(_CLOSED) from exc
        return await running


# The tool call, or the block of reads, that this code runs in. Threads and tasks that
# are started with a copy of the context share its snapshot.
_CALL: ContextVar[_Snapshot | None] = ContextVar("pipecat_hub_postgres_call", default=None)
# When the search that this thread works for has to end, on the monotonic clock.
_DEADLINE: ContextVar[float | None] = ContextVar("pipecat_hub_postgres_deadline", default=None)


def _require_time_left() -> None:
    deadline = _DEADLINE.get()
    if deadline is not None and time.monotonic() > deadline:
        raise IndexUnavailableError(_TOO_SLOW)


class PostgresServingIndex:
    """The reader for ``serve``, the one-shot commands and the dashboard scripts.

    It follows the live build, so it needs no reopening after a refresh and
    stays available during one. The build before the live one is kept, so a
    call that a refresh overtakes still finishes on the build it began with.
    """

    def __init__(self, storage: StorageConfig) -> None:
        url, self.location = _parse_url(storage)
        self._address = _index_address(storage)
        self._tokenizer = _Tokenizer()
        self._pinned: _BuildReader | None = None
        self._counts: dict[str, tuple[object, Any]] = {}
        #: The last build that was found to have records.
        self._not_empty: int | None = None
        self._lock = threading.Lock()
        self._closed = False
        # Every slow read runs here, so together they hold no more connections than this.
        self._searches = ThreadPoolExecutor(
            max_workers=_SEARCH_CONNECTIONS, thread_name_prefix="hub-postgres-search"
        )
        # Opens on first use, and replaces connections that the server dropped.
        self._pool: ConnectionPool[_Connection] = ConnectionPool(
            url,
            connection_class=_Connection,
            min_size=0,
            max_size=_POOL_SIZE,
            open=False,
            timeout=_CONNECT_TIMEOUT_SECS,
            # The pool retries at growing intervals and starts no other attempt
            # meanwhile. Give up early, so that the next call after an outage connects.
            reconnect_timeout=_CONNECT_TIMEOUT_SECS,
            configure=_configure_reader,
            check=ConnectionPool.check_connection,
            kwargs=_connect_options(url),
        )
        try:
            # Reports why a connection fails; the pool only says that it timed out.
            _Connection.connect(url, connect_timeout=_CONNECT_TIMEOUT_SECS).close()
        except psycopg.Error as exc:
            raise _unavailable(self.location, exc) from exc
        self._pool.open()

    # -- lifecycle ---------------------------------------------------------

    def open_now(self) -> None:
        """Check that a build is live. Raises ``IndexUnavailableError`` with the reason."""
        self._live_reader()

    def pin(self) -> None:
        """Read only the build that is live now, for as long as this index is open.

        For a command or an export, whose reads together give one result.
        """
        self._pinned = self._live_reader()

    def unavailable_reason(self) -> str | None:
        """Gate run before every tool call: a message to answer with, or None."""
        try:
            self.open_now()
        except IndexUnavailableError as exc:
            return str(exc)
        return None

    def close(self, wait_secs: float = 0.0) -> bool:
        """Refuse new reads and close the pool, waiting at most *wait_secs* for running ones.

        ``False`` if some were still running. They finish on their own connections.
        """
        self._closed = True
        self._searches.shutdown(wait=False)
        deadline = time.monotonic() + max(wait_secs, 0.0)
        while (busy := self._busy()) and time.monotonic() < deadline:
            time.sleep(0.01)
        self._pool.close(timeout=max(deadline - time.monotonic(), 0.1))
        return not busy

    def _busy(self) -> bool:
        stats = self._pool.get_stats()
        return stats.get("pool_size", 0) > stats.get("pool_available", 0)

    # -- reads -------------------------------------------------------------

    def _run(self, query: sql.Composed, params: Sequence[Any]) -> list[tuple[Any, ...]]:
        return self._with_connection(lambda conn: conn.execute(query, params).fetchall())

    def _run_unlimited(self, query: sql.Composed, params: Sequence[Any]) -> list[tuple[Any, ...]]:
        def work(conn: _Conn) -> list[tuple[Any, ...]]:
            with conn.transaction():
                conn.execute("SET LOCAL statement_timeout = 0")
                return conn.execute(query, params).fetchall()

        return self._with_connection(work)

    def _with_connection(self, work: Callable[[_Conn], _T]) -> _T:
        try:
            return self._work(work)
        except IndexUnavailableError as exc:
            self.snapshot().refused = exc
            raise

    def _work(self, work: Callable[[_Conn], _T]) -> _T:
        if self._closed:
            raise IndexUnavailableError(_CLOSED)
        _require_time_left()
        try:
            with self._pool.connection() as conn:
                _require_time_left()  # the wait for a connection can be long
                return work(conn)
        except psycopg.errors.UndefinedTable as exc:
            # Two refreshes finished during one search, so its build is gone.
            raise IndexUnavailableError(
                "The Pipecat context index was replaced during this call. Retry it."
            ) from exc
        except psycopg.errors.InsufficientPrivilege as exc:
            # Each refresh creates new tables, so a grant on the old ones is not enough.
            _log_reason(self.location, exc)
            raise IndexUnavailableError(
                f"The database user may not read the index at {self.location}. "
                "Grant it USAGE on the schema pipecat_hub and on the one that holds pgvector, "
                "and SELECT on the tables of pipecat_hub, with default privileges for those of "
                "later refreshes (docs/configuration.md)."
            ) from exc
        except psycopg.errors.QueryCanceled as exc:
            _log_reason(self.location, exc)
            raise IndexUnavailableError(_TOO_SLOW) from exc
        except (psycopg.Error, PoolTimeout) as exc:
            raise _unavailable(self.location, exc) from exc

    def _live_reader(self) -> _BuildReader:
        """The build that this call reads."""
        return self.snapshot().reader()

    def _latest_reader(self) -> _BuildReader:
        if self._pinned is not None:
            return self._pinned
        live = self._with_connection(lambda conn: _live_build(conn, self.location, self._address))
        if live is None:
            raise _not_built(self.location, self._address)
        reader = _BuildReader(*live, self._run, self._tokenizer)
        if reader.build != self._not_empty:  # a live build never changes
            if not reader.rows("SELECT 1 FROM {chunk} LIMIT 1"):
                raise _not_built(self.location, self._address)
            self._not_empty = reader.build
        return reader

    def snapshot(self) -> _Snapshot:
        call = _CALL.get()
        return call if call is not None and call.index is self else _Snapshot(self)

    async def vector_search(self, query: IndexQuery) -> list[IndexResult]:
        return await self.snapshot().vector_search(query)

    async def keyword_search(self, query: IndexQuery) -> list[IndexResult]:
        return await self.snapshot().keyword_search(query)

    @contextlib.contextmanager
    def one_call(self) -> Iterator[None]:
        """Every read inside the block comes from one build, also in the threads and tasks
        that it starts. Inside another such block, from the build of that one.

        It holds nothing between its reads, so it can surround a whole tool call.
        """
        token = _CALL.set(self.snapshot())
        try:
            yield
        finally:
            _CALL.reset(token)

    @contextlib.contextmanager
    def one_state(self) -> Iterator[None]:
        """:meth:`one_call` for reads whose results are combined: if one of them was refused,
        the block fails, even where the caller has swallowed that."""
        with self.one_call():
            call = self.snapshot()
            before = call.refused
            yield
            if call.refused is not None and call.refused is not before:
                raise call.refused

    def get_all_metadata(self) -> dict[str, str]:
        return self._live_reader().metadata()

    def served_version(self) -> ServedVersion | None:
        """The version whose build this call reads. None for the index of ``refresh``."""
        return self.snapshot().served_version()

    def deprecation_map_json(self) -> str | None:
        """The deprecation map stored with a versioned build. Only
        ``reopening.load_deprecation_map`` asks for it, and not for the index of ``refresh``."""
        reader = self._live_reader()
        found = reader.shared_rows(
            "SELECT deprecation_map_json FROM pipecat_hub.locked_build WHERE build = %s",
            [reader.build],
        )
        return str(found[0][0]) if found else None

    def get_index_stats(self) -> dict[str, Any]:
        return self._counted("stats", _BuildReader.stats)

    def get_counts_by_repo(self) -> dict[str, int]:
        return self._counted("by_repo", _BuildReader.counts_by_repo)

    def _counted(self, name: str, count: Callable[[_BuildReader], dict[str, _V]]) -> dict[str, _V]:
        """*count*, once for each build: a live build never changes."""
        reader = self._live_reader()
        with self._lock:
            cached = self._counts.get(name)
        if cached is None or cached[0] != reader.build:
            cached = (reader.build, count(reader))
            with self._lock:
                self._counts[name] = cached
        result: dict[str, _V] = copy.deepcopy(cached[1])
        return result

    def vector_count(self) -> int:
        return self._live_reader().vector_count()

    def get_vector_page(self, *, offset: int, limit: int, include: list[Any]) -> dict[str, Any]:
        """Raw vector records, for export tools. :meth:`pin` first, to read several pages.

        A page is large and can take long to send, so no time limit applies.
        """
        live = self._live_reader()
        reader = _BuildReader(live.build, live.pgvector, self._run_unlimited, self._tokenizer)
        return reader.vector_page(offset=offset, limit=limit, include=include)
