"""Versions of the index in one Postgres database, for a hub that serves several.

Each version is an address of its own beside the ``local`` one of ``refresh``, with its builds
in tables of their own (``postgres.py``). The table ``version`` adds what a version is:
``active``, or ``frozen`` once a newer Pipecat release has ended it. No branch is followed for
a frozen one, and its live build stays as it is.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

import psycopg

from pipecat_context_hub.services.index.postgres import (
    PostgresIndexStore,
    _configure,
    _Conn,
    _connect_options,
    _Connection,
    _parse_url,
    _unavailable,
)
from pipecat_context_hub.shared.config import StorageConfig
from pipecat_context_hub.shared.versioning import HEAD_SENTINEL

logger = logging.getLogger(__name__)

ACTIVE = "active"
FROZEN = "frozen"


class VersionChangedError(RuntimeError):
    """A version was frozen, or thawed, while a build of it ran. The build is not published."""


@dataclass(frozen=True)
class LockedBuild:
    """What is stored with a versioned build, apart from its records and deprecation map."""

    name: str
    lock_json: str
    lock_digest: str
    report_json: str
    published_at: datetime


@dataclass(frozen=True)
class VersionRow:
    name: str
    pipecat_version: str
    commits_ahead: int
    state: str
    frozen_at: datetime | None
    superseded_by: str | None
    hold: bool
    checked_at: datetime | None
    #: None for a version that is known but has no good build yet.
    live: LockedBuild | None
    previous: LockedBuild | None


@dataclass(frozen=True)
class Versions:
    rows: dict[str, VersionRow]
    latest: str | None


def version_order(name: str) -> tuple[float, float]:
    """Sorts version names as versions, with ``head`` after all releases."""
    if name == HEAD_SENTINEL:
        return float("inf"), 0
    major, minor = name.split(".")
    return int(major), int(minor)


@contextlib.contextmanager
def _connected(storage: StorageConfig) -> Iterator[_Conn]:
    url, location = _parse_url(storage)
    try:
        with _Connection.connect(url, **_connect_options(url)) as conn:
            _configure(conn)
            yield conn
    except psycopg.Error as exc:
        raise _unavailable(location, exc) from exc


def read_versions(storage: StorageConfig) -> Versions:
    """Every version in the database, oldest first. All from one statement, so they fit."""
    with _connected(storage) as conn:
        found = conn.execute("SELECT to_regclass('pipecat_hub.locked_build')").fetchone()
        if found is None or found[0] is None:
            return Versions({}, None)  # nothing was ever built here
        rows = conn.execute(
            "SELECT (SELECT version FROM pipecat_hub.latest), v.name, v.pipecat_version,"
            " v.commits_ahead, v.state, v.frozen_at, v.superseded_by, v.hold, v.checked_at,"
            " live.name, live.lock_json, live.lock_digest, live.report_json,"
            " live_build.published_at, before.name, before.lock_json, before.lock_digest,"
            " before.report_json, before_build.published_at"
            " FROM pipecat_hub.version v"
            " LEFT JOIN pipecat_hub.live l ON l.address = v.name"
            " LEFT JOIN pipecat_hub.build live_build ON live_build.id = l.build"
            " LEFT JOIN pipecat_hub.locked_build live ON live.build = l.build"
            " LEFT JOIN pipecat_hub.build before_build ON before_build.id = l.previous"
            " LEFT JOIN pipecat_hub.locked_build before ON before.build = l.previous"
        ).fetchall()
    versions = [
        VersionRow(
            *(
                *row[1:9],
                LockedBuild(*row[9:14]) if row[9] else None,
                LockedBuild(*row[14:19]) if row[14] else None,
            )
        )
        for row in rows
    ]
    versions.sort(key=lambda version: version_order(version.name))
    return Versions({v.name: v for v in versions}, rows[0][0] if rows else None)


def _register(conn: _Conn, name: str, pipecat_version: str, superseded_by: str | None) -> str:
    """Add the version if it is new, and freeze it if *superseded_by* ended it. Gives its
    state. Nothing here makes a frozen version active again."""
    state = ACTIVE if superseded_by is None else FROZEN
    conn.execute(
        "INSERT INTO pipecat_hub.version AS v"
        " (name, pipecat_version, commits_ahead, state, frozen_at, superseded_by)"
        " VALUES (%(name)s, %(pipecat)s, 0, %(state)s,"
        " CASE WHEN %(state)s = 'frozen' THEN now() END, %(by)s)"
        " ON CONFLICT (name) DO UPDATE SET state = 'frozen', frozen_at = now(),"
        " superseded_by = excluded.superseded_by"
        " WHERE v.state = 'active' AND excluded.state = 'frozen'",
        {"name": name, "pipecat": pipecat_version, "state": state, "by": superseded_by},
    )
    row = conn.execute("SELECT state FROM pipecat_hub.version WHERE name = %s", (name,)).fetchone()
    assert row is not None  # nosec B101 - no code deletes one
    return str(row[0])


def confirm_up_to_date(storage: StorageConfig, name: str, superseded_by: str | None) -> None:
    """Record that the live build of the version *name* is still what a new one would be."""
    with _connected(storage) as conn, conn.transaction():
        _register(conn, name, "", superseded_by)
        conn.execute("UPDATE pipecat_hub.version SET checked_at = now() WHERE name = %s", (name,))


class VersionIndexStore(PostgresIndexStore):
    """Writes one new build of a version, which starts empty."""

    def __init__(
        self, storage: StorageConfig, name: str, pipecat_version: str, superseded_by: str | None
    ) -> None:
        super().__init__(storage, reset=True, address=name)
        try:
            with self._using() as conn:
                #: The state that the version has when the build starts.
                self.state = _register(conn, name, pipecat_version, superseded_by)
        except BaseException:
            self.close()
            raise

    def publish_version(
        self,
        *,
        name: str,
        pipecat_version: str,
        commits_ahead: int,
        lock_json: str,
        lock_digest: str,
        report_json: str,
        deprecation_map_json: str,
    ) -> None:
        """Make the build live under *name*, and ``/latest`` follow, in one transaction.

        Refused with :class:`VersionChangedError` if the version was frozen since the build
        began. Whoever freezes it changes the same row, so either that comes first and this
        sees it, or this does and the freeze keeps this build.
        """

        def record(conn: _Conn, build: int) -> None:
            row = conn.execute(
                "SELECT state FROM pipecat_hub.version WHERE name = %s FOR UPDATE", (self._address,)
            ).fetchone()
            if row is None or row[0] != self.state:
                raise VersionChangedError(
                    f"{self._address} became {row[0] if row else 'unknown'} while it was being "
                    "built, so this build is not published"
                )
            conn.execute(
                "UPDATE pipecat_hub.version SET pipecat_version = %s, commits_ahead = %s,"
                " checked_at = now() WHERE name = %s",
                (pipecat_version, commits_ahead, self._address),
            )
            conn.execute(
                "INSERT INTO pipecat_hub.locked_build (build, name, lock_json, lock_digest,"
                " report_json, deprecation_map_json) VALUES (%s, %s, %s, %s, %s, %s)",
                (build, name, lock_json, lock_digest, report_json, deprecation_map_json),
            )
            _move_latest(conn)

        self.publish(also=record)


def _move_latest(conn: _Conn) -> None:
    """Let ``/latest`` name the newest release that has a live build."""
    served = [
        name
        for (name,) in conn.execute(
            "SELECT v.name FROM pipecat_hub.version v"
            " JOIN pipecat_hub.live l ON l.address = v.name WHERE v.name <> %s",
            (HEAD_SENTINEL,),
        )
    ]
    if served:
        conn.execute(
            "INSERT INTO pipecat_hub.latest (version) VALUES (%s)"
            " ON CONFLICT (only_row) DO UPDATE SET version = excluded.version",
            (max(served, key=version_order),),
        )
