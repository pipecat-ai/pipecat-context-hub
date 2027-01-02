"""The ``builds`` command group: versioned builds for a shared hub. For its operators.

Exit codes: 0 done, or already up to date; 1 a lock that may not be built, or the build failed and
nothing changed for readers; 2 the database cannot be used, or was lost: if that was while a build
was published, it may be live, so look with `builds show` first; 75 another build or `refresh` is
running. As in every command of this CLI, click exits with 2 for a command line that is wrong, a
bad version name included.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import click

from pipecat_context_hub.shared.env_keys import DATABASE_URL_ENV
from pipecat_context_hub.shared.exit_codes import EXIT_INDEX_UNREADY
from pipecat_context_hub.shared.index_lock import RefreshInProgressError
from pipecat_context_hub.shared.interfaces import FatalIndexError, IndexUnavailableError
from pipecat_context_hub.shared.paths import redact_home_in_text
from pipecat_context_hub.shared.terminal import echo, echo_json
from pipecat_context_hub.shared.versioning import is_version_name, version_order

if TYPE_CHECKING:
    from pipecat_context_hub.builds.checks import Baseline
    from pipecat_context_hub.services.index.postgres_versions import Versions
    from pipecat_context_hub.shared.config import HubConfig

logger = logging.getLogger(__name__)


@click.group("builds", hidden=True)
def builds_group() -> None:
    """Build and list the Pipecat versions that a shared hub serves from Postgres."""


def register_builds_commands(group: click.Group) -> None:
    """Attach the ``builds`` command group to the main CLI group."""
    group.add_command(builds_group)


def _time(ctx: click.Context, param: click.Parameter, value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        time = datetime.fromisoformat(value)
    except ValueError:
        raise click.BadParameter(f"{value!r} is not a time such as 2026-12-18T04:05Z") from None
    return time if time.tzinfo is not None else time.replace(tzinfo=UTC)


def _version(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    if value is not None and not is_version_name(value):
        raise click.BadParameter(f"{value!r} is not a version such as 1.19, or head")
    return value


@contextlib.contextmanager
def _database(config: HubConfig) -> Iterator[None]:
    """Turn what can be wrong with the database into an exit code and one message."""
    from pipecat_context_hub.cli import _RefreshLockBusy
    from pipecat_context_hub.services.index.reopening import load_postgres_backend

    if config.storage.database_url is None:
        raise click.ClickException(
            f"Versioned builds need a Postgres database: set {DATABASE_URL_ENV}"
        )
    try:
        load_postgres_backend()  # says what to install
        yield
    except RefreshInProgressError as exc:
        raise _RefreshLockBusy(str(exc)) from exc
    except (FatalIndexError, IndexUnavailableError) as exc:
        logger.error("%s", redact_home_in_text(str(exc)))
        raise SystemExit(EXIT_INDEX_UNREADY) from exc


@builds_group.command("show")
@click.argument("version", required=False, callback=_version)
@click.option("--lock", "show_lock", is_flag=True, help="Print the lock of VERSION's live build.")
@click.option("--report", is_flag=True, help="Print the report of VERSION's live build.")
@click.option("--json", "as_json", is_flag=True, help="Print the public version list.")
@click.pass_context
def show_command(
    ctx: click.Context, version: str | None, show_lock: bool, report: bool, as_json: bool
) -> None:
    """List the versions, or show what VERSION was built from."""
    config: HubConfig = ctx.obj["config"]
    if show_lock + report + as_json > 1:
        raise click.UsageError("--lock, --report and --json exclude each other")
    if (show_lock or report) and version is None:
        raise click.UsageError("--lock and --report need a VERSION")
    if as_json and version is not None:
        raise click.UsageError("--json lists every version")
    with _database(config):
        from pipecat_context_hub.builds.versions import read_build, version_list
        from pipecat_context_hub.services.index.postgres_versions import read_versions

        versions = read_versions(config.storage)
    if as_json:
        echo_json(json.dumps(version_list(versions, datetime.now(UTC)), indent=2))
        return
    if version is not None:
        row = versions.rows.get(version)
        if row is None or ((show_lock or report) and row.live is None):
            raise click.ClickException(f"There is no build of {version}")
        if row.live is not None and (show_lock or report):
            echo_json(row.live.lock_json if show_lock else row.live.report_json)
            return
    for row in versions.rows.values():
        if version in (None, row.name):
            built = "no build yet"
            if row.live is not None:
                built = f"{row.live.name}, published {row.live.published_at:%Y-%m-%d %H:%M} UTC"
                if not row.live.readable:
                    built += ", in a format that this hub cannot read"
                elif read_build(row.live) is None:
                    built += ", with a lock or report that this hub cannot read"
            notes = [row.state if row.superseded_by is None else f"frozen by {row.superseded_by}"]
            notes += ["latest"] * (row.name == versions.latest) + ["on hold"] * row.hold
            echo(f"{row.name:<6} {built} ({', '.join(notes)})")
    if not versions.rows:
        echo("No version has been built yet.")


@builds_group.command("create")
@click.option("--version", "name", callback=_version, help="What to build: 1.19, or head.")
@click.option("--as-of", callback=_time, help="Build what the version was at this time (UTC).")
@click.option("--docs-commit", help="Use this commit of the docs, a full SHA.")
@click.option(
    "--lock",
    "lock_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Build exactly what this file names (`builds show VERSION --lock` prints one).",
)
@click.option("--force", is_flag=True, help="Build even if nothing has changed.")
@click.option("--accept-shrink", is_flag=True, help="Publish even if many records are gone.")
@click.option("--dry-run", is_flag=True, help="Print the lock and stop.")
@click.pass_context
def create_command(
    ctx: click.Context,
    name: str | None,
    as_of: datetime | None,
    docs_commit: str | None,
    lock_file: Path | None,
    force: bool,
    accept_shrink: bool,
    dry_run: bool,
) -> None:
    """Build one version, check it and publish it.

    A version that a newer release has ended is built as it was then, and is frozen.
    """
    from pipecat_context_hub.cli import _acquire_refresh_lock_or_exit, _require_free_disk

    config: HubConfig = ctx.obj["config"]
    if lock_file is not None and (as_of or docs_commit):
        raise click.UsageError("--lock names every commit, so it excludes the other two")
    if name is None and lock_file is None:
        raise click.UsageError("Name a --version or a --lock file")
    with _database(config):
        from pipecat_context_hub.builds.builder import BuildFailedError
        from pipecat_context_hub.builds.lock import LockError
        from pipecat_context_hub.builds.resolve import ResolveError
        from pipecat_context_hub.services.index.postgres_versions import VersionChangedError

        _require_free_disk(config.storage.data_dir, command="builds create")
        _acquire_refresh_lock_or_exit(config.storage.data_dir, logger, index_in_data_dir=False)
        try:
            _create(config, name, as_of, docs_commit, lock_file, force, accept_shrink, dry_run)
        except (BuildFailedError, LockError, ResolveError, VersionChangedError) as exc:
            raise click.ClickException(redact_home_in_text(str(exc))) from exc


def _create(
    config: HubConfig,
    name: str | None,
    as_of: datetime | None,
    docs_commit: str | None,
    lock_file: Path | None,
    force: bool,
    accept_shrink: bool,
    dry_run: bool,
) -> None:
    from pipecat_context_hub.builds.builder import Builder
    from pipecat_context_hub.builds.choose import choose_lock
    from pipecat_context_hub.builds.lock import Lock, LockError
    from pipecat_context_hub.builds.resolve import Resolver, ResolveError
    from pipecat_context_hub.builds.sources import load_hosted_sources
    from pipecat_context_hub.services.embedding import (
        EmbeddingIndexWriter,
        EmbeddingService,
        download_models,
    )
    from pipecat_context_hub.services.index.postgres_versions import (
        VersionIndexStore,
        confirm_up_to_date,
        freeze,
        read_versions,
    )
    from pipecat_context_hub.services.ingest.github_ingest import GitHubRepoIngester

    sources = load_hosted_sources()
    versions = read_versions(config.storage, to_write=True)
    given: Lock | None = None
    if lock_file is not None:
        try:
            text = lock_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LockError(f"The lock cannot be read: {exc}") from exc
        given = Lock.from_json(text)
        if name not in (None, given.version):
            raise click.UsageError(f"The lock is for {given.version}, not {name}")
        name = given.version
    assert name is not None  # nosec B101 - the caller checked it
    known = versions.rows.get(name)
    live = known.live if known is not None else None

    embedding = EmbeddingService(config.embedding)
    # Nothing is written through this one before there is a store: it makes the clones.
    cloner = GitHubRepoIngester(config, EmbeddingIndexWriter(None, embedding))
    resolver = Resolver(sources, cloner)
    ended: str | None = None
    try:
        chosen = choose_lock(
            name,
            known,
            resolver,
            sources,
            config.sources,
            given=given,
            as_of=as_of,
            docs_commit=docs_commit,
        )
        ended = chosen.superseded_by
    except (LockError, ResolveError):
        # If a release has ended the version, that holds all the same. Not looked at for a lock
        # from a file, which says nothing about it, or for an earlier time.
        if known is not None and given is None and as_of is None and not dry_run:
            with contextlib.suppress(ResolveError):  # the first error is the one to report
                ended = resolver.superseded_by(name)
        raise
    finally:
        # Now, because what follows can fail or find another build running, and the version
        # would stay active. One without a row gets its state when its build starts.
        if known is not None and ended is not None and not dry_run:
            freeze(config.storage, {name: ended})
    lock, superseded_by, compared = chosen.lock, chosen.superseded_by, chosen.compared
    if dry_run:
        echo_json(lock.to_json())
        return
    if (
        not force
        and known is not None
        and live is not None
        and live.readable
        and live.lock_digest == lock.digest
    ):
        confirm_up_to_date(config.storage, known, compared=compared)
        echo(f"{name} is up to date: {live.name}")
        return

    download_models(config)
    store = VersionIndexStore(
        config.storage, name, lock.pipecat_version, superseded_by, known, compared=compared
    )
    try:
        github = GitHubRepoIngester(config, EmbeddingIndexWriter(store, embedding))
        builder = Builder(config, sources, lock, store, github, resolver.clone, embedding)
        try:
            built, report = asyncio.run(
                builder.run(baseline=_baseline(versions, name), accept_shrink=accept_shrink)
            )
        except BaseException:
            # Not needed for a correct state: the next build of this version would do it.
            with contextlib.suppress(FatalIndexError):
                store.drop()
            raise
    finally:
        store.close()
    echo(f"Published {built}: {report.total} records in {report.seconds:.0f} s ({store.state})")


@builds_group.command("fetch-models")
@click.pass_context
def fetch_models_command(ctx: click.Context) -> None:
    """Download the models that searches need, for a machine that only serves versions.

    Needs no database. `refresh` and `builds create` download them too.
    """
    from pipecat_context_hub.services.embedding import download_models

    config: HubConfig = ctx.obj["config"]
    try:
        complete = download_models(config)
    except Exception as exc:
        reason = redact_home_in_text(str(exc))
        raise click.ClickException(f"The embedding model cannot be downloaded: {reason}") from exc
    if not complete:
        model = config.reranker.effective_model
        raise click.ClickException(f"The reranking model {model} cannot be downloaded or loaded")
    echo("The models are ready. Start `serve` again if it is running.")


def _baseline(versions: Versions, name: str) -> Baseline | None:
    """The live build of this version, or for its first one that of the nearest version. One
    whose report this hub cannot read is passed over."""
    from pipecat_context_hub.builds.checks import Baseline, Report, ReportError

    order = sorted({*versions.rows, name}, key=version_order)
    for row in sorted(
        versions.rows.values(), key=lambda row: abs(order.index(row.name) - order.index(name))
    ):
        if row.live is None:
            continue
        try:
            return Baseline(row.live.name, Report.from_json(row.live.report_json).total)
        except ReportError as exc:
            logger.warning("The size is not compared with %s. %s", row.live.name, exc)
    return None
