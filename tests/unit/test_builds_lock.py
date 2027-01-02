"""The lock of a versioned build, the hosted sources and the release tags: no network, no database."""

from __future__ import annotations

import json
from typing import Any

import pytest
from packaging.version import Version

from pipecat_context_hub.builds.checks import Check, Report, ReportError
from pipecat_context_hub.builds.lock import Lock, LockError, Source
from pipecat_context_hub.builds.resolve import Release, final_releases, successor_of
from pipecat_context_hub.builds.sources import load_hosted_sources, require_hosted
from pipecat_context_hub.shared.config import SourceConfig
from pipecat_context_hub.shared.versioning import is_version_name, version_name, version_order

_A, _B = "a" * 40, "b" * 40


def _lock(**changes: Any) -> Lock:
    fields: dict[str, Any] = {
        "version": "1.19",
        "pipecat_version": "1.19.0",
        "docs_repo": "pipecat-ai/docs",
        "docs_path": "llms-full.txt",
        "docs": Source("next/pipecat", _A),
        "repos": {"o/b": Source("main", _A), "o/a": Source("v1.19.0", _B)},
    }
    return Lock(**(fields | changes))


def test_a_lock_survives_its_text() -> None:
    lock = _lock()
    again = Lock.from_json(lock.to_json())
    assert again == lock and again.digest == lock.digest
    reordered = _lock(repos=dict(reversed(lock.repos.items())))
    assert reordered.digest == lock.digest and reordered.to_json() == lock.to_json()


def test_every_part_of_the_content_changes_the_digest() -> None:
    different = [
        _lock(),
        _lock(version="head"),
        _lock(pipecat_version="1.19.1"),
        _lock(docs_repo="o/docs"),
        _lock(docs_path="other.txt"),
        _lock(docs=Source("main", _A)),
        _lock(docs=Source("next/pipecat", _B)),
        _lock(repos={"o/b": Source("main", _A)}),
        _lock(repos={"o/b": Source("main", _B), "o/a": Source("v1.19.0", _B)}),
    ]
    assert len({lock.digest for lock in different}) == len(different)


def _changed(path: str, value: object) -> str:
    data = json.loads(_lock().to_json())
    *parents, last = path.split(".")
    place = data
    for key in parents:
        place = place[key]
    place[last] = value
    return json.dumps(data)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "[" * 100_000,
        '{"schema": 1, "schema": 1}',
        '{"schema": ' + "1" * 5000 + "}",
        _changed("schema", 2),
        _changed("schema", True),
        _changed("extra", 1),
        _changed("version", "latest"),
        _changed("version", "1.18"),
        _changed("version", "local"),
        _changed("pipecat_version", "1.19.0; x"),
        _changed("pipecat_version", 1.19),
        _changed("sources.docs.commit", "abc1234"),
        _changed("sources.docs.commit", _A.upper()),
        _changed("sources.docs.ref", "--upload-pack=x"),
        _changed("sources.docs.path", "../../etc/passwd"),
        _changed("sources.docs.repo", "https://example.com/x"),
        _changed("sources.repos", []),
        _changed("sources.repos", {"../x": {"ref": "main", "commit": _A}}),
        _changed("sources.repos", {"o/a": {"ref": "main\n", "commit": _A}}),
        _changed("sources.repos", {"o/a": {"commit": _A}}),
    ],
)
def test_what_is_not_a_lock_is_refused(text: str) -> None:
    with pytest.raises(LockError):
        Lock.from_json(text)


def test_version_names() -> None:
    assert all(map(is_version_name, ("1.19", "0.9", "10.0", "head")))
    bad = (
        "1",
        "1.19.0",
        "01.2",
        "1.٣",
        "latest",
        "local",
        "main",
        "1.19\n",
        "",
        "-1.2",
        "1.9999999",
    )
    assert not any(map(is_version_name, bad))


def test_the_name_and_order_of_a_version() -> None:
    names = ["0.9", "1.9", "1.10", "2.0", "10.0"]
    for name in names:
        release = Version(f"{name}.3")
        assert version_name(release) == name
        assert Release(release, f"v{name}.3", _A).minor == version_order(name)
    assert sorted(["head", *reversed(names)], key=version_order) == [*names, "head"]


_PIPECAT = "pipecat-ai/pipecat"


@pytest.mark.parametrize(
    "changes, named",
    [
        ({}, None),
        ({"repos": {_PIPECAT: Source("v1.19.0", _A)}}, None),
        ({"docs_repo": "someone/docs"}, "someone/docs"),
        ({"docs_path": "private.txt"}, "private.txt"),
        ({"repos": {_PIPECAT: Source("v1.19.0", _A), "someone/x": Source("a", _A)}}, "someone/x"),
        ({"repos": {}}, _PIPECAT),
        ({"repos": {"pipecat-ai/pipecat-examples": Source("main", _A)}}, _PIPECAT),
    ],
)
def test_a_given_lock_names_only_hosted_sources(changes: dict[str, Any], named: str | None) -> None:
    hosted = load_hosted_sources()
    lock = _lock(**({"repos": {slug: Source("main", _A) for slug in hosted.repos}} | changes))
    if named is None:
        require_hosted(lock, hosted)
        return
    with pytest.raises(LockError, match=named):
        require_hosted(lock, hosted)


_TAGS = f"""
{_A}\trefs/tags/v1.9.0
{_A}\trefs/tags/v1.10.0
{_B}\trefs/tags/v1.10.0^{{}}
{_A}\trefs/tags/v1.10.1
{_A}\trefs/tags/v1.11.0rc1
{_A}\trefs/tags/v1.11.0.dev3
{_A}\trefs/tags/v2.0.0+build
{_A}\trefs/tags/some-tag
{_A}\trefs/tags/v2.0.0
warning: something else
"""


def test_final_releases() -> None:
    found = final_releases(_TAGS)
    assert [release.tag for release in found] == ["v1.9.0", "v1.10.0", "v1.10.1", "v2.0.0"]
    assert found[1].commit == _B  # of an annotated tag, what it points to

    def after(major: int, minor: int) -> str | None:
        successor = successor_of((major, minor), found)
        return None if successor is None else successor.tag

    assert after(1, 9) == "v1.10.0"  # not the patch, which came later
    assert after(1, 10) == "v2.0.0"
    assert after(2, 0) is None
    assert successor_of(version_order("head"), found) is None


def test_the_hosted_sources() -> None:
    hosted = load_hosted_sources()
    assert set(SourceConfig().repos) <= set(hosted.repos)
    assert len(hosted.repos) == 16
    assert {"docs", "api", "examples"} == {search.tool for search in hosted.searches}


_REPORT = Report(
    hub_version="0.12.0",
    built_at="2027-01-01T00:00:00+00:00",
    seconds=1.5,
    embedding_model="m",
    embedding_revision=None,
    total=3,
    counts_by_type={"doc": 3},
    counts_by_repo={"o/a": 3},
    left_out=["o/b"],
    checks=[Check("size", True, "ok")],
    record_digest=_A,
)


def test_a_report_survives_its_text() -> None:
    assert Report.from_json(_REPORT.to_json()) == _REPORT


@pytest.mark.parametrize(
    "change",
    [
        {"schema": 2},
        {"schema": True},
        {"schema": None},
        {"extra": 1},
        {"total": "3"},
        {"total": True},
        {"built_at": "today"},
        {"built_at": 5},
        {"checks": None},
        {"checks": [{"name": "size"}]},
    ],
)
def test_a_report_of_another_hub(change: dict[str, Any]) -> None:
    with pytest.raises(ReportError):
        Report.from_json(json.dumps(json.loads(_REPORT.to_json()) | change))


@pytest.mark.parametrize("field", [*json.loads(_REPORT.to_json())])
def test_a_report_without_a_field(field: str) -> None:
    data = json.loads(_REPORT.to_json())
    del data[field]
    with pytest.raises(ReportError):
        Report.from_json(json.dumps(data))


@pytest.mark.parametrize("text", ["", "[]", "1", "null", "{}", "[" * 100_000])
def test_what_is_no_report(text: str) -> None:
    with pytest.raises(ReportError):
        Report.from_json(text)
