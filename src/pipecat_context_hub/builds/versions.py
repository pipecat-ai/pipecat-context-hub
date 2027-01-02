"""The public list of versions, ``versions.json``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pipecat_context_hub.builds.checks import Report, ReportError
from pipecat_context_hub.builds.lock import Lock, LockError
from pipecat_context_hub.shared.versioning import HEAD_SENTINEL

if TYPE_CHECKING:
    from pipecat_context_hub.services.index.postgres_versions import (
        LockedBuild,
        VersionRow,
        Versions,
    )

SCHEMA = 1


def _utc(time: datetime) -> str:
    return f"{time.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"


def read_build(build: LockedBuild) -> tuple[Lock, Report] | None:
    """What is stored with *build*. None if this hub cannot read it: hubs of several releases
    can share a database, and a version that one of them cannot read must not hide the others."""
    try:
        return Lock.from_json(build.lock_json), Report.from_json(build.report_json)
    except (LockError, ReportError):
        return None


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
    stored = None if live is None else read_build(live)
    if live is not None and (stored is None or not live.readable):
        entry["unreadable"] = True
    return entry | {
        "build": live.name if live else None,
        "previous_build": previous.name if previous else None,
        "built_at": stored[1].built_at.replace("+00:00", "Z") if stored else None,
        "repos": sorted(stored[0].repos) if stored else [],
    }
