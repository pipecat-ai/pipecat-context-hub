"""Turns a version into a lock: looks up its Pipecat release and a commit of every source.

The rule that keeps versions apart: list the releases, take the commits, list the releases
again. A release that appears in between may already be in the commits, so they are thrown away.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from git import Repo as GitRepo
from git.exc import BadName, BadObject, GitCommandError
from packaging.version import InvalidVersion, Version

from pipecat_context_hub.builds.lock import Lock, Source
from pipecat_context_hub.builds.sources import HostedSources
from pipecat_context_hub.services.ingest.github_ingest import GitHubRepoIngester
from pipecat_context_hub.services.ingest.pipecat_versions import (
    _FRAMEWORK_REPO,
    describe_framework_checkout,
)
from pipecat_context_hub.shared.repo_access import clone_failure_message
from pipecat_context_hub.shared.versioning import (
    HEAD_SENTINEL,
    parse_release_version,
    version_name,
    version_order,
)

logger = logging.getLogger(__name__)

_TAG_LINE = re.compile(r"([0-9a-f]{40})\s+refs/tags/(\S+?)(\^\{\})?")


class ResolveError(RuntimeError):
    """A version for which no lock can be made. The message says why."""


class Release(NamedTuple):
    """A final Pipecat release. They compare as versions do."""

    version: Version
    tag: str
    commit: str

    @property
    def minor(self) -> tuple[float, float]:
        return version_order(self.name)

    @property
    def name(self) -> str:
        """The name of the version that it belongs to, such as 1.19."""
        return version_name(self.version)


def final_releases(ls_remote: str) -> list[Release]:
    """The final releases among the tags that ``git ls-remote --tags`` lists, oldest first."""
    commits: dict[str, str] = {}
    for line in ls_remote.splitlines():
        if match := _TAG_LINE.fullmatch(line.strip()):
            commit, tag, peeled = match.groups()
            # The commit of an annotated tag has a line of its own, after that of the tag.
            if peeled or tag not in commits:
                commits[tag] = commit
    found = {}
    for tag, commit in sorted(commits.items()):
        try:
            version = parse_release_version(tag)
        except InvalidVersion:
            continue
        if not (version.is_prerelease or version.local or version.epoch):
            found[version] = Release(version, tag, commit)
    return sorted(found.values())


def successor_of(minor: tuple[float, float], releases: Iterable[Release]) -> Release | None:
    """The release that *minor* is said to have ended by: the lowest later version. None for
    head, which never ends. It need not be the first one that came out: 2.0.0 can be older than
    1.20.0. So where the sources of *minor* stop is decided by the time of all later ones."""
    return min((r for r in releases if r.minor > minor), default=None)


def ended_by(version: str, releases: Iterable[Release]) -> str | None:
    """The release that ended the version of this name. None for head, which never ends."""
    successor = successor_of(version_order(version), releases)
    return None if successor is None else str(successor.version)


@dataclass(frozen=True)
class Resolved:
    lock: Lock
    #: The release that came after this version, if there is one: the version is then frozen.
    superseded_by: str | None


class Resolver:
    """Makes locks from the clones of *github*, which it fetches first."""

    def __init__(self, sources: HostedSources, github: GitHubRepoIngester) -> None:
        self._sources = sources
        self._github = github
        self._clones: dict[str, Path] = {}

    def releases(self) -> list[Release]:
        """Pipecat's final releases, as GitHub has them now."""
        path = self.clone(_FRAMEWORK_REPO)
        try:
            output = GitRepo(path).git.ls_remote("--tags", "origin")
        except GitCommandError as exc:
            raise ResolveError(clone_failure_message(_FRAMEWORK_REPO, exc)) from exc
        found = final_releases(str(output))
        if not found:
            # Never true. An empty answer must not look as if every release had gone.
            raise ResolveError("GitHub lists no Pipecat release")
        return found

    def superseded_by(self, version: str) -> str | None:
        """The release that ended *version*. None while it is the newest, and for head."""
        return ended_by(version, self.releases())

    def resolve(
        self,
        version: str,
        *,
        as_of: datetime | None = None,
        docs_commit: str | None = None,
        frozen_by: str | None = None,
    ) -> Resolved:
        """The lock of *version* now, or as it would have been at *as_of*.

        *docs_commit* is used for the docs instead of a branch. *frozen_by* is the release that
        is known to have ended the version. Without that one there is no telling where the
        version stops, so it is refused, also if GitHub lists other later ones.
        """
        before = self.releases()
        for _ in range(2):
            if frozen_by is not None and frozen_by not in {
                str(r.version) for r in before if r.minor > version_order(version)
            }:
                raise ResolveError(
                    f"{version} was frozen by {frozen_by}, which is not among the later releases "
                    "that GitHub lists. So its sources cannot be looked up. Name them with --lock"
                )
            self._clones.clear()  # so that every commit is newer than that list
            resolved = self._resolve(version, before, as_of, docs_commit)
            after = self.releases()
            if after == before:
                return resolved
            logger.warning("Pipecat's releases changed meanwhile; taking the commits again")
            before = after
        raise ResolveError("Pipecat's releases changed twice while the commits were looked up")

    def _resolve(
        self,
        version: str,
        releases: list[Release],
        as_of: datetime | None,
        docs_commit: str | None,
    ) -> Resolved:
        sources = self._sources
        if as_of is not None:
            releases = [r for r in releases if self._released_at(r) < as_of]
        if version == HEAD_SENTINEL:
            successor = None
            framework = self._branch_commit(_FRAMEWORK_REPO, None, as_of)
            if framework is None:
                raise ResolveError(f"{_FRAMEWORK_REPO} has no commit before {as_of}")
            path = self.clone(_FRAMEWORK_REPO)
            tags = {release.tag for release in releases}
            last = describe_framework_checkout(path, framework.commit, tags=tags)
            if last.version is None:
                raise ResolveError("No Pipecat release comes before this commit of its main branch")
            pipecat_version = last.version
            docs_branch = sources.docs_head_branch
        else:
            own = [r for r in releases if r.name == version]
            if not own:
                raise ResolveError(f"Pipecat has no final release of {version}")
            newest = own[-1]
            successor = successor_of(newest.minor, releases)
            pipecat_version = str(newest.version)
            framework = Source(newest.tag, newest.commit)
            docs_branch = sources.docs_branch
        # Everything else stops where the first later version starts. Of Pipecat itself, a patch
        # that came later still belongs to this one.
        later = [] if successor is None else [r for r in releases if r.minor >= successor.minor]
        until = min(map(self._released_at, later), default=as_of)

        repos = {_FRAMEWORK_REPO: framework}
        for slug in sources.repos:
            if slug == _FRAMEWORK_REPO:
                continue
            found = self._branch_commit(slug, None, until)
            if found is None:
                logger.warning("%s has no commit before %s, so it is left out", slug, until)
            else:
                repos[slug] = found
        if docs_commit is not None:
            docs = Source(docs_branch, docs_commit)
        elif until is not None and until < sources.docs_reliable_since:
            raise ResolveError(
                f"The docs of {version} cannot be found by time: until "
                f"{sources.docs_reliable_since:%Y-%m-%d}, docs for the next release were merged "
                "early. Name their commit with --docs-commit"
            )
        else:
            docs_found = self._branch_commit(sources.docs_repo, docs_branch, until)
            if docs_found is None:
                raise ResolveError(f"The docs have no commit before {until}")
            docs = docs_found
        lock = Lock(
            version=version,
            pipecat_version=pipecat_version,
            docs_repo=sources.docs_repo,
            docs_path=sources.docs_path,
            docs=docs,
            repos=repos,
        )
        return Resolved(lock, None if successor is None else str(successor.version))

    def clone(self, slug: str) -> Path:
        """An up-to-date clone of *slug*, without a checkout. Fetched once."""
        if slug not in self._clones:
            try:
                self._clones[slug] = self._github.clone_or_fetch(slug, checkout=False).path
            except Exception as exc:
                raise ResolveError(clone_failure_message(slug, exc)) from exc
        return self._clones[slug]

    def _released_at(self, release: Release) -> datetime:
        """When the tag was made, or for a lightweight one its commit."""
        repo = GitRepo(self.clone(_FRAMEWORK_REPO))
        made = repo.git.for_each_ref(f"refs/tags/{release.tag}", format="%(creatordate:unix)")
        if not made:
            raise ResolveError(f"The tag {release.tag} is not in the clone of {_FRAMEWORK_REPO}")
        return datetime.fromtimestamp(int(made), UTC)

    def _branch_commit(
        self, slug: str, branch: str | None, before: datetime | None
    ) -> Source | None:
        """The last commit of *branch*, or of the default one, before that time."""
        repo = GitRepo(self.clone(slug))
        ref = f"refs/remotes/origin/{branch or 'HEAD'}"
        try:
            if branch is None:
                branch = repo.git.symbolic_ref(ref).removeprefix("refs/remotes/origin/")
            # What a merge brought in counts from when it was merged, so first parents only.
            limit = [] if before is None else [f"--before={int(before.timestamp()) - 1}"]
            commit = repo.git.rev_list("-1", "--first-parent", *limit, ref, "--")
        except (GitCommandError, BadName, BadObject) as exc:
            raise ResolveError(f"{slug} has no branch {branch or 'by default'}") from exc
        return Source(branch, commit) if commit else None
