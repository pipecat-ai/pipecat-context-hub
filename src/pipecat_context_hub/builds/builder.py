"""Makes one build of a version from its lock, checks it and publishes it.

It uses the ingesters of ``refresh``, but not ``refresh`` itself: most of that is about an
index that exists already, and it goes on when a source fails. Here the index starts empty,
and any error ends the build.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from git import Repo as GitRepo

from pipecat_context_hub.builds.checks import (
    Baseline,
    Check,
    check_records,
    check_release,
    check_searches,
)
from pipecat_context_hub.builds.lock import Lock
from pipecat_context_hub.builds.sources import HostedSources
from pipecat_context_hub.services.embedding import EmbeddingIndexWriter, EmbeddingService
from pipecat_context_hub.services.index.fts import METADATA_CONTRACT_VERSION
from pipecat_context_hub.services.ingest.deprecation_map import (
    REGISTRY_RELATIVE_PATH,
    REMOVALS_RELATIVE_PATH,
    DeprecationMap,
    add_removals_from_registry,
    build_deprecation_map_from_registry,
)
from pipecat_context_hub.services.ingest.docs_crawler import _MAX_LLMS_TXT_BYTES, DocsCrawler
from pipecat_context_hub.services.ingest.github_ingest import GitHubRepoIngester
from pipecat_context_hub.services.ingest.pipecat_versions import (
    _FRAMEWORK_REPO,
    FrameworkVersion,
    framework_release,
)
from pipecat_context_hub.services.ingest.source_ingest import SourceIngester
from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever
from pipecat_context_hub.shared.config import HubConfig
from pipecat_context_hub.shared.index_metadata import (
    DOCS_HASH_KEY,
    indexed_version_metadata,
    repo_sha_key,
    repo_version_key,
    version_label,
)
from pipecat_context_hub.shared.versioning import HEAD_SENTINEL

if TYPE_CHECKING:
    from pipecat_context_hub.services.index.postgres_versions import VersionIndexStore

logger = logging.getLogger(__name__)

REPORT_SCHEMA = 1


class BuildFailedError(RuntimeError):
    """The build is not fit to be published. The message names every reason."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("\n".join(reasons))


@dataclass(frozen=True)
class Report:
    """What is known about a build, stored beside it."""

    hub_version: str
    built_at: str
    seconds: float
    embedding_model: str
    embedding_revision: str | None
    total: int
    counts_by_type: dict[str, int]
    counts_by_repo: dict[str, int]
    #: The hosted repos that did not exist yet when this version ended.
    left_out: list[str]
    checks: list[Check]
    record_digest: str
    schema: int = REPORT_SCHEMA

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)


class Builder:
    """Fills the empty build of *store* with what *lock* names, then publishes it.

    *clone* gives an up-to-date clone of a repo. It is the one that *github* works in.
    """

    def __init__(
        self,
        config: HubConfig,
        sources: HostedSources,
        lock: Lock,
        store: VersionIndexStore,
        github: GitHubRepoIngester,
        clone: Callable[[str], Path],
        embedding: EmbeddingService,
    ) -> None:
        self._config = config
        self._sources = sources
        self._lock = lock
        self._store = store
        self._github = github
        self._clone = clone
        self._embedding = embedding
        self._writer = EmbeddingIndexWriter(store, embedding)

    async def run(self, *, baseline: Baseline | None, accept_shrink: bool) -> tuple[str, Report]:
        """Gives the name of the published build and its report. Raises
        :class:`BuildFailedError` if anything is wrong; nothing is published then."""
        started = time.monotonic()
        await self._ingest_docs()
        path = await self._checked_out(_FRAMEWORK_REPO)
        source = self._lock.repos[_FRAMEWORK_REPO]
        release = await asyncio.to_thread(framework_release, path, source.commit, source.ref)
        # Before hours of work on a commit that is something else.
        self._require([check_release(self._lock, release)])
        for slug in sorted(self._lock.repos):
            await self._ingest_repo(slug, release)
        deprecations = await self._deprecations(path)
        self._write_metadata(release, started)

        checks = [check_release(self._lock, release)]
        checks += await asyncio.to_thread(
            check_records,
            self._store,
            self._lock,
            self._sources,
            baseline,
            accept_shrink=accept_shrink,
        )
        self._require(checks)  # the searches below would only repeat what these say
        retriever = HybridRetriever(self._store, self._embedding)
        searches = await check_searches(retriever, self._sources)
        self._require(searches)

        report = await asyncio.to_thread(self._report, checks + searches, started)
        built_at = datetime.fromisoformat(report.built_at)
        what = HEAD_SENTINEL if self._lock.version == HEAD_SENTINEL else self._lock.pipecat_version
        name = f"{what}-{built_at:%Y%m%dT%H%M%SZ}-{self._lock.digest[:8]}"
        await asyncio.to_thread(
            self._store.publish_version,
            name=name,
            pipecat_version=self._lock.pipecat_version,
            commits_ahead=release.commits_ahead or 0,
            lock_json=self._lock.to_json(),
            lock_digest=self._lock.digest,
            report_json=report.to_json(),
            deprecation_map_json=deprecations.to_json(),
        )
        return name, report

    async def _ingest_docs(self) -> None:
        lock = self._lock

        def read() -> str:
            path = self._clone(lock.docs_repo)
            self._github.ensure_commit(path, lock.docs.commit)
            try:
                blob = GitRepo(str(path)).commit(lock.docs.commit).tree[lock.docs_path]
            except KeyError as exc:
                raise BuildFailedError([f"The docs have no {lock.docs_path}"]) from exc
            if blob.size > _MAX_LLMS_TXT_BYTES:
                raise BuildFailedError([f"{lock.docs_path} is larger than the limit"])
            return bytes(blob.data_stream.read()).decode("utf-8", errors="replace")

        text = await asyncio.to_thread(read)
        crawler = DocsCrawler(self._writer, self._config.sources, self._config.chunking)
        result = await crawler.ingest(prefetched_text=text)
        self._stop_for(lock.docs_repo, result.errors)
        self._store.set_metadata(DOCS_HASH_KEY, hashlib.sha256(text.encode()).hexdigest())

    async def _checked_out(self, slug: str) -> Path:
        def check_out() -> Path:
            path = self._clone(slug)
            commit = self._lock.repos[slug].commit
            self._github.ensure_commit(path, commit)
            # Always, not only when HEAD is elsewhere: a clone made without a checkout has
            # no files, and an interrupted one not all of them.
            self._github.checkout_commit(path, commit)
            return path

        return await asyncio.to_thread(check_out)

    async def _ingest_repo(self, slug: str, release: FrameworkVersion) -> None:
        commit = self._lock.repos[slug].commit
        path = await self._checked_out(slug)
        # `repos` is named, or the ingester takes those of this machine's settings.
        code = await self._github.ingest(
            repos=[slug], prefetched={slug: (path, commit)}, framework_version=release
        )
        source = await SourceIngester(self._config, self._writer, slug).ingest(
            framework_version=release
        )
        self._stop_for(slug, [*code.errors, *source.errors])
        self._store.set_metadata(repo_sha_key(slug), commit)
        logger.info("Indexed %s at %s", slug, commit[:8])

    async def _deprecations(self, framework: Path) -> DeprecationMap:
        def read() -> DeprecationMap:
            # Still checked out: each repo has a clone of its own.
            commit = self._lock.repos[_FRAMEWORK_REPO].commit
            found = build_deprecation_map_from_registry(
                framework / REGISTRY_RELATIVE_PATH, commit_sha=commit
            )
            add_removals_from_registry(found, framework / REMOVALS_RELATIVE_PATH)
            return found

        try:
            return await asyncio.to_thread(read)
        except Exception as exc:
            raise BuildFailedError([f"The list of deprecated APIs is unreadable: {exc}"]) from exc

    def _write_metadata(self, release: FrameworkVersion, started: float) -> None:
        """What `refresh` would say about the same index."""
        framework = self._lock.repos[_FRAMEWORK_REPO]
        stats = self._store.get_index_stats()
        pin = HEAD_SENTINEL if self._lock.version == HEAD_SENTINEL else framework.ref
        metadata = {
            "metadata_contract_version": str(METADATA_CONTRACT_VERSION),
            "framework_version": pin,
            "deprecation_map_commit_sha": framework.commit,
            "content_type_counts": json.dumps(stats["counts_by_type"]),
            "last_refresh_at": datetime.now(UTC).isoformat(),
            "last_refresh_duration_seconds": str(round(time.monotonic() - started, 1)),
            "last_refresh_records_upserted": str(stats["total"]),
            "last_refresh_error_count": "0",
            **indexed_version_metadata(release),
        }
        if (label := version_label(release)) is not None:
            metadata[repo_version_key(_FRAMEWORK_REPO)] = label
        self._store.set_metadata_batch(metadata)

    def _report(self, checks: list[Check], started: float) -> Report:
        from pipecat_context_hub.server.main import _SERVER_VERSION
        from pipecat_context_hub.services.onnx_backend import _pinned_revision, resolve_repo_id

        stats: dict[str, Any] = self._store.get_index_stats()
        model = self._config.embedding.model_name
        return Report(
            hub_version=_SERVER_VERSION,
            built_at=datetime.now(UTC).isoformat(timespec="seconds"),
            seconds=round(time.monotonic() - started, 1),
            embedding_model=model,
            embedding_revision=_pinned_revision(resolve_repo_id(model)),
            total=stats["total"],
            counts_by_type=stats["counts_by_type"],
            counts_by_repo=self._store.get_counts_by_repo(),
            left_out=[slug for slug in self._sources.repos if slug not in self._lock.repos],
            checks=checks,
            record_digest=self._store.record_digest(),
        )

    @staticmethod
    def _stop_for(what: str, errors: list[str]) -> None:
        if errors:
            # Both ingesters read some of the same files.
            raise BuildFailedError([f"{what}: {error}" for error in dict.fromkeys(errors)])

    @staticmethod
    def _require(checks: list[Check]) -> None:
        if failed := [check for check in checks if not check.passed]:
            raise BuildFailedError([f"Check {c.name} failed: {c.detail}" for c in failed])
