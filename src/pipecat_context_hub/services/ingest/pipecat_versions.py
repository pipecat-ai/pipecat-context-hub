"""Which Pipecat version the code of a repo is for: the one rule of both ingesters.

``refresh`` uses ``describe_framework_checkout`` too, to say which release it indexed.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from pathlib import Path

from git import Repo as GitRepo
from git.exc import GitCommandError
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from pipecat_context_hub.services.ingest.ingest_filters import is_plain_file
from pipecat_context_hub.shared.versioning import exact_release_version

logger = logging.getLogger(__name__)


def _pipecat_pin(dependencies: Iterable[object]) -> str | None:
    """The version constraint of the ``pipecat-ai`` requirement among *dependencies*.

    One with an environment marker is left out. It holds for some environments only, and
    the index does not know which one the reader has.
    """
    for dependency in dependencies:
        try:
            requirement = Requirement(dependency)  # type: ignore[arg-type]
        except (InvalidRequirement, TypeError):
            continue
        if canonicalize_name(requirement.name) == "pipecat-ai" and requirement.marker is None:
            return str(requirement.specifier) or None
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
                return str(version)
    except Exception:
        return None
    return None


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
    example_dir: Path, repo_root: Path, *, client_js: bool = True
) -> str | None:
    """Walk upward from example_dir looking for pipecat-ai dependency.

    Checks pyproject.toml, requirements.txt, and package.json at each level.
    package.json names ``@pipecat-ai/client-js``, whose versions are not those of
    ``pipecat-ai``: ``client_js=False`` leaves it out.
    Returns the version constraint string or None. Raises ``OSError`` if one of
    them cannot be read.
    """
    resolved_root = repo_root.resolve()
    current = example_dir
    while current != repo_root.parent:
        pyproject = current / "pyproject.toml"
        if is_plain_file(pyproject) and _is_safe_file(pyproject, resolved_root):
            version = _parse_pipecat_version_from_pyproject(pyproject)
            if version is not None:
                return version
        reqs = current / "requirements.txt"
        if is_plain_file(reqs) and _is_safe_file(reqs, resolved_root):
            version = _parse_pipecat_version_from_requirements(reqs)
            if version is not None:
                return version
        pkg_json = current / "package.json"
        if client_js and is_plain_file(pkg_json) and _is_safe_file(pkg_json, resolved_root):
            version = _parse_pipecat_version_from_package_json(pkg_json)
            if version is not None:
                return version
        current = current.parent
    return None


def describe_framework_checkout(
    repo_path: Path, commit: str = "HEAD"
) -> tuple[str | None, int | None]:
    """Describe *commit* as (nearest release tag, commits ahead of that tag).

    A ``head`` refresh tracks the default branch, where the nearest tag is a
    floor rather than an identity — a checkout eighty commits past ``v1.5.0``
    still describes as ``v1.5.0``. Anything comparing the index against a
    project's installed pipecat needs the distance to tell "this index *is*
    1.5.0" from "this index is somewhere after 1.5.0".

    Returns ``(None, None)`` when the version cannot be determined — no reachable
    tags, an unreadable repository, or output this cannot parse. Callers stamp
    provenance from this, so a wrong answer is worse than no answer; the reason
    is logged rather than raised.
    """
    try:
        repo = GitRepo(str(repo_path))
        described = str(repo.git.describe("--tags", "--long", commit)).strip()
    except GitCommandError:
        # The ordinary case: a tag-less clone. `git describe` exits non-zero
        # with "no names found", which is expected often enough not to log.
        return None, None
    except Exception as exc:
        # A broken git install or an unreadable checkout is not the routine
        # no-tags case — surface it at warning so it doesn't look identical
        # to "no tags" and go unnoticed at default log verbosity.
        logger.warning("Unexpected error describing checkout at %s: %s", repo_path, exc)
        return None, None
    # --long always renders as <tag>-<commits>-g<sha>. Splitting from the right
    # keeps tags that themselves contain hyphens (e.g. v1.0.0-rc1) intact.
    try:
        tag, commits_ahead_str, _sha = described.rsplit("-", 2)
        commits_ahead = int(commits_ahead_str)
    except ValueError:
        logger.debug("Unexpected `git describe --long` output: %r", described)
        return None, None
    exact_version = exact_release_version(tag)
    if exact_version is None:
        logger.debug("Nearest tag %r does not parse as a release; not stamping provenance", tag)
        return None, None
    return exact_version, commits_ahead


def _get_framework_version(repo_path: Path) -> str | None:
    """Get pipecat version from git tag (setuptools_scm repos).

    The nearest tag only — see :func:`describe_framework_checkout` when the
    distance from that tag matters too.
    """
    tag, _commits_ahead = describe_framework_checkout(repo_path)
    return tag  # "v0.0.108" → "0.0.108"


# Framework repo slug — examples in this repo derive version from git tag.
_FRAMEWORK_REPO = "pipecat-ai/pipecat"


class PipecatVersions:
    """Which Pipecat version the chunks of a repo are for: the one rule of both ingesters.

    All of the framework repo is for the release that ``refresh`` checked out,
    *framework_checkout_version*. If that is None, git describes the checkout. Its nearest
    tag is then only a floor, which will do for an example. *api_source* has none past
    that tag, because it holds APIs that no release has.

    Any other repo is for the version that its nearest dependency file asks for. An
    example without a Python one can take that of ``@pipecat-ai/client-js``.

    A file that cannot be read is added to *errors*, once.
    """

    def __init__(
        self,
        repo_slug: str,
        repo_path: Path,
        errors: list[str],
        *,
        framework_checkout_version: str | None,
        api_source: bool,
    ) -> None:
        self._repo_slug = repo_slug
        self._repo_path = repo_path
        self._errors = errors
        self._api_source = api_source
        self._by_directory: dict[Path, str | None] = {}
        self._is_framework = repo_slug == _FRAMEWORK_REPO
        self._framework_version: str | None = None
        if not self._is_framework:
            return
        if framework_checkout_version is not None:
            self._framework_version = framework_checkout_version.strip()
        elif api_source:
            tag, commits_ahead = describe_framework_checkout(repo_path)
            self._framework_version = tag if commits_ahead == 0 else None
        else:
            self._framework_version = _get_framework_version(repo_path)

    def of(self, directory: Path) -> str | None:
        """The version that the files directly in *directory* are for."""
        if self._is_framework:
            return self._framework_version
        if directory not in self._by_directory:
            self._by_directory[directory] = self._declared(directory)
        return self._by_directory[directory]

    def _declared(self, directory: Path) -> str | None:
        try:
            return _extract_pipecat_version(
                directory, self._repo_path, client_js=not self._api_source
            )
        except OSError as exc:
            error = f"Error reading the Pipecat version of {self._repo_slug}: {exc}"
            if error not in self._errors:  # a file further up is read for each directory
                self._errors.append(error)
            return None
