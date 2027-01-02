"""Which lock a run builds: every origin of a lock against every state of the version."""

from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from packaging.version import Version

pytest.importorskip("psycopg")

from pipecat_context_hub.builds.choose import choose_lock  # noqa: E402
from pipecat_context_hub.builds.lock import Lock, LockError, Source  # noqa: E402
from pipecat_context_hub.builds.resolve import (  # noqa: E402
    Release,
    Resolved,
    ResolveError,
    Resolver,
    ended_by,
)
from pipecat_context_hub.builds.sources import load_hosted_sources  # noqa: E402
from pipecat_context_hub.services.index.postgres_versions import (  # noqa: E402
    LockedBuild,
    VersionRow,
)
from pipecat_context_hub.shared.config import SourceConfig  # noqa: E402
from pipecat_context_hub.shared.versioning import version_order  # noqa: E402

_NOW = datetime(2027, 3, 1, tzinfo=UTC)
_SOURCES = load_hosted_sources()
_PIPECAT = "pipecat-ai/pipecat"
_EXAMPLES = "pipecat-ai/pipecat-examples"
_TAGS = {
    "1.19.0": datetime(2027, 1, 1, tzinfo=UTC),
    "1.20.0": datetime(2027, 2, 1, tzinfo=UTC),
    "1.20.1": datetime(2027, 2, 2, tzinfo=UTC),
    "2.0.0": datetime(2027, 1, 15, tzinfo=UTC),  # before a minor release of 1
}


def _release(version: str) -> Release:
    return Release(Version(version), f"v{version}", "a" * 40)


def _lock(digit: str) -> Lock:
    return Lock(
        version="1.19",
        pipecat_version="1.19.0",
        docs_repo=_SOURCES.docs_repo,
        docs_path=_SOURCES.docs_path,
        docs=Source("production", digit * 40),
        repos={_PIPECAT: Source("v1.19.0", "a" * 40), _EXAMPLES: Source("main", digit * 40)},
    )


class _Resolver(Resolver):
    """The real rules about releases, without Git: the commits only say until when."""

    def __init__(self, tags: list[str]) -> None:
        self._tags = [_release(tag) for tag in tags]
        self._clones = {}
        self.until: list[datetime | None] = []

    def releases(self) -> list[Release]:
        return self._tags

    def _resolve(
        self,
        version: str,
        releases: list[Release],
        as_of: datetime | None,
        docs_commit: str | None,
    ) -> Resolved:
        known = [r for r in releases if as_of is None or _TAGS[str(r.version)] < as_of]
        ended = ended_by(version, known)
        later = [_TAGS[str(r.version)] for r in known if r.minor > version_order(version)]
        self.until.append(min(later, default=as_of))
        return Resolved(_lock("c"), ended)

    def clone(self, slug: str) -> Path:
        return Path("/nowhere")  # only opened for an excluded tag


_ORIGINS: dict[str, dict[str, Any]] = {
    "file": {"given": _lock("f")},
    "plain": {},
    "early": {"as_of": _TAGS["1.20.0"] - timedelta(days=1)},
    "late": {"as_of": _TAGS["1.20.0"] + timedelta(days=9)},
    "docs": {"docs_commit": "d" * 40},
}
_STATES = ["unknown", "active", "active live", "frozen", "frozen live", "frozen by nobody"]
_SUCCESSORS = {
    "none": ["1.19.0"],
    "there": ["1.19.0", "1.20.0"],
    "another": ["1.19.0", "1.20.1"],
    "major first": ["1.19.0", "1.20.0", "2.0.0"],
}


def _row(state: str, lock: Lock) -> VersionRow | None:
    if state == "unknown":
        return None
    frozen = state.startswith("frozen")
    live = LockedBuild("b", lock.to_json(), lock.digest, "{}", _NOW, True)
    return VersionRow(
        name="1.19",
        pipecat_version="1.19.0",
        commits_ahead=0,
        state="frozen" if frozen else "active",
        frozen_at=_NOW if frozen else None,
        superseded_by="1.20.0" if frozen and "nobody" not in state else None,
        hold=False,
        checked_at=None,
        live=live if "live" in state else None,
        previous=None,
    )


def _choose(origin: str, state: str, tags: list[str], lock: Lock | None = None) -> Any:
    resolver = _Resolver(tags)
    options: dict[str, Any] = dict(_ORIGINS[origin])
    if lock is not None and "given" in options:
        options["given"] = lock
    chosen = choose_lock(
        "1.19",
        _row(state, lock or _lock("5")),
        resolver,
        _SOURCES,
        SourceConfig(),
        **options,
    )
    return chosen, resolver.until


@pytest.mark.parametrize(
    "origin, state, successor", itertools.product(_ORIGINS, _STATES, _SUCCESSORS)
)
def test_every_origin_and_state(origin: str, state: str, successor: str) -> None:
    """No case is impossible here. A frozen version without a recorded release is one that only
    someone who edits the table can make."""
    tags = _SUCCESSORS[successor]
    frozen, live = state.startswith("frozen"), "live" in state
    ended = {"none": None, "another": "1.20.1"}.get(successor, "1.20.0")
    if origin == "file":
        expected = "f"
    elif origin == "plain" and live and (frozen or ended):
        expected = "5"
    else:
        expected = "c"
    if expected == "c" and frozen and ("1.20.0" not in tags or "nobody" in state):
        with pytest.raises(ResolveError, match="1.19 was frozen by"):
            _choose(origin, state, tags)
        return
    chosen, until = _choose(origin, state, tags)
    assert chosen.lock == _lock(expected)
    seen = ended
    if origin == "early":  # the day before 1.20.0
        seen = "2.0.0" if "2.0.0" in tags else None
    assert chosen.superseded_by == (None if frozen else seen)
    # Today's branches are followed only by a version that goes on.
    newest = until == [None]
    assert chosen.compared == (newest and origin == "plain")
    if newest:
        assert not frozen and ended is None
    if frozen and until:
        assert until[0] is not None and until[0] <= _TAGS["1.20.0"]


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("by", ["1.19.0", "1.20.0", "2.0.0", "1.20.1"])
@pytest.mark.parametrize("tags", [*_SUCCESSORS.values(), ["1.19.0", "2.0.0"]])
def test_the_release_that_froze_it(tags: list[str], by: str, live: bool) -> None:
    """Any later release may have done it, as long as GitHub still lists it."""
    row = _row("frozen live" if live else "frozen", _lock("5"))
    assert row is not None
    row, resolver = replace(row, superseded_by=by), _Resolver(tags)

    def choose(**options: Any) -> Any:
        return choose_lock("1.19", row, resolver, _SOURCES, SourceConfig(), **options)

    if live:
        assert choose().lock == _lock("5")
    for options in ({"docs_commit": "d" * 40}, *([] if live else [{}])):
        if by in tags and by != "1.19.0":
            assert choose(**options).superseded_by is None  # the row keeps what it says
            assert resolver.until[-1] == min(_TAGS[tag] for tag in tags if tag != "1.19.0")
        else:
            with pytest.raises(ResolveError, match="1.19 was frozen by"):
                choose(**options)


@pytest.mark.parametrize("state", _STATES)
@pytest.mark.parametrize(
    "version, pipecat, ref, digit, listed",
    [
        ("1.19", "1.19.0", "v1.19.0", "a", True),
        ("1.19", "1.19.0", "v1.19.0", "b", False),
        ("1.19", "1.19.0", "main", "a", False),
        ("1.19", "1.19.7", "v1.19.7", "a", False),
        ("1.91", "1.91.0", "v1.91.0", "a", False),
        ("1.20", "1.20.0rc1", "v1.20.0rc1", "a", False),
        ("head", "1.19.0", "main", "b", True),  # between two releases
    ],
)
def test_a_lock_from_a_file_names_a_release(
    state: str, version: str, pipecat: str, ref: str, digit: str, listed: bool
) -> None:
    lock = _lock("f")
    framework = Source(ref, digit * 40)
    lock = replace(
        lock, version=version, pipecat_version=pipecat, repos=lock.repos | {_PIPECAT: framework}
    )
    resolver = _Resolver(_SUCCESSORS["there"])
    row = _row(state, _lock("5"))

    def choose() -> Any:
        return choose_lock(version, row, resolver, _SOURCES, SourceConfig(), given=lock)

    if listed:
        assert choose().lock == lock
    else:
        with pytest.raises(LockError, match=f"no tag {ref} of the commit"):
            choose()


@pytest.mark.parametrize("state", ["active live", "frozen live"])
@pytest.mark.parametrize("origin", ["file", "plain"])
@pytest.mark.parametrize("wrong", ["repo", "docs repo", "docs path", "no pipecat"])
def test_a_lock_that_names_something_else(origin: str, state: str, wrong: str) -> None:
    """A lock that was just resolved cannot: it is made from the hosted sources."""
    lock = _lock("5")
    private = {"someone/private": Source("main", "5" * 40)}
    lock = {
        "repo": replace(lock, repos=lock.repos | private),
        "docs repo": replace(lock, docs_repo="someone/private"),
        "docs path": replace(lock, docs_path="private.txt"),
        "no pipecat": replace(lock, repos={_EXAMPLES: lock.repos[_EXAMPLES]}),
    }[wrong]
    with pytest.raises(LockError) as caught:
        _choose(origin, state, _SUCCESSORS["there"], lock)
    assert ("no longer hosted" in str(caught.value)) == (origin == "plain")


@pytest.mark.parametrize("upper", [False, True])
@pytest.mark.parametrize("slug", [_SOURCES.docs_repo, _EXAMPLES])
@pytest.mark.parametrize("by", ["repo", "commit", "other commit"])
@pytest.mark.parametrize(
    "origin, state, digit",
    [("file", "unknown", "f"), ("plain", "frozen live", "5"), ("plain", "active", "c")],
)
def test_an_excluded_source(
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    state: str,
    digit: str,
    by: str,
    slug: str,
    upper: bool,
) -> None:
    named = slug.upper() if upper else slug
    if by == "repo":
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", named)
    else:
        commit = (digit if by == "commit" else "0") * 8
        # Another spelling beside it must not hide it.
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REFS", f"{named}@{commit},{slug}@1234567")
    successor = _SUCCESSORS["none" if state == "active" else "there"]
    if by == "other commit":
        _choose(origin, state, successor)
        return
    with pytest.raises(LockError, match="excludes a source") as caught:
        _choose(origin, state, successor)
    assert slug in str(caught.value)
