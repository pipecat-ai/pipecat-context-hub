"""``builds create`` and ``builds show`` against real Git repos and a real database."""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg import conninfo, sql  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from pipecat_context_hub.builds import sources as hosted  # noqa: E402
from pipecat_context_hub.builds.builder import Builder  # noqa: E402
from pipecat_context_hub.builds.resolve import Resolver  # noqa: E402
from pipecat_context_hub.services.index.postgres import PostgresIndexStore, _names  # noqa: E402
from pipecat_context_hub.services.embedding import EmbeddingService  # noqa: E402
from pipecat_context_hub.services.index.postgres_versions import (  # noqa: E402
    VersionChangedError,
    VersionIndexStore,
    confirm_up_to_date,
    read_versions,
)
from pipecat_context_hub.services.ingest.source_ingest import SourceIngester  # noqa: E402
from pipecat_context_hub.shared.config import SourceConfig, StorageConfig  # noqa: E402
from pipecat_context_hub.shared.interfaces import IndexUnavailableError  # noqa: E402
from tests.integration._release_world import (  # noqa: E402
    DOCS,
    EXAMPLES,
    LATER,
    PIPECAT,
    ReleaseWorld,
)

_SERVER = os.environ.get("PIPECAT_HUB_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not _SERVER, reason="PIPECAT_HUB_TEST_DATABASE_URL is not set (needs Postgres with pgvector)"
)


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


class _World(ReleaseWorld):
    """With what a test asks of the database."""

    admin: Any

    def storage(self, **settings: Any) -> StorageConfig:
        """For what a test does beside the commands, as another machine."""
        url = SecretStr(os.environ["PIPECAT_HUB_DATABASE_URL"])
        return StorageConfig(data_dir=self.root / "other", database_url=url, **settings)

    def clones(self) -> list[str]:
        return [path.name for path in (self.root / "data/repos").glob("*")]

    def save_lock(self, version: str, **changes: Any) -> str:
        """A file with the lock of *version*. Of *changes*, `repos` are of its repos."""
        lock = self.lock(version)
        lock["sources"]["docs"] |= changes.get("docs", {})
        lock["sources"]["repos"] |= changes.get("repos", {})
        path = self.root / "lock.json"
        path.write_text(json.dumps(lock))
        return str(path)

    def show(self) -> dict[str, Any]:
        result = self.run("builds", "show", "--json")
        assert result.exit_code == 0, result.output
        listed: dict[str, Any] = json.loads(result.stdout)
        return listed

    def report(self, version: str) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(self.run("builds", "show", version, "--report").stdout)
        return found

    def lock(self, version: str) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(self.run("builds", "show", version, "--lock").stdout)
        return found

    def text(self, version: str) -> str:
        """Every row of the live build of *version*."""
        row = self.admin.execute(
            "SELECT build FROM pipecat_hub.live WHERE address = %s", (version,)
        ).fetchone()
        return "\n".join(
            str(record)
            for table in _names(row[0]).values()
            for record in self.admin.execute(
                sql.SQL("SELECT t::text FROM {} t ORDER BY 1").format(table)
            )
        )

    def tables(self) -> int:
        row = self.admin.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname = 'pipecat_hub'"
            " AND tablename LIKE 'chunk\\_%'"
        ).fetchone()
        return int(row[0])


@pytest.fixture
def world(database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    with psycopg.connect(database, autocommit=True) as admin:
        admin.execute("DROP SCHEMA IF EXISTS pipecat_hub CASCADE")
        world = _World(tmp_path, database, monkeypatch)
        world.admin = admin

        def no_settings(self: SourceConfig) -> list[str]:
            raise AssertionError("a build asked for the repos of this machine's settings")

        patched = property(no_settings)
        create = world.create

        def create_without_settings(version: str, *args: str) -> Any:
            with monkeypatch.context() as patch:
                patch.setattr(SourceConfig, "effective_repos", patched)
                return create(version, *args)

        world.create = create_without_settings  # type: ignore[method-assign]
        world.release("1.19.0")
        yield world


def _ok(result: Any) -> str:
    assert result.exit_code == 0, result.output
    return str(result.output)


def test_a_release_and_head_side_by_side(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.write_everywhere("second")
    _ok(world.create("1.19"))
    _ok(world.create("head"))
    listed = world.show()
    assert listed["latest"] == "1.19" and [*listed["versions"]] == ["1.19", "head"]
    release, head = listed["versions"]["1.19"], listed["versions"]["head"]
    assert release["state"] == head["state"] == "active"
    assert head["pipecat_version"] == "1.19.0" and head["commits_ahead"] == 1
    assert release["repos"] == [LATER, PIPECAT, EXAMPLES]  # and nothing of this machine's settings
    assert re.fullmatch(r"1\.19\.0-\d{8}T\d{6}Z-[0-9a-f]{8}", release["build"])
    lock = world.lock("1.19")["sources"]
    assert lock["repos"][PIPECAT]["ref"] == "v1.19.0" and lock["docs"]["ref"] == "production"
    assert world.lock("head")["sources"]["docs"]["ref"] == "next/pipecat"
    assert world.report("1.19")["left_out"] == []

    def ask(version: str, *command: str) -> dict[str, Any]:
        monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", version)
        answer: dict[str, Any] = json.loads(_ok_stdout(world.run(*command)))
        return answer

    # Each address answers from its own build, its list of deprecated APIs included.
    for version, word, other in (("1.19", "first", "second"), ("head", "second", "first")):
        api = json.dumps(ask(version, "search-api", "Pipeline"))
        assert word in api and other not in api
        assert ask(version, "check-deprecation", f"Old{word}")["deprecated"]
        assert not ask(version, "check-deprecation", f"Old{other}")["deprecated"]
    assert ask("latest", "status") == ask("1.19", "status")
    assert ask("1.19", "status")["indexed_framework_commits_ahead"] == 0

    monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", "1.18")
    result = world.run("status")
    assert result.exit_code == 2 and "holds no build of 1.18" in result.output
    result = world.run("refresh")
    assert result.exit_code == 1 and "builds create" in result.output
    monkeypatch.delenv("PIPECAT_HUB_INDEX_VERSION")
    assert world.run("status").exit_code == 2  # `refresh` has built nothing here


def _ok_stdout(result: Any) -> str:
    assert result.exit_code == 0, result.output
    return str(result.stdout)


def test_a_version_that_has_a_successor(world: _World) -> None:
    """It gets everything as it was when the next one came out, and stays like that."""
    world.release("1.20.0")
    world.write_everywhere("later")
    world.release("1.20.1")
    _ok(world.create("1.20"))
    assert world.show()["latest"] == "1.20"
    assert "frozen" in _ok(world.create("1.19"))
    listed = world.show()
    old = listed["versions"]["1.19"]
    assert old["state"] == "frozen" and old["superseded_by"] == "1.20.0"
    assert listed["latest"] == "1.20" and listed["versions"]["1.20"]["pipecat_version"] == "1.20.1"
    assert world.report("1.19")["left_out"] == [LATER]
    before = world.text("1.19")
    assert "later" not in before and "later" in world.text("1.20")

    world.write_everywhere("evenlater")
    assert "up to date" in _ok(world.create("1.19"))
    assert "Published" in _ok(world.create("1.20"))
    assert "up to date" in _ok(world.create("1.20"))
    assert world.text("1.19") == before and "evenlater" in world.text("1.20")
    # Made again for a new index format, it has the same content.
    digest = world.report("1.19")["record_digest"]
    _ok(world.create("1.19", "--force"))
    assert world.report("1.19")["record_digest"] == digest
    assert world.show()["versions"]["1.19"]["previous_build"] == old["build"]


def test_a_live_version_freezes_when_a_successor_is_seen(world: _World) -> None:
    _ok(world.create("1.19"))
    build = world.show()["versions"]["1.19"]["build"]
    world.release("1.20.0")
    world.write_everywhere("later")
    assert "up to date" in _ok(world.create("1.19"))
    listed = world.show()
    assert listed["versions"]["1.19"]["state"] == "frozen"
    assert listed["versions"]["1.19"]["build"] == build
    assert listed["latest"] == "1.19"  # until there is a build of 1.20


def test_the_same_lock_gives_the_same_records(
    world: _World, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _ok(world.create("1.19"))
    first = world.report("1.19")
    saved = tmp_path / "lock.json"
    saved.write_text(world.run("builds", "show", "1.19", "--lock").stdout)
    # Not even a branch that was rewritten since stands in the way.
    world.git(EXAMPLES, "commit", "-q", "--amend", "-m", "rewritten")
    world.write_everywhere("second")
    _ok(world.create("1.19"))
    assert world.report("1.19")["record_digest"] != first["record_digest"]
    assert "No branch or tag" not in caplog.text
    result = world.run("builds", "create", "--lock", str(saved))
    assert result.exit_code == 0, result.output
    assert caplog.text.count(f"No branch or tag of {EXAMPLES} has the commit") == 1
    assert world.report("1.19")["record_digest"] == first["record_digest"]

    lock = json.loads(saved.read_text())
    lock["sources"]["repos"]["someone/private"] = lock["sources"]["repos"][PIPECAT]
    saved.write_text(json.dumps(lock))
    result = world.run("builds", "create", "--lock", str(saved))
    assert result.exit_code == 1 and "someone/private" in result.output


@pytest.mark.parametrize("failure", ["ingest", "docs", "no docs", "search", "shrink", "database"])
def test_a_failed_build_changes_nothing(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    _ok(world.create("1.19"))
    before = world.show()["versions"], world.text("1.19")
    world.write(EXAMPLES, "second")
    expected = 1
    with monkeypatch.context() as patch:
        if failure == "ingest":
            ingest = SourceIngester.ingest

            async def unreadable(self: SourceIngester, *args: Any, **kwargs: Any) -> Any:
                result = await ingest(self, *args, **kwargs)
                return result.model_copy(update={"errors": ["one file could not be read"]})

            patch.setattr(SourceIngester, "ingest", unreadable)
            message = "one file could not be read"
        elif failure in ("docs", "no docs"):
            file = world.github / f"{DOCS}.git/llms-full.txt"
            world.write(DOCS, "x", "production")
            file.write_text("Sorry, try again later") if failure == "docs" else file.unlink()
            world.git(DOCS, "commit", "-qam", "broken")
            message = "No documentation pages" if failure == "docs" else "have no llms-full.txt"
        elif failure == "search":
            searches = (hosted.CheckSearch("api", "Pipeline", "NoSuchThing"),)
            plan = hosted.load_hosted_sources()
            changed = type(plan)(**{**vars(plan), "searches": searches})
            patch.setattr(hosted, "load_hosted_sources", lambda: changed)
            message = "looking for NoSuchThing"
        elif failure == "shrink":
            big = {**world.report("1.19"), "total": 1000}
            world.admin.execute(
                "UPDATE pipecat_hub.locked_build SET report_json = %s", (json.dumps(big),)
            )
            message = "1000 in 1.19.0-"
        else:
            publish = VersionIndexStore.publish_version

            def lost(self: VersionIndexStore, **kwargs: Any) -> None:
                world.admin.execute(
                    "SELECT pg_terminate_backend(%s)", (self._conn.info.backend_pid,)
                )
                publish(self, **kwargs)

            patch.setattr(VersionIndexStore, "publish_version", lost)
            message, expected = "live index is unchanged", 2
        caplog.clear()
        result = world.create("1.19")
        assert result.exit_code == expected, result.output
        assert message in result.output + caplog.text
        assert world.show()["versions"] == before[0] and world.text("1.19") == before[1]
        if failure != "database":
            assert world.tables() == 1
        if failure == "shrink":
            _ok(world.create("1.19", "--accept-shrink"))
            return
    if failure in ("docs", "no docs"):
        world.write(DOCS, "mended", "production")
    _ok(world.create("1.19"))
    assert world.tables() == 2  # the live one and the one before


def test_frozen_while_it_is_being_built(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A freeze does not wait for the build, and the build then cannot go live."""
    _ok(world.create("1.19"))
    before = world.show()["versions"]["1.19"]["build"]
    world.write(EXAMPLES, "second")
    run = Builder._write_metadata

    def freeze(self: Builder, *args: Any) -> None:
        world.admin.execute(
            "UPDATE pipecat_hub.version SET state = 'frozen', frozen_at = now(),"
            " superseded_by = '1.20.0' WHERE name = '1.19'"
        )
        run(self, *args)

    monkeypatch.setattr(Builder, "_write_metadata", freeze)
    result = world.create("1.19")
    assert result.exit_code == 1 and "became frozen" in result.output
    version = world.show()["versions"]["1.19"]
    assert version["build"] == before and version["state"] == "frozen"
    assert world.tables() == 1


@pytest.mark.parametrize("frozen", [False, True])
def test_a_build_in_another_format(
    world: _World, monkeypatch: pytest.MonkeyPatch, frozen: bool
) -> None:
    """No hub of this version can answer from it, so it is not up to date."""
    if frozen:
        world.release("1.20.0")
    _ok(world.create("1.19"))
    digest = world.report("1.19")["record_digest"]
    world.write_everywhere("second")
    world.admin.execute("UPDATE pipecat_hub.build SET format = format - 1")
    monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", "1.19")
    assert world.run("status").exit_code == 2
    assert "cannot read" in _ok(world.run("builds", "show"))

    assert "Published" in _ok(world.create("1.19"))
    _ok(world.run("status"))
    assert "cannot read" not in _ok(world.run("builds", "show"))
    assert (world.report("1.19")["record_digest"] == digest) == frozen
    assert "up to date" in _ok(world.create("1.19"))


# What a run read, whether it freezes the version itself, what another one did before this one
# could take the lock, and the state to build in. None: refused.
_OPENED = [
    (None, False, None, "active"),
    (None, True, None, "frozen"),
    (None, False, "registers", "active"),
    (None, True, "registers", "frozen"),
    (None, False, "freezes", None),
    (None, True, "freezes", "frozen"),
    (None, False, "publishes", None),
    (None, True, "publishes", None),
    ("active", False, None, "active"),
    ("active", True, None, "frozen"),
    ("active", False, "freezes", None),
    ("active", True, "freezes", "frozen"),
    ("active", False, "publishes", None),
    ("active", True, "publishes", None),
    ("frozen", False, None, "frozen"),
    ("frozen", True, None, "frozen"),
    ("frozen", False, "thaws", None),
    ("frozen", True, "thaws", None),
    ("frozen", False, "publishes", None),
    ("frozen", True, "publishes", None),
]


@pytest.mark.parametrize("then_frozen", [False, True])
@pytest.mark.parametrize("before, ended, other, state", _OPENED)
def test_a_version_that_changes_under_a_run(
    world: _World,
    before: str | None,
    ended: bool,
    other: str | None,
    state: str | None,
    then_frozen: bool,
) -> None:
    """What was read decides what is built, so it must still hold when that is published."""
    storage = world.storage()
    texts = dict.fromkeys(
        ("pipecat_version", "lock_json", "lock_digest", "report_json", "deprecation_map_json"), "x"
    )

    def publish(store: VersionIndexStore, name: str) -> None:
        store.publish_version(name=name, commits_ahead=0, **texts)

    def another(name: str) -> None:
        row = read_versions(storage).rows.get("1.19")
        store = VersionIndexStore(storage, "1.19", "1.19.0", None, row, compared=True)
        publish(store, name)
        store.close()

    def set_state(state: str) -> None:
        world.admin.execute(
            "INSERT INTO pipecat_hub.version (name, pipecat_version, commits_ahead, state)"
            " VALUES ('1.19', '1.19.0', 0, %s)"
            " ON CONFLICT (name) DO UPDATE SET state = excluded.state",
            (state,),
        )

    VersionIndexStore(
        storage, "head", "1.19.0", None, None, compared=True
    ).close()  # makes the tables
    if before is not None:
        another("first")
        set_state(before)
    read = read_versions(storage, to_write=True).rows.get("1.19")
    if other == "publishes":
        another("second")
    elif other is not None:
        set_state({"registers": "active", "freezes": "frozen", "thaws": "active"}[other])

    def open_store() -> VersionIndexStore:
        by = "1.20.0" if ended else None
        return VersionIndexStore(storage, "1.19", "1.19.0", by, read, compared=True)

    def live() -> str | None:
        found = read_versions(storage).rows.get("1.19")
        return found.live.name if found is not None and found.live is not None else None

    unchanged = live()
    if state is None:
        with pytest.raises(VersionChangedError, match="after this run had looked at it"):
            open_store()
        assert live() == unchanged
        return
    store = open_store()
    try:
        assert store.state == state
        if then_frozen:
            set_state("frozen")
        if then_frozen and state == "active":
            with pytest.raises(VersionChangedError, match="became frozen"):
                publish(store, "new")
            assert live() == unchanged
        else:
            publish(store, "new")
            assert live() == "new"
    finally:
        store.close()


def test_frozen_before_the_build_starts(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    _ok(world.create("1.19"))
    before = world.show()["versions"]["1.19"]["build"]
    world.write(EXAMPLES, "second")

    def freeze(self: EmbeddingService) -> None:
        world.admin.execute("UPDATE pipecat_hub.version SET state = 'frozen'")

    monkeypatch.setattr(EmbeddingService, "ensure_model", freeze)
    result = world.create("1.19")
    assert result.exit_code == 1 and "became frozen" in result.output
    assert world.show()["versions"]["1.19"]["build"] == before and world.tables() == 1


def test_interrupted_right_after_publishing(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cleanup leaves the build, which is live, and the interrupt is what is reported."""
    publish = VersionIndexStore.publish_version

    def interrupted(self: VersionIndexStore, **kwargs: Any) -> None:
        publish(self, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(VersionIndexStore, "publish_version", interrupted)
    result = world.create("1.19")
    assert result.exit_code == 1 and "Aborted" in result.output
    assert world.show()["versions"]["1.19"]["build"] is not None and world.tables() == 1


def test_a_version_is_published_only_with_its_lock(world: _World) -> None:
    store = VersionIndexStore(world.storage(), "1.19", "1.19.0", None, None, compared=True)
    try:
        with pytest.raises(NotImplementedError):
            store.publish()
    finally:
        store.close()
    assert world.show()["versions"]["1.19"]["build"] is None


def test_the_tables_of_another_user(world: _World, caplog: pytest.LogCaptureFixture) -> None:
    """Their owner could run code with the rights of whoever builds, also where nothing has to
    be built. `builds show` only reads, and readers trust the owner."""
    _ok(world.create("1.19"))
    checked = read_versions(world.storage()).rows["1.19"].checked_at
    role = sql.Identifier(f"other_{uuid.uuid4().hex[:12]}")
    world.admin.execute(sql.SQL("CREATE ROLE {}").format(role))
    try:
        world.admin.execute(sql.SQL("ALTER TABLE pipecat_hub.version OWNER TO {}").format(role))
        for args in ([], ["--dry-run"], ["--force"]):
            caplog.clear()
            assert world.create("1.19", *args).exit_code == 2
            assert "pipecat_hub.version belongs to the database user" in caplog.text
            assert "`builds create` as that user" in caplog.text
            assert "`refresh`" not in caplog.text
        with pytest.raises(IndexUnavailableError, match="belongs to the database user"):
            confirm_up_to_date(world.storage(), "1.19", None, compared=True)
        assert read_versions(world.storage()).rows["1.19"].checked_at == checked
        _ok(world.run("builds", "show"))
    finally:
        world.admin.execute(sql.SQL("DROP OWNED BY {0} CASCADE").format(role))
        world.admin.execute(sql.SQL("DROP ROLE {}").format(role))


@pytest.mark.parametrize("address", ["1.19", "latest"])
def test_what_a_version_says_about_itself(
    world: _World, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """`refresh` never changes a version, so no answer advises it."""
    _ok(world.create("1.19"))
    monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", address)

    def note() -> Any:
        answer = _ok_stdout(world.run("search-api", "Pipeline"))
        assert "context-hub refresh" not in answer
        return json.loads(answer).get("index_staleness")

    def set_version(what: str) -> None:
        world.admin.execute(f"UPDATE pipecat_hub.version SET {what}")

    # The build itself is old, which says nothing: no source may have changed since.
    world.admin.execute(
        "UPDATE pipecat_hub.metadata SET value = '2026-01-01T00:00:00+00:00'"
        " WHERE key = 'last_refresh_at'"
    )
    assert note() is None
    set_version("checked_at = now() - interval '21 days'")
    assert "builds create --version 1.19'" in note()["hint"]
    set_version("state = 'frozen'")
    assert note() is None

    # `someone/private` is in this machine's settings.
    assert json.loads(_ok_stdout(world.run("status")))["configured_no_records"] == []
    status = json.loads(_ok_stdout(world.run("status")))
    assert status["index_version"] == "1.19" and status["index_version_checked_at"]
    world.admin.execute("UPDATE pipecat_hub.locked_build SET deprecation_map_json = '{'")
    answer = json.loads(_ok_stdout(world.run("check-deprecation", "Oldfirst")))
    assert "`pipecat-context-hub builds create --version 1.19 --force`" in answer["note"]


def test_a_lock_that_does_not_name_a_release(world: _World) -> None:
    """A lock is only text. What it calls 1.19.0 has to be what the tag v1.19.0 is."""
    _ok(world.create("1.19"))
    before = world.show()["versions"]
    tagged = world.lock("1.19")["sources"]["repos"][PIPECAT]
    other = world.write(PIPECAT, "second")
    for source in (
        tagged | {"commit": other},
        tagged | {"ref": "main"},
        tagged | {"ref": "v1.19.7"},
        {"ref": "main", "commit": other},
    ):
        saved = world.save_lock("1.19", repos={PIPECAT: source})
        result = world.run("builds", "create", "--lock", saved)
        assert result.exit_code == 1 and f"has no tag {source['ref']} of" in result.output
    for docs, named in (({"repo": EXAMPLES}, EXAMPLES), ({"path": "x.txt"}, "x.txt")):
        result = world.run("builds", "create", "--lock", world.save_lock("1.19", docs=docs))
        assert result.exit_code == 1 and named in result.output
    (world.root / "lock.json").write_bytes(b"\xff")
    result = world.run("builds", "create", "--lock", str(world.root / "lock.json"))
    assert result.exit_code == 1 and "cannot be read" in result.output
    assert world.show()["versions"] == before


def test_a_head_lock_outlives_the_next_release(world: _World) -> None:
    """A tag that is put on a commit later does not change what its lock says."""
    world.write_everywhere("second")
    then = world.clock
    _ok(world.create("head"))
    digest, saved = world.report("head")["record_digest"], world.save_lock("head")
    world.release("1.20.0")  # of the same commit
    _ok(world.run("builds", "create", "--lock", saved, "--force"))
    assert world.report("head")["record_digest"] == digest
    assert world.show()["versions"]["head"]["pipecat_version"] == "1.19.0"

    def resolved(*args: str) -> str:
        lock = json.loads(_ok_stdout(world.create("head", "--dry-run", *args)))
        return str(lock["pipecat_version"])

    assert resolved() == "1.20.0" and resolved("--as-of", then.isoformat()) == "1.19.0"


def test_a_commit_or_a_list_that_git_cannot_get(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One message, not a traceback."""
    result = world.create("1.19", "--docs-commit", "b" * 40)
    assert result.exit_code == 1 and f"Failed to clone/fetch {DOCS}" in result.output
    assert world.show()["versions"]["1.19"]["build"] is None
    clone = Resolver.clone

    def then_offline(self: Resolver, slug: str) -> Path:
        path = clone(self, slug)
        if world.github.exists():
            world.github.rename(world.root / "offline")
        return path

    monkeypatch.setattr(Resolver, "clone", then_offline)
    result = world.create("1.19")
    assert result.exit_code == 1 and f"Failed to clone/fetch {PIPECAT}" in result.output


@pytest.mark.parametrize("given", [False, True])
@pytest.mark.parametrize(
    "setting, blocked, cloned",
    [
        (f"REPOS={EXAMPLES.upper()},{DOCS}", [EXAMPLES, DOCS], False),
        (f"REFS={EXAMPLES}@COMMIT", [EXAMPLES], False),
        (f"REFS={PIPECAT}@v1.19.0", [PIPECAT], True),
        (f"REFS={PIPECAT}@aaaaaaaa", [], True),
        ("REPOS=someone/else", [], True),
        (f"REFS={EXAMPLES.upper()}@COMMIT", [EXAMPLES], False),
    ],
)
def test_a_source_that_is_excluded_here(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
    blocked: list[str],
    cloned: bool,
    given: bool,
) -> None:
    """The build is refused, because without that source it would not be what its lock says."""
    commit = world.git(EXAMPLES, "rev-parse", "HEAD")
    args = ["1.19", "--force"]
    if given:
        _ok(world.create("1.19"))
        args += ["--lock", world.save_lock("1.19")]
        shutil.rmtree(world.root / "data/repos")
    kind, _, value = setting.partition("=")
    monkeypatch.setenv(f"PIPECAT_HUB_TAINTED_{kind}", value.replace("COMMIT", commit[:10]))
    result = world.create(*args)
    assert result.exit_code == (1 if blocked else 0), result.output
    assert all(slug in result.output for slug in blocked)
    # Which commit a branch is can be known only from a clone, and so can a tag.
    assert bool(world.clones()) == (cloned or ("COMMIT" in setting and not given))


def test_a_release_while_the_commits_are_looked_up(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What was taken before is thrown away, because the sources may already be past it."""
    resolve = Resolver._resolve
    seen: list[Any] = []

    def overtaken(self: Resolver, *args: Any) -> Any:
        if not seen:
            world.release("1.20.0")
            world.write_everywhere("later")
        seen.append(resolve(self, *args))
        return seen[-1]

    monkeypatch.setattr(Resolver, "_resolve", overtaken)
    _ok(world.create("1.19"))
    assert [found.superseded_by for found in seen] == [None, "1.20.0"]
    assert world.show()["versions"]["1.19"]["state"] == "frozen"
    assert "later" not in world.text("1.19")


def test_only_a_look_at_the_branches_counts_as_a_check(world: _World) -> None:
    """Anything else would hide that the content is old."""

    def checked() -> Any:
        return read_versions(world.storage()).rows["1.19"].checked_at

    world.write(EXAMPLES, "second")
    saved = json.dumps(json.loads(_ok_stdout(world.create("1.19", "--dry-run"))))
    lock = world.root / "first.json"
    lock.write_text(saved)
    then, docs = world.clock.isoformat(), world.git(DOCS, "rev-parse", "production")
    others = (["--lock", str(lock)], ["--as-of", then], ["--docs-commit", docs])
    for args in others:
        assert "Published" in _ok(world.create("1.19", "--force", *args))
        assert "up to date" in _ok(world.create("1.19", *args))
        assert checked() is None
    assert "up to date" in _ok(world.create("1.19"))
    first = checked()
    assert first is not None
    for args in others:
        _ok(world.create("1.19", *args))
        _ok(world.create("1.19", "--force", *args))
        assert checked() == first
    assert "up to date" in _ok(world.create("1.19"))
    assert checked() > first


def test_a_frozen_version_whose_successor_is_gone(world: _World) -> None:
    """Its first build failed after the freeze. Without the tag nothing says where it ends."""
    world.release("1.20.0")
    world.write(DOCS, "broken", "production")
    world.git(DOCS, "rm", "-q", "llms-full.txt")
    world.clock -= timedelta(days=1)
    world.git(DOCS, "commit", "-qm", "broken")
    world.clock += timedelta(days=1)
    with_docs = world.git(DOCS, "rev-parse", "production~2")
    assert (
        world.create("1.19", "--docs-commit", world.git(DOCS, "rev-parse", "HEAD")).exit_code == 1
    )
    row = world.show()["versions"]["1.19"]
    assert row["state"] == "frozen" and row["build"] is None
    world.git(PIPECAT, "tag", "-d", "v1.20.0")
    world.write_everywhere("later")
    for args in ([], ["--as-of", world.clock.isoformat()], ["--docs-commit", with_docs]):
        result = world.create("1.19", *args)
        assert result.exit_code == 1 and "1.19 was frozen by 1.20.0" in result.output
    world.release("1.21.0")
    result = world.create("1.19", "--docs-commit", with_docs)
    assert result.exit_code == 1 and "1.21.0 ended it" in result.output
    assert world.show()["versions"]["1.19"]["build"] is None


def test_a_stored_lock_with_a_repo_that_is_not_hosted(world: _World) -> None:
    """Whoever may change that one row must not get a private repo into a public build."""
    world.release("1.20.0")
    _ok(world.create("1.19"))
    before = world.show()["versions"]
    lock = world.lock("1.19")
    lock["sources"]["repos"]["someone/private"] = lock["sources"]["repos"][EXAMPLES]
    world.admin.execute("UPDATE pipecat_hub.locked_build SET lock_json = %s", (json.dumps(lock),))
    for args in ([], ["--force"], ["--dry-run"]):
        result = world.create("1.19", *args)
        assert result.exit_code == 1
        assert "no longer hosted" in result.output and "someone/private" in result.output
    assert world.show()["versions"]["1.19"]["build"] == before["1.19"]["build"]


def test_a_repo_that_changes_its_default_branch(world: _World) -> None:
    """Git sets it only when it clones, and the clones stay."""

    def examples() -> Any:
        lock = json.loads(_ok_stdout(world.create("head", "--dry-run")))
        return lock["sources"]["repos"][EXAMPLES]

    main = examples()
    assert main["ref"] == "main"
    world.git(EXAMPLES, "checkout", "-q", "-b", "trunk")
    trunk = world.write(EXAMPLES, "second", "trunk")
    assert examples() == {"ref": "trunk", "commit": trunk}
    # The branch that it knew is gone.
    world.git(EXAMPLES, "branch", "-m", "trunk", "next")
    assert examples() == {"ref": "next", "commit": trunk}


def test_a_release_tag_that_was_deleted(world: _World) -> None:
    """The clone still has it, but GitHub does not."""
    world.release("1.20.0")

    def release_of_head() -> Any:
        return json.loads(_ok_stdout(world.create("head", "--dry-run")))["pipecat_version"]

    assert release_of_head() == "1.20.0"
    world.git(PIPECAT, "tag", "-d", "v1.20.0")
    assert release_of_head() == "1.19.0"


def test_as_of_a_time(world: _World) -> None:
    """The world as it was then: 1.19 has no successor yet."""
    then = world.clock
    world.release("1.20.0")
    world.write_everywhere("later")
    _ok(world.create("1.19", "--as-of", then.isoformat()))
    assert world.show()["versions"]["1.19"]["state"] == "active"
    assert "later" not in world.text("1.19")
    result = world.create("1.20", "--as-of", then.isoformat())
    assert result.exit_code == 1 and "no final release of 1.20" in result.output


def test_docs_from_before_their_branches_were_reliable(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.release("1.20.0")
    plan = hosted.load_hosted_sources()
    late = type(plan)(**{**vars(plan), "docs_reliable_since": world.clock + timedelta(days=90)})
    monkeypatch.setattr(hosted, "load_hosted_sources", lambda: late)
    commit = world.git(DOCS, "rev-parse", "production")
    world.write_everywhere("later")
    result = world.create("1.19")
    assert result.exit_code == 1 and "--docs-commit" in result.output
    assert world.show()["versions"] == {}
    _ok(world.create("1.19", "--docs-commit", commit))
    assert "up to date" in _ok(world.create("1.19"))
    _ok(world.create("1.19", "--force"))  # without naming it again
    assert world.lock("1.19")["sources"]["docs"]["commit"] == commit
    assert "later" not in world.text("1.19")


def test_beside_an_unfinished_refresh(world: _World) -> None:
    """It has a lock of its own, and its build is not cleaned up."""
    storage = world.storage()
    store = PostgresIndexStore(storage)
    try:
        _ok(world.create("1.19"))
        _ok(world.create("1.19", "--force"))
        store.set_metadata("still", "here")
        assert world.tables() == 3
        store.publish()
    finally:
        store.close()

    other = VersionIndexStore(storage, "head", "1.19.0", None, None, compared=True)
    try:
        result = world.create("1.19", "--force")
        assert result.exit_code == 75 and "build of a version" in result.output
    finally:
        other.close()
    assert world.show()["versions"]["head"]["build"] is None
    assert "no build yet" in _ok(world.run("builds", "show"))


def test_without_a_build(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert world.show() | {"updated_at": ""} == {
        "schema": 1,
        "updated_at": "",
        "latest": None,
        "versions": {},
    }
    assert "No version" in _ok(world.run("builds", "show"))
    assert json.loads(_ok_stdout(world.create("1.19", "--dry-run")))["version"] == "1.19"
    assert world.admin.execute("SELECT to_regnamespace('pipecat_hub')").fetchone() == (None,)
    for args in (["1.19", "--lock"], ["1.19"]):
        assert world.run("builds", "show", *args).exit_code == 1
    for bad in ("1.19.0", "latest", "local", "../x"):
        assert world.create(bad).exit_code == 2
    monkeypatch.setenv("PIPECAT_HUB_DATABASE_URL", "postgresql://u:s3cret@127.0.0.1:1/x")
    result = world.create("1.19")
    assert result.exit_code == 2 and "s3cret" not in result.output + caplog.text
    monkeypatch.delenv("PIPECAT_HUB_DATABASE_URL")
    result = world.create("1.19")
    assert result.exit_code == 1 and "PIPECAT_HUB_DATABASE_URL" in result.output
    monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", "1.19")
    result = world.run("status")
    assert result.exit_code == 2 and "Postgres" in result.output
