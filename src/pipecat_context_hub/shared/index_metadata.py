"""The metadata keys that say what an index holds.

``refresh`` and ``builds create`` both write them, and the tools read them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from pipecat_context_hub.services.ingest.pipecat_versions import FrameworkVersion

# Version of the published read contract over `index_metadata` — the shape
# external tooling may depend on when reading this database directly (see
# "Index metadata contract" in docs/index-contract.md). Bump only on a breaking change
# to that table's shape or to the meaning of a documented key; adding a new key
# is backwards compatible and does not warrant a bump. Written on refresh, so
# an index built before the contract was published simply lacks it — consumers
# treat an absent value as "pre-contract", not as an error.
#
# v2: `framework_version` can now hold the literal sentinel "latest" in
# addition to a concrete tag — a value consumers doing their own version
# comparison need to special-case.
# v3: successful default refreshes now record the `latest` sentinel in
# `framework_version`; absence means the index has no framework records to
# attribute a pin to.
METADATA_CONTRACT_VERSION = 3

#: A hash of the docs file that was indexed.
DOCS_HASH_KEY = "docs:content_hash"
#: Which Pipecat was asked for: a tag, ``latest`` or ``head``.
FRAMEWORK_PIN_KEY = "framework_version"
#: The commit that the list of deprecated APIs was made from.
DEPRECATION_COMMIT_KEY = "deprecation_map_commit_sha"


class ServedVersion(NamedTuple):
    """The version that an index made by ``builds create`` answers for."""

    name: str
    #: When it was last compared with its sources. None if it is frozen and follows none.
    checked_at: datetime | None


def served_version(index: object) -> ServedVersion | None:
    """What version *index* is, or None for the index of ``refresh``. Only
    ``PostgresServingIndex`` can hold one."""
    read = getattr(index, "served_version", None)
    found = read() if read is not None else None
    return found if isinstance(found, ServedVersion) else None


def rebuild_command(index: object) -> str:
    """What builds *index* again from nothing. ``refresh`` never changes a version."""
    version = served_version(index)
    if version is None:
        return "pipecat-context-hub refresh --force"
    return f"pipecat-context-hub builds create --version {version.name} --force"


def run_metadata(
    *, at: str, seconds: float, records: int, errors: int, counts_by_type: Mapping[str, int]
) -> dict[str, str]:
    """What every run says about itself, whatever it indexed."""
    return {
        "metadata_contract_version": str(METADATA_CONTRACT_VERSION),
        "last_refresh_at": at,
        "last_refresh_duration_seconds": str(round(seconds, 1)),
        "last_refresh_records_upserted": str(records),
        "last_refresh_error_count": str(errors),
        "content_type_counts": json.dumps(counts_by_type),
    }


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
