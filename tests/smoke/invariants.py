"""Reusable layout invariants for offline and drift smoke checks.

Each helper is pure (no side effects, no pytest fixtures): it takes a ``Path``
to a repo root — optionally plus a fresh :class:`ExampleTaxonomyBuilder` — and
raises :class:`AssertionError` on violation.

Single source of truth for both the Phase 4 PR-gate tests in
``tests/smoke/test_pipecat_layout.py`` and the Phase 5 live-network drift
script in ``scripts/check_pipecat_drift.py``.

Design notes
------------
- Invariants parameterise over ``_find_example_dirs`` output, not over
  hard-coded topic lists. Adding or renaming a topic upstream MUST NOT break
  the assertions; removing *all* topics (the original regression) MUST.
- Helpers never import from private test modules so the drift script can reuse
  them directly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from pipecat_context_hub.services.ingest.github_ingest import (
    _CODE_EXTENSIONS,
    _NON_EXAMPLE_ROOT_DIRS,
    _SKIP_DIRS,
    _SOURCE_EXTENSIONS,
    _example_code_files,
    _find_example_dirs,
    _is_code_file,
)
from pipecat_context_hub.services.ingest.ingest_filters import is_plain_dir
from pipecat_context_hub.services.ingest.taxonomy import TaxonomyBuilder


def _iter_discovered_dirs(repo_root: Path) -> list[Path]:
    """Return the directories a real refresh would discover in ``repo_root``.

    Calls ``_find_example_dirs`` itself rather than re-deriving its branching, so
    the smoke check can never disagree with a refresh about what counts as
    ``examples/`` (a symlinked one included): it walks ``examples/`` when that is
    a real directory (the pipecat-ai/pipecat layout) and otherwise the repo's
    root-level directories (the pipecat-examples layout).
    """
    return list(_find_example_dirs(repo_root))


def _dir_contains_code_file(directory: Path) -> bool:
    return any(_is_code_file(entry) for entry in directory.rglob("*"))


def assert_discovery_yields_code_files(repo_root: Path) -> None:
    """At least one discovered example dir must contain an ingestible code file.

    Catches the original regression where the discovery layer silently stopped
    returning anything (e.g. because ``examples/foundational/`` was removed and
    no fallback fired).
    """
    discovered = _iter_discovered_dirs(repo_root)
    assert discovered, f"No example dirs discovered under {repo_root}"
    dirs_with_code = [d for d in discovered if _dir_contains_code_file(d)]
    assert dirs_with_code, (
        f"No discovered example dir under {repo_root} contains code files "
        f"with extensions {sorted(_CODE_EXTENSIONS)}; discovered={discovered!r}"
    )


def assert_no_example_dir_missed(repo_root: Path) -> None:
    """Every source file in an example folder must be under a discovered dir.

    The other invariants check only what discovery returns, so they passed while
    26 of the 41 folders of pipecat-examples were missing. What ingest reads as source
    code is ingest's own rule here. Only the choice of the folders is checked without
    the discovery code.

    Of a root-level folder that was split into its subfolders, the hidden ones are
    left out on purpose.
    """
    examples = repo_root / "examples"
    base = examples if is_plain_dir(examples) else repo_root
    discovered = _iter_discovered_dirs(repo_root)
    split = {d.parent for d in discovered if d.parent.parent == repo_root}
    missed: set[str] = set()
    for path in base.rglob("*"):
        parts = path.relative_to(base).parts
        if len(parts) < 2 or parts[0].startswith("."):
            continue  # Not in an example folder.
        if base == repo_root and (
            parts[0] in _NON_EXAMPLE_ROOT_DIRS
            or (repo_root / parts[0] in split and parts[1].startswith("."))
        ):
            continue
        if path.suffix not in _SOURCE_EXTENSIONS or _SKIP_DIRS.intersection(parts):
            continue
        # ``examples/`` itself is discovered only for the files directly in it.
        if _is_code_file(path) and not any(
            path.is_relative_to(d) for d in discovered if d != examples
        ):
            missed.add(path.relative_to(repo_root).as_posix())
    assert not missed, f"Source files that no discovered example dir covers: {sorted(missed)!r}"


def assert_every_discovered_dir_has_taxonomy_entry(
    repo_root: Path, builder: TaxonomyBuilder
) -> None:
    """Each dir returned by discovery must have a matching taxonomy entry.

    This is the load-bearing lookup-key invariant: the ingester keys the
    taxonomy lookup on ``ex_dir.relative_to(repo_root).as_posix()`` for every
    ``ex_dir`` discovery returns. If the builder emits a different path shape,
    the ingester silently loses metadata.
    """
    entries = builder.build_from_directory(repo_root, repo="fixture", commit_sha="SYNTHETIC")
    lookup = {entry.path: entry for entry in entries}
    discovered = _iter_discovered_dirs(repo_root)
    missing: list[str] = []
    for ex_dir in discovered:
        rel = ex_dir.relative_to(repo_root).as_posix()
        # Root fallback keys under "." — synthesised by the ingester, not the
        # builder. Skip that case here.
        if rel == ".":
            continue
        if rel not in lookup:
            missing.append(rel)
    assert not missing, (
        f"Taxonomy lookup missing entries for discovered dirs under {repo_root}: "
        f"missing={missing!r}; available_paths={sorted(lookup)!r}"
    )


def assert_no_junk_entries(
    repo_root: Path,
    builder: TaxonomyBuilder,
    forbidden: Iterable[str] = ("src", "tests", "docs", "scripts"),
) -> None:
    """No taxonomy entry may have a top-level path component in ``forbidden``.

    Guards against the root-level fallback emitting entries for ``src/``,
    ``tests/``, ``docs/``, etc. when a packaged project falls through the
    dispatch.
    """
    entries = builder.build_from_directory(repo_root, repo="fixture", commit_sha="SYNTHETIC")
    forbidden_set = set(forbidden)
    junk: list[str] = []
    for entry in entries:
        first_component = entry.path.split("/", 1)[0]
        if first_component in forbidden_set:
            junk.append(entry.path)
    assert not junk, (
        f"Found junk taxonomy entries under {repo_root} whose top-level path "
        f"component is in {sorted(forbidden_set)!r}: {junk!r}"
    )


def _has_source_code(repo_root: Path, entry_path: str) -> bool:
    path = repo_root / entry_path
    # An entry can be for one file, as in a flat ``examples/foundational/``.
    files = _example_code_files(path, repo_root) if is_plain_dir(path) else [path]
    return any(f.suffix in _SOURCE_EXTENSIONS for f in files)


def assert_capability_tags_non_empty(repo_root: Path, builder: TaxonomyBuilder) -> None:
    """Every example with source code must carry at least one capability tag.

    Entries without tags degrade search filter/rank quality; if the whole
    builder output is tagless, capability-tag derivation is broken. An example
    that holds only config (``group/two/config.yaml``) has nothing to infer from.
    """
    entries = builder.entries
    assert entries, "Builder has no accumulated entries to check for capability tags"
    tagless = [
        entry.path
        for entry in entries
        if not entry.capabilities and _has_source_code(repo_root, entry.path)
    ]
    assert not tagless, f"Taxonomy entries with empty capability_tags: {tagless!r}"
