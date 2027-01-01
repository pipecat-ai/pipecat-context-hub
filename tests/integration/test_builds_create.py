"""``builds create`` and ``builds show`` against real Git repos and a real database."""

from __future__ import annotations

import json
import os
import re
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
from pipecat_context_hub.services.index.postgres_versions import VersionIndexStore  # noqa: E402
from pipecat_context_hub.services.ingest.source_ingest import SourceIngester  # noqa: E402
from pipecat_context_hub.shared.config import SourceConfig, StorageConfig  # noqa: E402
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


def test_the_same_lock_gives_the_same_records(world: _World, tmp_path: Path) -> None:
    _ok(world.create("1.19"))
    first = world.report("1.19")
    saved = tmp_path / "lock.json"
    saved.write_text(world.run("builds", "show", "1.19", "--lock").stdout)
    # Not even a branch that was rewritten since stands in the way.
    world.git(EXAMPLES, "commit", "-q", "--amend", "-m", "rewritten")
    world.write_everywhere("second")
    _ok(world.create("1.19"))
    assert world.report("1.19")["record_digest"] != first["record_digest"]
    result = world.run("builds", "create", "--lock", str(saved))
    assert result.exit_code == 0, result.output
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


def test_beside_an_unfinished_refresh(world: _World, database: str) -> None:
    """It has a lock of its own, and its build is not cleaned up."""
    storage = StorageConfig(data_dir=world.root / "other", database_url=SecretStr(database))
    store = PostgresIndexStore(storage)
    try:
        _ok(world.create("1.19"))
        _ok(world.create("1.19", "--force"))
        store.set_metadata("still", "here")
        assert world.tables() == 3
        store.publish()
    finally:
        store.close()

    other = VersionIndexStore(storage, "head", "1.19.0", None)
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
