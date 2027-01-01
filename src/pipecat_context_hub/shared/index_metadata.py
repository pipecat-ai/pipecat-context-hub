"""The metadata keys that say what an index holds.

``refresh`` and ``builds create`` both write them, and the tools read them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pipecat_context_hub.services.ingest.pipecat_versions import FrameworkVersion

#: A hash of the docs file that was indexed.
DOCS_HASH_KEY = "docs:content_hash"


def repo_sha_key(slug: str) -> str:
    """The commit at which the repo *slug* was indexed."""
    return f"repo:{slug}:commit_sha"


def repo_version_key(slug: str) -> str:
    """The Pipecat version that the indexed records of the framework repo are labelled with,
    as `version_label` writes it. No key: none was known, or a version of the hub that did
    not label source wrote them.

    The commit marker does not say it, because a release tag can be added to a commit that
    is indexed already. Nor does `indexed_framework_version`, which can be missing while
    the records are there.
    """
    return f"repo:{slug}:pipecat_version"


def version_label(decided: FrameworkVersion | None) -> str | None:
    if decided is None or decided.version is None:
        return None
    return f"{decided.version}+{decided.commits_ahead}"


def indexed_version_metadata(decided: FrameworkVersion | None) -> dict[str, str]:
    """What the index says about the release that its framework records are, or are past.
    Empty if no release is known: the keys must then be absent."""
    if decided is None or decided.version is None:
        return {}
    return {
        "indexed_framework_version": decided.version,
        "indexed_framework_commits_ahead": str(decided.commits_ahead),
    }
