"""Which Pipecat version the code of a repo is for: the one rule of both ingesters.

``refresh`` uses ``describe_framework_checkout`` too, to say which release it indexed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from git import Repo as GitRepo
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from pipecat_context_hub.services.ingest.ingest_filters import Unlisted, is_plain_file
from pipecat_context_hub.shared.versioning import exact_release_version

logger = logging.getLogger(__name__)


# Far more than a version constraint needs, and little enough that each number in it can be
# converted: Python refuses one of more than 4,300 digits.
_PIN_RE = re.compile(r"[ -~]{1,200}")


def _usable(pin: object) -> str | None:
    """*pin* if the index can hold it and the scorer can read it, else None."""
    return pin if isinstance(pin, str) and _PIN_RE.fullmatch(pin) else None


def _pipecat_pin(dependencies: Iterable[object]) -> str | None:
    """The version constraint of the ``pipecat-ai`` requirement among *dependencies*.

    One with an environment marker is left out. It holds for some environments only, and
    the index does not know which one the reader has.
    """
    for dependency in dependencies:
        requirement: Requirement | None
        try:
            requirement = Requirement(dependency)  # type: ignore[arg-type]
        except Exception:  # not only `InvalidRequirement`: brackets can nest too deep
            requirement = None
        if (
            requirement is not None
            and canonicalize_name(requirement.name) == "pipecat-ai"
            and requirement.marker is None
        ):
            return _usable(str(requirement.specifier))
    return None


# The three parsers below raise ``OSError`` if the file cannot be read: a retry can
# help. One that is malformed has no version, because a retry finds the same.
def _parse_pipecat_version_from_pyproject(path: Path) -> str | None:
    """Extract pipecat-ai version constraint from pyproject.toml."""
    import tomllib

    raw = path.read_bytes()
    try:
        deps = list(tomllib.loads(raw.decode("utf-8")).get("project", {}).get("dependencies", []))
    except Exception:
        return None
    return _pipecat_pin(deps)


def _parse_pipecat_version_from_requirements(path: Path) -> str | None:
    """Extract pipecat-ai version constraint from requirements.txt."""
    lines = map(str.strip, path.read_text(encoding="utf-8", errors="replace").splitlines())
    return _pipecat_pin(line for line in lines if line and not line.startswith(("#", "-")))


def _parse_pipecat_version_from_package_json(path: Path) -> str | None:
    """Extract @pipecat-ai/client-js version from package.json."""
    import json as _json

    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        data = _json.loads(text)
        for section in ("dependencies", "devDependencies"):
            version = data.get(section, {}).get("@pipecat-ai/client-js")
            if version:
                return _usable(version)
    except Exception:
        return None
    return None


# The files that say which version of a package a directory needs, the first one first.
_DependencyFiles = tuple[tuple[str, Callable[[Path], str | None]], ...]
_PIPECAT_AI: _DependencyFiles = (
    ("pyproject.toml", _parse_pipecat_version_from_pyproject),
    ("requirements.txt", _parse_pipecat_version_from_requirements),
)
_CLIENT_JS: _DependencyFiles = (("package.json", _parse_pipecat_version_from_package_json),)


def _is_safe_file(path: Path, repo_root_resolved: Path) -> bool:
    """Check that a file is not a symlink and resolves within the repo root."""
    if path.is_symlink():
        return False
    try:
        path.resolve().relative_to(repo_root_resolved)
        return True
    except ValueError:
        return False


def _extract_pipecat_version(
    directory: Path,
    repo_root: Path,
    files: _DependencyFiles = _PIPECAT_AI,
    unlisted: Unlisted | None = None,
) -> str | None:
    """The version constraint in the nearest of *files*, from *directory* up to *repo_root*.

    Returns None if there is none. See ``list_dir`` for *unlisted*.
    """
    resolved_root = repo_root.resolve()
    current = directory
    while current != repo_root.parent:
        for name, parse in files:
            path = current / name
            if is_plain_file(path) and _is_safe_file(path, resolved_root):
                try:
                    version = parse(path)
                except OSError as exc:
                    if unlisted is None:
                        raise
                    unlisted[path] = exc
                    continue
                if version is not None:
                    return version
        current = current.parent
    return None


class FrameworkVersion(NamedTuple):
    """The release that a commit of the framework is, or is *commits_ahead* commits past.

    Both are None if no release is known. That is an answer too: where a
    ``FrameworkVersion`` is optional, None means that nobody has asked yet.
    """

    version: str | None = None
    commits_ahead: int | None = None


def describe_framework_checkout(
    repo_path: Path,
    commit: str = "HEAD",
    version: str | None = None,
    *,
    before: datetime | None = None,
) -> FrameworkVersion:
    """Find the release tag that is nearest to *commit*, among those that it contains.

    A ``head`` refresh tracks the default branch, where that tag is a floor rather than an
    identity — a checkout eighty commits past ``v1.5.0`` still describes as ``v1.5.0``.
    Anything comparing the index against a project's installed pipecat needs the distance to
    tell "this index *is* 1.5.0" from "this index is somewhere after 1.5.0".

    A tag that names no release does not count. Of several releases on one commit, the
    highest does, so a final release and not its release candidate. With *version*, only the
    tags of that release count, and with *before*, only those made before that time.

    If git fails, no release is known: callers stamp provenance from this, so a wrong answer
    is worse than none. The reason is logged rather than raised.
    """
    try:
        git = GitRepo(str(repo_path)).git
        tags = git.for_each_ref(
            "refs/tags",
            merged=commit,
            format="%(refname:strip=2) %(creatordate:unix) %(objectname) %(*objectname)",
        )
        # `git describe` stops at the nearest tag of any name, and prefers an annotated one
        # on the same commit. So it gets to see one tag for each released commit.
        releases: dict[str, tuple[Version, str]] = {}
        for line in tags.splitlines():
            name, made, *objects = line.split()  # an annotated tag's last one is its commit
            if before is not None and int(made) >= before.timestamp():
                continue
            found = exact_release_version(name)
            if found is not None and version in (None, found):
                release = (Version(found), name)
                releases[objects[-1]] = max(release, releases.get(objects[-1], release))
        if not releases:
            return FrameworkVersion()
        described = git.describe(
            "--tags", "--long", *(f"--match={name}" for _, name in releases.values()), commit
        )
        # --long always renders as <tag>-<commits>-g<sha>. Splitting from the right
        # keeps tags that themselves contain hyphens (e.g. v1.0.0-rc1) intact.
        tag, commits_ahead, _sha = described.strip().rsplit("-", 2)
        return FrameworkVersion(exact_release_version(tag), int(commits_ahead))
    except Exception as exc:
        logger.warning("Unexpected error describing checkout at %s: %s", repo_path, exc)
        return FrameworkVersion()


def framework_release(
    repo_path: Path, commit: str, tag: str | None, last: str | None = None
) -> FrameworkVersion:
    """The release that *commit* of the framework is, or is past.

    *tag*, from which the commit was resolved, counts if it names a release: the commit can
    have the tag of another one too. A default-branch checkout has no tag, and git accepts
    tags that name no release; the nearest release tag is then only a floor. *last* is that
    release where it was decided before, so that a tag added since then changes nothing.
    """
    exact = exact_release_version(tag)
    return (
        FrameworkVersion(exact, 0)
        if exact is not None
        else describe_framework_checkout(repo_path, commit, last)
    )


# Framework repo slug — examples in this repo derive version from git tag.
_FRAMEWORK_REPO = "pipecat-ai/pipecat"


class PipecatVersions:
    """Which Pipecat version the chunks of a repo are for: the one rule of both ingesters.

    All of the framework repo is for the version that ``refresh`` decided on,
    *framework_version*. If that is None, nobody did, and git describes the checkout. Past a
    release, an example is for that release. *api_source* is for none then, because it holds
    APIs that no release has.

    A file of any other repo is for the version that the nearest dependency file asks for,
    from its directory up. If there is none, one of an example is for the version of
    ``@pipecat-ai/client-js`` that the example asks for.

    A file that cannot be read is added to *unlisted*.
    """

    def __init__(
        self,
        repo_slug: str,
        repo_path: Path,
        unlisted: Unlisted,
        *,
        framework_version: FrameworkVersion | None,
        api_source: bool,
    ) -> None:
        self._repo_path = repo_path
        self._unlisted = unlisted
        self._declared: dict[tuple[Path, _DependencyFiles], str | None] = {}
        self._is_framework = repo_slug == _FRAMEWORK_REPO
        self._framework_version: str | None = None
        if not self._is_framework:
            return
        if framework_version is None:
            framework_version = describe_framework_checkout(repo_path)
        if framework_version.commits_ahead == 0 or not api_source:
            self._framework_version = framework_version.version

    def of(self, directory: Path, example: Path | None = None) -> str | None:
        """The version that the files directly in *directory* are for, in *example* if given."""
        if self._is_framework:
            return self._framework_version
        version = self._nearest(directory, _PIPECAT_AI)
        if version is None and example is not None:
            version = self._nearest(example, _CLIENT_JS)
        return version

    def _nearest(self, directory: Path, files: _DependencyFiles) -> str | None:
        key = (directory, files)
        if key not in self._declared:
            self._declared[key] = _extract_pipecat_version(
                directory, self._repo_path, files, self._unlisted
            )
        return self._declared[key]
