"""GitHub repository ingester for the Pipecat Context Hub.

Clones/fetches pipecat-ai repos, discovers example directories, chunks code
files, and produces ChunkedRecord objects via an IndexWriter.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import stat
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from git import Repo as GitRepo
from git import TagReference
from git.exc import BadObject, GitCommandError, InvalidGitRepositoryError, NoSuchPathError
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from pipecat_context_hub.services.ingest.ingest_filters import (
    Unlisted,
    hash_source,
    is_plain_dir,
    is_plain_file,
    is_storybook_file,
    list_dir,
    unlisted_errors,
    walk,
)
from pipecat_context_hub.shared.config import HubConfig
from pipecat_context_hub.shared.interfaces import FatalIndexError
from pipecat_context_hub.shared.repo_access import clone_failure_message
from pipecat_context_hub.shared.repo_slug import is_valid_repo_slug
from pipecat_context_hub.shared.terminal import shown
from pipecat_context_hub.shared.types import ChunkedRecord, IngestResult, TaxonomyEntry
from pipecat_context_hub.shared.versioning import (
    LATEST_SENTINEL,
    exact_release_version,
    is_head_sentinel,
    is_latest_sentinel,
    parse_release_version,
)

if TYPE_CHECKING:
    from pipecat_context_hub.shared.interfaces import IndexWriter

logger = logging.getLogger(__name__)

# File extensions we consider "code" for ingestion.
_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
    }
)

# Directories to skip during traversal.
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".egg-info",
    }
)

# Max file size (bytes) we'll attempt to chunk.
_MAX_FILE_BYTES: int = 512_000  # 500 KB

# File extension → language name for metadata.
_EXTENSION_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".ts": "typescript",
    ".jsx": "javascript",
    ".tsx": "typescript",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".swift": "swift",
    ".kt": "kotlin",
    ".cpp": "cpp",
    ".h": "cpp",
    ".hpp": "cpp",
}


# ---------------------------------------------------------------------------
# Code chunker
# ---------------------------------------------------------------------------

# Patterns that mark a logical boundary in Python code.
_BOUNDARY_RE = re.compile(
    r"^(?:def |class |async def |@)",
    re.MULTILINE,
)

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
# Tag names this tool accepts as operator input and can hand back to git
# (e.g. "v0.0.96", "0.0.96"). It also bounds `latest` candidacy, since a
# selected tag is re-resolved through this same validation — see
# `_is_latest_candidate`.
_TAG_INPUT_RE = re.compile(r"^v?[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")

_ZERO_VERSION = Version("0")


class TagNotFoundError(ValueError):
    """A requested git tag does not exist in the repo, or is malformed.

    Subclasses ``ValueError`` so the pre-existing ``except ValueError``
    callers keep working unchanged; the distinct type is what lets ``refresh``
    tell an operator's bad ``--framework-version`` (invalid input — abort with
    a non-zero exit) apart from a transient clone/fetch failure (warn, keep
    the other repos, carry on). Conflating the two is how a typo'd pin used to
    finish with exit 0 and a silently un-reindexed framework repo.
    """


class CloneResult(NamedTuple):
    """Outcome of one clone/fetch: where, at what commit, and — when a tag was
    requested — the concrete tag that commit was resolved from.

    ``resolved_tag`` is the *verified* answer: for the ``latest`` sentinel it is
    the tag ``_resolve_latest_tag`` selected and checked against origin, and for
    a literal pin it is the operator's tag. Returning it (rather than letting a
    caller re-derive it from the clone afterwards) is what makes it impossible
    for the commit and the tag naming it to come from two different resolutions.
    """

    path: Path
    commit_sha: str
    resolved_tag: str | None


def _canonical_version_tag(tags: list[str]) -> str:
    """Choose a stable spelling for aliases of one normalized version.

    Pipecat release tags conventionally use a lowercase ``v`` prefix. Prefer
    that spelling when both forms exist, then use a case-sensitive name order
    only as a deterministic tie-breaker after commit identity has been checked.
    """
    return min(tags, key=lambda tag: (0 if tag.startswith("v") else 1, tag.casefold(), tag))


def _version_sort_key(tag: str) -> tuple[int, Version, str]:
    """Order version-like tags above unparseable ones, newest last.

    The leading flag keeps junk tags (``nightly``, ``archive``) below every real
    release rather than interleaved with them by string comparison. Sorting on
    the tag name alone is wrong the moment a double-digit minor lands: ``v1.7.0``
    sorts above ``v1.10.0`` lexicographically.
    """
    try:
        return (1, parse_release_version(tag), tag)
    except InvalidVersion:
        return (0, _ZERO_VERSION, tag)


def _is_latest_candidate(name: str) -> bool:
    """A tag eligible to be selected as ``latest``.

    Two independent requirements, both necessary: it must parse as a release
    version (ordering), and it must be re-resolvable through ``_resolve_tag``
    (``_TAG_INPUT_RE``) — selecting a tag we cannot then resolve turns a filter
    into a crash. PEP 440 local-version segments (``v1.10.0+cu121``) are excluded
    by the second rule, and that exclusion is load-bearing rather than
    incidental: such a version sorts *above* the bare release it decorates, so
    without it a build-tagged ref would win ``latest`` and then be rejected by
    ``_resolve_tag``, failing every refresh.
    """
    if not _TAG_INPUT_RE.fullmatch(name):
        return False
    try:
        parse_release_version(name)
    except InvalidVersion:
        return False
    return True


def _is_valid_clone(repo_path: Path) -> bool:
    """Return True if ``repo_path`` is a valid git working tree.

    Uses GitPython to defer to git's own definition of a repository. Catches
    the failure modes seen in the wild when a prior clone was interrupted
    (missing HEAD, config, or refs/ under .git/).
    """
    if not repo_path.exists() or not (repo_path / ".git").is_dir():
        return False
    try:
        GitRepo(str(repo_path))
    except (InvalidGitRepositoryError, NoSuchPathError):
        return False
    return True


def _force_rmtree(path: Path) -> None:
    """Remove a directory tree, clearing read-only attributes first.

    Git marks loose object files read-only on every platform. POSIX's
    ``os.unlink`` can still remove a read-only file as long as the containing
    directory is writable, but Windows refuses to delete a read-only-flagged
    file outright — a plain ``shutil.rmtree`` over a real (non-bare) clone's
    ``.git/objects`` raises ``PermissionError`` there even though the caller
    owns the whole tree. Walk it first and clear the read-only bit so the
    subsequent ``rmtree`` can't hit that wall.
    """

    def _add_owner_write(target: str | Path) -> None:
        try:
            os.chmod(target, os.stat(target).st_mode | stat.S_IWRITE)
        except OSError:
            pass  # best-effort; rmtree below still raises on real failures

    _add_owner_write(path)
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            _add_owner_write(os.path.join(root, name))
    shutil.rmtree(path)


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token."""
    return len(text) // 4


def repo_ref_is_tainted(repo_path: Path, commit_sha: str, tainted_refs: set[str]) -> bool:
    """Return True when *commit_sha* matches a tainted commit-ish or tag name.

    Hex refs are treated as commit SHA prefixes. Non-hex refs are matched
    against local tag names fetched for the repository.
    """
    if not tainted_refs:
        return False

    sha = commit_sha.lower()
    for ref in tainted_refs:
        normalized = ref.strip()
        if normalized and _HEX_SHA_RE.fullmatch(normalized) and sha.startswith(normalized.lower()):
            return True

    named_refs = [
        ref.strip()
        for ref in tainted_refs
        if ref.strip() and not _HEX_SHA_RE.fullmatch(ref.strip())
    ]
    if not named_refs:
        return False

    try:
        git_repo = GitRepo(str(repo_path))
    except Exception:
        logger.warning(
            "Failed to open repo for tainted-ref check at %s; treating named refs as tainted",
            repo_path,
        )
        return True

    tags_by_name = {tag.name: tag for tag in git_repo.tags if tag.name in named_refs}
    for ref in named_refs:
        tag = tags_by_name.get(ref)
        if tag is None:
            logger.warning(
                "Tainted ref %s not found locally in %s; treating ref as tainted",
                ref,
                repo_path,
            )
            return True
        try:
            if tag.commit.hexsha.lower() == sha:
                return True
        except (AttributeError, BadObject, GitCommandError, ValueError):
            logger.warning(
                "Failed to resolve tainted tag %s in %s; treating ref as tainted",
                ref,
                repo_path,
            )
            return True

    return False


def _resolve_origin_head_commit(git_repo: GitRepo) -> str:
    """Resolve the current commit for the remote default branch."""
    try:
        return git_repo.commit("origin/HEAD").hexsha
    except Exception:
        origin = git_repo.remotes.origin
        if not origin.refs:
            raise ValueError("Remote origin has no refs to resolve")
        return origin.refs[0].commit.hexsha


def _chunk_code(
    source: str,
    *,
    max_tokens: int = 256,
    overlap_tokens: int = 25,
    prefer_boundaries: bool = True,
) -> list[str]:
    """Split source code into chunks respecting function/class boundaries.

    Falls back to line-based splitting when boundary-aware splitting isn't
    feasible.
    """
    if _estimate_tokens(source) <= max_tokens:
        return [source]

    lines = source.splitlines(keepends=True)

    if prefer_boundaries:
        chunks = _chunk_by_boundaries(lines, max_tokens=max_tokens, overlap_tokens=overlap_tokens)
        if chunks:
            return chunks

    # Fallback: simple line-based chunking.
    return _chunk_by_lines(lines, max_tokens=max_tokens, overlap_tokens=overlap_tokens)


def _chunk_by_boundaries(
    lines: list[str],
    *,
    max_tokens: int,
    overlap_tokens: int,
) -> list[str]:
    """Split at function/class boundaries.

    Returns empty list if no boundaries found (caller should fall back).
    """
    boundary_indices: list[int] = []
    for i, line in enumerate(lines):
        if _BOUNDARY_RE.match(line):
            boundary_indices.append(i)

    if not boundary_indices:
        return []

    # Build segments between boundaries.
    segments: list[list[str]] = []
    for idx, start in enumerate(boundary_indices):
        end = boundary_indices[idx + 1] if idx + 1 < len(boundary_indices) else len(lines)
        segments.append(lines[start:end])

    # Prepend any leading lines (imports, module docstring) to first segment.
    if boundary_indices[0] > 0:
        preamble = lines[: boundary_indices[0]]
        segments[0] = preamble + segments[0]

    # Merge small adjacent segments so we don't create tiny chunks.
    merged: list[str] = []
    buf: list[str] = []
    for seg in segments:
        candidate = buf + seg
        if _estimate_tokens("".join(candidate)) > max_tokens and buf:
            merged.append("".join(buf))
            buf = seg[:]
        else:
            buf = candidate
    if buf:
        merged.append("".join(buf))

    # Apply overlap: prepend last N tokens worth of the previous chunk.
    if overlap_tokens > 0 and len(merged) > 1:
        overlap_chars = overlap_tokens * 4
        result: list[str] = [merged[0]]
        for i in range(1, len(merged)):
            prev = merged[i - 1]
            overlap_text = prev[-overlap_chars:] if len(prev) > overlap_chars else prev
            result.append(overlap_text + merged[i])
        return result

    return merged


def _chunk_by_lines(
    lines: list[str],
    *,
    max_tokens: int,
    overlap_tokens: int,
) -> list[str]:
    """Simple line-based chunking with overlap."""
    max_chars = max_tokens * 4
    overlap_chars = overlap_tokens * 4

    chunks: list[str] = []
    buf: list[str] = []
    buf_chars = 0

    for line in lines:
        line_chars = len(line)
        if buf_chars + line_chars > max_chars and buf:
            chunks.append("".join(buf))
            # Keep overlap from end of buffer.
            overlap_buf: list[str] = []
            overlap_count = 0
            for prev_line in reversed(buf):
                if overlap_count + len(prev_line) > overlap_chars:
                    break
                overlap_buf.insert(0, prev_line)
                overlap_count += len(prev_line)
            buf = overlap_buf + [line]
            buf_chars = overlap_count + line_chars
        else:
            buf.append(line)
            buf_chars += line_chars

    if buf:
        chunks.append("".join(buf))

    return chunks


def _make_chunk_id(repo: str, path: str, commit_sha: str, chunk_index: int) -> str:
    """Deterministic chunk ID derived from repo + path + commit + index."""
    key = f"{repo}:{path}:{commit_sha}:{chunk_index}"
    return hashlib.sha256(key.encode()).hexdigest()[:24]


# ---------------------------------------------------------------------------
# Example directory discovery
# ---------------------------------------------------------------------------


# Root-level directories to skip when scanning repos without an ``examples/`` dir.
_NON_EXAMPLE_ROOT_DIRS: frozenset[str] = frozenset(
    {
        *_SKIP_DIRS,
        "src",
        "lib",
        "docs",
        "doc",
        "tests",
        "test",
        "scripts",
        "tools",
        "ci",
        ".github",
        ".tox",
        ".nox",
        "assets",
        "static",
        "bin",
        "include",
        "man",
        "config",
        "deploy",
    }
)

# Top-level directories to skip when the repo root IS the single example.
# Only checked against the FIRST path component relative to the scan root —
# nested dirs with the same name (e.g. ``src/pkg/config/``) are NOT excluded.
# Keeps ``src/`` and ``lib/`` since those contain actual source code.
_ROOT_FALLBACK_SKIP_ROOT_DIRS: frozenset[str] = frozenset(
    {
        "docs",
        "doc",
        "tests",
        "test",
        "scripts",
        "tools",
        "ci",
        ".github",
        ".tox",
        ".nox",
        "assets",
        "static",
        "bin",
        "include",
        "man",
        "config",
        "deploy",
    }
)


def _find_example_dirs(repo_root: Path, unlisted: Unlisted | None = None) -> list[Path]:
    """Discover example directories within a cloned repo.

    Handles two repo layouts:
    - **examples/ dir present** (e.g. ``pipecat-ai/pipecat``): returns each
      immediate subdirectory of ``examples/`` (or sub-subdirectory for
      category/topic dirs such as the legacy ``examples/foundational/`` or
      the newer topic-based layout ``examples/voice/``, ``examples/rag/``
      etc.). When a category/topic dir contains code files directly (flat
      file layout), it's returned as-is.
    - **No examples/ dir** (e.g. ``pipecat-ai/pipecat-examples``): falls back
      to scanning root-level directories that contain code files.
    """
    examples_dir = repo_root / "examples"
    if is_plain_dir(examples_dir):
        return _discover_under_examples(examples_dir, unlisted)

    # Fall back: root-level directories (pipecat-examples pattern).
    return _discover_root_level_examples(repo_root, unlisted)


def _discover_under_examples(examples_dir: Path, unlisted: Unlisted | None = None) -> list[Path]:
    """Discover example dirs under an ``examples/`` directory.

    Handles three layouts:
    1. Subdirectories with code files (e.g. ``examples/my-bot/bot.py``)
    2. Category/topic dirs that group examples one level deeper. Covers both
       the legacy numbered ``examples/foundational/07-interruptible/`` pattern
       and the newer topic-based pipecat layout (``examples/voice/<name>/``,
       ``examples/rag/<name>/``, ``examples/function-calling/<name>/`` …).
    3. Flat code files directly in ``examples/`` (e.g. ``examples/single_agent.py``)
       — returns ``examples/`` itself so the files are indexed.

    Guarantee: every returned path is ``examples_dir`` itself or a real directory
    (``is_plain_dir``: never a symlink or junction) one or two levels below it, so
    callers such as ``taxonomy._scan_topic_tree`` need not re-check for links.
    Precondition: ``is_plain_dir`` inspects only the last path component, so the
    caller must already have validated ``examples_dir`` and its ancestors (both
    callers check ``is_plain_dir(examples_dir)`` first). Pinned by
    ``TestSymlinkedExampleDirs`` in ``tests/unit/test_github_ingest.py``.
    """
    result: list[Path] = []
    has_flat_code = False

    for child in list_dir(examples_dir, unlisted):
        if is_plain_file(child) and child.suffix in _CODE_EXTENSIONS:
            has_flat_code = True
            continue
        if child.name in _SKIP_DIRS or not is_plain_dir(child):
            continue
        # Check if this dir directly contains code files.
        entries = list_dir(child, unlisted)
        sub_has_code = any(f.suffix in _CODE_EXTENSIONS for f in entries if is_plain_file(f))
        if sub_has_code:
            result.append(child)
        else:
            # Category/topic dir without direct code files — descend one level.
            # Covers legacy ``examples/foundational/`` and the newer topic
            # layout (``examples/voice/``, ``examples/rag/`` etc.).
            for grandchild in entries:
                if is_plain_dir(grandchild) and grandchild.name not in _SKIP_DIRS:
                    result.append(grandchild)

    # Flat code files directly in examples/ — treat the dir itself as an example.
    if has_flat_code:
        result.append(examples_dir)

    return result


def _discover_root_level_examples(repo_root: Path, unlisted: Unlisted | None = None) -> list[Path]:
    """Discover example dirs at the repo root (no ``examples/`` dir).

    When no qualifying subdirectories are found (e.g. single-project repos
    where all code lives under ``src/``), falls back to returning the repo
    root itself so that ``_iter_code_files`` can recurse into it.
    """
    result: list[Path] = []
    for child in list_dir(repo_root, unlisted):
        if not is_plain_dir(child):
            continue
        if child.name.startswith(".") or child.name in _NON_EXAMPLE_ROOT_DIRS:
            continue
        # Only include dirs that directly contain code files.
        entries = list_dir(child, unlisted)
        has_code = any(f.suffix in _CODE_EXTENSIONS for f in entries if is_plain_file(f))
        if has_code:
            result.append(child)

    # Fallback: treat the whole repo as a single example when no qualifying
    # subdirectories are found (e.g. src/-layout packages).
    if not result:
        result.append(repo_root)

    return result


def _iter_code_files(
    directory: Path,
    unlisted: Unlisted | None = None,
    *,
    skip_root_dirs: frozenset[str] = frozenset(),
) -> list[Path]:
    """Return all code files under *directory*, respecting skip/size rules.

    Args:
        directory: Root directory to scan recursively.
        skip_root_dirs: Extra directory names to exclude, checked only against
            the **first** path component relative to *directory*.  This avoids
            excluding nested modules that share a name with a top-level
            non-source directory (e.g. ``src/pkg/config/`` is kept even when
            top-level ``config/`` is excluded).  ``_SKIP_DIRS`` is always
            checked at all depths.
    """

    def skip(entered: Path) -> bool:
        at_top = entered.parent == directory
        return entered.name in _SKIP_DIRS or (at_top and entered.name in skip_root_dirs)

    files: list[Path] = []
    for p in walk(directory, unlisted, skip=skip):
        if not is_plain_file(p):
            continue
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if skip_root_dirs:
            first_component = p.relative_to(directory).parts[0]
            if first_component in skip_root_dirs:
                continue
        if p.suffix not in _CODE_EXTENSIONS:
            continue
        # Storybook CSF fixtures: shared with source_ingest.py's TS walk via
        # is_storybook_file() -- see ingest_filters.py for why this can't be
        # a check local to just one ingester.
        if is_storybook_file(p):
            continue
        if p.stat().st_size > _MAX_FILE_BYTES:
            continue
        files.append(p)
    return files


def _iter_root_level_code_files(directory: Path, unlisted: Unlisted | None = None) -> list[Path]:
    """Return code files directly in *directory* (non-recursive).

    Captures entry-point files (e.g. ``sidekick.py``, config YAMLs) that
    sit at the repo root alongside subdirectory examples.
    """
    files: list[Path] = []
    for p in list_dir(directory, unlisted):
        if not is_plain_file(p):
            continue
        if p.suffix not in _CODE_EXTENSIONS:
            continue
        if is_storybook_file(p):
            continue
        if p.stat().st_size > _MAX_FILE_BYTES:
            continue
        files.append(p)
    return files


# ---------------------------------------------------------------------------
# Taxonomy + metadata enrichment
# ---------------------------------------------------------------------------


def _build_taxonomy_lookup(
    repo_path: Path,
    repo_slug: str,
    commit_sha: str,
    unlisted: Unlisted | None = None,
) -> dict[str, TaxonomyEntry]:
    """Run TaxonomyBuilder on a cloned repo and return a path→entry lookup.

    Keys are relative directory paths — e.g. ``examples/voice/twilio-chatbot``
    on the current topic-based pipecat layout, or
    ``examples/foundational/07-interruptible`` on legacy framework pins.
    """
    from pipecat_context_hub.services.ingest.taxonomy import TaxonomyBuilder

    builder = TaxonomyBuilder(unlisted)
    entries = builder.build_from_directory(repo_path, repo=repo_slug, commit_sha=commit_sha)
    lookup: dict[str, TaxonomyEntry] = {}
    for entry in entries:
        lookup[entry.path] = entry
    logger.debug(
        "Taxonomy built for %s: %d entries",
        repo_slug,
        len(lookup),
    )
    return lookup


# Tags whose presence implies the example requires a cloud service.
_CLOUD_TAGS: frozenset[str] = frozenset(
    {
        "daily",
        "twilio",
        "vonage",
        "livekit",
        "azure",
        "aws",
        "google",
    }
)


def _infer_execution_mode(capability_tags: list[str]) -> str:
    """Infer execution_mode from capability tags.

    If any tag implies a hosted transport or cloud service, the example
    is classified as ``"cloud"``; otherwise ``"local"``.
    """
    for tag in capability_tags:
        if tag in _CLOUD_TAGS:
            return "cloud"
    return "local"


def _infer_domain(rel_path: str, language: str | None) -> str:
    """Infer a domain tag from file path and language.

    Categories:
    - ``backend`` — Python files (bot code, pipeline logic, server code)
    - ``frontend`` — JavaScript/TypeScript files in client-like paths
    - ``config`` — YAML, TOML, JSON config files, docker-compose
    - ``infra`` — CI/deploy YAML files in .github/, ci/, or deploy/ directories

    Note: only files with extensions in ``_CODE_EXTENSIONS`` reach this
    function.  Dockerfiles, Makefiles, etc. are not ingested and cannot
    be classified here.
    """
    path_lower = rel_path.lower()
    name = path_lower.rsplit("/", 1)[-1] if "/" in path_lower else path_lower

    # Infra: CI/deploy configs in .github/, ci/, or deploy/ directories
    if "ci/" in path_lower or ".github/" in path_lower or "deploy/" in path_lower:
        return "infra"

    # Config files by name or extension
    if language in ("yaml", "toml", "json") or name in (
        "docker-compose.yml",
        "docker-compose.yaml",
        "pcc-deploy.toml",
        ".env.example",
        "config.yaml",
        "config.example.yaml",
        "requirements.txt",
        "pyproject.toml",
        "package.json",
        "tsconfig.json",
    ):
        return "config"

    # Frontend: JS/TS files, especially in client-like directories
    if language in ("javascript", "typescript"):
        return "frontend"

    # Backend: Python files (default for pipeline/bot code)
    if language == "python":
        return "backend"

    # Fallback: anything not matched above defaults to backend
    return "backend"


def _build_readme_chunk(
    repo_path: Path,
    repo_slug: str,
    commit_sha: str,
    now: datetime,
) -> ChunkedRecord | None:
    """Build a doc chunk from the repo README for zero-code-chunk repos.

    Returns ``None`` if no README is found or if it is empty. Raises ``OSError``
    if it cannot be read.
    """
    for name in ("README.md", "readme.md", "README.rst", "README.txt", "README"):
        readme_path = repo_path / name
        if is_plain_file(readme_path):
            break
    else:
        return None

    content = readme_path.read_text(encoding="utf-8", errors="replace").strip()
    if not content:
        return None

    # Truncate very long READMEs to keep chunk size reasonable
    max_chars = 8000
    if len(content) > max_chars:
        content = content[:max_chars] + "\n\n[Truncated — see full README on GitHub]"

    chunk_id = hashlib.sha256(f"readme:{repo_slug}:{commit_sha}".encode()).hexdigest()[:24]

    source_url = f"https://github.com/{repo_slug}/blob/{commit_sha}/{readme_path.name}"

    return ChunkedRecord(
        chunk_id=chunk_id,
        content=content,
        content_type="doc",
        source_url=source_url,
        repo=repo_slug,
        path=readme_path.name,
        commit_sha=commit_sha,
        indexed_at=now,
        metadata={
            "repo": repo_slug,
            "commit_sha": commit_sha,
            "chunk_index": 0,
            "language": None,
            "is_readme_fallback": True,
        },
    )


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


def _build_chunk_metadata(
    *,
    repo_slug: str,
    commit_sha: str,
    chunk_index: int,
    language: str | None,
    line_start: int,
    line_end: int,
    rel_path: str = "",
    taxonomy_entry: TaxonomyEntry | None,
    pipecat_version: str | None = None,
) -> dict[str, object]:
    """Build enriched metadata dict for a ChunkedRecord.

    Merges basic provenance fields with taxonomy-derived fields
    (``foundational_class`` — deprecated, written only for legacy
    ``examples/foundational/`` entries; ``capability_tags``, ``key_files``,
    ``execution_mode``) and inferred domain tag
    (backend/frontend/config/infra).
    """
    meta: dict[str, object] = {
        "repo": repo_slug,
        "commit_sha": commit_sha,
        "chunk_index": chunk_index,
        "line_start": line_start,
        "line_end": line_end,
    }
    if language is not None:
        meta["language"] = language
    meta["domain"] = _infer_domain(rel_path, language)

    if taxonomy_entry is not None:
        if taxonomy_entry.foundational_class is not None:
            meta["foundational_class"] = taxonomy_entry.foundational_class
        cap_tag_names = [t.name for t in taxonomy_entry.capabilities]
        if cap_tag_names:
            meta["capability_tags"] = cap_tag_names
        if taxonomy_entry.key_files:
            meta["key_files"] = taxonomy_entry.key_files
        if taxonomy_entry.readme_content is not None:
            meta["readme_content"] = taxonomy_entry.readme_content[:65536]
        meta["execution_mode"] = _infer_execution_mode(cap_tag_names)

    if pipecat_version is not None:
        meta["pipecat_version_pin"] = pipecat_version

    return meta


def _compute_chunk_line_ranges(
    source: str,
    chunks: list[str],
) -> list[tuple[int, int]]:
    """Compute approximate (line_start, line_end) 1-indexed for each chunk.

    Uses sequential line counting. With overlap, ranges may slightly
    overlap between adjacent chunks — acceptable for v0.
    """
    if not chunks:
        return []

    total_lines = len(source.splitlines())
    ranges: list[tuple[int, int]] = []
    line_cursor = 1

    for chunk in chunks:
        num_lines = len(chunk.splitlines()) if chunk else 1
        line_start = max(1, line_cursor)
        line_end = min(line_start + num_lines - 1, total_lines)
        ranges.append((line_start, line_end))
        # Advance cursor to next unique content start.
        # With overlap, some lines are shared with the next chunk,
        # but for line tracking we simply advance past this chunk.
        line_cursor = line_end + 1

    return ranges


# ---------------------------------------------------------------------------
# GitHubRepoIngester
# ---------------------------------------------------------------------------


class GitHubRepoIngester:
    """Ingests pipecat-ai GitHub repos into the index.

    Implements the ``Ingester`` protocol.
    """

    def __init__(self, config: HubConfig, writer: IndexWriter) -> None:
        self._config = config
        self._writer = writer
        self._repos_dir = config.storage.data_dir / "repos"
        self._recovered_repos: set[str] = set()

    @property
    def recovered_repos(self) -> set[str]:
        """Repo slugs whose local clone was corrupt and re-cloned this session."""
        return self._recovered_repos

    # -- Ingester protocol ---------------------------------------------------

    async def ingest(
        self,
        repos: list[str] | None = None,
        prefetched: dict[str, tuple[Path, str]] | None = None,
        framework_checkout_version: str | None = None,
    ) -> IngestResult:
        """Clone (or fetch) repos and ingest their examples.

        Args:
            repos: Specific repo slugs to ingest. If None, uses all
                configured repos from ``effective_repos``.
            prefetched: Optional mapping of ``{repo_slug: (repo_path, commit_sha)}``
                from prior ``clone_or_fetch`` calls, avoiding redundant fetches.
            framework_checkout_version: The concrete, already-normalized version
                for a pinned framework checkout (e.g. from
                ``exact_release_version``). When omitted, the framework version
                is derived with git-describe floor semantics for an unpinned
                default-branch refresh.
        """
        start = time.monotonic()
        all_errors: list[str] = []
        total_upserted = 0
        prefetched = prefetched or {}

        target_repos = repos if repos is not None else self._config.sources.effective_repos
        for repo_slug in target_repos:
            result = await self._ingest_repo(
                repo_slug,
                prefetched=prefetched.get(repo_slug),
                framework_checkout_version=framework_checkout_version,
            )
            total_upserted += result.records_upserted
            all_errors.extend(result.errors)

        return IngestResult(
            source="github",
            records_upserted=total_upserted,
            errors=all_errors,
            duration_seconds=round(time.monotonic() - start, 3),
        )

    # -- Internal helpers ----------------------------------------------------

    async def _ingest_repo(
        self,
        repo_slug: str,
        prefetched: tuple[Path, str] | None = None,
        framework_checkout_version: str | None = None,
    ) -> IngestResult:
        """Clone/fetch a single repo and ingest its example directories.

        Args:
            repo_slug: GitHub repo slug (e.g. ``pipecat-ai/pipecat``).
            prefetched: Optional ``(repo_path, commit_sha)`` from a prior
                ``clone_or_fetch`` call, avoiding a redundant fetch.
            framework_checkout_version: Concrete, already-normalized version
                supplied for a pinned framework checkout (e.g. from
                ``exact_release_version``). ``None`` preserves git-describe
                floor semantics for unpinned default-branch refreshes.
        """
        errors: list[str] = []
        records: list[ChunkedRecord] = []

        if prefetched is not None:
            repo_path, commit_sha = prefetched
            try:
                await asyncio.to_thread(self.ensure_checkout, repo_path, commit_sha)
            except Exception as exc:
                msg = f"Failed to checkout prefetched ref for {repo_slug}: {exc}"
                logger.error(msg)
                return IngestResult(source=repo_slug, errors=[msg])
        else:
            try:
                clone = await asyncio.to_thread(self.clone_or_fetch, repo_slug)
                repo_path, commit_sha = clone.path, clone.commit_sha
            except Exception as exc:
                msg = clone_failure_message(repo_slug, exc)
                logger.error(msg)
                return IngestResult(source=repo_slug, errors=[msg])

        # Every directory below is listed through this, so that one that cannot be is an
        # error of this repo, never a repo with less in it.
        unlisted: Unlisted = {}

        # Build taxonomy for this repo to enrich chunk metadata.
        taxonomy_lookup = _build_taxonomy_lookup(repo_path, repo_slug, commit_sha, unlisted)

        example_dirs = _find_example_dirs(repo_path, unlisted)
        if not example_dirs:
            logger.warning("No example directories found in %s", repo_slug)

        # When the root fallback is active (repo_path IS an example dir),
        # the taxonomy lookup key is "." but build_from_directory never
        # produces that key.  Synthesize it so chunks get full enrichment
        # (execution_mode, capability_tags, key_files).
        if repo_path in example_dirs and "." not in taxonomy_lookup:
            from pipecat_context_hub.services.ingest.taxonomy import TaxonomyBuilder

            root_builder = TaxonomyBuilder(unlisted)
            taxonomy_lookup["."] = root_builder.build_entry_for_repo_root(
                repo_path,
                repo=repo_slug,
                commit_sha=commit_sha,
            )

        now = datetime.now(tz=UTC)
        chunking = self._config.chunking

        versions = PipecatVersions(
            repo_slug,
            repo_path,
            errors,
            framework_checkout_version=framework_checkout_version,
            api_source=False,
        )

        is_root_fallback = repo_path in example_dirs
        duplicate_files_skipped = 0

        for ex_dir in example_dirs:
            # Look up taxonomy entry at the directory level.
            rel_ex_dir = ex_dir.relative_to(repo_path).as_posix()
            dir_taxonomy_entry = taxonomy_lookup.get(rel_ex_dir)
            if dir_taxonomy_entry is None:
                logger.warning(
                    "No taxonomy entry for example dir %s in %s — "
                    "chunks will lack capability_tags, execution_mode, key_files",
                    rel_ex_dir,
                    repo_slug,
                )

            ex_version = versions.of(ex_dir)

            # When the repo root IS the example, skip top-level non-source
            # dirs (tests/, docs/, .github/, …) to avoid polluting example
            # search.  Only the first path component is checked so nested
            # modules like src/pkg/config/ are still indexed.
            #
            # When examples/ itself is in the list (flat-file layout),
            # only index direct children to avoid re-processing subdirectory
            # examples that are already handled as separate entries.
            examples_subdir = repo_path / "examples"
            if ex_dir == examples_subdir:
                code_files = _iter_root_level_code_files(ex_dir, unlisted)
            elif is_root_fallback and ex_dir == repo_path:
                code_files = _iter_code_files(
                    ex_dir, unlisted, skip_root_dirs=_ROOT_FALLBACK_SKIP_ROOT_DIRS
                )
            else:
                code_files = _iter_code_files(ex_dir, unlisted)

            # Process shallower paths first: when byte-identical content is
            # later found at a deeper path (e.g. a registry component also
            # vendored into a demo app's src tree), the shallower/more-likely
            # canonical location is the one kept below, not whichever
            # happened to sort alphabetically first. Scoped to this one
            # ex_dir (not across every example_dir in the repo): distinct
            # examples legitimately share boilerplate, and deduping across
            # them would silently drop content from one example's chunk set.
            code_files = sorted(
                code_files, key=lambda p: (len(p.relative_to(ex_dir).parts), p.as_posix())
            )
            seen_source_hashes: set[str] = set()

            for code_file in code_files:
                # Skip symlinks to prevent reading files outside the repo
                if code_file.is_symlink():
                    continue
                try:
                    # Verify resolved path stays within the repo root
                    code_file.resolve().relative_to(repo_path.resolve())
                    content = code_file.read_text(encoding="utf-8", errors="replace")
                except Exception as exc:
                    errors.append(f"Error reading {code_file.relative_to(repo_path)}: {exc}")
                    continue

                # Skip files byte-identical to one already processed for this
                # ex_dir (e.g. a shadcn-style registry component vendored,
                # byte-for-byte, into a demo app under the same repo).
                source_hash = hash_source(content)
                if source_hash in seen_source_hashes:
                    duplicate_files_skipped += 1
                    continue
                seen_source_hashes.add(source_hash)

                rel_path = code_file.relative_to(repo_path).as_posix()
                # Try per-file taxonomy lookup first (flat files like a
                # legacy ``examples/foundational/01-say-one-thing.py`` or a
                # topic dir containing flat ``.py`` files), then fall back
                # to directory-level lookup (subdirectory examples, which
                # covers most of the current topic-based layout).
                taxonomy_entry = taxonomy_lookup.get(rel_path) or dir_taxonomy_entry

                source_url = f"https://github.com/{repo_slug}/blob/{commit_sha}/{rel_path}"
                language = _EXTENSION_TO_LANGUAGE.get(code_file.suffix)

                chunks = _chunk_code(
                    content,
                    max_tokens=chunking.code_max_tokens,
                    overlap_tokens=chunking.code_overlap_tokens,
                    prefer_boundaries=chunking.code_prefer_function_boundaries,
                )
                line_ranges = _compute_chunk_line_ranges(content, chunks)

                for idx, chunk_text in enumerate(chunks):
                    chunk_id = _make_chunk_id(repo_slug, rel_path, commit_sha, idx)
                    line_start, line_end = line_ranges[idx]

                    meta = _build_chunk_metadata(
                        repo_slug=repo_slug,
                        commit_sha=commit_sha,
                        chunk_index=idx,
                        language=language,
                        line_start=line_start,
                        line_end=line_end,
                        rel_path=rel_path,
                        taxonomy_entry=taxonomy_entry,
                        pipecat_version=ex_version,
                    )

                    records.append(
                        ChunkedRecord(
                            chunk_id=chunk_id,
                            content=chunk_text,
                            content_type="code",
                            source_url=source_url,
                            repo=repo_slug,
                            path=rel_path,
                            commit_sha=commit_sha,
                            indexed_at=now,
                            metadata=meta,
                        )
                    )

        if duplicate_files_skipped:
            logger.info(
                "Skipped %d byte-identical duplicate file(s) during example ingest (%s)",
                duplicate_files_skipped,
                repo_slug,
            )

        # For Layout B repos (no real examples/ directory: absent, or a symlink/
        # junction, which is refused) where subdirectory examples
        # were found, also capture root-level code files (e.g. entry-point
        # scripts like sidekick.py) that would otherwise be missed.
        examples_dir = repo_path / "examples"
        is_layout_b = not is_plain_dir(examples_dir)
        has_subdir_examples = any(d != repo_path for d in example_dirs)
        if is_layout_b and has_subdir_examples:
            # Ensure a repo-root taxonomy entry exists so root-level files
            # inherit execution_mode / capability_tags (file-level keys like
            # "sidekick.py" almost never appear in the taxonomy).
            if "." not in taxonomy_lookup:
                from pipecat_context_hub.services.ingest.taxonomy import TaxonomyBuilder

                root_builder = TaxonomyBuilder(unlisted)
                taxonomy_lookup["."] = root_builder.build_entry_for_repo_root(
                    repo_path,
                    repo=repo_slug,
                    commit_sha=commit_sha,
                )
            root_taxonomy = taxonomy_lookup.get(".")

            root_version = versions.of(repo_path)

            root_files = _iter_root_level_code_files(repo_path, unlisted)
            for code_file in root_files:
                if code_file.is_symlink():
                    continue
                try:
                    # Verify resolved path stays within the repo root
                    code_file.resolve().relative_to(repo_path.resolve())
                    content = code_file.read_text(encoding="utf-8", errors="replace")
                except Exception as exc:
                    errors.append(f"Error reading {code_file.relative_to(repo_path)}: {exc}")
                    continue

                rel_path = code_file.relative_to(repo_path).as_posix()
                taxonomy_entry = taxonomy_lookup.get(rel_path) or root_taxonomy
                source_url = f"https://github.com/{repo_slug}/blob/{commit_sha}/{rel_path}"
                language = _EXTENSION_TO_LANGUAGE.get(code_file.suffix)
                chunks = _chunk_code(
                    content,
                    max_tokens=chunking.code_max_tokens,
                    overlap_tokens=chunking.code_overlap_tokens,
                    prefer_boundaries=chunking.code_prefer_function_boundaries,
                )
                line_ranges = _compute_chunk_line_ranges(content, chunks)

                for idx, chunk_text in enumerate(chunks):
                    chunk_id = _make_chunk_id(repo_slug, rel_path, commit_sha, idx)
                    line_start, line_end = line_ranges[idx]
                    meta = _build_chunk_metadata(
                        repo_slug=repo_slug,
                        commit_sha=commit_sha,
                        chunk_index=idx,
                        language=language,
                        line_start=line_start,
                        line_end=line_end,
                        rel_path=rel_path,
                        taxonomy_entry=taxonomy_entry,
                        pipecat_version=root_version,
                    )
                    records.append(
                        ChunkedRecord(
                            chunk_id=chunk_id,
                            content=chunk_text,
                            content_type="code",
                            source_url=source_url,
                            repo=repo_slug,
                            path=rel_path,
                            commit_sha=commit_sha,
                            indexed_at=now,
                            metadata=meta,
                        )
                    )

        # Fallback: index README as a doc chunk for repos with zero code chunks.
        # This ensures repos like iOS/Android SDKs (no code files matching
        # _CODE_EXTENSIONS) are still discoverable via search_docs.
        if not records:
            try:
                readme_record = _build_readme_chunk(repo_path, repo_slug, commit_sha, now)
            except OSError as exc:
                errors.append(f"Error reading the README of {repo_slug}: {exc}")
                readme_record = None
            if readme_record:
                records.append(readme_record)
                logger.info(
                    "Zero code chunks for %s — indexed README as doc chunk",
                    repo_slug,
                )

        errors.extend(unlisted_errors(unlisted, repo_path))

        upserted = 0
        if records:
            try:
                upserted = await self._writer.upsert(records)
            except FatalIndexError:
                # Corrupt index (post-write HNSW guard): abort the refresh
                # rather than keep writing into it. See DocsCrawler.ingest.
                raise
            except Exception as exc:
                errors.append(f"IndexWriter.upsert failed for {repo_slug}: {exc}")

        return IngestResult(
            source=repo_slug,
            records_upserted=upserted,
            errors=errors,
        )

    def clone_or_fetch(
        self,
        repo_slug: str,
        checkout: bool = True,
        tag: str | None = None,
    ) -> CloneResult:
        """Clone repo if not present, otherwise fetch latest.

        Args:
            repo_slug: GitHub org/repo slug.
            checkout: Whether to checkout the resolved commit.
            tag: Optional git tag to resolve instead of HEAD (e.g. ``"v0.0.96"``).
                 Only used for the framework repo to support version-pinned indexing.
                 Pass ``tag=None`` (not the ``"head"`` sentinel string) to request
                 a default-branch checkout — the ``"head"`` sentinel is rejected.

        Returns:
            A :class:`CloneResult`. ``resolved_tag`` is ``None`` only when no tag
            was requested (a default-branch refresh); otherwise it names the tag
            the returned commit was resolved from.
        """
        if not is_valid_repo_slug(repo_slug):
            raise ValueError(f"Invalid repo slug: {shown(repo_slug)}")
        if tag is not None and is_head_sentinel(tag):
            raise ValueError(
                "clone_or_fetch: tag must not be the 'head' sentinel; "
                "pass tag=None for a default-branch checkout"
            )
        # Sanitize slug to prevent path traversal
        safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", repo_slug)
        repo_path = self._repos_dir / safe_name
        # Verify resolved path stays under repos dir
        self._repos_dir.mkdir(parents=True, exist_ok=True)
        repo_path.resolve().relative_to(self._repos_dir.resolve())

        was_corrupt = False
        if repo_path.exists() and not _is_valid_clone(repo_path):
            # Guard: only remove paths that resolve under the hub's repos dir.
            repo_path.resolve().relative_to(self._repos_dir.resolve())
            logger.warning(
                "Detected corrupt clone for %s at %s (not a valid git repo); "
                "removing and re-cloning",
                repo_slug,
                repo_path,
            )
            _force_rmtree(repo_path)
            was_corrupt = True

        resolved_tag: str | None = None
        if (repo_path / ".git").is_dir():
            git_repo = GitRepo(str(repo_path))
            self._fetch_origin_tags(git_repo, prune_tags=is_latest_sentinel(tag))
            if tag:
                if is_latest_sentinel(tag):
                    resolved_tag, commit_sha = self._resolve_latest_tag(git_repo)
                else:
                    resolved_tag = tag
                    commit_sha = self._resolve_tag(git_repo, tag)
            else:
                commit_sha = _resolve_origin_head_commit(git_repo)
            if checkout:
                self.checkout_commit(repo_path, commit_sha)
        else:
            clone_url = f"https://github.com/{repo_slug}.git"
            git_repo = GitRepo.clone_from(
                clone_url,
                str(repo_path),
                no_checkout=not checkout,
            )
            self._fetch_origin_tags(git_repo, prune_tags=is_latest_sentinel(tag))
            if tag:
                if is_latest_sentinel(tag):
                    resolved_tag, commit_sha = self._resolve_latest_tag(git_repo)
                else:
                    resolved_tag = tag
                    commit_sha = self._resolve_tag(git_repo, tag)
                if checkout:
                    self.checkout_commit(repo_path, commit_sha)
            else:
                commit_sha = git_repo.head.commit.hexsha

        # Only flag the repo as recovered once the fresh clone completes —
        # otherwise a failed re-clone would be surfaced in the summary as
        # "recovered" even though the directory is gone and we errored out.
        if was_corrupt:
            self._recovered_repos.add(repo_slug)

        return CloneResult(repo_path, commit_sha, resolved_tag)

    @staticmethod
    def _latest_version_tag(git_repo: GitRepo) -> str:
        """Return the highest release tag in the fetched origin tag mirror.

        Prefers final releases, falling back to prereleases only when the repo
        has nothing else. ``pipecat`` publishes no prerelease tags today, so the
        filter guards against a future ``v2.0.0-rc1`` outranking ``v1.9.0``
        rather than fixing an observed case.

        Raises ``ValueError`` when no tag parses as a version — a bare clone with
        no tags, or a repo that names its refs something else entirely.

        PEP 440-equal tag aliases (e.g. ``v1.10`` and ``v1.10.0``, which both
        parse to ``Version("1.10")``) are treated as aliases of *one* release,
        not silently collapsed: they are grouped under the same ``by_version``
        key deliberately, and the ambiguous-commit check below still fires if
        the aliases disagree on which commit that release actually is.
        """
        # Select from tag *names* only — no `.commit` access, so this pass
        # cannot raise. Validation is deferred to the selected version alone
        # (below): one dangling ref or one historical ambiguous alias pair used
        # to abort `latest` resolution for the whole repo, even when neither tag
        # was remotely the newest.
        by_version: dict[Version, list[tuple[str, TagReference]]] = {}
        for tag_ref in git_repo.tags:
            name = str(tag_ref)
            if not _is_latest_candidate(name):
                continue
            by_version.setdefault(parse_release_version(name), []).append((name, tag_ref))

        if not by_version:
            raise ValueError("Cannot resolve 'latest': repository has no version-like tags")

        finals = [version for version in by_version if not version.is_prerelease]
        selected = max(finals or list(by_version))

        # Only now resolve commits, and only for the tag actually being
        # returned. Both failures stay fatal — `_resolve_latest_tag` is
        # fail-closed by design — but they are now scoped to the answer, not to
        # an unrelated tag nobody asked for.
        aliases = by_version[selected]
        commit_shas: set[str] = set()
        for name, tag_ref in aliases:
            try:
                commit_shas.add(tag_ref.commit.hexsha.lower())
            except (AttributeError, BadObject, GitCommandError, ValueError) as exc:
                raise ValueError(f"Cannot resolve version-like tag {name!r}") from exc
        if len(commit_shas) > 1:
            names = sorted(name for name, _tag_ref in aliases)
            raise ValueError(
                f"Ambiguous version aliases for {selected}: {names} resolve to different commits"
            )
        return _canonical_version_tag([name for name, _tag_ref in aliases])

    @staticmethod
    def _fetch_origin_tags(git_repo: GitRepo, *, prune_tags: bool) -> None:
        """Mirror origin's tags, optionally pruning releases deleted upstream.

        ``--prune`` alone does not remove ordinary local tags. ``--prune-tags``
        makes the local ``refs/tags`` namespace follow origin, so ``latest``
        cannot select a release that no longer exists upstream — but it also
        deletes any locally-fetched tag origin no longer advertises, including
        the tag a caller pinned to explicitly. Only pass ``prune_tags=True``
        when resolving the ``latest`` sentinel; a literal pinned tag must not
        be pruned out from under a caller relying on it still resolving.
        """
        args = ["origin", "--tags", "--prune"]
        if prune_tags:
            args.append("--prune-tags")
        git_repo.git.fetch(*args)

    @staticmethod
    def _origin_tag_commit(git_repo: GitRepo, tag: str) -> str | None:
        """Return origin's commit for *tag*, preferring an annotated peel.

        Residual limitation: this parses whichever of the peeled/direct lines
        ``git ls-remote`` happens to emit for *tag*, falling back to the direct
        SHA only when no peeled line is present. It does not independently
        verify that the peeled and direct SHAs (when both are present)
        actually describe the same tag object versus a same-named but
        differently-typed ref collision — that class of ambiguity is assumed
        away by trusting ``ls-remote``'s own pairing of ref name to SHA.
        """
        direct_ref = f"refs/tags/{tag}"
        peeled_ref = f"{direct_ref}^{{}}"
        try:
            output = str(git_repo.git.ls_remote("origin", direct_ref, peeled_ref))
        except GitCommandError as exc:
            raise ValueError(f"Could not verify tag {tag!r} against origin") from exc

        direct_sha: str | None = None
        peeled_sha: str | None = None
        for line in output.splitlines():
            fields = line.split()
            if len(fields) != 2:
                continue
            sha, ref = fields
            if ref == peeled_ref:
                peeled_sha = sha
            elif ref == direct_ref:
                direct_sha = sha
        return peeled_sha or direct_sha

    def _resolve_latest_tag(self, git_repo: GitRepo) -> tuple[str, str]:
        """Select latest and verify its local commit still matches origin."""
        tag = self._latest_version_tag(git_repo)
        logger.info("Resolved framework version '%s' to tag %s", LATEST_SENTINEL, tag)
        commit_sha = self._resolve_tag(git_repo, tag)
        origin_sha = self._origin_tag_commit(git_repo, tag)
        if origin_sha is None:
            raise ValueError(f"Selected latest tag {tag!r} no longer exists on origin")
        if origin_sha.lower() != commit_sha.lower():
            raise ValueError(
                f"Selected latest tag {tag!r} resolves locally to {commit_sha} but "
                f"origin resolves it to {origin_sha}"
            )
        return tag, commit_sha

    @staticmethod
    def _resolve_tag(git_repo: GitRepo, tag: str) -> str:
        """Resolve a literal git tag name to a commit SHA.

        Handles both lightweight and annotated tags. Does **not** resolve the
        ``latest`` sentinel — every production caller resolves it via
        ``_resolve_latest_tag``/``_latest_version_tag`` first, so a caller
        passing the literal string ``"latest"`` here gets the same
        not-found error as any other nonexistent tag. Raises
        :class:`TagNotFoundError` if the tag does not exist or has an invalid
        format.
        """
        if is_head_sentinel(tag):
            raise ValueError(
                "_resolve_tag: tag must not be the 'head' sentinel; "
                "pass tag=None to clone_or_fetch for a default-branch checkout"
            )
        if not _TAG_INPUT_RE.fullmatch(tag):
            raise TagNotFoundError(f"Invalid tag format: {tag!r}")
        # Normalise: accept "v0.0.96", "V0.0.96", and "0.0.96" alike. Mirrors
        # the case-insensitive guard in `shared/versioning.parse_release_version`
        # — deliberately NOT routed through `strip_v_prefix`, which is
        # lowercase-only by design (other callers rely on that strict
        # contract); this is a separate, narrower case-insensitive check
        # local to candidate generation.
        bare = tag[1:] if tag[:1].lower() == "v" else tag
        candidates = list(dict.fromkeys([tag, f"v{bare}", bare]))

        for candidate in candidates:
            try:
                # Dereference annotated tags to their commit
                obj = git_repo.tag(candidate).commit
                return obj.hexsha
            except (ValueError, IndexError, BadObject, GitCommandError):
                continue

        newest = sorted((str(t) for t in git_repo.tags), key=_version_sort_key, reverse=True)[:5]
        raise TagNotFoundError(
            f"Tag '{tag}' not found in repository. Available tags (latest 5): {newest}"
        )

    def checkout_commit(self, repo_path: Path, commit_sha: str) -> None:
        """Reset the local working tree to a specific commit."""
        git_repo = GitRepo(str(repo_path))
        git_repo.head.reset(git_repo.commit(commit_sha), index=True, working_tree=True)

    def ensure_checkout(self, repo_path: Path, commit_sha: str) -> None:
        """Ensure the working tree matches *commit_sha* before reading files."""
        git_repo = GitRepo(str(repo_path))
        try:
            if git_repo.head.commit.hexsha.lower() == commit_sha.lower():
                return
        except Exception:
            logger.debug("HEAD lookup failed for %s; forcing checkout", repo_path, exc_info=True)
        git_repo.head.reset(git_repo.commit(commit_sha), index=True, working_tree=True)
