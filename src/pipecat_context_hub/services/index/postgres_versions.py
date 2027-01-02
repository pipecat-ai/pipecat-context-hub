"""Versions of the index in one Postgres database, for a hub that serves several.

Each version is an address of its own beside the ``local`` one of ``refresh``, with its builds
in tables of their own (``postgres.py``). The table ``version`` adds what a version is:
``active``, or ``frozen`` once a newer Pipecat release has ended it. No branch is followed for
a frozen one, and its live build stays as it is.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg

from pipecat_context_hub.services.index.postgres import (
    PostgresIndexStore,
    _configure,
    _Conn,
    _connect_options,
    _Connection,
    _FORMAT,
    _parse_url,
    _refuse_unsafe_objects,
    _unavailable,
)
from pipecat_context_hub.shared.config import StorageConfig
from pipecat_context_hub.shared.index_metadata import ServedVersion
from pipecat_context_hub.shared.interfaces import FatalIndexError
from pipecat_context_hub.shared.versioning import HEAD_SENTINEL, version_order

logger = logging.getLogger(__name__)

ACTIVE = "active"
FROZEN = "frozen"


class VersionChangedError(RuntimeError):
    """A version was frozen or thawed, or got another build, since this run read it. Nothing is
    published."""


@dataclass(frozen=True)
class LockedBuild:
    """What is stored with a versioned build, apart from its records and deprecation map."""

    name: str
    lock_json: str
    lock_digest: str
    report_json: str
    published_at: datetime
    #: Whether it is in the format of this hub. If not, this hub cannot answer from it.
    readable: bool


@dataclass(frozen=True)
class VersionRow:
    name: str
    pipecat_version: str
    commits_ahead: int
    state: str
    frozen_at: datetime | None
    superseded_by: str | None
    hold: bool
    #: When it was last compared with the newest commits of its sources. None if it never was.
    checked_at: datetime | None
    #: None for a version that is known but has no good build yet.
    live: LockedBuild | None
    previous: LockedBuild | None


@dataclass(frozen=True)
class Versions:
    rows: dict[str, VersionRow]
    latest: str | None


@contextlib.contextmanager
def _connected(storage: StorageConfig) -> Iterator[_Conn]:
    url, location = _parse_url(storage)
    try:
        with _Connection.connect(url, **_connect_options(url)) as conn:
            _configure(conn)
            yield conn
    except psycopg.Error as exc:
        raise _unavailable(location, exc) from exc


@contextlib.contextmanager
def _writing(storage: StorageConfig) -> Iterator[_Conn | None]:
    """A connection in a transaction that may change versions. None if there never was one."""
    with _connected(storage) as conn, conn.transaction():
        # Looked up first: a table that is missing when the owners are checked could be someone
        # else's view a moment later, and even a read of that runs its owner's code.
        found = conn.execute("SELECT to_regclass('pipecat_hub.locked_build')").fetchone()
        if found is None or found[0] is None:
            yield None
            return
        _refuse_unsafe_objects(conn, _parse_url(storage)[1], command="builds create")
        yield conn


def read_versions(storage: StorageConfig, *, to_write: bool = False) -> Versions:
    """Every version in the database, oldest first. All from one statement, so they fit.

    A command that writes what follows from them says so with *to_write*. Then the owners of
    the tables are checked before they are read, as in :func:`_writing`; readers trust them.
    """
    with _connected(storage) as conn:
        found = conn.execute("SELECT to_regclass('pipecat_hub.locked_build')").fetchone()
        if found is None or found[0] is None:
            return Versions({}, None)  # nothing was ever built here
        if to_write:
            _refuse_unsafe_objects(conn, _parse_url(storage)[1], command="builds create")
        rows = conn.execute(
            "SELECT (SELECT version FROM pipecat_hub.latest), v.name, v.pipecat_version,"
            " v.commits_ahead, v.state, v.frozen_at, v.superseded_by, v.hold, v.checked_at,"
            " live.name, live.lock_json, live.lock_digest, live.report_json,"
            " live_build.published_at, live_build.format = %(format)s, before.name,"
            " before.lock_json, before.lock_digest, before.report_json,"
            " before_build.published_at, before_build.format = %(format)s"
            " FROM pipecat_hub.version v"
            " LEFT JOIN pipecat_hub.live l ON l.address = v.name"
            " LEFT JOIN pipecat_hub.build live_build ON live_build.id = l.build"
            " LEFT JOIN pipecat_hub.locked_build live ON live.build = l.build"
            " LEFT JOIN pipecat_hub.build before_build ON before_build.id = l.previous"
            " LEFT JOIN pipecat_hub.locked_build before ON before.build = l.previous",
            {"format": _FORMAT},
        ).fetchall()
    versions = [
        VersionRow(
            *(
                *row[1:9],
                LockedBuild(*row[9:15]) if row[9] else None,
                LockedBuild(*row[15:21]) if row[15] else None,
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


def _refuse_change_since(
    conn: _Conn, name: str, read: VersionRow | None, *, may_be_frozen: bool
) -> None:
    """Lock the row of the version *name* and refuse if it is not as in *read*, apart from a
    freeze if *may_be_frozen*."""
    row = conn.execute(
        "SELECT state FROM pipecat_hub.version WHERE name = %s FOR UPDATE", (name,)
    ).fetchone()
    if row is None:
        return  # no code deletes one, so there was none before either
    # A statement of its own: one that waited for the lock would still see the build from before.
    found = conn.execute(
        "SELECT k.name FROM pipecat_hub.live l"
        " JOIN pipecat_hub.locked_build k ON k.build = l.build WHERE l.address = %s",
        (name,),
    ).fetchone()
    state, build = row[0], None if found is None else found[0]
    live = None if read is None else read.live
    if build != (None if live is None else live.name):
        what = f"got the build {build}"
    elif state != (ACTIVE if read is None else read.state) and not (
        state == FROZEN and may_be_frozen
    ):
        what = f"became {state}"
    else:
        return
    raise VersionChangedError(
        f"{name} {what} after this run had looked at it, so nothing is built. Run the command again"
    )


def confirm_up_to_date(storage: StorageConfig, read: VersionRow, *, compared: bool) -> None:
    """Record that the live build of *read* is what this run would build. Only if it was
    *compared* with the newest commits of its sources is it up to date as of now.

    :class:`VersionChangedError` if the version has another build by now.
    """
    with _writing(storage) as conn:
        assert conn is not None  # nosec B101 - it has a live build
        _refuse_change_since(conn, read.name, read, may_be_frozen=True)
        if compared:
            conn.execute(
                "UPDATE pipecat_hub.version SET checked_at = now() WHERE name = %s", (read.name,)
            )


def freeze(storage: StorageConfig, ended: Mapping[str, str]) -> list[str]:
    """Freeze the active versions among *ended*, each by the release that it names. Gives those."""
    with _writing(storage) as conn:
        if conn is None:
            return []
        return [
            name
            for name, release in ended.items()
            if conn.execute(
                "UPDATE pipecat_hub.version SET state = 'frozen', frozen_at = now(),"
                " superseded_by = %s WHERE name = %s AND state = 'active'",
                (release, name),
            ).rowcount
        ]


class VersionIndexStore(PostgresIndexStore):
    """Writes one new build of a version, which starts empty.

    *read* is the version as it was when the caller chose what to build, or None if there was
    none. If it is another one by now, that choice may be wrong: :class:`VersionChangedError`.
    Only a freeze by *superseded_by* is no change, because the caller reckoned with it.

    *compared* says that the build has the newest commits of the version's sources.
    """

    def __init__(
        self,
        storage: StorageConfig,
        name: str,
        pipecat_version: str,
        superseded_by: str | None,
        read: VersionRow | None,
        *,
        compared: bool,
    ) -> None:
        self._compared = compared
        super().__init__(storage, reset=True, address=name)
        try:
            with self._using() as conn, conn.transaction():
                _refuse_change_since(conn, name, read, may_be_frozen=superseded_by is not None)
                #: The state that the version has when the build starts.
                self.state = _register(conn, name, pipecat_version, superseded_by)
        except BaseException:
            with contextlib.suppress(FatalIndexError):
                self.drop()
            self.close()
            raise

    def served_version(self) -> ServedVersion:
        """The version that is being built, as it is if the build goes live now."""
        now = datetime.now(UTC)
        return ServedVersion(
            self._address, self.state == FROZEN, now if self._compared else None, now
        )

    def publish(self, also: Callable[[_Conn, int], None] | None = None) -> None:
        """Never on its own: the build would have no lock, and a freeze would not stop it."""
        raise NotImplementedError("Use publish_version")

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
                " checked_at = CASE WHEN %s THEN now() ELSE checked_at END WHERE name = %s",
                (pipecat_version, commits_ahead, self._compared, self._address),
            )
            conn.execute(
                "INSERT INTO pipecat_hub.locked_build (build, name, lock_json, lock_digest,"
                " report_json, deprecation_map_json) VALUES (%s, %s, %s, %s, %s, %s)",
                (build, name, lock_json, lock_digest, report_json, deprecation_map_json),
            )
            _move_latest(conn)

        super().publish(also=record)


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
