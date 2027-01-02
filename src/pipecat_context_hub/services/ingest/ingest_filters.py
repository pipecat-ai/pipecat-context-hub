"""Per-file ingest filters shared by ``source_ingest.py`` and ``github_ingest.py``.

The two ingesters walk the *same* cloned TypeScript/JavaScript trees
independently and for different corpora: ``source_ingest.py`` builds the
symbol-level ``content_type="source"`` chunks behind ``search_api`` /
``get_code_snippet``; ``github_ingest.py`` builds the raw-text
``content_type="code"`` chunks behind ``search_examples``. A per-file
exclusion or dedup rule added to only one silently leaves the same noise in
the other's results.

That's exactly what happened: Storybook-fixture exclusion and
byte-identical-file dedup (``.stories.ts(x)`` files, and a shadcn-style
registry component vendored byte-for-byte into a demo app under the same
repo) were added to ``source_ingest.py`` only. A live end-to-end refresh
against ``pipecat-ai/pipecat-ui`` after it went public found both problems
still present in ``search_examples`` results — the fixture file and the
vendored duplicate were never filtered from ``github_ingest.py``'s
independent file walk. These two helpers are the single source of truth for
both ingesters going forward, so a future fix here can't drift the same way.

The same module owns ``is_plain_file`` / ``is_plain_dir``, the one rule for which
filesystem entries an example walk may discover and follow (real files and
directories, never a symlink or junction). ``github_ingest.py``, ``taxonomy.py``
and ``source_ingest.py`` all apply it to the entries they discover.

That is a different question from containment, which is deliberately a separate,
defense-in-depth rule: the per-file ``resolve()``-within-root checks still run at
the code/TypeScript/RST/``.pyi`` read sites in ``github_ingest.py`` and
``source_ingest.py`` and, for the version files, in ``pipecat_versions._is_safe_file``,
so a path that slips past discovery (a linked parent, a race) still cannot leave
the clone there. The ``taxonomy.py`` README and ``.py`` readers and the README
fallback under the clone root have no ``resolve()`` check and rely on
``is_plain_file`` alone.

``list_dir`` and ``walk`` are the only ways an ingester lists a directory of a clone.
``Path.rglob`` and ``Path.glob`` leave out a directory that they cannot list without a
word, and the predicates call an entry that they cannot look at neither a file nor a
directory. The repo would then count as completely indexed.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path

from pipecat_context_hub.shared.paths import is_reparse_link

# Storybook Component Story Format files. Fixture/demo code co-located next
# to the real component they document, not excludable by directory the way
# tests/examples dirs are.
_STORYBOOK_SUFFIXES: tuple[str, ...] = (".stories.ts", ".stories.tsx")


def is_plain_file(path: Path) -> bool:
    """True for a regular file that is not a link. Never raises.

    The discovery rule only: it does not check the file lies inside the clone
    (that is the separate ``resolve()``-within-root containment check).

    One ``lstat`` (does not follow links), so it can neither be fooled by nor
    trip over a link's target. ``Path.is_file()`` follows the link first and, on
    Python 3.11-3.13, raises ``PermissionError`` for a link into a directory the
    user cannot traverse (3.14 returns False), which aborts the whole refresh
    just as a dangling link did.
    """
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except (OSError, ValueError):
        return False


def is_plain_dir(path: Path) -> bool:
    """True for a real directory that is not a symlink or Windows junction. Never raises.

    The discovery rule for every directory an ingester treats as an example (or
    as the ``examples/`` tree holding them); containment of the files read from
    it is the separate ``resolve()``-within-root check. A committed directory
    symlink can point outside the clone, so following it reads files that were
    never part of the repo; ``github_ingest`` and the taxonomy builder must
    refuse the same ones, or one indexes what the other skipped.

    Only the final path component is inspected: a real directory reached through
    a linked *parent* still passes, so a caller must validate each ancestor it
    does not already trust (``examples/`` before ``examples/foundational``).
    """
    try:
        return not is_reparse_link(path) and stat.S_ISDIR(path.lstat().st_mode)
    except (OSError, ValueError):
        return False


#: What the ingest of a clone misses, with the reason: directories that could not be listed,
#: entries that could not be looked at, and files that could not be read. By path, so that
#: each is one error, however many readers it has.
Unlisted = dict[Path, Exception]


def list_dir(directory: Path, unlisted: Unlisted | None = None) -> list[Path]:
    """The entries of *directory* except ``.git``, sorted.

    No commit can hold a path with that name, so whatever has it is git's own: the
    repository of the clone, or the link of a submodule. Git also changes it at any time,
    with the garbage collection that a fetch leaves running.

    A directory that cannot be listed, and an entry that cannot be looked at, is added to
    *unlisted* and left out. Without *unlisted* the ``OSError`` is raised.

    That includes an entry that vanished after its name was read. Nothing else may change a
    clone during a refresh, so the files are then not those of the commit.
    """
    entries: list[Path] = []
    try:
        names = os.listdir(directory)
        # Without the right to search it, the names are there but every ``lstat`` fails.
        # One error for the directory says more than one for each entry.
        os.lstat(os.path.join(directory, "."))
    except OSError as exc:
        if unlisted is None:
            raise
        unlisted[directory] = exc
        return entries
    for name in names:
        if name == ".git":
            continue
        path = directory / name
        try:
            os.lstat(path)
        except OSError as exc:
            if unlisted is None:
                raise
            unlisted[path] = exc
        else:
            entries.append(path)
    return sorted(entries)


def walk(
    directory: Path,
    unlisted: Unlisted | None = None,
    *,
    skip: Callable[[Path], bool] = lambda _: False,
) -> list[Path]:
    """Everything under *directory* except ``.git``, sorted, as ``rglob("*")`` finds it.

    It enters real directories only (``is_plain_dir``), and none that *skip* names, so one
    that nobody would read is not reported either. See ``list_dir`` for *unlisted*.
    """
    found: list[Path] = []
    pending = [directory]
    while pending:
        for path in list_dir(pending.pop(), unlisted):
            found.append(path)
            if is_plain_dir(path) and not skip(path):
                pending.append(path)
    return sorted(found)


def read_file(path: Path, unlisted: Unlisted | None = None) -> str | None:
    """The text of *path*, or None if it cannot be read. See ``list_dir`` for *unlisted*."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        if unlisted is None:
            raise
        unlisted[path] = exc
        return None


def unlisted_errors(unlisted: Unlisted, root: Path) -> dict[Path, str]:
    """The ingest error for each path of the clone *root* that is in *unlisted*."""
    return {
        path: f"Error reading {path.relative_to(root).as_posix()}: {unlisted[path]}"
        for path in sorted(unlisted)
    }


def is_storybook_file(path: Path) -> bool:
    """True for a Storybook CSF fixture (``*.stories.ts`` / ``*.stories.tsx``)."""
    return path.name.endswith(_STORYBOOK_SUFFIXES)


# The suffixes of config and data, which hold no program.
DATA_SUFFIXES: frozenset[str] = frozenset({".json", ".yaml", ".yml", ".toml"})

# By form, not by exact name: a tool can put a branch, project, platform or environment into the
# name, and write another suffix (``conda-lock --lockfile``). Another ``*.lock.*`` can be config.
# ``uv.lock`` or ``yarn.lock`` is never a candidate: its suffix does not count as code.
_LOCKFILE_RE = re.compile(
    rf"""
    (?: package-lock | npm-shrinkwrap
      | shrinkwrap                      # pnpm before version 3
      | pnpm-lock (?: \..+ )?           # one for each git branch: gitBranchLockfile
      | packages (?: \..+ )? \.lock     # NuGet, also one for each project
      | (?: .+\. )? conda-lock
      | conda-[^.]+ \.lock              # conda-lock, rendered for one platform
    ) (?: {"|".join(re.escape(suffix) for suffix in sorted(DATA_SUFFIXES))} )
    | pylock (?: \.[^.]+ )? \.toml      # PEP 751: a name without a dot
    """,
    re.VERBOSE,
)


def is_lockfile(path: Path) -> bool:
    """True for a dependency lockfile: generated, and as long as hundreds of chunks."""
    return _LOCKFILE_RE.fullmatch(path.name) is not None


def hash_source(text: str) -> str:
    """Content hash used to detect byte-identical files vendored at multiple
    paths within the same repo (e.g. a shadcn-style registry component also
    copied into a demo app).

    Hashed on raw file text, before any chunk rendering: a rendered chunk's
    ``content`` typically embeds the file's own path (e.g. a "Module: <path>"
    header), so it differs even between byte-identical files and can't be
    used for this comparison.

    ``github_ingest.py`` compares the suffix too, because it takes the language and the
    tags of an example from it. ``source_ingest.py`` need not: it keeps the symbols of a
    file, and equal text declares the same ones.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
