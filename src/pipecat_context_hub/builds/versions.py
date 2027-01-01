"""The public list of versions, ``versions.json``."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pipecat_context_hub.builds.lock import Lock
from pipecat_context_hub.shared.versioning import HEAD_SENTINEL

if TYPE_CHECKING:
    from pipecat_context_hub.services.index.postgres_versions import VersionRow, Versions

SCHEMA = 1


def _utc(time: datetime) -> str:
    return f"{time.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"


def version_list(versions: Versions, now: datetime) -> dict[str, Any]:
    """What everyone may see of *versions*: nothing about the machine or the database."""
    return {
        "schema": SCHEMA,
        "updated_at": _utc(now),
        "latest": versions.latest,
        "versions": {name: _entry(version) for name, version in versions.rows.items()},
    }


def _entry(version: VersionRow) -> dict[str, Any]:
    live, previous = version.live, version.previous
    entry: dict[str, Any] = {"state": version.state, "pipecat_version": version.pipecat_version}
    if version.name == HEAD_SENTINEL:
        entry["commits_ahead"] = version.commits_ahead
    if version.frozen_at is not None:
        entry["frozen_at"] = _utc(version.frozen_at)
        entry["superseded_by"] = version.superseded_by
    if version.hold:
        entry["hold"] = True
    return entry | {
        "build": live.name if live else None,
        "previous_build": previous.name if previous else None,
        "built_at": json.loads(live.report_json)["built_at"].replace("+00:00", "Z")
        if live
        else None,
        "repos": sorted(Lock.from_json(live.lock_json).repos) if live else [],
    }
