"""get_hub_status MCP tool handler."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Callable, Set
from concurrent.futures import Executor
from typing import Any, TypeVar

from pipecat_context_hub.shared.corpus_hint import (
    configured_no_records,
    groups_not_indexed,
    indexed_repos,
)
from pipecat_context_hub.shared.index_metadata import FRAMEWORK_PIN_KEY, ServedVersion
from pipecat_context_hub.shared.interfaces import ServingIndex
from pipecat_context_hub.shared.repo_catalog import load_catalog
from pipecat_context_hub.shared.types import HubStatusOutput, RerankerStatus

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _parse(value: str | None, cast: Callable[[str], _T]) -> _T | None:
    """Convert a metadata string, or None when it is absent or malformed.

    Status is what an operator reaches for when something looks wrong, so a
    single unparseable value must not be what stops them seeing the rest.
    """
    if not value:
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        logger.warning("Ignoring unparseable index metadata value: %r", value)
        return None


async def handle_get_hub_status(
    arguments: dict[str, Any],
    index_store: ServingIndex,
    reranker_status: RerankerStatus | None = None,
    *,
    configured_repos: Set[str],
    tainted_repos: Set[str],
    executor: Executor | None = None,
) -> str:
    """Return index health metadata: freshness, record counts, commit SHAs, repo coverage.

    *reranker_status* reflects live runtime state (not configured intent),
    built by the CLI after the reranker is constructed or skipped. When
    omitted, reranker fields report as disabled.

    *configured_repos* and *tainted_repos* are captured once at process start
    (``config.sources.repo_sets()``, on both front doors). Required, with no
    default, as in ``cli_query._QueryRuntime``. An unreadable per-repo count
    leaves the three repo-status fields empty.

    The index reads run together on one thread of *executor* (the default
    pool when ``None``).
    """
    # Import here to use the same version string as the server.
    from pipecat_context_hub.server.main import _SERVER_VERSION

    def read_index() -> tuple[
        dict[str, Any], dict[str, str], frozenset[str] | None, ServedVersion | None
    ]:
        with index_store.one_state():
            return (
                index_store.get_index_stats(),
                index_store.get_all_metadata(),
                indexed_repos(index_store),
                index_store.served_version(),
            )

    stats, metadata, indexed, version = await asyncio.get_running_loop().run_in_executor(
        executor, contextvars.copy_context().run, read_index
    )

    duration = _parse(metadata.get("last_refresh_duration_seconds"), float)
    commits_ahead = _parse(metadata.get("indexed_framework_commits_ahead"), int)

    if reranker_status is None:
        # Caller didn't wire a provider — we don't actually know why
        # reranking is off, so leave disabled_reason unset.
        reranker_status = RerankerStatus(enabled=False)

    output = HubStatusOutput(
        server_version=_SERVER_VERSION,
        last_refresh_at=metadata.get("last_refresh_at"),
        last_refresh_duration_seconds=duration,
        total_records=stats["total"],
        counts_by_type=stats["counts_by_type"],
        commit_shas=stats.get("commit_shas", []),
        index_path=index_store.location,
        index_version=None if version is None else version.name,
        index_version_checked_at=version.checked_at.isoformat()
        if version is not None and version.checked_at is not None
        else None,
        framework_version=metadata.get(FRAMEWORK_PIN_KEY),
        indexed_framework_version=metadata.get("indexed_framework_version"),
        indexed_framework_commits_ahead=commits_ahead,
        indexed_repos=sorted(indexed) if indexed is not None else [],
        # Tainted slugs are never reported as missing coverage.
        # This machine's settings say nothing about a version, and no `refresh` adds to it.
        configured_no_records=configured_no_records(
            configured_repos if version is None else frozenset(),
            indexed,
            tainted=tainted_repos,
        ),
        catalog_groups_not_indexed=groups_not_indexed(
            load_catalog(), indexed, tainted=tainted_repos
        ),
        reranker_enabled=reranker_status.enabled,
        reranker_model=reranker_status.model,
        reranker_configured_model=reranker_status.configured_model,
        reranker_disabled_reason=reranker_status.disabled_reason,
    )
    return output.model_dump_json()
