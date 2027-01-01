"""CLI entry point for the Pipecat Context Hub.

Provides ``serve`` (default) and ``refresh`` commands, plus the one-shot query
subcommands registered from :mod:`pipecat_context_hub.cli_query`.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import sys
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import click

from pipecat_context_hub.cli_audit import audit_group, register_audit_commands
from pipecat_context_hub.cli_install import register_install_command
from pipecat_context_hub.cli_query import register_query_commands
from pipecat_context_hub.cli_repos import register_repos_commands, repos_group
from pipecat_context_hub.shared import env_loading
from pipecat_context_hub.shared.config import HubConfig, ServerConfig
from pipecat_context_hub.shared.exit_codes import EXIT_INDEX_UNREADY, EXIT_REFRESH_IN_PROGRESS
from pipecat_context_hub.shared.repo_access import clone_failure_message
from pipecat_context_hub.shared.index_lock import (
    CLONES_LOCK,
    REFRESH_LOCK,
    SERVE_LOCK,
    IndexLock,
    IndexLockedError,
    RefreshInProgressError,
    refresh_in_progress,
    serve_is_running,
)
from pipecat_context_hub.shared.interfaces import (
    DOCS_COUNT_KEY,
    FatalIndexError,
    IndexUnavailableError,
)
from pipecat_context_hub.shared.paths import (
    is_reparse_link,
    redact_home,
    redact_home_in_text,
    same_dir,
    shown_path,
)
from pipecat_context_hub.shared.support_links import bug_report_hint
from pipecat_context_hub.shared.terminal import echo, escaped_click_errors, shown
from pipecat_context_hub.shared.versioning import (
    canonicalize_framework_pin,
    exact_release_version,
    is_head_sentinel,
    is_sentinel_pin,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pipecat_context_hub.server.http_transport import ShutdownSignals
    from pipecat_context_hub.services.index.postgres import PostgresIndexStore
    from pipecat_context_hub.services.index.reopening import ReopeningIndexStore
    from pipecat_context_hub.services.index.store import IndexStore
    from pipecat_context_hub.services.ingest.github_ingest import TagNotFoundError
    from pipecat_context_hub.services.ingest.pipecat_versions import FrameworkVersion
    from pipecat_context_hub.shared.types import ChunkedRecord

# Shared sentinel used by refresh bookkeeping for missing/unknown cells
# (SHA, existing count, updated count). Centralised so the summary
# renderer and the producers cannot drift.
_MISSING_SENTINEL = "\u2014"

# Every metadata key that describes the framework repo's records: its version
# provenance, and in Postgres the deprecation map built from it. Cleared
# together whenever those records are purged, replaced, or fail to re-ingest
# \u2014 centralised so the call sites that clear them (`_delete_repo_index_data`,
# `_settle_sources` and two branches in `refresh`) can't drift. What the records themselves
# say of their version is `_repo_version_key`.
_FRAMEWORK_PROVENANCE_METADATA_KEYS: tuple[str, ...] = (
    "framework_version",
    "indexed_framework_version",
    "indexed_framework_commits_ahead",
    "deprecation_map_commit_sha",
)


def _framework_pin_not_found(fw_version: str, exc: TagNotFoundError) -> click.ClickException:
    """Translate a `TagNotFoundError` for `--framework-version` into the
    user-facing `ClickException`. Shared by the pre-flight check and the
    clone-loop backstop so the message can't drift between the two sites."""
    return click.ClickException(f"--framework-version {fw_version!r}: {exc}")


_module_logger = logging.getLogger(__name__)


def _log_index_failure(config: HubConfig, logger: logging.Logger, exc: Exception) -> None:
    """Log why the index cannot be used, without the user's home directory.

    A database that cannot be reached is not a bug in the hub, so there is no hint to
    report one with Postgres storage.
    """
    hint = "" if config.storage.database_url is not None else f" {bug_report_hint()}"
    logger.error("%s%s", redact_home_in_text(str(exc)), hint)


def _open_index_store_or_exit(
    config: HubConfig, logger: logging.Logger, *, rebuild: bool, reset: bool = False
) -> IndexStore | PostgresIndexStore:
    """Open the on-disk index store, or exit with `EXIT_INDEX_UNREADY`.

    Shared by both `refresh` call sites (pre-`--reset-index` fail-fast path
    and the post-delete rebuild) so the error handling — including the
    redacted, front-door-consistent error message — cannot drift between them.
    *rebuild* is ``--force``: only then may a lost vector collection beside a
    populated keyword index be recreated (see :class:`IndexStore`). A lost
    keyword half beside vector records is refused either way.

    With Postgres storage neither applies; *reset* starts from an empty build,
    and the live one keeps serving until the new one is published.
    """
    from pipecat_context_hub.services.index.store import IndexStore

    try:
        if config.storage.database_url is not None:
            from pipecat_context_hub.services.index.reopening import load_postgres_backend

            pg_store: PostgresIndexStore = load_postgres_backend().PostgresIndexStore(
                config.storage, reset=reset
            )
            return pg_store
        # recover=True: refresh holds the exclusive refresh lock, so it alone
        # may repair an interrupted compaction while opening.
        return IndexStore(config.storage, recover=True, create=True, rebuild=rebuild)
    except RefreshInProgressError as exc:  # another machine is writing to the database
        raise _RefreshLockBusy(str(exc)) from exc
    except (FatalIndexError, IndexUnavailableError) as exc:
        # A pre-1.0 Chroma dir or a corrupt graph (IncompatibleIndexFormatError),
        # an interrupted compaction the open could not restore
        # (CompactionRestoreError), an unreadable keyword database
        # (CorruptKeywordIndexError), without --force a lost vector
        # collection (MissingVectorCollectionError, raised before the vector
        # half is touched), or, even with --force, a lost keyword half beside
        # vector records (LostKeywordIndexError: the reset remedy).
        _log_index_failure(config, logger, exc)
        raise SystemExit(EXIT_INDEX_UNREADY) from exc


# Per-source skip markers: `refresh` skips a source whose marker matches what
# it fetched. Built and parsed only through these, so the skip shortcut, the
# stale-repo cleanup and `_distrust_skip_markers` agree on their shape.
_DOCS_HASH_KEY = "docs:content_hash"
# Says for the docs what `_repo_vector_empty_key` says for a repo.
_DOCS_REINGEST_KEY = "docs:reingest"


def _repo_sha_key(slug: str) -> str:
    return f"repo:{slug}:commit_sha"


def _repo_slug_of_key(key: str) -> str | None:
    """The repo that any of the keys below or above is about, or None for another key."""
    kind, _, rest = key.partition(":")
    slug, _, _ = rest.rpartition(":")
    return slug if kind == "repo" and slug else None


def _repo_slug_of_sha_key(key: str) -> str | None:
    """The repo a :func:`_repo_sha_key` key names, or None for any other key."""
    slug = _repo_slug_of_key(key)
    return slug if slug is not None and key == _repo_sha_key(slug) else None


def _repo_delete_pending_key(slug: str) -> str:
    """Write-ahead flag: a delete of ``slug``'s records has started and no
    clean re-ingest has followed it yet (it may have failed, or been aborted).
    Also set on a repo whose refresh failed before its delete (checkout), so
    it is retried while keeping the commit marker cleanup discovers it by.

    The on-disk name ``cleanup_failed`` predates the write-ahead use; it is
    kept so indexes written by earlier versions keep their flags.
    """
    return f"repo:{slug}:cleanup_failed"


def _repo_vector_empty_key(slug: str) -> str:
    """Flag: re-ingest ``slug`` even at the commit that its marker names. Set when the
    vector half opened empty, and when an ingest failed and the live records were put
    back (`_settle_sources`)."""
    return f"repo:{slug}:vector_empty"


def _repo_version_key(slug: str) -> str:
    """The Pipecat version that the indexed records of the framework repo are labelled with,
    as `_version_label` writes it. No key: none was known, or a version of the hub that did
    not label source wrote them.

    The commit marker does not say it, because a release tag can be added to a commit that
    is indexed already. Nor does `indexed_framework_version`, which can be missing while
    the records are there.
    """
    return f"repo:{slug}:pipecat_version"


def _version_label(decided: FrameworkVersion | None) -> str | None:
    if decided is None or decided.version is None:
        return None
    return f"{decided.version}+{decided.commits_ahead}"


def _repo_reingest_flag_keys(slug: str) -> tuple[str, str]:
    """Flags that each block ``slug``'s unchanged-skip shortcut until a
    successful re-ingest (or the repo's removal) clears them all."""
    return _repo_delete_pending_key(slug), _repo_vector_empty_key(slug)


def _is_excluded(config: HubConfig, slug: str, sha: str) -> bool:
    """Whether local policy excludes the repo *slug*, or its commit *sha*.

    Which commit a tag names is known only from the local clone. Without it, or if it has
    no such tag, the commit counts as excluded.
    """
    from pipecat_context_hub.services.ingest.github_ingest import repo_ref_is_tainted
    from pipecat_context_hub.services.ingest.source_ingest import _sanitize_slug

    refs = set(config.sources.tainted_refs_by_repo.get(slug, []))
    clone = config.storage.data_dir / "repos" / _sanitize_slug(slug)
    return config.sources.is_tainted(slug) or repo_ref_is_tainted(clone, sha, refs)


def _settle_sources(config: HubConfig, store: PostgresIndexStore) -> None:
    """Bring every source of a Postgres build into one of three states.

    - Complete at the revision that its marker names: this run ingested it, or skipped it
      because the live build has it at that revision.
    - As it is in the live build, marker included, because this run failed to complete it.
      A flag makes the next refresh ingest it even if it has not changed: `--force` asked
      for that, and did not get it.
    - Absent, with its marker and all other metadata about it: policy or pruning removed
      it, or it never was complete.

    This is the one rule for what a refresh may publish, so it runs just before
    ``publish``. No revision that policy excludes is in either of the first two states.

    The build began as a copy of the live one, or empty after ``--reset-index`` or beside a
    live one of another format. Then there is nothing to go back to. A repo is incomplete
    while it has its delete-pending flag, set before anything of it is deleted and cleared
    after an ingest without errors.
    The docs have no marker from then until such an ingest. So only an error makes a source
    incomplete, never a count: a repo that has become empty is complete.
    """
    from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

    counts, metadata = store.get_counts_by_repo(), store.get_all_metadata()
    live = store.fallback_metadata()
    repos = {slug for slug in map(_repo_slug_of_key, metadata) if slug is not None}
    for source in sorted({DOCS_COUNT_KEY, *repos, *counts}):
        docs = source == DOCS_COUNT_KEY
        marker = _DOCS_HASH_KEY if docs else _repo_sha_key(source)
        complete = marker in metadata and _repo_delete_pending_key(source) not in metadata
        if complete and not _is_excluded(config, source, metadata[marker]):
            continue
        from_live = marker in live and not _is_excluded(config, source, live[marker])
        if from_live:
            _module_logger.warning(
                "The index keeps what it had of %s, because this refresh did not complete it",
                source,
            )
        elif complete or marker in live:
            _module_logger.warning(
                "Leaving %s out of the index: PIPECAT_HUB_TAINTED_REPOS or "
                "PIPECAT_HUB_TAINTED_REFS excludes what the index had of it, or names a tag "
                "that its local clone does not have, so that it cannot be checked. The next "
                "refresh that can fetch it adds it again if it is not excluded",
                source,
            )
        else:
            _module_logger.warning(
                "The index does not have %s, because this refresh did not complete it", source
            )
        flags = (_DOCS_REINGEST_KEY,) if docs else _repo_reingest_flag_keys(source)
        keys = [marker, *flags]
        if source == _FRAMEWORK_REPO:
            keys += [_repo_version_key(source), *_FRAMEWORK_PROVENANCE_METADATA_KEYS]
        store.restore(None if docs else source, keys, from_live=from_live)
        if from_live:
            store.set_metadata(flags[-1], "1")


def _keep_live_index(config: HubConfig, store: PostgresIndexStore) -> bool:
    """Whether the live index stays, because the settled build has no records and must not
    replace it.

    An empty build never replaces a live one of another format, for whatever reason it is
    empty: it could copy nothing from that one, which servers of its version still read.

    Otherwise the live index stays only if it has records of a source that is still wanted,
    and that this run did not complete. That happens only after ``--reset-index``, because
    otherwise such a source went back to its live state. A source that failed but has no
    records there, or that is excluded or no longer configured by now, keeps nothing alive.
    """
    if store.get_index_stats()["total"]:
        return False
    if store.live_is_other_format:
        return True
    counts, live = store.live_sources()
    metadata = store.get_all_metadata()
    for source in counts:
        docs = source == DOCS_COUNT_KEY
        marker = _DOCS_HASH_KEY if docs else _repo_sha_key(source)
        wanted = docs or source in config.sources.effective_repos
        # Settled, so each marker that is there vouches for a complete source.
        failed = wanted and marker in live and marker not in metadata
        if failed and not _is_excluded(config, source, live[marker]):
            return True
    return False


def _distrust_skip_markers(index_store: IndexStore | PostgresIndexStore) -> None:
    """Stop every skip marker from vouching for records the vector half lacks.

    Called when the vector half opened empty (lost and recreated by
    ``--force``, or created beside a keyword half that kept its markers). The
    docs hash is dropped. Each repo keeps its commit marker (the stale-repo
    cleanup and the tainted-ref purge find repos through it) and is flagged
    ``vector_empty`` instead, which the skip shortcut honours and a successful
    re-ingest (or the repo's cleanup) clears. So a source this run cannot
    fetch is still re-ingested by the next plain refresh.
    """
    metadata = index_store.get_all_metadata()
    flags = {
        _repo_vector_empty_key(slug): "1"
        for slug in map(_repo_slug_of_sha_key, metadata)
        if slug is not None
    }
    drop = [_DOCS_HASH_KEY] if _DOCS_HASH_KEY in metadata else []
    if flags or drop:
        index_store.set_metadata_batch(flags, delete_keys=drop)


# Free space `refresh` requires on the data-dir volume before it starts. The
# index plus repo clones are ~2 GB; a runaway HNSW file once consumed ~325 GB
# and left the machine with 4 GB free, so refuse early with room to spare.
_MIN_FREE_GB_DEFAULT = 5.0
_MIN_FREE_GB_ENV = env_loading.MIN_FREE_GB_ENV_VAR


def _min_free_bytes(env: dict[str, str] | None = None) -> int:
    """Required free bytes for `refresh`; ``PIPECAT_HUB_MIN_FREE_GB=0`` disables."""
    default = int(_MIN_FREE_GB_DEFAULT * 1024**3)
    raw = (os.environ if env is None else env).get(_MIN_FREE_GB_ENV)
    if raw is None or not raw.strip():
        return default
    try:
        gb = float(raw)
    except ValueError:
        return default
    if not math.isfinite(gb) or gb < 0:
        return default
    try:
        return int(gb * 1024**3)
    except OverflowError:  # e.g. 1e300 GB overflows to inf
        return default


def _require_free_disk(data_dir: Path, *, min_free: int | None = None) -> None:
    """Abort `refresh` before it writes anything if the volume is nearly full."""
    required = _min_free_bytes() if min_free is None else min_free
    if required <= 0:
        return
    probe = data_dir.expanduser()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return  # can't tell; never block a refresh on a failed probe
    if free < required:
        raise click.ClickException(
            f"Refusing to refresh: only {free / 1024**3:.1f} GB free on the volume holding "
            f"{shown_path(data_dir)} (need {required / 1024**3:.1f} GB). Free up space, or set "
            f"{_MIN_FREE_GB_ENV}=0 to skip this check."
        )


# How long `refresh` waits for readers' brief shared holds on its lock (an
# index open takes well under this) before deciding another refresh runs.
_REFRESH_LOCK_ATTEMPTS = 200
_REFRESH_LOCK_RETRY_DELAY = 0.05

# How long stdio `serve` waits, before it closes the index on exit, for a read that
# is still running. A read takes milliseconds; the bound is for one that is stuck.
_SERVE_CLOSE_WAIT_SECS = 5.0
# The same when a watchdog ends stdio `serve`. Shorter than the 1 s that
# `server/transport.py` gives this step before it exits without it.
_WATCHDOG_CLOSE_WAIT_SECS = 0.5
_INDEX_LEFT_OPEN = "Shutdown: index left open, a call is still using it."


class _RefreshLockBusy(click.ClickException):
    """A retry-later refusal: exits 75 (EX_TEMPFAIL) like the query commands."""

    exit_code = EXIT_REFRESH_IN_PROGRESS


def _acquire_refresh_lock_or_exit(
    data_dir: Path, logger: logging.Logger, *, index_in_data_dir: bool = True
) -> None:
    """Take the exclusive locks of a refresh, released when the click command ends.

    Every refresh on a data dir works in the same repo clones, so each takes the
    clones lock. One that also rewrites the index there takes the refresh lock,
    which makes its readers wait: two of them would interleave writes to the same
    Chroma HNSW files. *index_in_data_dir* is False with Postgres storage: such a
    refresh leaves an index in the data dir alone, and must not stop its readers.
    A live `serve` is only warned about, never refused: it is a
    long-running reader and refresh-while-serving is the normal workflow.
    """
    clones = IndexLock(data_dir, CLONES_LOCK, exclusive=True)
    try:
        clones.acquire()
    except IndexLockedError as exc:
        raise _RefreshLockBusy(
            f"Another `refresh` is already running on {shown_path(data_dir)}. "
            "Wait for it to finish; both would work in the same repo clones."
        ) from exc
    click.get_current_context().call_on_close(clones.release)
    if not index_in_data_dir:
        return
    lock = IndexLock(data_dir, REFRESH_LOCK, exclusive=True)
    try:
        # Readers hold this lock shared while they open the index (and probe
        # it before every call), so contention is not proof of another
        # refresh: retry for a while before calling it one.
        lock.acquire(attempts=_REFRESH_LOCK_ATTEMPTS, delay=_REFRESH_LOCK_RETRY_DELAY)
    except IndexLockedError as exc:
        # Still busy after the retries: a shared probe tells an exclusive
        # holder (another refresh) from readers that kept it busy.
        if not refresh_in_progress(data_dir):
            raise _RefreshLockBusy(
                f"Processes reading the index on {shown_path(data_dir)} (`serve` or CLI "
                "queries opening it) kept the refresh lock busy. Retry the refresh."
            ) from exc
        raise _RefreshLockBusy(
            f"Another `refresh` is already running on {shown_path(data_dir)}. "
            "Wait for it to finish; concurrent refreshes can corrupt the vector index."
        ) from exc
    click.get_current_context().call_on_close(lock.release)
    if serve_is_running(data_dir):
        logger.warning(
            "A `serve` process has this index open. Refresh will proceed; the server "
            "answers tool calls with a retry-in-60-120-seconds message meanwhile and "
            "reopens the rebuilt index afterwards."
        )


# Values of PIPECAT_HUB_WARMUP that disable pre-warm. Anything else
# (including unset, "1", "true", or garbage like "yes") enables it — the
# default is "warm unless explicitly told not to".
_WARMUP_DISABLED_VALUES = frozenset({"0", "false", "False", "FALSE", "no", "No", "NO"})


def _warmup_enabled(env: dict[str, str] | None = None) -> bool:
    """Return True when model pre-warm should run.

    Reads ``PIPECAT_HUB_WARMUP`` from ``env`` (defaults to ``os.environ``).
    Disabled on ``0`` / ``false`` / ``no`` (any common casing). Any other
    value — including unset — enables pre-warm.
    """
    source = env if env is not None else os.environ
    return source.get("PIPECAT_HUB_WARMUP", "1").strip() not in _WARMUP_DISABLED_VALUES


# Env-var values that turn on a *default-off* opt-in — shared by
# PIPECAT_HUB_PRUNE (refresh's repo-deletion cleanup) and
# PIPECAT_HUB_DEBUG_PROBE (serve's probe file). Named for the shape rather
# than for the first consumer, since it now has two.
#
# Unlike _WARMUP_DISABLED_VALUES above, membership *enables*: pruning deletes
# previously-indexed data, so an unrecognized value (typo, unexpected casing)
# must resolve to False, not True.
_OPT_IN_ENABLED_VALUES = frozenset({"1", "true", "True", "TRUE", "yes", "Yes", "YES"})


def _prune_enabled(env: dict[str, str] | None = None) -> bool:
    """Return True when refresh should delete unconfigured-this-run repo data.

    Reads ``env_loading.PRUNE_ENV_VAR`` (``PIPECAT_HUB_PRUNE``) from ``env``
    (defaults to ``os.environ``). Deliberately not wired through Click's
    ``envvar=`` for the ``--prune`` option: Click's own boolean parser would
    reject a garbage value with a UsageError before this function's
    safe-default handling could apply. Enabled only on an exact match
    (case-exact, after stripping whitespace) against
    ``_OPT_IN_ENABLED_VALUES``; any other value — including unset, "0", or a
    typo like "tRuE" — resolves to False (no deletion).
    """
    source = env if env is not None else os.environ
    return source.get(env_loading.PRUNE_ENV_VAR, "").strip() in _OPT_IN_ENABLED_VALUES


def _debug_probe_enabled(env: dict[str, str] | None = None) -> bool:
    """Return True when `serve` should write the opt-in debug probe file.

    Shares ``_OPT_IN_ENABLED_VALUES`` with :func:`_prune_enabled` rather than
    testing ``== "1"`` inline: both are default-off opt-ins, and there is no
    reason for ``PIPECAT_HUB_DEBUG_PROBE=true`` to silently do nothing while
    ``PIPECAT_HUB_PRUNE=true`` works. Same safe default — an unrecognized
    value resolves to False.
    """
    source = env if env is not None else os.environ
    return source.get(env_loading.DEBUG_PROBE_ENV_VAR, "").strip() in _OPT_IN_ENABLED_VALUES


def _prewarm_models(
    embedding_svc: object,
    cross_encoder: object | None,
    *,
    stopping: Callable[[], bool] = lambda: False,
) -> None:
    """Eagerly load retrieval models so the first MCP query is warm.

    Far cheaper than it once was: loading through ``sentence_transformers``
    dragged in ``torch`` and could take 30-130s on Windows CPU, whereas the
    ONNX backend imports and loads in well under a second. Pre-warming is kept
    because it still moves that cost off the first query, and because
    ``PIPECAT_HUB_WARMUP=0`` is a documented escape hatch. Failures are logged
    and swallowed — the lazy-load paths still handle first-query loading.

    *stopping* is asked before each load; once true, nothing more is loaded.
    """
    if stopping():
        return
    if not _warmup_enabled():
        _module_logger.info("Model pre-warm skipped: PIPECAT_HUB_WARMUP=0")
        return
    warmup_start = time.monotonic()
    try:
        embedding_svc.embed_query("warmup")  # type: ignore[attr-defined]
        _module_logger.info("Embedding model pre-warmed in %.1fs", time.monotonic() - warmup_start)
    except Exception:
        _module_logger.exception("Embedding model pre-warm failed; falling back to lazy load")
    if cross_encoder is not None and not stopping():
        ce_start = time.monotonic()
        try:
            cross_encoder.ensure_model()  # type: ignore[attr-defined]
            _module_logger.info("Cross-encoder pre-warmed in %.1fs", time.monotonic() - ce_start)
        except Exception:
            _module_logger.exception("Cross-encoder pre-warm failed; falling back to lazy load")


def _configure_logging(level: str) -> None:
    """Set up basic logging to stderr (stdout is used by MCP stdio transport)."""
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )


def _refuse_unsafe_data_dir(data_dir: Path, resolved_data_dir: Path) -> None:
    """Raise unless ``resolved_data_dir`` is a plausible index directory.

    Deliberately a *floor*, not a whitelist: it refuses the three targets
    whose deletion is never a legitimate ``--reset-index`` — a filesystem
    root, the home directory itself, and any ancestor of home (``/Users``,
    ``/home``). A depth threshold (``len(parts) < 3``) was considered and
    rejected: it would refuse a perfectly reasonable containerised
    ``PIPECAT_HUB_DATA_DIR=/data``.

    Comparison is by *filesystem identity* (``shared.paths.same_dir``, i.e.
    ``(st_dev, st_ino)``), not ``==``, for the same reason
    ``config_collides_with_dir()`` uses it: ``Path.resolve()`` preserves the
    caller's casing on case-insensitive volumes, so
    ``PIPECAT_HUB_DATA_DIR=/Users/Varun`` would pass a string comparison
    against a real home of ``/Users/varun`` and reach ``shutil.rmtree``. The
    string comparison is kept as well, since it still catches a
    not-yet-existing path that cannot be stat'd.
    """
    unsafe: list[Path] = [Path(resolved_data_dir.anchor or resolved_data_dir.root)]
    try:
        home = Path.home().resolve(strict=False)
    except (RuntimeError, OSError):
        home = None
    if home is not None:
        unsafe.append(home)
        unsafe.extend(home.parents)

    try:
        target_stat: os.stat_result | None = resolved_data_dir.stat()
    except (OSError, ValueError):
        target_stat = None

    def _is_unsafe(candidate: Path) -> bool:
        if resolved_data_dir == candidate:
            return True
        if target_stat is None:
            return False
        return same_dir(candidate, target_stat)

    if any(_is_unsafe(candidate) for candidate in unsafe):
        raise click.ClickException(
            f"Refusing to delete {shown_path(data_dir)}: it is a filesystem root or "
            "home directory, not an index directory. Point PIPECAT_HUB_DATA_DIR at a "
            "dedicated directory before retrying --reset-index."
        )


def _delete_local_index_storage(data_dir: Path, *, keep: Collection[str] = ()) -> None:
    """Delete the persisted local index directory for a clean rebuild.

    The files in it that *keep* names are never touched, and then the directory
    stays too.

    Defense in depth against a colliding ``PIPECAT_HUB_DATA_DIR`` supplied by
    a real environment variable or cwd ``.env`` (the narrower case of a
    colliding value originating in ``config.toml`` itself is handled by
    ``load_global_config()``'s own skip-and-warn above): if the active
    config file (per ``resolve_global_config_path()``) lives or resolves
    inside ``data_dir`` and actually exists, abort before ``shutil.rmtree``
    rather than delete the operator's machine-global config out from under
    them. A stale/deleted or never-created config path never blocks a real
    ``--reset-index`` — only an existing file in effect is worth protecting.

    The same protection covers the *project-local* config source, the cwd
    ``.env`` (``env_loading.dotenv_collides_with_dir``, sharing one predicate
    with the ``config.toml`` check above). Protecting only ``config.toml`` left
    the more natural spelling of the same hazard wide open: a project ``.env``
    saying ``PIPECAT_HUB_DATA_DIR=.`` makes the data dir the working tree that
    holds that very ``.env``, and the ``config.toml`` check cannot fire because
    the machine-global file lives elsewhere.

    A second, unconditional floor guards the case the config-collision check
    structurally cannot: an operator who has never created a ``config.toml``
    (i.e. every user before this branch) gets no collision hit at all, so a
    ``PIPECAT_HUB_DATA_DIR`` of ``/`` or ``$HOME`` would otherwise reach
    ``shutil.rmtree`` unguarded. Refuse a filesystem root, the home directory
    itself, and any ancestor of home — see ``_refuse_unsafe_data_dir()`` for
    the exact contract (notably: no depth threshold, which was considered and
    rejected).

    Both guards, and the deletion itself, operate on the *normalized* path, so
    what was validated is exactly what is removed.

    One post-deletion repair: when ``data_dir`` is itself a symlink to a
    directory — or, on Windows, a directory junction, which ``resolve()``
    follows identically but ``is_symlink()`` does not report (see
    :func:`~pipecat_context_hub.shared.paths.is_reparse_link`) —
    ``rmtree(resolved_data_dir)`` deletes the link's *target* through the link,
    leaving the link dangling. ``IndexStore``'s subsequent
    ``data_dir.mkdir(parents=True, exist_ok=True)`` then raises
    ``FileExistsError`` — ``exist_ok`` only suppresses when the existing path
    ``is_dir()``, which a dangling symlink is not — so the reset would abort
    the very rebuild it exists to enable. Recreating the resolved directory
    restores the link. Deliberately scoped to the symlink case: for an
    ordinary directory the contract is "gone after reset", which
    ``TestDataDirSafetyFloor`` pins.
    """
    try:
        expanded_data_dir = data_dir.expanduser()
    except (ValueError, OSError, RuntimeError):
        expanded_data_dir = data_dir
    try:
        resolved_data_dir = expanded_data_dir.resolve(strict=False)
    except (ValueError, OSError, RuntimeError):
        # Same crash-safety contract as env_loading.config_collides_with_dir:
        # `resolve()` raises RuntimeError for a symlink loop on Python <=3.12.
        resolved_data_dir = Path(os.path.abspath(data_dir))
    data_dir_was_symlink = is_reparse_link(expanded_data_dir)
    _refuse_unsafe_data_dir(data_dir, resolved_data_dir)
    colliding_config_path = env_loading.config_collides_with_dir(resolved_data_dir)
    if colliding_config_path is not None:
        raise click.ClickException(
            f"Refusing to delete {shown_path(data_dir)}: it contains the active "
            f"config.toml ({shown_path(colliding_config_path)}). Move PIPECAT_HUB_DATA_DIR "
            "or the config file so they don't collide, then retry --reset-index."
        )
    colliding_dotenv_path = env_loading.dotenv_collides_with_dir(resolved_data_dir)
    if colliding_dotenv_path is not None:
        raise click.ClickException(
            f"Refusing to delete {shown_path(data_dir)}: it contains the active "
            f"project .env ({shown_path(colliding_dotenv_path)}). Point PIPECAT_HUB_DATA_DIR "
            "at a directory outside your project (or run from elsewhere), then retry "
            "--reset-index."
        )
    if keep:
        for path in [path for path in resolved_data_dir.iterdir() if path.name not in keep]:
            # The link first: `is_dir` follows it, and raises if it leads somewhere forbidden.
            if not is_reparse_link(path) and path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    path.unlink()
    else:
        shutil.rmtree(resolved_data_dir, ignore_errors=True)
    if data_dir_was_symlink:
        # See the docstring: the symlink survives, its target does not. Put
        # the target back so `PIPECAT_HUB_DATA_DIR=<symlink>` still resolves
        # to a directory for the rebuild that immediately follows.
        try:
            resolved_data_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # Never fatal: the rebuild's own mkdir gets the next attempt, and
            # a reset that deleted successfully has already done its job.
            _module_logger.warning(
                "Could not recreate %s after reset (%s); the symlinked data dir may "
                "need to be recreated manually",
                shown_path(resolved_data_dir),
                exc,
            )


async def _delete_repo_index_data(
    index_store: IndexStore | PostgresIndexStore, slug: str, meta_key: str
) -> bool:
    """Remove every trace of ``slug`` from the index: records + bookkeeping.

    Shared by every deletion site in ``refresh``'s cleanup pass — tainted
    repo, ``--prune``-authorized removal of an unconfigured one, and a
    tainted ref whose already-*indexed* ref is also tainted — so the
    sequence — including the framework-repo special case, whose version
    metadata describes records that no longer exist once the repo is gone —
    cannot drift between them.

    Best-effort: ``IndexStore.delete_by_repo`` can now raise on an FTS-layer
    failure (round-5 gauntlet fix). This is a cleanup pass, not core
    ingestion, so a failure here is logged and swallowed rather than crashing
    the whole refresh. The repo's stale data may persist for another run;
    that is strictly better than aborting an otherwise-successful refresh
    over cleanup of an already-unwanted repo. Every caller reports a
    ``False`` return through ``all_errors`` so the failure is visible in the
    refresh summary, not just a log line.

    Returns ``True`` on success, ``False`` if the record or bookkeeping delete
    failed — callers use this to surface the failure through the refresh
    summary rather than only a log line. The framework provenance keys and the
    repo commit marker are cleared in one atomic batch (a batch call can't
    leave partial state, so there is no ordering concern between them).

    Write-ahead: the repo's delete-pending flag is set *before* the
    records are touched and cleared only with the commit marker, so a partial
    delete (vector side gone, FTS rows left) can never sit behind an
    unchanged-skip marker. If the flag cannot be written, nothing is deleted.
    """
    from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

    try:
        index_store.set_metadata(_repo_delete_pending_key(slug), "1")
        await index_store.delete_by_repo(slug)
    except FatalIndexError:
        raise
    except Exception:
        _module_logger.exception(
            "Failed to delete index data for %s during cleanup; its stale "
            "records may persist until a future refresh retries the cleanup",
            slug,
        )
        return False
    try:
        # No framework records left for the pin or provenance to describe.
        # The re-ingest flags too: with the commit marker gone, cleanup never
        # finds this repo again to clear them.
        repo_keys = [meta_key, _repo_version_key(slug), *_repo_reingest_flag_keys(slug)]
        delete_keys = (
            [*_FRAMEWORK_PROVENANCE_METADATA_KEYS, *repo_keys]
            if slug == _FRAMEWORK_REPO
            else repo_keys
        )
        index_store.set_metadata_batch({}, delete_keys=delete_keys)
    except FatalIndexError:
        raise
    except Exception:
        _module_logger.exception(
            "Failed to clear bookkeeping metadata for %s after a successful "
            "index delete; its stale metadata keys may persist until a "
            "future refresh retries the cleanup",
            slug,
        )
        return False
    return True


def _log_serve_cwd() -> None:
    """Log the cwd and PIPECAT_HUB_* key names this invocation actually saw.

    Permanent diagnostic (not removed after investigation): confirms, at a
    glance, what config provenance a globally-installed MCP server had, whose
    cwd/env may differ from an operator's interactive shell. Key *names* only,
    never values (``PIPECAT_HUB_EXTRA_REPOS`` can be ~70 repos), and the cwd is
    home-redacted through the same helper as the startup banner — these stderr
    lines are exactly what operators paste into the bug-report flow
    ``shared/support_links.py`` promotes, and an absolute cwd carries the OS
    username and often a client or project name.
    """
    # `Path.cwd()` is not infallible: it raises FileNotFoundError when the
    # process's working directory has been unlinked (a real case for a
    # long-lived MCP server whose launching project directory is deleted or
    # moved), and OSError/RuntimeError on other getcwd failures. This
    # diagnostic is *mandatory* on every serve boot, so it must be at least as
    # crash-safe as its opt-in sibling `_write_serve_debug_probe` — which
    # already wraps the identical call precisely because a diagnostic must
    # never take down `serve`.
    try:
        cwd = redact_home(Path.cwd())
    except Exception:
        cwd = "<unavailable>"
    _module_logger.info(
        "serve cwd=%s env_keys=%s",
        cwd,
        sorted(k for k in os.environ if k.startswith("PIPECAT_HUB_")),
    )


def _write_serve_debug_probe() -> None:
    """Write cwd/env-key evidence to a temp file, opt-in via PIPECAT_HUB_DEBUG_PROBE=1.

    Secondary observable for Phase 0's MCP-cwd verification, for use only if
    the MCP client's stderr/log surface can't be located. Never fires unless
    explicitly requested — it is not a substitute for the permanent
    ``logger.info`` line above, just a fallback in case that line's output
    isn't reachable. Failures are logged and swallowed; a debug probe must
    never crash `serve`.
    """
    try:
        home = Path.home()
        probe_dir = home / ".cache" / "pipecat-context-hub"
        probe_path = probe_dir / "serve-debug.log"
        # O_NOFOLLOW below protects the *leaf* only. `mkdir(parents=True)`
        # follows a symlinked (or, on Windows, junctioned) intermediate
        # component without complaint, so a `~/.cache` — or
        # `~/.cache/pipecat-context-hub` — planted as a link by another local
        # account would have this probe create its directory and append its
        # diagnostics inside an attacker-chosen tree, with the leaf-level
        # O_NOFOLLOW reporting success. Refuse any linked component *under*
        # home instead: home itself is legitimately a link on plenty of setups
        # (`/home/u` -> `/mnt/…`), and it is the account's own directory, so it
        # is the trust root here rather than something to check.
        #
        # This is a pre-flight check, not an atomic one — a link planted
        # between the check and the mkdir still wins. That race needs write
        # access to a directory under the server user's own home, and this is
        # an opt-in diagnostic with a permanent `logger.info` equivalent, so
        # closing the common pre-planted case is the proportionate fix.
        for ancestor in (probe_dir.parent, probe_dir):
            if is_reparse_link(ancestor):
                _module_logger.warning(
                    "PIPECAT_HUB_DEBUG_PROBE=1: skipping debug probe — %s is a symlink or "
                    "junction, so writing through it could land the probe in a directory "
                    "chosen by another account. Use the `serve cwd=… env_keys=…` log line "
                    "instead.",
                    redact_home(ancestor),
                )
                return
        # 0o700, not mkdir's default 0o777&~umask: this directory is created
        # by a *server* process and holds a log only its owner should read or
        # replace. exist_ok=True means an already-present directory keeps its
        # mode, which is fine — the point is not to create a world-traversable
        # one here.
        probe_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # O_NOFOLLOW + O_CREAT is what makes the append safe: `open("a")`
        # follows symlinks, so anyone able to write in this directory could
        # pre-create the log as a symlink and have `serve` append to an
        # arbitrary file the server user can write. With O_NOFOLLOW the open
        # fails (ELOOP) instead, and the failure is logged and swallowed like
        # every other probe failure. 0o600 keeps the created file private.
        #
        # Where the flag does not exist (notably Windows), the previous
        # `getattr(os, "O_NOFOLLOW", 0)` spelling silently OR'd in a no-op and
        # opened the path anyway — i.e. the one platform without the
        # protection was the one that skipped it. Refuse instead: this is an
        # optional diagnostic with a permanent `logger.info` equivalent, so
        # not writing it costs nothing next to appending into an
        # attacker-chosen file.
        nofollow = getattr(os, "O_NOFOLLOW", None)
        if nofollow is None:
            _module_logger.warning(
                "PIPECAT_HUB_DEBUG_PROBE=1: skipping debug probe — this platform has no "
                "O_NOFOLLOW, so the append at %s could follow a symlink planted by "
                "another account. Use the `serve cwd=… env_keys=…` log line instead.",
                redact_home(probe_path),
            )
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | nofollow
        fd = os.open(probe_path, flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(
                f"{datetime.now(UTC).isoformat()} serve cwd={redact_home(Path.cwd())} "
                f"env_keys={sorted(k for k in os.environ if k.startswith('PIPECAT_HUB_'))}\n"
            )
        _module_logger.info(
            "PIPECAT_HUB_DEBUG_PROBE=1: wrote serve debug probe to %s",
            redact_home(probe_path),
        )
    except Exception as exc:
        # Path.home() raises RuntimeError (not OSError) when the home
        # directory can't be determined — broadened from except OSError to
        # actually cover that case, matching shared/paths.py's redact_home,
        # which wraps the same call for the same reason. A debug probe must
        # never crash serve, regardless of which exception it hits.
        #
        # A redacted single-line warning, not `logger.exception`: the traceback
        # renders source lines and the exception's own `__str__`, and OSError's
        # `__str__` appends the absolute filename it failed on — putting the
        # operator's home directory, and with it the OS username, into exactly
        # the stderr lines `shared/support_links.py`'s bug-report flow asks
        # them to paste. The success path above and `_log_serve_cwd` both
        # already redact; this path was the one hole. The exception type is
        # named explicitly since the traceback no longer supplies it, and the
        # message goes through `redact_home_in_text` (not `redact_home`) because
        # the path is embedded mid-string rather than being the whole argument.
        _module_logger.warning(
            "PIPECAT_HUB_DEBUG_PROBE=1: failed to write serve debug probe (%s: %s)",
            type(exc).__name__,
            redact_home_in_text(str(exc)),
        )


class TerminalSafeGroup(click.Group):
    """The hub's root group: click's own error rendering is terminal-safe.

    Click prints a ``ClickException`` itself (``ClickException.show`` in
    ``main``), bypassing ``terminal.echo``, and several embed configured paths
    (the data dir, a colliding ``config.toml``). Root-level parsing
    (``make_context``) and dispatch (``invoke``: every subcommand's parsing and
    callback, nested groups included) run inside
    :func:`terminal.escaped_click_errors`, so the message is escaped before
    ``main`` shows it. ``plugin.py``'s bridge calls this group's ``main``, so
    both front doors share it. A source test pins that every group in ``src/``
    is this class or reachable from it.
    """

    def make_context(
        self,
        info_name: str | None,
        args: list[str],
        parent: click.Context | None = None,
        **extra: Any,
    ) -> click.Context:
        with escaped_click_errors():
            return super().make_context(info_name, args, parent=parent, **extra)

    def invoke(self, ctx: click.Context) -> Any:
        with escaped_click_errors():
            return super().invoke(ctx)


@click.group(cls=TerminalSafeGroup, invoke_without_command=True)
@click.version_option(package_name="pipecat-ai-context-hub", prog_name="pipecat-context-hub")
@click.option("--log-level", default="INFO", help="Logging level.")
@click.pass_context
def main(ctx: click.Context, log_level: str) -> None:
    """Pipecat Context Hub — local-first MCP server + one-shot query CLI.

    \b
    Query commands (search-*, get-*, check-deprecation, status) print the
    tool's JSON to stdout; logs and errors go to stderr. Exit codes:
    0 = success, 1 = invalid input, 2 = index missing or empty — build it
    once with `pipecat-context-hub refresh` (first run takes minutes).
    """
    # Loader calls run *after* _configure_logging (deliberately inverting the
    # prior order): no .env/config.toml-settable key feeds logging setup
    # (it reads only the --log-level CLI option), so nothing is lost by
    # moving both later, and malformed-config warnings are emitted through
    # configured logging instead of Python's last-resort handler.
    _configure_logging(log_level)
    # `repos` is a config editor: the loader's "Loaded N key(s) from config.toml" INFO line is
    # noise there, and `repos add` is about to rewrite that very file. `audit` never reads the
    # config at all. Warnings still show.
    # An explicit `--log-level` is honoured: only the default level is muted.
    log_level_is_default = (
        ctx.get_parameter_source("log_level") is click.core.ParameterSource.DEFAULT
    )
    with _loader_info_muted(
        ctx.invoked_subcommand in {repos_group.name, audit_group.name} and log_level_is_default
    ):
        provenance = env_loading.load_env_layers()
    ctx.ensure_object(dict)
    ctx.obj["env_provenance"] = provenance
    config = HubConfig()
    ctx.obj["config"] = config.model_copy(
        update={"server": config.server.model_copy(update={"log_level": log_level})}
    )
    if ctx.invoked_subcommand is None:
        ctx.invoke(serve)


@contextlib.contextmanager
def _loader_info_muted(mute: bool) -> Iterator[None]:
    """Raise the env loader's effective threshold to WARNING for the block when ``mute``.

    Uses the *effective* (inherited) level, not the logger's own ``.level`` (``NOTSET`` = 0
    when it inherits): otherwise ``--log-level ERROR`` would be lowered to WARNING. The
    raw own level is what gets restored.
    """
    loader_logger = logging.getLogger(env_loading.__name__)
    previous = loader_logger.level
    if mute:
        loader_logger.setLevel(max(loader_logger.getEffectiveLevel(), logging.WARNING))
    try:
        yield
    finally:
        loader_logger.setLevel(previous)


def _resolve_watch_and_idle_plan(
    config: HubConfig, original_ppid: int, logger: logging.Logger
) -> tuple[int | None, float]:
    """Resolve the client-death watch plan and the gated idle timeout.

    Centralizes the policy that sits between the config layer (operator
    intent) and the transport layer (process topology): when a reliable
    client-death watchdog is active, the idle timeout is redundant and
    would only reap a warm hub during a quiet stretch of an active
    session, so it is disabled — unless the operator set it explicitly.
    Returns ``(client_watch_pid, idle_timeout_secs)`` for ``serve_stdio``.

    Call this at process entry, *before* the slow index/model startup.
    ``resolve_watch_plan`` probes the parent with ``ps``; a client that
    dies during the cold-start window would, by the time startup
    finishes, have left ``uv`` reparented to PID 1 — unresolvable — so
    the grandparent watch would never be installed. Resolving early
    captures the grandparent while its PID is still live.
    """
    from pipecat_context_hub.server.transport import resolve_watch_plan

    idle_timeout_secs = config.server.effective_idle_timeout_secs
    parent_watch_secs = config.server.effective_parent_watch_interval_secs
    # Reliable client-death detection is only available off-Windows with
    # the parent-watch enabled; otherwise the idle timeout stays as the
    # sole fallback and is never auto-disabled.
    if sys.platform == "win32" or parent_watch_secs <= 0:
        return (None, idle_timeout_secs)

    plan = resolve_watch_plan(original_ppid)
    if (
        plan.detection_reliable
        and idle_timeout_secs > 0
        and not config.server.idle_timeout_explicitly_set
    ):
        target = (
            "direct-parent death"
            if plan.client_watch_pid is None
            else f"client pid {plan.client_watch_pid} (intermediate launcher)"
        )
        logger.info(
            "Idle watchdog disabled: watching %s for client exit. "
            "Set PIPECAT_HUB_IDLE_TIMEOUT_SECS to re-enable an idle backstop.",
            target,
        )
        idle_timeout_secs = 0.0
    return (plan.client_watch_pid, idle_timeout_secs)


def _serve_options(command: Callable[..., None]) -> Callable[..., None]:
    """The options ``serve`` and ``start`` share.

    Every default is ``None`` (or empty), so that an HTTP option given without
    ``--transport http`` can be told from one left alone.
    """
    options = (
        click.option(
            "--transport",
            type=click.Choice(["stdio", "http"]),
            help="How clients connect.  [default: stdio]",
        ),
        click.option(
            "--host",
            help="Address to listen on (--transport http only).  [default: 127.0.0.1]",
        ),
        click.option(
            "--port",
            type=click.IntRange(1, 65535),
            help="Port to listen on (--transport http only).  [default: 8000]",
        ),
        click.option(
            "--allowed-host",
            "allowed_hosts",
            multiple=True,
            metavar="HOST[:PORT]",
            help=(
                "Host header to accept (--transport http only; repeatable). "
                "Needed to listen on a non-loopback address."
            ),
        ),
    )
    for option in reversed(options):
        command = option(command)
    return command


def _resolve_http_settings(
    server: ServerConfig,
    transport: str | None,
    host: str | None,
    port: int | None,
    allowed_hosts: tuple[str, ...],
) -> ServerConfig:
    """Apply the ``serve`` options to *server*, refusing combinations that cannot work."""
    transport = transport or server.transport
    if transport != "http":
        given = [
            name
            for name, is_given in (
                ("--host", host is not None),
                ("--port", port is not None),
                ("--allowed-host", bool(allowed_hosts)),
            )
            if is_given
        ]
        if given:
            raise click.ClickException(
                f"{', '.join(given)} only applies to the HTTP server: add --transport http."
            )
        return server

    from pipecat_context_hub.server.http_transport import bind_error, parse_allowed_host

    host = server.host if host is None else host
    try:
        allowed = tuple(map(parse_allowed_host, allowed_hosts or server.allowed_hosts))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    problem = bind_error(host, allowed, exposed=())
    if problem:
        raise click.ClickException(problem)
    return server.model_copy(
        update={
            "transport": transport,
            "host": host,
            "port": server.port if port is None else port,
            "allowed_hosts": allowed,
        }
    )


@main.command()
@_serve_options
@click.pass_context
def serve(
    ctx: click.Context,
    transport: str | None,
    host: str | None,
    port: int | None,
    allowed_hosts: tuple[str, ...],
) -> None:
    """Start the MCP server (stdio by default, or HTTP).

    With --transport http, MCP is served at /mcp over stateless HTTP. The
    endpoint has no authentication.
    """
    # Capture PPID at the very top — before IndexStore/embedding/reranker
    # construction, which can take several seconds. If the client dies
    # during that startup window, os.getppid() has already flipped to 1
    # by the time run_stdio() snapshots it, and the watchdog would lock
    # in the already-reparented PID and never fire.
    _original_ppid = os.getppid()

    config: HubConfig = ctx.obj["config"]
    logger = logging.getLogger(__name__)
    config = config.model_copy(
        update={
            "server": _resolve_http_settings(config.server, transport, host, port, allowed_hosts)
        }
    )

    # HTTP: claim the port and take over the signals before the slow startup.
    signals: ShutdownSignals | None = None
    binding: HttpBinding | None = None
    if config.server.transport == "http":
        from pipecat_context_hub.server.http_transport import (
            BindError,
            HttpBinding,
            ShutdownSignals,
            bind,
        )

        try:
            binding = bind(config.server.host, config.server.port, config.server.allowed_hosts)
        except BindError as exc:
            raise click.ClickException(str(exc)) from exc
        ctx.call_on_close(binding.close)
        # Until here the default signal handling applies: the sockets are bound, but
        # no model or index is open. HTTP ends in os._exit, which skips click's
        # cleanup and `finally`: what must also run then needs `atexit`.
        signals = ShutdownSignals(config.server.effective_shutdown_wait_secs)
        signals.install()
        ctx.call_on_close(signals.uninstall)
        # Only now, because writing to stderr can block.
        if binding.exposed:
            logger.warning(
                "Listening on a non-loopback address. The endpoint has no authentication: "
                "anyone who can reach it can use this server."
            )

    # Quiet, offline-first model loading (must precede the heavy imports):
    # skips huggingface_hub's network revalidation of already-cached models
    # (~20 HEAD requests, seconds off every boot) and keeps progress bars and
    # the transformers load report out of the MCP logs. setdefault semantics —
    # an explicit env (e.g. HF_HUB_OFFLINE=0) always wins. `refresh` must NOT
    # do this: it is the code path that downloads models.
    from pipecat_context_hub.shared.model_loading import quiet_model_loading

    quiet_model_loading()

    from pipecat_context_hub.server.main import create_server
    from pipecat_context_hub.server.search_limit import SearchLimit
    from pipecat_context_hub.server.transport import serve_stdio
    from pipecat_context_hub.services.embedding import EmbeddingService
    from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker
    from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
    from pipecat_context_hub.shared.tracking import IdleTracker

    logger.info("Starting server with transport=%s", config.server.transport)
    _log_serve_cwd()
    if _debug_probe_enabled():
        _write_serve_debug_probe()

    # Resolve the client-death watch plan now, before the slow index +
    # model startup below. A client that dies during cold-start would
    # leave `uv` reparented to PID 1 (unresolvable) by the time startup
    # finishes, so the grandparent watch would never be installed. See
    # _resolve_watch_and_idle_plan.
    # An HTTP server belongs to no one client, so it has no watchdogs.
    if signals is None:
        client_watch_pid, idle_timeout_secs = _resolve_watch_and_idle_plan(
            config, _original_ppid, logger
        )

    # Advertise this server so a concurrent `refresh` can warn about it.
    # Best-effort: a lock failure must never stop the server from starting.
    # Not with Postgres storage: no refresh of the data dir's index concerns it.
    if config.storage.database_url is None:
        try:
            serve_lock = IndexLock(config.storage.data_dir, SERVE_LOCK, exclusive=False)
            serve_lock.acquire(attempts=5)
            ctx.call_on_close(serve_lock.release)
            if signals is not None:
                atexit.register(serve_lock.release)
        except (IndexLockedError, OSError):
            logger.debug(
                "Could not take the serve lock; refresh won't see this server", exc_info=True
            )

    from pipecat_context_hub.services.index.reopening import open_serving_index

    # Every open, this one included, runs under a shared hold on the refresh
    # lock: a running refresh is rewriting the index files and opening them
    # then is unsafe (a likely trigger for the graph corruption in
    # chroma#7510). If one is running, start anyway with the index unopened, so
    # the MCP client connects and its tool calls get a "retry in 60-120
    # seconds" answer instead of a dead server.
    # (Postgres storage has no such limit: a refresh writes a separate build.)
    stats: dict[str, Any] = {}
    deferred_open = False
    try:
        index_store = open_serving_index(config.storage)
        try:
            index_store.open_now()
            stats = index_store.get_index_stats()
        except RefreshInProgressError:
            deferred_open = True
            logger.warning(
                "A `refresh` is running; deferring index open until it finishes. "
                "Tool calls will ask the client to retry in 60-120 seconds."
            )
        except BaseException:
            index_store.close()
            raise
    except IndexUnavailableError as exc:
        logger.error("%s", exc)
        raise SystemExit(EXIT_INDEX_UNREADY) from exc

    # Startup banner: one line so operators can confirm version, data dir,
    # and content-type shape from an MCP JSONL trace. Helps diagnose
    # "upgraded but still running the old exe" and "docs indexed but code
    # didn't" without extra tooling.
    #
    # Logs the raw counts_by_type mapping (whose keys — doc, code, source —
    # come straight from FTS) so a future content_type rename or new type
    # cannot silently zero out this signal. `data_dir` is redacted to ~/…
    # because server instructions now encourage clients to share startup
    # log lines in bug reports.
    from pipecat_context_hub.server.main import _SERVER_VERSION

    counts_by_type = stats.get("counts_by_type", {}) or {}
    counts_repr = ",".join(f"{k}={v}" for k, v in sorted(counts_by_type.items()))
    logger.info(
        "pipecat-context-hub v%s starting: data_dir=%s%s total=%d counts_by_type={%s}",
        _SERVER_VERSION,
        shown_path(config.storage.data_dir),
        "" if config.storage.database_url is None else f" database={index_store.location}",
        stats.get("total", 0),
        counts_repr or ("(deferred: refresh running)" if deferred_open else "(empty)"),
    )

    # From here on, any failure must close the index_store — otherwise a
    # crash between open and serve_stdio() leaks Chroma/SQLite handles and
    # hinders the `refresh --reset-index` recovery path.
    try:
        embedding_svc = EmbeddingService(config.embedding)
        search_slots = None if signals is None else config.server.effective_max_concurrent_searches

        # Optional cross-encoder reranker (env var or config). The config/cache
        # decision (and the operator's raw requested_model, surfaced by
        # get_hub_status even on a typo'd env var) is shared with the one-shot
        # CLI via probe_reranker so the two front doors cannot drift on which
        # reasons disable the reranker.
        from pipecat_context_hub.shared.reranker import probe_reranker, runtime_reranker_reason
        from pipecat_context_hub.shared.types import RerankerStatus

        cross_encoder: CrossEncoderReranker | None = None
        active_model, requested_model, startup_disabled_reason = probe_reranker(config)
        if startup_disabled_reason is None:
            cross_encoder = CrossEncoderReranker(
                model_name=active_model,
                top_n=config.reranker.top_n,
                enabled=True,
                max_concurrent=search_slots,
            )
            logger.info("Cross-encoder reranker enabled: %s", active_model)

        # Single telemetry line when the reranker is off at boot. Operators
        # grep this from MCP traces to diagnose degraded startups without
        # calling get_hub_status.
        if startup_disabled_reason is not None:
            hint = ""
            if startup_disabled_reason == "config_disabled":
                hint = (
                    "PIPECAT_HUB_RERANKER_ENABLED=0 (or config). "
                    "Unset the env var (or set it to 1) to re-enable."
                )
            elif startup_disabled_reason == "not_cached":
                probed = shown_path(CrossEncoderReranker.resolve_hf_cache_dir())
                hint = (
                    f"model not downloaded (checked HF cache: {probed}). "
                    "Run 'pipecat-context-hub refresh' to pre-download, or set "
                    "PIPECAT_HUB_RERANKER_MODEL to a smaller cached model "
                    "(e.g. cross-encoder/ms-marco-TinyBERT-L-2-v2). "
                    "If this path is unexpected, check HF_HOME / HUGGINGFACE_HUB_CACHE. "
                    f"{bug_report_hint()}"
                )
            logger.warning(
                "Reranker disabled at startup: reason=%s configured_model=%s — %s",
                startup_disabled_reason,
                requested_model or "(default)",
                hint,
            )

        _prewarm_models(
            embedding_svc,
            cross_encoder,
            stopping=lambda: signals is not None and signals.requested,
        )

        def _reranker_status() -> RerankerStatus:
            """Compute live reranker status at get_hub_status query time."""
            reason = runtime_reranker_reason(cross_encoder, startup_disabled_reason)
            if reason is None:
                return RerankerStatus(
                    enabled=True,
                    model=active_model,
                    configured_model=requested_model,
                )
            return RerankerStatus(
                enabled=False,
                configured_model=requested_model,
                disabled_reason=reason,
            )

        retriever = HybridRetriever(index_store, embedding_svc, cross_encoder=cross_encoder)

        # Load deprecation map from disk if available. A refresh publishes it
        # alongside the index. The embedded index is reopened after one, which reloads
        # the map too. An index in Postgres changes at any moment and several calls can
        # read different builds, so each call loads the map that its own build names.
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        def _read_deprecation_map() -> DeprecationMap:
            path = config.storage.deprecation_map_for(index_store.get_all_metadata)
            return DeprecationMap.load(path)

        def _load_deprecation_map() -> None:
            retriever.deprecation_map = _read_deprecation_map()
            if retriever.deprecation_map.load_error:
                logger.warning(
                    "Deprecation map %s (%s); check_deprecation cannot report "
                    "deprecations until `refresh` rebuilds it",
                    retriever.deprecation_map.load_error,
                    shown_path(config.storage.deprecation_map_for(index_store.get_all_metadata)),
                )
            if retriever.deprecation_map.entries:
                logger.info(
                    "Loaded deprecation map: %d entries", len(retriever.deprecation_map.entries)
                )

        try:
            _load_deprecation_map()
        except IndexUnavailableError as exc:
            logger.error("%s", exc)
            raise SystemExit(EXIT_INDEX_UNREADY) from exc
        embedded = config.storage.database_url is None
        if embedded:
            cast("ReopeningIndexStore", index_store).add_open_listener(_load_deprecation_map)

        idle_tracker = IdleTracker() if signals is None else None
        search_limit = (
            None
            if search_slots is None
            else SearchLimit(search_slots, config.server.effective_search_wait_secs)
        )
        configured_repos, tainted_repos = config.sources.repo_sets()

        server = create_server(
            retriever,
            index_store,
            reranker_status_provider=_reranker_status,
            idle_tracker=idle_tracker,
            # Back off while a refresh runs; reopen after any refresh.
            unavailable_reason=index_store.unavailable_reason,
            configured_repos=configured_repos,
            tainted_repos=tainted_repos,
            search_limit=search_limit,
            one_call=index_store.one_call,
            deprecation_map=None if embedded else _read_deprecation_map,
        )

        if signals is not None and search_limit is not None and binding is not None:
            from pipecat_context_hub.server.http_transport import serve_http

            # Does not return: it closes the index and ends the process.
            serve_http(
                server,
                binding=binding,
                search_limit=search_limit,
                index_store=index_store,
                signals=signals,
            )
            return

        def _close_index_store_on_watchdog_shutdown() -> None:
            """Release index handles on any watchdog-triggered shutdown.

            `run_stdio` calls this on both the graceful watchdog path
            (inline, while the hard-exit timer is armed) and the
            hard-exit path (timer thread, if graceful unwind hangs).
            A single-shot guard in `run_stdio` ensures at most one
            invocation. Since `os._exit(0)` then skips the outer
            `finally`, closing the store here keeps Chroma's SQLite
            WAL / FTS handles from leaking on abrupt exit. An index that a
            read still uses is left open, as on every other exit.
            """
            try:
                if not index_store.close(wait_secs=_WATCHDOG_CLOSE_WAIT_SECS):
                    logger.warning(_INDEX_LEFT_OPEN)
            except Exception:
                logger.exception("Failed to close index store on watchdog shutdown")

        # `client_watch_pid` and the gated `idle_timeout_secs` were
        # resolved at process entry (see _resolve_watch_and_idle_plan),
        # before the slow startup above, so a client that died during
        # cold-start was still captured while its PID was live.
        serve_stdio(
            server,
            original_ppid=_original_ppid,
            idle_tracker=idle_tracker,
            parent_watch_interval_secs=config.server.effective_parent_watch_interval_secs,
            idle_timeout_secs=idle_timeout_secs,
            client_watch_pid=client_watch_pid,
            on_watchdog_shutdown=_close_index_store_on_watchdog_shutdown,
            exit_on_watchdog_shutdown=True,
        )
    finally:
        # The server's short-work threads outlive its event loop, so a read may
        # still be using the index here. Python waits for them before it exits, so
        # one that outlasts this wait is left to finish, with the index open.
        if not index_store.close(wait_secs=_SERVE_CLOSE_WAIT_SECS):
            logger.warning(_INDEX_LEFT_OPEN)


@main.command()
@_serve_options
@click.pass_context
def start(ctx: click.Context, /, **options: Any) -> None:
    """Start the MCP server (alias for `serve`)."""
    ctx.invoke(serve, **options)


class _PinPreflightWriter:
    """Stand-in ``IndexWriter`` for the framework-pin pre-flight.

    The pre-flight has to run before ``--reset-index`` deletes the data dir,
    which is before any real ``IndexStore``/``EmbeddingIndexWriter`` exists.
    ``GitHubRepoIngester.clone_or_fetch`` — the only method the pre-flight
    calls — never touches the writer, so these methods exist solely to satisfy
    the constructor's contract and to fail loudly rather than silently write
    somewhere unexpected if that ever changes.
    """

    async def upsert(self, records: list[ChunkedRecord]) -> int:
        raise AssertionError("framework-pin pre-flight must not write to the index")

    async def delete_by_source(self, source_url: str) -> int:
        raise AssertionError("framework-pin pre-flight must not write to the index")


@main.command()
@click.option("--force", is_flag=True, help="Force full refresh, ignoring cached state.")
@click.option(
    "--reset-index",
    is_flag=True,
    help="Rebuild the index from nothing. Use this when the index is unhealthy. Local index "
    "files are deleted first; an index in Postgres stays in use until the new one is ready.",
)
@click.option(
    "--framework-version",
    default=None,
    help="Pin the framework repo (pipecat-ai/pipecat) to a specific git tag "
    "(e.g. 'v0.0.96'), 'latest' for its newest release tag, or 'head' for its "
    "default branch. Defaults to 'latest'; use 'head' when working against "
    "unreleased framework code. Can also be set via "
    "PIPECAT_HUB_FRAMEWORK_VERSION env var.",
)
@click.option(
    "--prune",
    is_flag=True,
    help="Delete previously-indexed data for repos not configured in this run. "
    "Without this flag, refresh only warns and leaves those records in place. "
    "Can also be enabled via PIPECAT_HUB_PRUNE=1.",
)
@click.pass_context
def refresh(
    ctx: click.Context,
    force: bool,
    reset_index: bool,
    framework_version: str | None,
    prune: bool,
) -> None:
    """Rebuild the index, skipping unchanged sources when possible.

    The first run downloads local embedding models and indexes all sources —
    allow several minutes. With an authenticated `gh` CLI, GitHub release
    notes are also ingested for deprecation data; without it,
    check-deprecation coverage is limited.
    """
    from pipecat_context_hub.services.embedding import (
        EmbeddingIndexWriter,
        EmbeddingService,
    )
    from pipecat_context_hub.services.index.fts import METADATA_CONTRACT_VERSION
    from pipecat_context_hub.services.ingest.docs_crawler import DocsCrawler
    from pipecat_context_hub.services.ingest.github_ingest import (
        CloneResult,
        GitHubRepoIngester,
        TagNotFoundError,
        repo_ref_is_tainted,
    )
    from pipecat_context_hub.services.ingest.pipecat_versions import (
        _FRAMEWORK_REPO,
        FrameworkVersion,
        describe_framework_checkout,
    )
    from pipecat_context_hub.services.ingest.source_ingest import SourceIngester

    logger = logging.getLogger(__name__)
    config: HubConfig = ctx.obj["config"]

    # Propagate --framework-version CLI flag into config (CLI > env var).
    if framework_version is not None:
        config = config.model_copy(update={"framework_version": framework_version})

    fw_version = config.effective_framework_version
    fw_at_head = is_head_sentinel(fw_version)
    # A pin only an operator could have typo'd. Both sentinels resolve against
    # whatever the repo actually has, so neither can be "not found"; only a
    # literal tag can, and that is invalid input rather than a bad-luck fetch.
    fw_pin_is_concrete = not is_sentinel_pin(fw_version)
    prune_enabled = prune or _prune_enabled()
    logger.info(
        "Starting index refresh (force=%s reset_index=%s framework_version=%s prune=%s)",
        force,
        reset_index,
        fw_version,
        prune_enabled,
    )
    start = time.monotonic()

    # `--reset-index` is the recovery path for a runaway index that has filled
    # the disk, so it must not be refused for lack of space the delete itself
    # frees: its check runs after the delete, below. With Postgres storage it
    # deletes nothing here, so nothing is freed and the check runs now.
    if not reset_index or config.storage.database_url is not None:
        _require_free_disk(config.storage.data_dir)
    _acquire_refresh_lock_or_exit(
        config.storage.data_dir, logger, index_in_data_dir=config.storage.database_url is None
    )

    def open_store(*, rebuild: bool, reset: bool = False) -> IndexStore | PostgresIndexStore:
        """Open the index, and close it however this command ends, before its locks go."""
        store = _open_index_store_or_exit(config, logger, rebuild=rebuild, reset=reset)
        ctx.call_on_close(store.close)
        return store

    # Fail fast on an incompatible on-disk index before spending a network
    # round-trip on the framework-pin pre-flight below. Skipped when
    # --reset-index will delete storage anyway — that branch opens the index
    # store after the delete, further down, preserving today's order where
    # the pin pre-flight validates the pin before destroying the existing
    # index (deliberate — see the pre-flight's own comment above).
    index_store: IndexStore | PostgresIndexStore
    if not reset_index:
        index_store = open_store(rebuild=force)

    # ----- 0. Validate an explicit framework pin -----
    # Resolve a concrete pin before any indexing work, so a typo costs one
    # fetch rather than a full docs crawl followed by a warning the run then
    # exits 0 on. Only concrete pins are checked, so the default (`latest`)
    # path pays no extra fetch.
    #
    # Deliberately ahead of the `--reset-index` deletion below: validating
    # after it meant a typo'd pin aborted the run *having already destroyed*
    # the existing index, leaving nothing usable behind. The cost is that a
    # `--reset-index` + concrete-pin run clones the framework repo once here
    # and again after the reset wipes `data_dir/repos` — paid only by that
    # rare flag combination, and cheaper than an index an operator has to
    # rebuild from scratch after a typo.
    #
    # The pre-flight needs its own ingester instance because the real one
    # cannot exist yet (its writer needs an IndexStore, which `--reset-index`
    # has not finished clearing the way for). `clone_or_fetch` is destructive
    # on a corrupt clone — it rmtree's and re-clones — and records that on the
    # *instance* it ran on, so the recovery is carried across to the shared
    # ingester below (`preflight_recovered_repos`). Without that hand-off the
    # main loop sees an already-healthy clone, `github.recovered_repos` stays
    # empty, and both the unchanged-SHA re-ingest guard and the summary's
    # "Recovered N corrupt clone(s)" line silently lose the event.
    preflight_recovered_repos: set[str] = set()
    # Captured on success so the main clone loop below can reuse it for the
    # framework repo instead of repeating an identical clone_or_fetch call —
    # see the reuse site further down. None when the pre-flight didn't run or
    # didn't complete.
    preflight_clone_result: CloneResult | None = None
    # With Postgres storage `--reset-index` deletes nothing in the data dir.
    reset_deletes_clones = reset_index and config.storage.database_url is None
    if fw_pin_is_concrete and _FRAMEWORK_REPO in config.sources.effective_repos:
        preflight_github = GitHubRepoIngester(config, _PinPreflightWriter())
        try:
            preflight_clone_result = preflight_github.clone_or_fetch(
                _FRAMEWORK_REPO, False, tag=fw_version
            )
        except TagNotFoundError as exc:
            raise _framework_pin_not_found(fw_version, exc) from exc
        except Exception:
            # Everything else — network, auth, disk — stays tolerant: the
            # repo loop below records it as a per-repo error and the rest
            # of the refresh still runs. Re-raising here would turn a
            # transient blip into a hard failure.
            logger.debug(
                "Framework pin pre-flight could not complete; deferring to repo loop",
                exc_info=True,
            )
        preflight_recovered_repos = set(preflight_github.recovered_repos)

    if reset_index and config.storage.database_url is not None:
        # The new build replaces the live one even if it lacks sources that failed, unless
        # it is empty and `_keep_live_index` says no; a later plain `refresh` fetches them.
        # The data dir may also hold an embedded index, which is not this one.
        logger.warning(
            "Rebuilding the index from nothing; the live one stays in use until this refresh ends"
        )
        force = True
        index_store = open_store(rebuild=True, reset=True)
    elif reset_index:
        logger.warning("Deleting local index storage before refresh")
        # The data dir can also hold the deprecation maps of indexes in Postgres,
        # which this reset does not rebuild.
        _delete_local_index_storage(
            config.storage.data_dir,
            keep={path.name for path in config.storage.postgres_deprecation_maps},
        )
        # The delete ignores errors; Windows refuses to delete a file another
        # process (a running `serve`) holds open. Never rebuild over the rest.
        # The deprecation map counts too: a stale one would be served beside
        # the rebuilt index when this run does not republish it.
        undeleted = [
            shown_path(path) for path in config.storage.index_artifact_paths if path.exists()
        ]
        if undeleted:
            raise click.ClickException(
                f"--reset-index could not delete {', '.join(undeleted)}: another process "
                "(such as a running `serve`) may have it open. Stop it, then retry."
            )
        _require_free_disk(config.storage.data_dir)
        force = True
        # Storage was just deleted, so this always opens a fresh index — the
        # IncompatibleIndexFormatError this guards against can't fire here,
        # but the same helper is reused for one open call site either way.
        index_store = open_store(rebuild=True)

    postgres = (
        cast("PostgresIndexStore", index_store) if config.storage.database_url is not None else None
    )
    if index_store.vector_empty:
        _distrust_skip_markers(index_store)

    embedding_svc = EmbeddingService(config.embedding)
    writer = EmbeddingIndexWriter(index_store, embedding_svc)

    # Pre-download the embedding model. refresh is the only code path allowed
    # to reach the network (serve and the one-shot CLI both set
    # HF_HUB_OFFLINE=1), so fetching here turns a missing or newly-required
    # model file into a clear failure now rather than an opaque one on the
    # first query. Cheap when already cached.
    embedding_svc.ensure_model()

    # Pre-download cross-encoder model if enabled (env var or config)
    if config.reranker.effective_enabled:
        from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker

        ce = CrossEncoderReranker(
            model_name=config.reranker.effective_model,
            enabled=True,
        )
        ce.ensure_model()

    total_upserted = 0
    all_errors: list[str] = []

    # Per-source tracking for the summary table.
    # Each entry: {status, sha, existing, updated}
    source_status: dict[str, dict[str, str | int]] = {}

    # Built inside _run_refresh; read later by the summary pass. Created
    # once per refresh invocation, so no cross-run state leakage.
    github = GitHubRepoIngester(config, writer)
    # Carry the pre-flight's corrupt-clone recovery onto the shared instance:
    # it repaired the clone, so the main loop's `clone_or_fetch` will see a
    # healthy one and record nothing. Skipped after `--reset-index`, which
    # deleted `data_dir/repos` (and with it that repaired clone) between the
    # two — the main loop clones from scratch there, so nothing was recovered
    # as far as this run's final state is concerned.
    if preflight_recovered_repos and not reset_deletes_clones:
        github.recovered_repos.update(preflight_recovered_repos)

    @dataclass
    class _FrameworkProvenance:
        """Tracks whether this run's framework repo state is safe to stamp.

        `ready` answers "does the recorded pin/stamp describe what the index
        holds" — previously two identical booleans (`framework_pin_applies`
        and `framework_provenance_ready`) were set together and read once
        each; they are now one field. True once this run's framework repo is
        represented in the index at the resolved pin: the clone succeeded,
        its ref was not tainted, and its records were either re-ingested
        error-free or left untouched because the repo was unchanged.

        `release`: the one that this run's framework commit is, or is some
        commits past. Decided once, after the fetch, for everything
        that needs it: the skip shortcut, both ingesters and the stamp.
        None if the clone failed, so that there was nothing to decide.

        `records_purged_this_run`: True when the framework repo's records
        were deleted this run but its re-ingest did not complete cleanly, so
        the previously recorded pin describes records that no longer exist.

        `records_replaced_this_run`: True when the framework repo's records
        were actually deleted and re-ingested (successfully) *this run*.
        Distinct from `ready`, which is also True when the framework repo
        simply didn't change this run.

        `deprecation_map_published`: True only once the deprecation map
        derived from this run's framework checkout has actually been
        written to disk. Separate from `ready`: building/saving the map is a
        further step that can independently fail.

        `dep_map_commit_sha`: the framework commit SHA whose registry
        produced the deprecation map just published, stamped into metadata
        so a reader can detect map/provenance divergence.

        `clone_or_fetch_failed`: True when this run's clone/fetch of the
        framework repo raised (network, auth, disk, etc.) for a concrete
        pin — used only to log a clearer signal, not to change what gets
        written to metadata.
        """

        ready: bool = False
        release: FrameworkVersion | None = None
        records_purged_this_run: bool = False
        records_replaced_this_run: bool = False
        deprecation_map_published: bool = False
        dep_map_commit_sha: str | None = None
        clone_or_fetch_failed: bool = False

    fw_state = _FrameworkProvenance()

    # Count of repos left un-pruned this run (not configured here, but not
    # deleted because --prune/PIPECAT_HUB_PRUNE wasn't set). Read later by
    # the summary pass.
    unpruned_repo_count = 0

    async def _run_refresh() -> None:
        nonlocal total_upserted, all_errors, unpruned_repo_count

        # Snapshot per-repo chunk counts before any changes.
        pre_counts = index_store.get_counts_by_repo()

        # ----- 1. Docs -----
        crawler = DocsCrawler(writer, config.sources, config.chunking)
        docs_key = DOCS_COUNT_KEY
        try:
            raw_text = await crawler.fetch_llms_txt()
        except Exception as exc:
            all_errors.append(f"Failed to fetch llms-full.txt: {exc}")
            raw_text = None
            source_status[docs_key] = {
                "status": "error",
                "sha": _MISSING_SENTINEL,
                "existing": pre_counts.get(docs_key, 0),
                "updated": _MISSING_SENTINEL,
            }

        if raw_text is not None:
            content_hash = hashlib.sha256(raw_text.encode()).hexdigest()
            stored_hash = index_store.get_metadata(_DOCS_HASH_KEY)
            reingest = index_store.get_metadata(_DOCS_REINGEST_KEY) is not None
            if not force and not reingest and stored_hash == content_hash:
                logger.info("Docs unchanged (hash=%s…), skipping", content_hash[:8])
                source_status[docs_key] = {
                    "status": "skipped",
                    "sha": _MISSING_SENTINEL,
                    "existing": pre_counts.get(docs_key, 0),
                    "updated": _MISSING_SENTINEL,
                }
            else:
                # Write-ahead: drop the skip marker BEFORE touching the docs
                # records, so no failure or interruption after this point can
                # leave `docs:content_hash` vouching for records that are gone.
                # If the marker cannot be dropped, leave the records intact.
                try:
                    index_store.delete_metadata(_DOCS_HASH_KEY)
                    # Docs-site records only: README-fallback chunks are also
                    # content_type="doc" but carry a repo and belong to that
                    # repo's ingest, which this pass does not re-run.
                    await index_store.delete_by_content_type("doc", without_repo=True)
                except FatalIndexError:
                    raise
                except Exception as exc:
                    all_errors.append(f"Failed to delete stale docs records: {exc}")
                    source_status[docs_key] = {
                        "status": "error",
                        "sha": _MISSING_SENTINEL,
                        "existing": pre_counts.get(docs_key, 0),
                        "updated": _MISSING_SENTINEL,
                    }
                else:
                    docs_result = await crawler.ingest(prefetched_text=raw_text)
                    total_upserted += docs_result.records_upserted
                    all_errors.extend(docs_result.errors)
                    logger.info(
                        "Docs crawl: upserted=%d errors=%d",
                        docs_result.records_upserted,
                        len(docs_result.errors),
                    )
                    if not docs_result.errors:
                        index_store.set_metadata(_DOCS_HASH_KEY, content_hash)
                        if reingest:
                            index_store.delete_metadata(_DOCS_REINGEST_KEY)
                    source_status[docs_key] = {
                        "status": "error" if docs_result.errors else "updated",
                        "sha": _MISSING_SENTINEL,
                        "existing": pre_counts.get(docs_key, 0),
                        "updated": docs_result.records_upserted,
                    }
        await crawler.close()

        # ----- 2. Repos (code + source) -----
        changed_repos: list[str] = []
        repo_shas: dict[str, str] = {}
        prefetched: dict[str, tuple[Path, str]] = {}
        frozen_sha_repos: set[str] = set()

        # Clean up repos removed from configuration (P2: stale data from
        # repos no longer in effective_repos would persist indefinitely).
        # Membership is by exact spelling, not `slug_key`: index records are
        # keyed by the spelling refresh ingested, and only the effective
        # spelling (first wins, `effective_repos`) is refreshed, so records
        # under another case variant are stale and handled like any
        # unconfigured repo (warn, or delete with --prune). Taint matching
        # stays `is_tainted` (slug_key), so tainted cleanup is unconditional.
        configured = set(config.sources.effective_repos)
        all_meta = index_store.get_all_metadata()
        for meta_key in all_meta:
            slug = _repo_slug_of_sha_key(meta_key)
            if slug is not None:
                if slug not in configured:
                    if config.sources.is_tainted(slug):  # the one (casefolded) rule
                        # Explicit exclusion — always cleaned up, regardless
                        # of --prune.
                        logger.warning("Repo %s is tainted by local policy, cleaning up", slug)
                        if not await _delete_repo_index_data(index_store, slug, meta_key):
                            all_errors.append(
                                f"Failed to clean up tainted repo {slug}; its stale index "
                                "records may persist until a future refresh retries the cleanup"
                            )
                    elif prune_enabled:
                        logger.info("Repo %s no longer configured, cleaning up", slug)
                        if not await _delete_repo_index_data(index_store, slug, meta_key):
                            all_errors.append(
                                f"Failed to prune unconfigured repo {slug}; its stale index "
                                "records may persist until a future refresh retries the cleanup"
                            )
                    elif pre_counts.get(slug, 0) > 0:
                        # Implicit absence — not seen from this invocation's
                        # env layering, but not necessarily unconfigured
                        # elsewhere. Leave both records and metadata in place
                        # (deleting metadata here would orphan this repo from
                        # future cleanup passes, since the loop keys off
                        # all_meta) so a later --prune can still find and
                        # remove them.
                        #
                        # Gated on there actually being records: a repo whose
                        # only remnant is the `repo:*:commit_sha` metadata key
                        # has no indexed data to protect, so warning "leaving 0
                        # indexed record(s) in place — pass --prune to remove"
                        # advertises a destructive flag whose sole effect would
                        # be dropping a stale key. Nothing is at risk, so say
                        # nothing.
                        unpruned_repo_count += 1
                        logger.warning(
                            "Repo %s not configured in this run; leaving %d indexed "
                            "record(s) in place — pass --prune to remove",
                            slug,
                            pre_counts.get(slug, 0),
                        )
                    else:
                        # Zero *FTS* records — which is not the same as zero
                        # records. `get_counts_by_repo()` reads SQLite only, so
                        # a divergent index (an interrupted delete leaving
                        # vector-only rows behind) reports 0 here while those
                        # rows still surface through the hybrid retriever.
                        # Staying silent entirely left that unexplainable, so
                        # the trace is kept — at INFO, and without the counter
                        # or the "Skipped pruning" summary line, because
                        # nothing is *provably* at risk and the warning above
                        # would be advertising a destructive flag on a guess.
                        logger.info(
                            "Repo %s not configured in this run; no indexed records found "
                            "(stale bookkeeping only — pass --prune to drop it)",
                            slug,
                        )

        framework_slug = _FRAMEWORK_REPO
        for repo_slug in config.sources.effective_repos:
            stored_sha_key = _repo_sha_key(repo_slug)
            # Pin the framework repo to the resolved tag. `head` asks for the
            # default branch, which `clone_or_fetch` expresses as no tag at all.
            repo_tag = fw_version if repo_slug == framework_slug and not fw_at_head else None
            try:
                if (
                    repo_slug == framework_slug
                    and preflight_clone_result is not None
                    and not reset_deletes_clones
                ):
                    # The pre-flight above already cloned/fetched and resolved
                    # this exact tag, and the clone is still there.
                    clone = preflight_clone_result
                else:
                    clone = await asyncio.to_thread(
                        github.clone_or_fetch, repo_slug, False, tag=repo_tag
                    )
                repo_path, commit_sha = clone.path, clone.commit_sha
                if repo_slug == framework_slug:
                    # The tag that `clone_or_fetch` resolved and verified counts, if it
                    # names a release: the commit can have the tag of another one too. A
                    # `head` refresh has no tag, and git accepts tags that name no
                    # release; the nearest release tag is then only a floor.
                    exact = exact_release_version(clone.resolved_tag)
                    fw_state.release = (
                        FrameworkVersion(exact, 0)
                        if exact is not None
                        else describe_framework_checkout(repo_path, commit_sha)
                    )
                repo_shas[repo_slug] = commit_sha
                prefetched[repo_slug] = (repo_path, commit_sha)
            except Exception as exc:
                if (
                    isinstance(exc, TagNotFoundError)
                    and repo_slug == framework_slug
                    and fw_pin_is_concrete
                ):
                    # Backstop for a tag that vanished between the pre-flight
                    # above and here. Same verdict: invalid input, not bad luck.
                    raise _framework_pin_not_found(fw_version, exc) from exc
                if repo_slug == framework_slug:
                    fw_state.clone_or_fetch_failed = True
                all_errors.append(clone_failure_message(repo_slug, exc))
                source_status[repo_slug] = {
                    "status": "error",
                    "sha": _MISSING_SENTINEL,
                    "existing": pre_counts.get(repo_slug, 0),
                    "updated": _MISSING_SENTINEL,
                }
                continue

            stored_sha = index_store.get_metadata(stored_sha_key)
            tainted_refs = set(config.sources.tainted_refs_by_repo.get(repo_slug, []))
            if tainted_refs and repo_ref_is_tainted(repo_path, commit_sha, tainted_refs):
                logger.warning(
                    "Repo %s resolved to tainted ref (sha=%s), skipping refresh",
                    repo_slug,
                    commit_sha[:8],
                )
                if stored_sha and repo_ref_is_tainted(repo_path, stored_sha, tainted_refs):
                    logger.warning(
                        "Indexed ref for %s is also tainted; removing local records",
                        repo_slug,
                    )
                    if not await _delete_repo_index_data(index_store, repo_slug, stored_sha_key):
                        # `_delete_repo_index_data` already logs the exception and
                        # leaves `stored_sha_key` (and, for the framework repo,
                        # its provenance keys) untouched — a future refresh still
                        # knows this repo's tainted records may still be sitting
                        # in the index. Record it here too so the failure is
                        # visible in the refresh summary, not just a log line.
                        all_errors.append(
                            f"Failed to purge records for tainted ref {repo_slug}; its stale "
                            "records may persist until a future refresh retries the cleanup"
                        )
                    source_status[repo_slug] = {
                        "status": "tainted",
                        "sha": commit_sha[:8],
                        "existing": pre_counts.get(repo_slug, 0),
                        "updated": 0,
                    }
                else:
                    source_status[repo_slug] = {
                        "status": "tainted",
                        "sha": commit_sha[:8],
                        "existing": pre_counts.get(repo_slug, 0),
                        "updated": _MISSING_SENTINEL,
                    }
                # Preserve the last known-good SHA (or lack of one) until this
                # repo is ingested successfully at a non-tainted ref.
                frozen_sha_repos.add(repo_slug)
                continue

            # The stored SHA is bookkeeping, not proof that the records it
            # describes are still in the index — the two diverge whenever a
            # repo's records are removed without its metadata key going with
            # them. A repo left unconfigured for one invocation keeps its key
            # (the no-prune default deliberately preserves it so a later
            # `--prune` can still find the repo), and an interrupted delete can
            # strip records the same way. Skipping on the SHA alone then left
            # the repo silently absent from the index — indefinitely, since
            # every subsequent run took the same shortcut — until someone
            # thought to run `--force`. So the shortcut requires both halves:
            # the SHA is unchanged *and* records for it actually exist.
            indexed_records = pre_counts.get(repo_slug, 0)
            # A delete of this repo's records that never completed with a
            # clean re-ingest (the flag is written ahead of every delete), or
            # a vector half that opened empty
            # (`_distrust_skip_markers`), leaves FTS rows behind even though
            # the vector store may be empty for it — `indexed_records` alone
            # can't tell those apart from a healthy repo. Don't take the
            # unchanged-skip shortcut while either flag is set; force a
            # re-ingest instead, which clears both on success below.
            delete_pending = (
                index_store.get_metadata(_repo_delete_pending_key(repo_slug)) is not None
            )
            vector_empty = index_store.get_metadata(_repo_vector_empty_key(repo_slug)) is not None
            # The records of another repo take their version from its files, so the commit
            # says it all.
            mislabelled = repo_slug == framework_slug and index_store.get_metadata(
                _repo_version_key(repo_slug)
            ) != _version_label(fw_state.release)
            if (
                not force
                and stored_sha == commit_sha
                and indexed_records > 0
                and repo_slug not in github.recovered_repos
                and not delete_pending
                and not vector_empty
                and not mislabelled
            ):
                logger.info(
                    "Repo %s unchanged (sha=%s…), skipping",
                    repo_slug,
                    commit_sha[:8],
                )
                source_status[repo_slug] = {
                    "status": "skipped",
                    "sha": commit_sha[:8],
                    "existing": pre_counts.get(repo_slug, 0),
                    "updated": _MISSING_SENTINEL,
                }
            else:
                if repo_slug in github.recovered_repos and stored_sha == commit_sha:
                    logger.warning(
                        "Repo %s SHA unchanged but local clone was recovered "
                        "from corrupt state — forcing re-ingest",
                        repo_slug,
                    )
                elif not force and stored_sha == commit_sha and indexed_records == 0:
                    logger.warning(
                        "Repo %s SHA unchanged (sha=%s…) but no indexed records "
                        "found — re-ingesting",
                        repo_slug,
                        commit_sha[:8],
                    )
                elif not force and stored_sha == commit_sha and delete_pending:
                    logger.warning(
                        "Repo %s SHA unchanged (sha=%s…) but an earlier delete of "
                        "its records was not followed by a clean re-ingest "
                        "(failed or interrupted) — re-ingesting to reconcile the index",
                        repo_slug,
                        commit_sha[:8],
                    )
                elif not force and stored_sha == commit_sha and vector_empty:
                    logger.warning(
                        "Repo %s SHA unchanged (sha=%s…) but the vector index "
                        "opened empty since it was indexed — re-ingesting",
                        repo_slug,
                        commit_sha[:8],
                    )
                elif not force and stored_sha == commit_sha and mislabelled:
                    logger.info(
                        "Repo %s SHA unchanged (sha=%s…) but its records do not name the "
                        "Pipecat version that it is now known as — re-ingesting",
                        repo_slug,
                        commit_sha[:8],
                    )
                changed_repos.append(repo_slug)

        # Delete and re-ingest each changed repo atomically to minimise
        # the window where a repo's index is empty (crash-safety).
        ingested_repos: set[str] = set()
        for repo_slug in changed_repos:
            repo_path, commit_sha = prefetched[repo_slug]
            try:
                await asyncio.to_thread(github.checkout_commit, repo_path, commit_sha)
            except Exception as exc:
                msg = f"Failed to checkout fetched ref for {repo_slug}: {exc}"
                all_errors.append(msg)
                logger.error(msg)
                source_status[repo_slug] = {
                    "status": "error",
                    "sha": commit_sha[:8],
                    "existing": pre_counts.get(repo_slug, 0),
                    "updated": _MISSING_SENTINEL,
                }
                continue

            try:
                # Write-ahead, as in `_delete_repo_index_data`: flag the repo
                # before deleting its records, so an abort anywhere between
                # here and the SHA bookkeeping below (which runs only at the
                # end of the loop) can't leave the unchanged-skip shortcut
                # trusting a partial index. The flag is cleared on a clean
                # re-ingest; if it can't be written, the records are left
                # intact.
                index_store.set_metadata(_repo_delete_pending_key(repo_slug), "1")
                await index_store.delete_by_repo(repo_slug)
            except FatalIndexError:
                raise
            except Exception as exc:
                msg = f"Failed to delete stale records for {repo_slug}: {exc}"
                all_errors.append(msg)
                logger.error(msg)
                source_status[repo_slug] = {
                    "status": "error",
                    "sha": commit_sha[:8],
                    "existing": pre_counts.get(repo_slug, 0),
                    "updated": _MISSING_SENTINEL,
                }
                continue
            logger.info("Deleted stale records for %s", repo_slug)

            repo_has_errors = False
            repo_upserted = 0

            # Code ingest (per-repo for error tracking)
            code_result = await github.ingest(
                repos=[repo_slug],
                prefetched=prefetched,
                framework_version=fw_state.release,
            )
            total_upserted += code_result.records_upserted
            repo_upserted += code_result.records_upserted
            all_errors.extend(code_result.errors)
            if code_result.errors:
                repo_has_errors = True
            logger.info(
                "GitHub ingest (%s): upserted=%d errors=%d",
                repo_slug,
                code_result.records_upserted,
                len(code_result.errors),
            )

            # Source ingest
            source_ingester = SourceIngester(config, writer, repo_slug)
            source_result = await source_ingester.ingest(framework_version=fw_state.release)
            total_upserted += source_result.records_upserted
            repo_upserted += source_result.records_upserted
            # Both ingesters read some of the same files and directories. What one of them
            # could not read is one error, also if the other one met another reason.
            reported = {e for path, e in source_result.unread.items() if path in code_result.unread}
            all_errors.extend(e for e in source_result.errors if e not in reported)
            if source_result.errors:
                repo_has_errors = True
            if source_result.records_upserted > 0:
                logger.info(
                    "Source ingest (%s): upserted=%d errors=%d",
                    repo_slug,
                    source_result.records_upserted,
                    len(source_result.errors),
                )

            # If ingest errored partway through, this repo's old records were
            # already deleted above and the new ingest is incomplete — leaving
            # the partial new records in place would silently mix stale-empty
            # state with a partial re-index. Purge them so the repo ends the
            # run with zero records rather than a misleading partial count;
            # `ingested_repos`/`fw_state.ready` gating already
            # correctly withholds itself on `repo_has_errors`, independent of
            # this record-level cleanup.
            if repo_has_errors:
                try:
                    await index_store.delete_by_repo(repo_slug)
                except FatalIndexError:
                    raise
                except Exception:
                    logger.exception(
                        "Failed to purge partial records for %s after ingest errors",
                        repo_slug,
                    )
                else:
                    logger.warning(
                        "Ingest for %s failed partway through; purged "
                        "partial records — a retry (refresh) is required to "
                        "fully re-index it",
                        repo_slug,
                    )

            if repo_slug == framework_slug and repo_has_errors:
                # Reaching here means `delete_by_repo` above succeeded (its
                # failure path `continue`s), so the framework repo's old
                # records are gone and the replacement ingest errored — the
                # purge above dropped whatever partial records it produced.
                # Whatever the index holds for the framework now, it is not
                # the pinned revision.
                fw_state.records_purged_this_run = True

            if not repo_has_errors:
                # Repo fully re-ingested — any earlier cleanup-failure flag
                # for it is now moot: the index is coherent again, so the
                # unchanged-skip shortcut can trust `indexed_records` for it
                # on future runs.
                if repo_slug == framework_slug:
                    # Before the flags go: a refresh that is interrupted after that must
                    # not leave the label of the old records.
                    version_key = _repo_version_key(repo_slug)
                    label = _version_label(fw_state.release)
                    if label is not None:
                        index_store.set_metadata(version_key, label)
                    elif index_store.get_metadata(version_key) is not None:
                        index_store.delete_metadata(version_key)
                for key in _repo_reingest_flag_keys(repo_slug):
                    index_store.delete_metadata(key)

            source_status[repo_slug] = {
                "status": "error" if repo_has_errors else "updated",
                "sha": repo_shas.get(repo_slug, _MISSING_SENTINEL)[:8],
                "existing": pre_counts.get(repo_slug, 0),
                "updated": repo_upserted,
            }

            if not repo_has_errors:
                ingested_repos.add(repo_slug)

        # Gated on error-free ingest (`ingested_repos`), not merely on record
        # *replacement*. `delete_by_repo` running is not enough on its own: a
        # framework ingest that errors out (e.g. `records_upserted=0` after the
        # delete) leaves the index in a state that does not correspond to any
        # coherent revision, so neither the deprecation map nor the provenance
        # stamp should follow it. A framework repo whose `checkout_commit`
        # failed never reached the delete, so its records still describe the
        # old revision and are left alone either way.
        #
        # Also excludes a tainted framework repo: `prefetched` is populated as
        # soon as the clone succeeds, before the taint check, but a tainted ref
        # is never ingested — stamping its version would describe content the
        # index does not hold.
        if (
            framework_slug in prefetched
            and framework_slug not in frozen_sha_repos
            and (framework_slug not in changed_repos or framework_slug in ingested_repos)
        ):
            # `ready` covers both "the pin describes what the index holds"
            # and "the framework records are coherent with it" — previously
            # two identically-set booleans, now one field.
            fw_state.ready = True
            fw_state.records_replaced_this_run = (
                framework_slug in changed_repos and framework_slug in ingested_repos
            )

        # Store SHAs: unchanged repos (handles first-run) + successfully ingested repos.
        # A failed repo (checkout, delete or ingest error) must be retried by
        # the next non-force refresh (P1: --force deletes records before
        # ingest, so a failure can leave the repo empty), but it may still
        # hold records, so it keeps a commit marker: the stale-repo cleanup
        # and `--prune` find repos only through that key. The delete-pending
        # flag, not the marker's absence, blocks the unchanged-skip shortcut.
        for repo_slug, sha in repo_shas.items():
            if repo_slug in frozen_sha_repos:
                continue
            sha_key = _repo_sha_key(repo_slug)
            if repo_slug not in changed_repos or repo_slug in ingested_repos:
                index_store.set_metadata(sha_key, sha)
            else:
                index_store.set_metadata_batch(
                    {
                        sha_key: index_store.get_metadata(sha_key) or sha,
                        _repo_delete_pending_key(repo_slug): "1",
                    }
                )

        # ----- 3. Deprecation map -----
        # Built solely from pipecat's machine-readable registry
        # (scripts/deprecations/deprecations.json) — the single source of truth.
        # It is read from the checkout of the commit it is labelled with, so
        # --framework-version pins it to the registry as it stood at that tag.
        from pipecat_context_hub.services.ingest.deprecation_map import (
            REGISTRY_RELATIVE_PATH,
            REMOVALS_RELATIVE_PATH,
            add_removals_from_registry,
            build_deprecation_map_from_registry,
        )

        # Reuse the same record-replacement gate as framework provenance below,
        # so the map and the stamp can never describe different revisions.
        # `prefetched` is populated immediately after clone/fetch, so it can
        # contain a new checkout whose records were never swapped in (tainted
        # ref, or a failed checkout); publishing its registry would then pair a
        # new deprecation map with old indexed framework records.
        if fw_state.ready:
            fw_path, fw_sha = prefetched[framework_slug]
            registry_path = fw_path / REGISTRY_RELATIVE_PATH
            try:
                if framework_slug not in ingested_repos:
                    # An unchanged repo was not checked out. Another index that uses this
                    # data dir can have left the clone at another commit, and a new clone
                    # has no files yet.
                    await asyncio.to_thread(github.checkout_commit, fw_path, fw_sha)
                dep_map = build_deprecation_map_from_registry(registry_path, commit_sha=fw_sha)
                # Merge removed symbols (no-op until pipecat ships removals.json).
                add_removals_from_registry(dep_map, fw_path / REMOVALS_RELATIVE_PATH)
                dep_map.save(
                    config.storage.deprecation_map_for(
                        lambda: {"deprecation_map_commit_sha": fw_sha}
                    )
                )
            except Exception as exc:
                # Either the registry was present-but-unreadable/malformed
                # (corrupt/truncated JSON, I/O error, structurally invalid
                # shape) or the save itself failed (disk/permission). Both
                # leave `deprecation_map_published` False, so the provenance
                # stamp below — gated on that flag, not on
                # `fw_state.ready` alone — is not advanced to
                # describe a checkout the on-disk map doesn't match. Do NOT
                # publish here — an empty/partial map would silently overwrite
                # (and thus hide) a previously-good deprecation map.
                msg = f"Deprecation registry unreadable or map unsaveable at {registry_path}; preserving existing map: {exc}"
                all_errors.append(msg)
                logger.warning(msg)
            else:
                fw_state.deprecation_map_published = True
                fw_state.dep_map_commit_sha = fw_sha
        else:
            logger.debug(
                "Framework repo %s not cloned or tainted — preserving existing deprecation map",
                framework_slug,
            )

    try:
        asyncio.run(_run_refresh())

        if force and not reset_index:
            # `--force` deletes then re-adds every record, which leaves the
            # deleted ones in the persisted HNSW graph (it grew by the whole
            # corpus per forced refresh). Rebuild it from the live records.
            # Non-fatal: the index is fully usable without it. Except a
            # FatalIndexError (the HNSW guard tripped on a graph written this
            # run, or the swap failed leaving no ``latest`` collection): that stops the refresh, exit 2.
            try:
                kept = index_store.compact_vector()
                if postgres is None:  # which has nothing to compact
                    logger.info("Compacted vector index after forced refresh (%d records)", kept)
            except FatalIndexError:
                raise
            except Exception:
                logger.warning(
                    "Vector index compaction failed; the index is valid but larger than needed",
                    exc_info=True,
                )

        duration = round(time.monotonic() - start, 1)
        logger.info(
            "Refresh complete: upserted=%d errors=%d duration=%.1fs",
            total_upserted,
            len(all_errors),
            duration,
        )
        if all_errors:
            for err in all_errors:
                logger.warning("  %s", err)

        # Persist refresh metadata for get_hub_status tool. Collected into a
        # single dict (plus a delete-keys list) and written with one batched
        # commit so a reader never observes a partially-updated related-key
        # set (e.g. a new indexed_framework_version paired with a stale
        # indexed_framework_commits_ahead).
        now = datetime.now(UTC).isoformat()
        metadata_to_set: dict[str, str] = {
            "metadata_contract_version": str(METADATA_CONTRACT_VERSION),
            "last_refresh_duration_seconds": str(duration),
            "last_refresh_records_upserted": str(total_upserted),
            "last_refresh_error_count": str(len(all_errors)),
        }
        metadata_to_delete: list[str] = []

        stats = index_store.get_index_stats()
        metadata_to_set["content_type_counts"] = json.dumps(stats["counts_by_type"])

        # Persist the framework pin for get_hub_status. Written only when the
        # pin describes what the index holds; a clone failure or a tainted ref
        # leaves it untouched, for the same reason `indexed_framework_version`
        # is left untouched — the records still describe whatever revision the
        # last good run indexed, and the last known-good answer beats a false
        # one. (When those records are purged outright, `_delete_repo_index_data`
        # clears this key with them.) Normalize a sentinel's case/whitespace so
        # a pin like " Latest " is recorded as the canonical "latest", matching
        # what `is_latest_sentinel` / `is_head_sentinel` accept everywhere else.
        if fw_state.ready and (
            fw_state.deprecation_map_published or not fw_state.records_replaced_this_run
        ):
            metadata_to_set["framework_version"] = canonicalize_framework_pin(fw_version)
        elif fw_state.records_purged_this_run:
            # The framework records this key described were deleted this run
            # and their replacement never landed. Leaving the old pin in place
            # would advertise a framework version the index no longer holds
            # any records for, so drop it and let `get_hub_status` /
            # `resolve_framework_version` fall back to intrinsic state.
            #
            # The provenance stamp goes with it, and for a stronger reason:
            # `resolve_framework_version` reads `indexed_framework_version`
            # FIRST and returns it outright when `commits_ahead == 0`, so a
            # surviving stamp is never even reached past — dropping only the
            # pin would leave `check_deprecation` confidently reporting a
            # release for an index holding zero framework records. That is
            # also the exact inversion of the ordering invariant
            # `_delete_repo_index_data` documents (the pin must never be the
            # key left standing alone); here the same set is cleared in one
            # batched commit, so no reader can observe a partial state.
            # Neither branch below can also *set* these keys: this branch runs
            # only when the framework ingest errored, which withholds both
            # `fw_state.deprecation_map_published` and
            # `fw_state.records_replaced_this_run`.
            metadata_to_delete.extend(_FRAMEWORK_PROVENANCE_METADATA_KEYS)
        elif fw_state.clone_or_fetch_failed and fw_pin_is_concrete:
            logger.warning(
                "Framework repo clone/fetch failed this run; framework_version "
                "metadata still reports the previous pin, not the requested "
                "%r. Re-run refresh once the clone/fetch error above is resolved.",
                fw_version,
            )

        # Record the pipecat revision the index was actually built from.
        # `framework_version` above is the pin that was requested; this is
        # observed from the checkout, so consumers can tell which
        # release the index reflects and whether it matches the version a
        # project builds against. Left untouched when the framework repo was
        # not cloned this run, so a transient clone failure keeps the last
        # known-good stamp rather than erasing it.
        if fw_state.deprecation_map_published:
            # Gated on the deprecation map having actually been published
            # (not just `fw_state.ready`) so the stamp and the
            # on-disk map always describe the same revision — see the
            # `deprecation_map_published` field docstring above.
            #
            # nosec B101 - invariant, not a runtime check: this branch only runs
            # when deprecation_map_published is True, which is set only after
            # dep_map_commit_sha is assigned alongside it (see its field
            # docstring above). AssertionError would mean a caller-contract
            # bug, not untrusted input.
            assert fw_state.dep_map_commit_sha is not None  # nosec B101
            metadata_to_set["deprecation_map_commit_sha"] = fw_state.dep_map_commit_sha

            if fw_state.release is not None and fw_state.release.version is not None:
                metadata_to_set["indexed_framework_version"] = fw_state.release.version
                metadata_to_set["indexed_framework_commits_ahead"] = str(
                    fw_state.release.commits_ahead
                )
            else:
                metadata_to_delete.append("indexed_framework_version")
                metadata_to_delete.append("indexed_framework_commits_ahead")
        elif fw_state.records_replaced_this_run:
            # The framework repo's records were deleted and re-ingested this
            # run, but the deprecation-map build/save failed (else
            # `deprecation_map_published` would be True) — the *old* stamp on
            # disk still matches the *old* (preserved) map, but both are now
            # stale relative to the NEW records the index actually holds.
            # Clear them so `resolve_framework_version` falls back to
            # intrinsic status instead of confidently reporting a version the
            # newly-indexed records may no longer match. The pin is cleared as
            # well: otherwise the reader would fall through to the new
            # concrete pin after the indexed-version stamp is removed, pairing
            # it with the preserved map from the old records.
            metadata_to_delete.extend(_FRAMEWORK_PROVENANCE_METADATA_KEYS)

        metadata_to_set["last_refresh_at"] = now
        if all_errors:
            metadata_to_set["last_refresh_errored_at"] = now

        index_store.set_metadata_batch(metadata_to_set, delete_keys=metadata_to_delete)
        if postgres is not None:
            _settle_sources(config, postgres)
            by_type = postgres.get_index_stats()["counts_by_type"]
            postgres.set_metadata("content_type_counts", json.dumps(by_type))
        if postgres is not None and _keep_live_index(config, postgres):
            postgres.discard()
        else:
            index_store.publish()

        # ----- Summary table -----
        _print_refresh_summary(
            source_status,
            total_upserted,
            len(all_errors),
            duration,
            recovered_repos=sorted(github.recovered_repos),
            unpruned_repo_count=unpruned_repo_count,
        )
    except FatalIndexError as exc:
        # Mid-run, only these raise it: the post-write HNSW guard (during ingest or
        # compaction), a compaction swap that failed leaving no ``latest``, and with
        # Postgres storage a database that was lost (the open-time checks fire in
        # `_open_index_store_or_exit`). The ingesters re-raise it so that the refresh
        # stops, instead of recording one more per-source error and going on to the
        # remaining sources.
        _log_index_failure(config, logger, exc)
        raise SystemExit(EXIT_INDEX_UNREADY) from exc


def _stdout_can_encode(text: str) -> bool:
    """Return True if ``sys.stdout`` can encode ``text`` without errors.

    Re-reads ``sys.stdout`` on every call so tests (and callers) can swap
    the stream. A missing ``encoding`` attribute is treated as ``ascii``.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def _encode_safe(value: str, fallback: str) -> str:
    """Return ``value`` if stdout can encode every character, else ``fallback``."""
    return value if _stdout_can_encode(value) else fallback


def _safe_hr(width: int) -> str:
    """Return a horizontal-rule string of ``width`` characters.

    Uses U+2500 (box-drawing light horizontal) when ``sys.stdout`` can encode
    it; falls back to ASCII ``-`` on non-UTF-8 consoles (cp1252, cp1254,
    cp437, etc.) so the refresh summary never crashes after a successful
    index.
    """
    if not _stdout_can_encode("\u2500"):
        return "-" * width
    return "\u2500" * width


def _safe_placeholder() -> str:
    """Return a missing-value placeholder that the current stdout can encode.

    U+2014 em dash on UTF-8 terminals; ASCII ``-`` when stdout cannot encode
    it (cp437 notably rejects U+2014). Used for empty SHA / count cells in
    the refresh summary.
    """
    if _stdout_can_encode("\u2014"):
        return "\u2014"
    return "-"


def _echo_prune_skip_notice(unpruned_repo_count: int) -> None:
    """Print the 'Skipped pruning' line, shared by both summary branches below."""
    if unpruned_repo_count:
        echo(
            f"Skipped pruning: {unpruned_repo_count} repo(s) not in this run's config "
            "(use --prune to remove)"
        )


def _print_refresh_summary(
    source_status: dict[str, dict[str, str | int]],
    total_upserted: int,
    error_count: int,
    duration: float,
    *,
    recovered_repos: list[str] | None = None,
    unpruned_repo_count: int = 0,
) -> None:
    """Print a summary table after refresh."""
    if not source_status:
        # Notice before the completion line, matching the table branch below —
        # a warning whose whole point is to be noticed shouldn't sit after the
        # line that reads as "done".
        _echo_prune_skip_notice(unpruned_repo_count)
        echo(f"Refresh complete: {total_upserted} records upserted in {duration}s.")
        return

    # Rows are keyed by configured repo entries, which nothing validated:
    # flag a non-printable one (and size the column by what is printed).
    labels = {name: shown(name) for name in source_status}
    name_width = max(len(label) for label in labels.values())
    name_width = max(name_width, len("Repository"))

    hr = f"{_safe_hr(name_width)}  {_safe_hr(8)}  {_safe_hr(10)}  {_safe_hr(8)}  {_safe_hr(8)}"
    placeholder = _safe_placeholder()

    # Header
    echo()
    echo(
        f"{'Repository':<{name_width}}  {'Status':<8}  {'SHA':<10}  {'Existing':>8}  {'Updated':>8}"
    )
    echo(hr)

    # Rows — updated/error first, then skipped
    total_existing = 0
    total_updated = 0
    for name in sorted(source_status, key=lambda n: (source_status[n]["status"] == "skipped", n)):
        entry = source_status[name]
        status = str(entry["status"])
        # Normalise any non-encodable cell (typically the missing-value
        # sentinel) to the placeholder so the summary never crashes on
        # terminals that cannot encode it.
        sha = _encode_safe(str(entry["sha"]), placeholder)
        existing = entry["existing"]
        updated = entry["updated"]

        existing_int = int(existing) if isinstance(existing, int) else 0
        total_existing += existing_int

        if isinstance(updated, int):
            total_updated += updated
            updated_str = f"{updated:,}"
        elif status == "skipped":
            # Skipped repos carry forward their existing count —
            # their chunks are still in the index unchanged.
            total_updated += existing_int
            updated_str = placeholder
        else:
            # Error repos: don't carry forward (chunks may have been deleted).
            updated_str = placeholder

        existing_str = f"{existing_int:,}" if existing_int else placeholder

        echo(
            f"{labels[name]:<{name_width}}  {status:<8}  {sha:<10}  {existing_str:>8}  {updated_str:>8}"
        )

    # Footer
    echo(hr)
    echo(f"{'Total':<{name_width}}  {'':<8}  {'':<10}  {total_existing:>8,}  {total_updated:>8,}")
    echo()
    if recovered_repos:
        echo(
            f"Recovered {len(recovered_repos)} corrupt clone(s): {', '.join(shown(r) for r in recovered_repos)}"
        )
    _echo_prune_skip_notice(unpruned_repo_count)
    echo(f"Refresh complete: {total_upserted:,} upserted, {error_count} errors, {duration}s.")


# One-shot query subcommands (search-docs, check-deprecation, status, ...) —
# the same tool handlers the MCP server dispatches, exposed for shell callers.
register_query_commands(main)
register_install_command(main)
register_repos_commands(main)
register_audit_commands(main)


if __name__ == "__main__":
    main()
