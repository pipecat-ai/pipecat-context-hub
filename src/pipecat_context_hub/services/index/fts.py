"""SQLite FTS5 keyword index for full-text search.

Stores ChunkedRecord content in an FTS5 virtual table for fast keyword
matching with BM25 ranking. A companion metadata table holds structured
fields for filtering.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from pipecat_context_hub.services.index.errors import (
    CorruptKeywordIndexError,
    MissingKeywordIndexError,
)
from pipecat_context_hub.services.index.readmes import restore_readme, split_readme
from pipecat_context_hub.shared.interfaces import DOCS_COUNT_KEY
from pipecat_context_hub.shared.types import ChunkedRecord, IndexQuery, IndexResult

logger = logging.getLogger(__name__)

# Version of the published read contract over `index_metadata` — the shape
# external tooling may depend on when reading this database directly (see
# "Index metadata contract" in docs/index-contract.md). Bump only on a breaking change
# to that table's shape or to the meaning of a documented key; adding a new key
# is backwards compatible and does not warrant a bump. Written on refresh, so
# an index built before the contract was published simply lacks it — consumers
# treat an absent value as "pre-contract", not as an error.
#
# v2: `framework_version` can now hold the literal sentinel "latest" in
# addition to a concrete tag — a value consumers doing their own version
# comparison need to special-case.
# v3: successful default refreshes now record the `latest` sentinel in
# `framework_version`; absence means the index has no framework records to
# attribute a pin to.
METADATA_CONTRACT_VERSION = 3

_SCHEMA_SQL = """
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

# Every table and trigger _SCHEMA_SQL creates: a reader refuses an index that lacks one. The
# table, column and index of the READMEs are not among them: an index of an older hub has none,
# and only a writer adds them.
_SCHEMA_OBJECTS = frozenset(
    {"chunks", "chunks_fts", "index_metadata", "chunks_ai", "chunks_ad", "chunks_au"}
)

# Deletes the READMEs that no chunk refers to. It looks up each one in chunks_readme_id.
_SWEEP_READMES_SQL = (
    "DELETE FROM readmes WHERE NOT EXISTS "
    "(SELECT 1 FROM chunks WHERE chunks.readme_id = readmes.readme_id)"
)
_INSERT_README_SQL = (
    "INSERT INTO readmes (readme_id, text_json) VALUES (?, ?) ON CONFLICT DO NOTHING"
)
# Every row whose README `split_readme` would move: `readme_content` with a string that is not
# empty. An unescaped quote is only in a key or at the edge of a string, so the text of a value
# does not match. A key further down does, and `split_readme` leaves such a row as it is.
_ROWS_WITH_README_SQL = """
SELECT rowid FROM chunks WHERE metadata_json GLOB '*"readme_content": "[^"]*'
"""
_UPDATE_TRIGGER_SQL = "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'chunks_au'"

# Primary SQLite result codes that describe the moment (contention, I/O,
# resources, permissions), not the file: an open failing with one of these is
# not told to rebuild the index. Every other code (SQLITE_NOTADB,
# SQLITE_CORRUPT, SQLITE_ERROR for a schema the index cannot use, ...) is.
_TRANSIENT_SQLITE_CODES = frozenset(
    {
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_NOMEM,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_INTERRUPT,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_PROTOCOL,
    }
)


def _is_unreadable(exc: BaseException) -> bool:
    """Whether *exc* says the database file itself cannot be used.

    False for transient failures and for errors SQLite gave no code for.
    """
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xFF not in _TRANSIENT_SQLITE_CODES


def is_transient_open_error(exc: BaseException) -> bool:
    """Whether an open failed for a reason of the moment (busy, locked, I/O,
    permissions, ...) that retrying, not rebuilding the index, addresses."""
    if isinstance(exc, OSError):
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    return (
        isinstance(exc, sqlite3.Error)
        and code is not None
        and code & 0xFF in _TRANSIENT_SQLITE_CODES
    )


def _record(row: Sequence[Any], *, keep_readme: bool = False) -> ChunkedRecord:
    """The record of *row*, the columns of ``chunks`` in the order that the reads select them.

    Only the lookup by id keeps ``readme_content``.
    """
    (
        chunk_id,
        content,
        content_type,
        source_url,
        repo,
        path,
        commit_sha,
        indexed_at_str,
        metadata_json,
    ) = row
    extra_meta: dict[str, Any] = json.loads(metadata_json) if metadata_json else {}
    if not keep_readme:
        extra_meta.pop("readme_content", None)
    return ChunkedRecord(
        chunk_id=chunk_id,
        content=content,
        content_type=content_type,
        source_url=source_url,
        repo=repo,
        path=path,
        commit_sha=commit_sha,
        indexed_at=datetime.fromisoformat(indexed_at_str),
        metadata=extra_meta,
    )


class FTSIndex:
    """SQLite FTS5 keyword index for full-text search.

    Maintains an FTS5 virtual table alongside a regular table for metadata
    filtering. Data persists in a SQLite database file on disk.

    A method that writes does so inside ``with self._lock, self._conn``. Leaving that commits,
    or rolls back if anything failed, the commit too. A transaction left open would be stored
    by the next write.
    """

    def __init__(self, sqlite_path: Path, *, create: bool = False) -> None:
        """Open the keyword index at *sqlite_path*.

        Only an incomplete schema is written to, so opening a complete
        database never writes. A reader (*create* False) never writes: a
        missing database, or one whose schema is incomplete (e.g. a 0-byte
        file), raises :class:`MissingKeywordIndexError`. With *create*
        (``refresh`` only) a missing database is created, and an incomplete
        one is completed and its FTS table rebuilt from ``chunks``, so rows
        written without the sync triggers are searchable rather than
        silently missing. An index of an older hub gets the table, column and
        index of the READMEs, which :meth:`convert_readmes` then fills. A
        database that cannot be read (or completed) raises
        :class:`CorruptKeywordIndexError`.
        """
        self._sqlite_path = sqlite_path
        self._lock = threading.RLock()
        if not create and not sqlite_path.is_file():
            raise MissingKeywordIndexError(sqlite_path)
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(sqlite_path), check_same_thread=False)
        try:
            present = {
                row[0]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
                )
            }
            missing = _SCHEMA_OBJECTS - present
            if missing and not create:
                raise MissingKeywordIndexError(sqlite_path)
            if missing:
                self._conn.execute("PRAGMA journal_mode=WAL")
                # One transaction: completing the schema and rebuilding the FTS
                # table commit together, so a failed rebuild leaves the schema
                # incomplete and the next refresh retries it (rather than
                # finding every object present and skipping the rebuild).
                rebuild = ""
                if "chunks" in present:
                    logger.warning(
                        "Keyword index at %s was incomplete (missing %s); rebuilding its FTS table",
                        sqlite_path,
                        ", ".join(sorted(missing)),
                    )
                    rebuild = "INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild');"
                self._conn.executescript(f"BEGIN;\n{_SCHEMA_SQL}\n{rebuild}\nCOMMIT;")
            if create:
                self._add_readme_schema()
        except BaseException as exc:
            self._conn.close()
            if _is_unreadable(exc):
                raise CorruptKeywordIndexError(sqlite_path, str(exc)) from exc
            raise
        self._closed = False
        logger.info("FTSIndex initialized at %s", sqlite_path)

    def _add_readme_schema(self) -> None:
        """Add what is missing of the table, column and index of the READMEs, all or none."""

        def has_column() -> bool:
            columns = self._conn.execute("PRAGMA table_info(chunks)")
            return "readme_id" in {row[1] for row in columns}

        present = {row[0] for row in self._conn.execute("SELECT name FROM sqlite_master")}
        if {"readmes", "chunks_readme_id"} <= present and has_column():
            return
        with self._conn:
            # Explicit: sqlite3 starts no transaction before CREATE or ALTER.
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS readmes "
                "(readme_id TEXT PRIMARY KEY, text_json TEXT NOT NULL)"
            )
            # Asked again in the transaction: where files cannot be locked, another refresh can
            # have added it since, and ADD COLUMN has no IF NOT EXISTS.
            if not has_column():
                self._conn.execute("ALTER TABLE chunks ADD COLUMN readme_id TEXT")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS chunks_readme_id ON chunks(readme_id) "
                "WHERE readme_id IS NOT NULL"
            )

    def convert_readmes(self) -> int:
        """Move each README that is in the metadata of a row into ``readmes``, and sweep.

        An index of an older hub has them there, also one that such a hub has written to since.
        One transaction. Returns the number of rows converted.

        The text of a chunk does not change, so the keyword index must not either: its trigger
        for updates, which writes the text there again, is away until the end of the transaction.
        """
        count = 0
        try:
            with self._lock, self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                rowids = [row[0] for row in self._conn.execute(_ROWS_WITH_README_SQL)]
                if rowids:
                    logger.info(
                        "Moving the READMEs of %d chunks in the keyword index into their own table",
                        len(rowids),
                    )
                    (trigger,) = self._conn.execute(_UPDATE_TRIGGER_SQL).fetchone()
                    self._conn.execute("DROP TRIGGER chunks_au")
                # One row at a time: a row can hold a README of 65,536 characters.
                for rowid in rowids:
                    (text,) = self._conn.execute(
                        "SELECT metadata_json FROM chunks WHERE rowid = ?", (rowid,)
                    ).fetchone()
                    try:
                        metadata = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(metadata, dict):
                        continue
                    meta_json, readme_id, stored = split_readme(metadata)
                    if readme_id is None:
                        continue
                    self._conn.execute(_INSERT_README_SQL, (readme_id, stored))
                    self._conn.execute(
                        "UPDATE chunks SET metadata_json = ?, readme_id = ? WHERE rowid = ?",
                        (meta_json, readme_id, rowid),
                    )
                    count += 1
                if rowids:
                    self._conn.execute(trigger)
                self._conn.execute(_SWEEP_READMES_SQL)
        except sqlite3.DatabaseError as exc:
            if _is_unreadable(exc):
                raise CorruptKeywordIndexError(self._sqlite_path, str(exc)) from exc
            raise
        return count

    def has_records(self) -> bool:
        """Whether any record is indexed (the open's first read of ``chunks``)."""
        with self._lock:
            try:
                return self._conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone() is not None
            except sqlite3.DatabaseError as exc:
                if _is_unreadable(exc):
                    raise CorruptKeywordIndexError(self._sqlite_path, str(exc)) from exc
                raise

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            if self._closed:
                return
            self._conn.close()
            self._closed = True

    def clear(self) -> None:
        """Delete all records (triggers sync FTS) and their READMEs."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM chunks")
            self._conn.execute("DELETE FROM readmes")
        logger.info("FTSIndex cleared")

    def clear_metadata(self) -> None:
        """Delete all persisted index metadata."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM index_metadata")
        logger.info("FTSIndex metadata cleared")

    def reset(self) -> None:
        """Delete all indexed content and cached metadata."""
        self.clear()
        self.clear_metadata()
        logger.info("FTSIndex reset")

    def upsert(self, records: list[ChunkedRecord]) -> int:
        """Upsert records into the FTS index, all or none. Returns count written.

        The sweep reads every README, so it runs only if a row lost the one that it referred
        to. Nothing else here can leave a README that no row refers to.
        """
        if not records:
            return 0

        with self._lock, self._conn:
            # Explicit: sqlite3 starts no transaction before the SELECT.
            self._conn.execute("BEGIN IMMEDIATE")
            count = 0
            replaced_readme = False
            for record in records:
                meta_json, readme_id, stored = split_readme(record.metadata)
                old = self._conn.execute(
                    "SELECT readme_id FROM chunks WHERE chunk_id = ?", (record.chunk_id,)
                ).fetchone()
                if old is not None and old[0] not in (None, readme_id):
                    replaced_readme = True
                # The README first: no row may refer to one that is not there.
                if readme_id is not None:
                    self._conn.execute(_INSERT_README_SQL, (readme_id, stored))
                self._conn.execute(
                    """
                    INSERT INTO chunks (chunk_id, content, content_type, source_url,
                                        repo, path, commit_sha, indexed_at, metadata_json,
                                        readme_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chunk_id) DO UPDATE SET
                        content = excluded.content,
                        content_type = excluded.content_type,
                        source_url = excluded.source_url,
                        repo = excluded.repo,
                        path = excluded.path,
                        commit_sha = excluded.commit_sha,
                        indexed_at = excluded.indexed_at,
                        metadata_json = excluded.metadata_json,
                        readme_id = excluded.readme_id
                    """,
                    (
                        record.chunk_id,
                        record.content,
                        record.content_type,
                        record.source_url,
                        record.repo,
                        record.path,
                        record.commit_sha,
                        record.indexed_at.isoformat(),
                        meta_json,
                        readme_id,
                    ),
                )
                count += 1
            if replaced_readme:
                self._conn.execute(_SWEEP_READMES_SQL)
        logger.debug("Upserted %d records into FTS index", count)
        return count

    def delete_by_content_type(self, content_type: str, *, without_repo: bool = False) -> int:
        """Delete all records with a given content type. Returns count deleted.

        ``without_repo`` narrows the delete to records with no repo (the
        docs-site records); see ``VectorIndex.delete_by_content_type``.
        """
        with self._lock, self._conn:
            if without_repo:
                count_sql = "SELECT COUNT(*) FROM chunks WHERE content_type = ? AND repo IS NULL"
                delete_sql = "DELETE FROM chunks WHERE content_type = ? AND repo IS NULL"
            else:
                count_sql = "SELECT COUNT(*) FROM chunks WHERE content_type = ?"
                delete_sql = "DELETE FROM chunks WHERE content_type = ?"
            cursor = self._conn.execute(count_sql, (content_type,))
            row = cursor.fetchone()
            count: int = row[0] if row else 0

            if count > 0:
                self._conn.execute(delete_sql, (content_type,))
                self._conn.execute(_SWEEP_READMES_SQL)
        if count > 0:
            logger.debug(
                "Deleted %d records from FTS index for content_type=%s", count, content_type
            )
        return count

    def delete_by_repo(self, repo: str) -> int:
        """Delete all records with a given repo. Returns count deleted."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "SELECT COUNT(*) FROM chunks WHERE repo = ?",
                (repo,),
            )
            row = cursor.fetchone()
            count: int = row[0] if row else 0

            if count > 0:
                self._conn.execute(
                    "DELETE FROM chunks WHERE repo = ?",
                    (repo,),
                )
                self._conn.execute(_SWEEP_READMES_SQL)
        if count > 0:
            logger.debug("Deleted %d records from FTS index for repo=%s", count, repo)
        return count

    def delete_by_source(self, source_url: str) -> int:
        """Delete all records with a given source URL. Returns count deleted."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "SELECT COUNT(*) FROM chunks WHERE source_url = ?",
                (source_url,),
            )
            row = cursor.fetchone()
            count: int = row[0] if row else 0

            if count > 0:
                self._conn.execute(
                    "DELETE FROM chunks WHERE source_url = ?",
                    (source_url,),
                )
                self._conn.execute(_SWEEP_READMES_SQL)
        if count > 0:
            logger.debug("Deleted %d records from FTS index for source %s", count, source_url)
        return count

    def search(self, query: IndexQuery) -> list[IndexResult]:
        """Search by keyword relevance using FTS5 BM25. Returns ranked results.

        When a ``chunk_id`` filter is present the search becomes a direct
        lookup and the FTS MATCH clause is skipped.
        """
        with self._lock:
            # Direct lookup by chunk_id — bypass FTS MATCH
            if "chunk_id" in query.filters:
                return self._get_by_chunk_id(query.filters["chunk_id"])

            # Filter-only lookup (no FTS MATCH) — used by get_doc path lookup
            if query.filter_only:
                return self._filter_only_search(query)

            if not query.query_text.strip():
                return []

            where_parts: list[str] = []
            params: list[Any] = []

            # FTS5 match
            where_parts.append("chunks_fts MATCH ?")
            params.append(self._sanitize_fts_query(query.query_text))

            # Metadata filters applied on the chunks table
            filter_clauses, filter_params = self._build_filter_sql(query.filters)
            where_parts.extend(filter_clauses)
            params.extend(filter_params)

            # `where_parts` only contains static clause templates; user input stays
            # parameterized in `params`, so joining the clauses is safe here.
            sql = "\n".join(
                [
                    "SELECT c.chunk_id, c.content, c.content_type, c.source_url,",
                    "       c.repo, c.path, c.commit_sha, c.indexed_at, c.metadata_json,",
                    "       bm25(chunks_fts) AS rank",
                    "FROM chunks_fts",
                    "JOIN chunks c ON c.rowid = chunks_fts.rowid",
                    "WHERE " + " AND ".join(where_parts),
                    "ORDER BY rank",
                    "LIMIT ?",
                ]
            )
            params.append(query.limit)

            items: list[IndexResult] = []
            # Row by row, so that the READMEs that are left out are never in memory together.
            # Closed, because a row that cannot be read would otherwise leave the statement open.
            with contextlib.closing(self._conn.execute(sql, params)) as cursor:
                for *row, bm25_score in cursor:
                    # BM25 returns negative scores (more negative = more relevant)
                    # Convert to positive (higher = better)
                    score = -float(bm25_score)
                    items.append(IndexResult(chunk=_record(row), score=score, match_type="keyword"))

        return items

    def _get_by_chunk_id(self, chunk_id: str) -> list[IndexResult]:
        """Direct lookup by chunk_id, bypassing FTS MATCH.

        The reads are in one transaction, because a refresh in another process can convert the
        index between them. An index of an older hub has no table ``readmes``.
        """
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                has_readmes = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'readmes'"
                ).fetchone()
                row = self._conn.execute(
                    """
                    SELECT chunk_id, content, content_type, source_url,
                           repo, path, commit_sha, indexed_at, metadata_json
                    FROM chunks
                    WHERE chunk_id = ?
                    LIMIT 1
                    """,
                    (chunk_id,),
                ).fetchone()
                readme = None
                if row is not None and has_readmes:
                    readme = self._conn.execute(
                        "SELECT r.text_json FROM chunks c JOIN readmes r USING (readme_id) "
                        "WHERE c.chunk_id = ?",
                        (chunk_id,),
                    ).fetchone()
            finally:
                self._conn.rollback()
        if row is None:
            return []
        record = _record(row, keep_readme=True)
        restore_readme(record.metadata, readme[0] if readme else None)
        return [IndexResult(chunk=record, score=1.0, match_type="keyword")]

    def _filter_only_search(self, query: IndexQuery) -> list[IndexResult]:
        """Search by metadata filters only, bypassing FTS MATCH.

        Used for direct lookups like get_doc by path where the query text
        is a path string, not a keyword search term.
        """
        filter_clauses, filter_params = self._build_filter_sql(query.filters)
        if not filter_clauses:
            return []

        sql = "\n".join(
            [
                "SELECT c.chunk_id, c.content, c.content_type, c.source_url,",
                "       c.repo, c.path, c.commit_sha, c.indexed_at, c.metadata_json",
                "FROM chunks c",
                "WHERE " + " AND ".join(filter_clauses),
                "ORDER BY c.rowid",
                "LIMIT ?",
            ]
        )
        filter_params.append(query.limit)

        items: list[IndexResult] = []
        # Row by row and closed, as in the ranked search.
        with contextlib.closing(self._conn.execute(sql, filter_params)) as cursor:
            for row in cursor:
                items.append(IndexResult(chunk=_record(row), score=1.0, match_type="keyword"))
        return items

    def set_metadata(self, key: str, value: str) -> None:
        """Upsert a key-value pair in the index_metadata table."""
        with self._lock, self._conn:
            now = datetime.now().astimezone().isoformat()
            self._conn.execute(
                """
                INSERT INTO index_metadata (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def get_metadata(self, key: str) -> str | None:
        """Get a metadata value by key, or None if not found."""
        with self._lock:
            cursor = self._conn.execute("SELECT value FROM index_metadata WHERE key = ?", (key,))
            row = cursor.fetchone()
            return row[0] if row else None

    def delete_metadata(self, key: str) -> None:
        """Remove a metadata key if it exists."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM index_metadata WHERE key = ?", (key,))

    def set_metadata_batch(self, pairs: dict[str, str], *, delete_keys: Iterable[str] = ()) -> None:
        """Upsert and delete metadata keys atomically in a single commit.

        Callers writing several related metadata keys (e.g. a refresh's
        end-of-run metadata pass) should use this instead of individual
        ``set_metadata``/``delete_metadata`` calls, so a reader never
        observes a partially-updated related-key set.
        """
        with self._lock, self._conn:
            now = datetime.now().astimezone().isoformat()
            for key, value in pairs.items():
                self._conn.execute(
                    """
                    INSERT INTO index_metadata (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, now),
                )
            for key in delete_keys:
                self._conn.execute("DELETE FROM index_metadata WHERE key = ?", (key,))

    def get_all_metadata(self) -> dict[str, str]:
        """Return all index_metadata as a dict."""
        with self._lock:
            cursor = self._conn.execute("SELECT key, value FROM index_metadata")
            return dict(cursor.fetchall())

    def data_version(self) -> int:
        """A number that changes once another connection has written to the database."""
        with self._lock:
            return int(self._conn.execute("PRAGMA data_version").fetchone()[0])

    def get_counts_by_repo(self) -> dict[str, int]:
        """Return record counts grouped by repo, plus ``DOCS_COUNT_KEY`` for crawled doc chunks."""
        with self._lock:
            counts: dict[str, int] = {}
            # Crawled doc chunks have no repo: count them separately. A repo's
            # README fallback is a doc chunk with a repo; it counts under its repo.
            cursor = self._conn.execute(
                "SELECT COUNT(*) FROM chunks WHERE content_type = 'doc' AND repo IS NULL"
            )
            doc_count = cursor.fetchone()[0]
            if doc_count:
                counts[DOCS_COUNT_KEY] = doc_count
            # Repo-scoped chunks
            cursor = self._conn.execute(
                "SELECT repo, COUNT(*) FROM chunks WHERE repo IS NOT NULL GROUP BY repo"
            )
            counts.update(dict(cursor.fetchall()))
            return counts

    def get_index_stats(self) -> dict[str, Any]:
        """Return record counts by content_type, total count, and distinct commit SHAs."""
        with self._lock:
            cursor = self._conn.execute(
                "SELECT content_type, COUNT(*) FROM chunks GROUP BY content_type"
            )
            counts_by_type: dict[str, int] = dict(cursor.fetchall())
            total: int = sum(counts_by_type.values())

            cursor = self._conn.execute(
                "SELECT DISTINCT commit_sha FROM chunks WHERE commit_sha IS NOT NULL"
            )
            commit_shas: list[str] = [r[0] for r in cursor.fetchall()]

            return {
                "counts_by_type": counts_by_type,
                "total": total,
                "commit_shas": commit_shas,
            }

    @staticmethod
    def _sanitize_fts_query(query_text: str) -> str:
        """Sanitize user query for FTS5 MATCH.

        Strips double quotes from tokens before wrapping in double quotes
        to prevent FTS5 syntax injection. Tokens are implicitly AND-ed.
        """
        tokens = query_text.split()
        # Strip quotes from each token to prevent FTS5 syntax breakout,
        # then wrap in double quotes (implicit AND in FTS5).
        return " ".join(
            f'"{token.replace(chr(34), "")}"'
            for token in tokens
            if token.strip() and token.replace('"', "").strip()
        )

    @staticmethod
    def _escape_like(value: str) -> str:
        """Escape LIKE metacharacters so they match literally."""
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _build_filter_sql(
        filters: dict[str, Any],
    ) -> tuple[list[str], list[Any]]:
        """Build SQL WHERE clauses for metadata filters.

        Returns (clause_list, param_list) to be appended to the WHERE.
        """
        esc = FTSIndex._escape_like
        clauses: list[str] = []
        params: list[Any] = []

        if "repo" in filters:
            clauses.append("c.repo = ?")
            params.append(filters["repo"])
        if "content_type" in filters:
            clauses.append("c.content_type = ?")
            params.append(filters["content_type"])
        if "source_url" in filters:  # one file at one commit; "path" is only a prefix
            clauses.append("c.source_url = ?")
            params.append(filters["source_url"])
        if "path" in filters:
            clauses.append("c.path LIKE ? ESCAPE '\\'")
            params.append(f"{esc(filters['path'])}%")
        if "capability_tags" in filters:
            tags = filters["capability_tags"]
            if isinstance(tags, list):
                for tag in tags:
                    clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
                    params.append(f"%{esc(tag)}%")
            else:
                clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
                params.append(f"%{esc(tags)}%")
        # Metadata JSON filters for fields stored in the JSON blob
        for key in ("foundational_class", "language", "domain", "execution_mode"):
            if key in filters:
                clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
                params.append(f'%"{key}": "{esc(filters[key])}"%')
        # Source API metadata filters (exact match)
        for key in ("chunk_type", "method_name"):
            if key in filters:
                clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
                params.append(f'%"{key}": "{esc(filters[key])}"%')
        # class_name is a prefix filter so "DailyTransport" matches
        # "DailyTransport", "DailyTransportClient", "DailyTransportParams"
        if "class_name" in filters:
            clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
            params.append(f'%"class_name": "{esc(filters["class_name"])}%')
        # module_path is a prefix filter (e.g. "pipecat.services" matches "pipecat.services.tts")
        if "module_path" in filters:
            clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
            params.append(f'%"module_path": "{esc(filters["module_path"])}%')
        if "is_dataclass" in filters:
            val = "true" if filters["is_dataclass"] else "false"
            clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
            params.append(f'%"is_dataclass": {val}%')
        # Call-graph metadata filters — anchor to the JSON array key,
        # quote the value, and close with `]` to prevent matching across
        # field boundaries (e.g. empty "calls": [] followed by "method_name": "push_frame").
        if "yields" in filters:
            clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
            params.append(f'%"yields": [%"{esc(filters["yields"])}"%]%')
        if "calls" in filters:
            clauses.append("c.metadata_json LIKE ? ESCAPE '\\'")
            params.append(f'%"calls": [%"{esc(filters["calls"])}"%]%')

        return clauses, params
