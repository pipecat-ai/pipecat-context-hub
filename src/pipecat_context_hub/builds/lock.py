"""The lock of a versioned build: one commit for the docs and for every repo.

Pure data. With a lock, its index can be made again from Git.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Final

from packaging.version import InvalidVersion

from pipecat_context_hub.shared.repo_slug import is_valid_repo_slug
from pipecat_context_hub.shared.terminal import shown
from pipecat_context_hub.shared.versioning import (
    HEAD_SENTINEL,
    is_version_name,
    parse_release_version,
)

SCHEMA: Final = 1

_COMMIT = re.compile(r"[0-9a-f]{40}")
#: A branch or tag as it is stored. It is shown to people; no command takes it from a lock.
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+-]{0,199}")
_DOCS_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class LockError(ValueError):
    """A text that is not a lock."""


def version_name(pipecat_version: str) -> str:
    """``1.19`` for ``1.19.2``."""
    version = parse_release_version(pipecat_version)
    return f"{version.major}.{version.minor}"


@dataclass(frozen=True)
class Source:
    """What a repo is built from: *commit*, which *ref* was when the lock was made."""

    ref: str
    commit: str

    def __post_init__(self) -> None:
        _require(_REF.fullmatch(self.ref), "a ref", self.ref)
        _require(_COMMIT.fullmatch(self.commit), "a full commit", self.commit)


@dataclass(frozen=True)
class Lock:
    """Everything that decides which records a build has, apart from the hub's own version."""

    version: str
    #: The release that the framework commit is. For ``head``, the last one before it.
    pipecat_version: str
    docs_repo: str
    docs_path: str
    docs: Source
    repos: dict[str, Source]

    def __post_init__(self) -> None:
        _require(is_version_name(self.version), "a version", self.version)
        try:
            name = version_name(self.pipecat_version)
        except InvalidVersion:
            name = ""
        fits = name and self.version in (HEAD_SENTINEL, name)
        _require(fits, f"a Pipecat version of {self.version}", self.pipecat_version)
        for slug in (self.docs_repo, *self.repos):
            _require(is_valid_repo_slug(slug), "a repo", slug)
        _require(_DOCS_PATH.fullmatch(self.docs_path), "a file name", self.docs_path)

    def _content(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "pipecat_version": self.pipecat_version,
            "sources": {
                "docs": {
                    "repo": self.docs_repo,
                    "path": self.docs_path,
                    "ref": self.docs.ref,
                    "commit": self.docs.commit,
                },
                "repos": {
                    slug: {"ref": source.ref, "commit": source.commit}
                    for slug, source in sorted(self.repos.items())
                },
            },
        }

    @property
    def digest(self) -> str:
        """Equal for two locks exactly if they name the same content."""
        text = json.dumps(self._content(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()

    def to_json(self) -> str:
        return json.dumps({"schema": SCHEMA, **self._content()}, indent=2)

    @classmethod
    def from_json(cls, text: str) -> Lock:
        """Read a lock. Anything missing, unknown or repeated in it is a :class:`LockError`."""
        try:
            data = json.loads(text, object_pairs_hook=_unrepeated)
        except RecursionError as exc:
            raise LockError("The lock is nested too deeply") from exc
        except json.JSONDecodeError as exc:
            raise LockError(f"The lock is not JSON: {exc}") from exc
        top = _fields(data, "the lock", "schema", "version", "pipecat_version", "sources")
        if type(top["schema"]) is not int or top["schema"] != SCHEMA:
            raise LockError(f"This hub reads locks of schema {SCHEMA}, not {top['schema']!r}")
        sources = _fields(top["sources"], "`sources`", "docs", "repos")
        docs = _fields(sources["docs"], "`docs`", "repo", "path", "ref", "commit")
        if not isinstance(sources["repos"], dict):
            raise LockError("`repos` of the lock is not an object")
        return cls(
            version=_string(top["version"]),
            pipecat_version=_string(top["pipecat_version"]),
            docs_repo=_string(docs["repo"]),
            docs_path=_string(docs["path"]),
            docs=Source(_string(docs["ref"]), _string(docs["commit"])),
            repos={
                slug: Source(*map(_string, _fields(entry, f"`{slug}`", "ref", "commit").values()))
                for slug, entry in sources["repos"].items()
            },
        )


def _require(valid: object, what: str, value: str) -> None:
    if not valid:
        raise LockError(f"The lock needs {what}, not {shown(value)!r}")


def _unrepeated(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise LockError("The lock has a key twice")
    return found


def _fields(value: object, what: str, *names: str) -> dict[str, Any]:
    """The fields of *value* in the order of *names*, which are exactly those it must have."""
    if not isinstance(value, dict) or value.keys() != set(names):
        raise LockError(f"{shown(what)} of the lock must be an object with {', '.join(names)}")
    return {name: value[name] for name in names}


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise LockError(f"The lock has {value!r} where it needs a string")
    return value
