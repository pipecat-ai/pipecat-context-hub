"""Decides which lock a run builds. :func:`choose_lock` is the only way to one.

There are three origins: a file, the lock that the version was last built from, and the sources
as they are now. Wherever it came from, a lock that is built

1. names only hosted sources, Pipecat among them;
2. names nothing that this machine's settings exclude. They never change what a lock names: a
   build without that source would not be what its lock says;
3. is never looked up anew for a frozen version, unless it ends at the release that froze it.

Only a lock from the newest commit of every branch says that the version was compared with its
sources (``compared``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pipecat_context_hub.builds.lock import Lock, LockError
from pipecat_context_hub.builds.resolve import ended_by
from pipecat_context_hub.builds.sources import HostedSources, require_hosted
from pipecat_context_hub.services.ingest.github_ingest import (
    commit_is_tainted,
    repo_ref_is_tainted,
)
from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO
from pipecat_context_hub.shared.config import SourceConfig
from pipecat_context_hub.shared.env_keys import TAINTED_REFS_ENV, TAINTED_REPOS_ENV
from pipecat_context_hub.shared.repo_slug import slug_key
from pipecat_context_hub.shared.versioning import HEAD_SENTINEL

if TYPE_CHECKING:
    from pipecat_context_hub.builds.resolve import Release, Resolver
    from pipecat_context_hub.services.index.postgres_versions import VersionRow


@dataclass(frozen=True)
class Chosen:
    lock: Lock
    #: The release that ended the version, which is to be frozen for it. None for one that goes
    #: on, or did at ``as_of``, and for one that is frozen already.
    superseded_by: str | None
    #: Whether *lock* is what the version's sources are now.
    compared: bool


def choose_lock(
    name: str,
    known: VersionRow | None,
    resolver: Resolver,
    sources: HostedSources,
    settings: SourceConfig,
    *,
    given: Lock | None = None,
    as_of: datetime | None = None,
    docs_commit: str | None = None,
) -> Chosen:
    """The lock of the version *name*, which the database has as *known*.

    *given* is the one from a file, which excludes *as_of* and *docs_commit*. Raises
    :class:`LockError` or ``ResolveError`` if there is none that may be built.
    """
    frozen = known is not None and known.state == "frozen"
    stored = None
    if known is not None and known.live is not None and as_of is None and docs_commit is None:
        stored = known.live.lock_json

    def allowed(lock: Lock, *, stored: bool = False) -> Lock:
        _require_allowed(lock, sources, settings, resolver.clone, stored=stored)
        return lock

    if given is not None:
        allowed(given)  # before the first clone is made
        releases = resolver.releases()
        _require_released(given, releases)
        return Chosen(given, None if frozen else ended_by(name, releases), compared=False)
    if stored is not None:
        # Looked at before the branches are, which may not have a commit for an ended version.
        ended = None if frozen else resolver.superseded_by(name)
        if frozen or ended is not None:
            return Chosen(allowed(Lock.from_json(stored), stored=True), ended, compared=False)
    # Only spares the clones: the lock itself is checked below.
    _refuse_excluded(settings, dict.fromkeys((sources.docs_repo, *sources.repos)))
    frozen_by = None
    if known is not None and frozen:
        frozen_by = known.superseded_by or "an unknown release"
    resolved = resolver.resolve(name, as_of=as_of, docs_commit=docs_commit, frozen_by=frozen_by)
    ended = resolved.superseded_by
    if stored is not None and ended is not None:  # it ended just now
        return Chosen(allowed(Lock.from_json(stored), stored=True), ended, compared=False)
    return Chosen(
        allowed(resolved.lock),
        None if frozen else ended,
        compared=ended is None and as_of is None and docs_commit is None,
    )


def _require_released(lock: Lock, releases: list[Release]) -> None:
    """Refuse a lock for a release that GitHub does not list, before the version gets a row that
    nothing ever deletes."""
    source = lock.repos[_FRAMEWORK_REPO]
    named = (lock.pipecat_version, source.ref, source.commit)
    if lock.version != HEAD_SENTINEL and named not in {
        (str(r.version), r.tag, r.commit) for r in releases
    }:
        raise LockError(
            f"{_FRAMEWORK_REPO} has no tag {source.ref} of the commit {source.commit} for a "
            f"final release {lock.pipecat_version}"
        )


def _require_allowed(
    lock: Lock,
    sources: HostedSources,
    settings: SourceConfig,
    clone: Callable[[str], Path],
    *,
    stored: bool,
) -> None:
    try:
        require_hosted(lock, sources)
    except LockError as exc:
        if not stored:
            raise
        raise LockError(
            f"{lock.version} was built from sources that are no longer hosted, so it cannot be "
            f"built again from its stored lock. {exc}"
        ) from exc
    commits = {slug: source.commit for slug, source in lock.repos.items()}
    _refuse_excluded(settings, {lock.docs_repo: lock.docs.commit, **commits}, clone)


def _refuse_excluded(
    settings: SourceConfig,
    commits: Mapping[str, str | None],
    clone: Callable[[str], Path] | None = None,
) -> None:
    """Only a clone can tell which commit an excluded tag is, so without *clone* those are left."""
    refs: dict[str, set[str]] = {}
    for slug, names in settings.tainted_refs_by_repo.items():
        refs.setdefault(slug_key(slug), set()).update(names)
    excluded = []
    for slug, commit in commits.items():
        named = refs.get(slug_key(slug), set())
        if settings.is_tainted(slug):
            excluded.append(slug)
        elif commit is not None and named:
            if commit_is_tainted(commit, named) or (
                clone is not None and repo_ref_is_tainted(clone(slug), commit, named)
            ):
                excluded.append(f"{slug} at {commit}")
    if excluded:
        raise LockError(
            f"{TAINTED_REPOS_ENV} or {TAINTED_REFS_ENV} excludes a source of this build: "
            f"{', '.join(excluded)}. A build has every source of its lock, so nothing was built"
        )
