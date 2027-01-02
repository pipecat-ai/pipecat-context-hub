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
    _ROOT_FALLBACK_SKIP_ROOT_DIRS,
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


def assert_discovery_yields_code_files(repo_root: Path) -> None:
    """At least one discovered example dir must have source code that ingest indexes.

    Catches the original regression where the discovery layer silently stopped
    returning anything (e.g. because ``examples/foundational/`` was removed and
    no fallback fired). Config alone does not count: the other invariants check what
    there is, so they pass on a repo whose examples have lost all their source code.
    """
    discovered = _iter_discovered_dirs(repo_root)
    assert discovered, f"No example dirs discovered under {repo_root}"
    files = [f for d in discovered for f in _example_code_files(d, repo_root, discovered)]
    assert any(f.suffix in _SOURCE_EXTENSIONS for f in files), (
        f"No discovered example dir under {repo_root} has source code to index, "
        f"with extensions {sorted(_SOURCE_EXTENSIONS)}; discovered={discovered!r}"
    )


# Which source files must be in an example, by the layout of the repo. ``parts`` is the path of a
# file from the repo root. ``.git`` and ``_SKIP_DIRS`` are left out before, at every depth and in
# every layout. Each rule says all that its layout leaves out, so a name or a dot that counts in
# one layout has no effect in another.


def _must_have_beside_examples_dir(parts: tuple[str, ...]) -> bool:
    """``_discover_under_examples``: all in ``examples/``, hidden or not, and nothing beside it."""
    return parts[0] == "examples"


def _is_example_folder(name: str) -> bool:
    return not name.startswith(".") and name not in _NON_EXAMPLE_ROOT_DIRS


def _must_have_in_root_level_folders(parts: tuple[str, ...], split: set[str]) -> bool:
    """``_discover_root_level_examples``: files directly in the root, and all in example folders.

    ``_split_group`` leaves out the hidden subfolders of the folders in *split*.
    """
    if len(parts) == 1:
        return True
    is_in_hidden_subfolder = len(parts) > 2 and parts[1].startswith(".")
    return _is_example_folder(parts[0]) and not (parts[0] in split and is_in_hidden_subfolder)


def _must_have_in_only_root(parts: tuple[str, ...]) -> bool:
    """``_example_files`` of the root alone: all, hidden or not, but its non-source folders."""
    return len(parts) == 1 or parts[0] not in _ROOT_FALLBACK_SKIP_ROOT_DIRS


def assert_no_example_dir_missed(repo_root: Path) -> None:
    """Every source file that is part of an example must be a file of a discovered one.

    The other invariants check only what discovery returns, so they passed while
    26 of the 41 folders of pipecat-examples were missing. What ingest reads as source
    code is ingest's own rule here. The layout and the choice of the folders are checked
    without the discovery code. Only which folders are split is taken from its result:
    this check is about missing files, not about how they are grouped.
    """
    discovered = _iter_discovered_dirs(repo_root)
    # By name, here and below: Windows paths that differ only in case are equal.
    indexed = {
        f.relative_to(repo_root).as_posix()
        for d in discovered
        for f in _example_code_files(d, repo_root, discovered)
    }
    never_read = {".git", *_SKIP_DIRS}
    code_files = [
        parts
        for path in repo_root.rglob("*")
        if path.suffix in _CODE_EXTENSIONS
        and never_read.isdisjoint(parts := path.relative_to(repo_root).parts)
        and _is_code_file(path)
    ]
    source_files = [parts for parts in code_files if Path(parts[-1]).suffix in _SOURCE_EXTENSIONS]

    if any(p.name == "examples" and is_plain_dir(p) for p in repo_root.iterdir()):
        wanted = [p for p in source_files if _must_have_beside_examples_dir(p)]
    elif any(len(p) == 2 and _is_example_folder(p[0]) for p in code_files):
        example_parts = [d.relative_to(repo_root).parts for d in discovered]
        split = {parts[0] for parts in example_parts if len(parts) == 2}
        wanted = [p for p in source_files if _must_have_in_root_level_folders(p, split)]
    else:
        wanted = [p for p in source_files if _must_have_in_only_root(p)]

    missed = {"/".join(parts) for parts in wanted} - indexed
    assert not missed, f"Source files that no discovered example has: {sorted(missed)!r}"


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


def _has_source_code(repo_root: Path, discovered: list[Path], entry_path: str) -> bool:
    path = repo_root / entry_path
    # An entry can be for one file, as in a flat ``examples/foundational/``.
    files = _example_code_files(path, repo_root, discovered) if is_plain_dir(path) else [path]
    return any(f.suffix in _SOURCE_EXTENSIONS for f in files)


def assert_capability_tags_non_empty(repo_root: Path, builder: TaxonomyBuilder) -> None:
    """Every example with source code must carry at least one capability tag.

    Entries without tags degrade search filter/rank quality; if the whole
    builder output is tagless, capability-tag derivation is broken. An example
    that holds only config (``group/two/config.yaml``) has nothing to infer from.
    """
    entries = builder.entries
    assert entries, "Builder has no accumulated entries to check for capability tags"
    discovered = _iter_discovered_dirs(repo_root)
    tagless = [
        entry.path
        for entry in entries
        if not entry.capabilities and _has_source_code(repo_root, discovered, entry.path)
    ]
    assert not tagless, f"Taxonomy entries with empty capability_tags: {tagless!r}"
