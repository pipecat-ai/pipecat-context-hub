"""The checks that a build must pass before it is published."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pipecat_context_hub.builds.lock import Lock
from pipecat_context_hub.builds.sources import CheckSearch, HostedSources
from pipecat_context_hub.shared.types import SearchApiInput, SearchDocsInput, SearchExamplesInput

if TYPE_CHECKING:
    from pipecat_context_hub.services.index.postgres import PostgresIndexStore
    from pipecat_context_hub.services.ingest.pipecat_versions import FrameworkVersion
    from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever

#: A build may have this share of the records of the one that it is compared with.
SMALLEST_SHARE = 0.8


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class Baseline:
    """The build that the size of a new one is compared with."""

    name: str
    total: int


def check_release(lock: Lock, release: FrameworkVersion) -> Check:
    """The commit of Pipecat is the release that the lock says, or is past it for head."""
    past = release.commits_ahead
    fits = release.version == lock.pipecat_version and (lock.version == "head" or past == 0)
    return Check("release", fits, f"{release.version}, {past} commits past it")


def check_records(
    store: PostgresIndexStore,
    lock: Lock,
    sources: HostedSources,
    baseline: Baseline | None,
    *,
    accept_shrink: bool,
) -> list[Check]:
    stats = store.get_index_stats()
    total, by_type = stats["total"], stats["counts_by_type"]
    wrong = [
        slug
        for slug, commits in store.get_commits_by_repo().items()
        if slug not in lock.repos or commits != [lock.repos[slug].commit]
    ]
    counts = store.get_counts_by_repo()
    empty = [slug for slug in lock.repos if not counts.get(slug)]
    unexpected = [slug for slug in empty if slug not in sources.may_be_empty]
    missing = [kind for kind in ("doc", "code", "source") if not by_type.get(kind)]
    vectors = store.vector_count()
    checks = [
        Check("commits", not wrong, _list("not at the commit of the lock", wrong)),
        Check("repos", not unexpected, _list("without records", empty)),
        Check("types", not missing, _list("missing", missing)),
        Check("vectors", vectors == total, f"{vectors} for {total} records"),
    ]
    if baseline is not None:
        enough = total >= SMALLEST_SHARE * baseline.total
        detail = f"{total} records, {baseline.total} in {baseline.name}"
        if not enough and accept_shrink:
            detail += ", accepted"
        checks.append(Check("size", enough or accept_shrink, detail))
    return checks


async def check_searches(retriever: HybridRetriever, sources: HostedSources) -> list[Check]:
    return [
        Check(
            f"search {search.tool}: {search.query}",
            any(search.finds in name for name in found),
            f"looking for {search.finds} in {', '.join(found) or 'no results'}",
        )
        for search in sources.searches
        for found in [await _found(retriever, search)]
    ]


async def _found(retriever: HybridRetriever, search: CheckSearch) -> list[str]:
    if search.tool == "docs":
        docs = await retriever.search_docs(SearchDocsInput(query=search.query))
        return [hit.citation.source_url for hit in docs.hits]
    if search.tool == "api":
        api = await retriever.search_api(SearchApiInput(query=search.query))
        return [f"{hit.module_path}:{hit.class_name}.{hit.method_name}" for hit in api.hits]
    examples = await retriever.search_examples(SearchExamplesInput(query=search.query))
    return [hit.path for hit in examples.hits]


def _list(what: str, items: list[str]) -> str:
    return f"{what}: {', '.join(items)}" if items else "ok"
