"""Source ingester using Python AST and TypeScript tree-sitter extraction.

Walks a cloned repo's ``src/`` packages (from GitHubRepoIngester's clone),
extracts API metadata via AST (Python) or regex (TypeScript), and produces
ChunkedRecord objects with content_type="source".
One SourceIngester instance per repo slug.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from git import Repo as GitRepo

from pipecat_context_hub.services.ingest.ast_extractor import (
    ClassInfo,
    FunctionInfo,
    MethodInfo,
    ModuleInfo,
    build_signature,
    extract_module_info,
)
from pipecat_context_hub.services.ingest.github_ingest import (
    _FRAMEWORK_REPO,
    _extract_pipecat_version,
    describe_framework_checkout,
)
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
from pipecat_context_hub.services.ingest.rst_type_parser import parse_rst_types
from pipecat_context_hub.services.ingest.ts_tree_sitter_parser import (
    TsDeclaration,
    parse_ts_source,
)
from pipecat_context_hub.shared.interfaces import FatalIndexError
from pipecat_context_hub.shared.types import ChunkedRecord, IngestResult

if TYPE_CHECKING:
    from pipecat_context_hub.shared.config import HubConfig
    from pipecat_context_hub.shared.interfaces import IndexWriter

logger = logging.getLogger(__name__)

# Directories to skip when walking the pipecat source tree.
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        "tests",
        "test",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)

# Directories to skip when walking TypeScript repos.
_TS_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        "tests",
        "test",
        "__tests__",
        "__mocks__",
        "examples",
        ".next",
        ".turbo",
        "coverage",
    }
)

# File extensions treated as TypeScript source.
_TS_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx"})

# Max file size for TS files (skip generated bundles).
_TS_MAX_FILE_BYTES: int = 512_000  # 500 KB

# Minimum body lines for a method/function to get its own chunk.
_MIN_METHOD_LINES = 3

# Repo slug → lazy-loaded method-to-type mapping for .pyi cross-referencing.
# Each entry's value is a module attribute path that resolves to a
# dict[str, list[str]].  Add new repos here as static type maps are created.
_REPO_TYPE_MAP_MODULES: dict[str, tuple[str, str]] = {
    "daily-co/daily-python": (
        "pipecat_context_hub.services.ingest.daily_type_map",
        "ALL_METHOD_TYPES",
    ),
}


def _load_type_map(repo_slug: str) -> dict[str, list[str]] | None:
    """Load the static method-to-type map for *repo_slug*, if one exists."""
    entry = _REPO_TYPE_MAP_MODULES.get(repo_slug)
    if entry is None:
        return None
    mod_path, attr = entry
    import importlib

    mod = importlib.import_module(mod_path)
    result = getattr(mod, attr)
    if not isinstance(result, dict):
        raise TypeError(f"{mod_path}.{attr} is not a dict: {type(result)}")
    return result


def _sanitize_slug(slug: str) -> str:
    """Sanitize a repo slug to a safe directory name.

    Must match the sanitization in GitHubRepoIngester.clone_or_fetch
    so source ingest finds the same clone directory.
    """
    return re.sub(r"[^a-zA-Z0-9_-]", "_", slug)


class SourceIngester:
    """Ingests source code from a single repository as API reference chunks."""

    def __init__(self, config: HubConfig, writer: IndexWriter, repo_slug: str) -> None:
        self._repos_dir = config.storage.data_dir / "repos"
        self._writer = writer
        self._repo_slug = repo_slug

    async def ingest(self) -> IngestResult:
        """Extract API metadata from repo source and index it."""
        start = time.monotonic()
        errors: list[str] = []
        records: list[ChunkedRecord] = []
        # Content hashes of files already processed this run, keyed by raw
        # source text (not rendered chunk content, which always differs by
        # path via its "Module: <path>" header even for byte-identical
        # files) -- see ingest_filters.hash_source.
        seen_source_hashes: set[str] = set()
        duplicate_files_skipped = 0

        # 1. Locate the repo clone
        clone_dir = self._repos_dir / _sanitize_slug(self._repo_slug)

        # Every directory below is listed through this, so that one that cannot be is an
        # error of this repo, never a repo with less in it.
        unlisted: Unlisted = {}
        root_entries = list_dir(clone_dir, unlisted) if clone_dir.is_dir() else []

        # 2. Check for .pyi stubs at repo root BEFORE src/ check.
        # Root-only glob (not recursive) — stubs are at repo root for known
        # targets like daily-python. .pyi files are NOT in _CODE_EXTENSIONS
        # to avoid duplicate indexing by GitHubRepoIngester.
        pyi_files: list[Path] = [f for f in root_entries if f.match("*.pyi") and is_plain_file(f)]

        # 3. Discover Python packages under src/
        src_dir = clone_dir / "src"
        pkg_dirs: list[Path] = []
        if is_plain_dir(src_dir):
            pkg_dirs = [
                d
                for d in list_dir(src_dir, unlisted)
                if is_plain_dir(d)
                and any(f.name == "__init__.py" and is_plain_file(f) for f in list_dir(d, unlisted))
            ]

        # 2b. Check for RST type docs in docs/
        rst_files: list[Path] = []
        docs_dir = clone_dir / "docs"
        if is_plain_dir(docs_dir):
            rst_files = [
                f for f in walk(docs_dir, unlisted) if f.match("*.rst") and is_plain_file(f)
            ]

        # 2c. Detect TypeScript repo (package.json or tsconfig.json at root
        # or in any immediate subdirectory — handles nested-package repos
        # like small-webrtc-prebuilt where TS lives under client/)
        ts_files: list[Path] = []
        is_ts_repo = _has_ts_markers(clone_dir, unlisted)
        if is_ts_repo:
            ts_files = _find_ts_files(clone_dir, unlisted)

        # Nothing to index
        if not pkg_dirs and not pyi_files and not rst_files and not ts_files:
            return IngestResult(
                source=f"source:{self._repo_slug}",
                errors=unlisted_errors(unlisted, clone_dir),
            )

        if pyi_files and not pkg_dirs:
            logger.info(
                "No Python packages in src/, found %d .pyi stubs at root (%s)",
                len(pyi_files),
                self._repo_slug,
            )

        # 3. Get commit SHA
        try:
            commit_sha = GitRepo(str(clone_dir)).head.commit.hexsha
        except Exception as exc:
            return IngestResult(
                source=f"source:{self._repo_slug}",
                errors=[f"Error reading the commit of {self._repo_slug}: {exc}"],
            )

        now = datetime.now(tz=UTC)

        # The Pipecat version that the code of each directory is for. A framework checkout
        # past its release tag holds unreleased APIs, so it has none.
        framework_version: str | None = None
        if self._repo_slug == _FRAMEWORK_REPO:
            tag, commits_ahead = describe_framework_checkout(clone_dir)
            framework_version = tag if commits_ahead == 0 else None
        versions: dict[Path, str | None] = {}

        def add(new_records: list[ChunkedRecord], file: Path) -> None:
            """Collect the records of ``file``, each with the Pipecat version it is for."""
            directory = file.parent
            if directory not in versions:
                versions[directory] = framework_version
                if self._repo_slug != _FRAMEWORK_REPO:
                    try:
                        versions[directory] = _extract_pipecat_version(
                            directory, clone_dir, client_js=False
                        )
                    except OSError as exc:
                        error = f"Error reading the Pipecat version of {self._repo_slug}: {exc}"
                        if error not in errors:  # a file further up is read for each directory
                            errors.append(error)
            if (version := versions[directory]) is not None:
                for record in new_records:
                    record.metadata["pipecat_version_pin"] = version
            records.extend(new_records)

        # 4. Walk each package directory
        total_files = 0
        for pkg_dir in pkg_dirs:
            py_files = _find_python_files(pkg_dir, unlisted)
            total_files += len(py_files)
            logger.info(
                "Found %d Python files in %s (%s)",
                len(py_files),
                pkg_dir.name,
                self._repo_slug,
            )

            for py_file in py_files:
                # Defense in depth beyond the is_plain_file discovery filter: skip
                # symlinks and files that resolve outside the repo
                if py_file.is_symlink():
                    continue
                try:
                    py_file.resolve().relative_to(clone_dir.resolve())
                    source = py_file.read_text(encoding="utf-8", errors="replace")
                except Exception as exc:
                    rel = py_file.relative_to(clone_dir).as_posix()
                    errors.append(f"Error reading {rel}: {exc}")
                    continue

                # Skip files byte-identical to one already processed this run
                # (e.g. a vendored copy of a shared module under a different
                # package path).
                source_hash = hash_source(source)
                if source_hash in seen_source_hashes:
                    duplicate_files_skipped += 1
                    continue
                seen_source_hashes.add(source_hash)

                rel_path_from_src = py_file.relative_to(src_dir).as_posix()
                rel_path = f"src/{rel_path_from_src}"
                module_path = rel_path_from_src.replace("/", ".").removesuffix(".py")
                # Handle __init__.py: module path is the parent package
                if module_path.endswith(".__init__"):
                    module_path = module_path.removesuffix(".__init__")

                try:
                    module_info = extract_module_info(source, module_path)
                except SyntaxError as exc:
                    errors.append(f"SyntaxError in {rel_path}: {exc}")
                    continue
                except Exception as exc:
                    errors.append(f"AST error in {rel_path}: {exc}")
                    continue

                file_records = _build_chunks(
                    module_info=module_info,
                    source=source,
                    rel_path=rel_path,
                    commit_sha=commit_sha,
                    now=now,
                    repo_slug=self._repo_slug,
                )
                add(file_records, py_file)

        # 4b. Index .pyi stubs (fallback path for repos without Python packages)
        # Resolve type map once before the loop.
        pyi_type_map = _load_type_map(self._repo_slug)

        for pyi_file in pyi_files:
            total_files += 1
            try:
                pyi_file.resolve().relative_to(clone_dir.resolve())
                source = pyi_file.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                errors.append(f"Error reading {pyi_file.name}: {exc}")
                continue

            rel_path = pyi_file.name  # e.g., "daily.pyi"
            module_path = pyi_file.stem  # e.g., "daily"

            try:
                module_info = extract_module_info(source, module_path)
            except SyntaxError as exc:
                errors.append(f"SyntaxError in {rel_path}: {exc}")
                continue
            except Exception as exc:
                errors.append(f"AST error in {rel_path}: {exc}")
                continue

            file_records = _build_chunks(
                module_info=module_info,
                source=source,
                rel_path=rel_path,
                commit_sha=commit_sha,
                now=now,
                repo_slug=self._repo_slug,
                type_map=pyi_type_map,
                is_stub=True,
            )
            add(file_records, pyi_file)

        # 4c. Index RST type definitions from docs/
        for rst_file in rst_files:
            try:
                rst_file.resolve().relative_to(clone_dir.resolve())
            except ValueError:
                errors.append(f"RST file escapes repo: {rst_file}")
                continue
            try:
                type_defs = parse_rst_types(rst_file)
            except OSError as exc:
                errors.append(f"Error reading {rst_file.relative_to(clone_dir).as_posix()}: {exc}")
                continue
            if not type_defs:
                continue

            total_files += 1
            rel_path = rst_file.relative_to(clone_dir).as_posix()
            # Derive module_path from repo slug (e.g. "daily-co/daily-python" → "daily").
            # This is intentionally approximate for RST sources — unlike AST chunks
            # where module_path is a dotted Python import path, RST files have no
            # Python import path. The derived name is used for module prefix filtering.
            module_path = self._repo_slug.split("/")[-1].replace("-", "_")
            # Strip common suffixes like "_python" for cleaner module names
            for suffix in ("_python", "_sdk", "_client"):
                if module_path.endswith(suffix):
                    module_path = module_path[: -len(suffix)]
                    break

            for typedef in type_defs:
                chunk_id = hashlib.sha256(
                    f"{self._repo_slug}:{rel_path}:{typedef.name}".encode()
                ).hexdigest()[:24]

                source_url = _make_source_url(
                    self._repo_slug,
                    rel_path,
                    commit_sha,
                    typedef.line_start,
                    typedef.line_end,
                )

                content = typedef.render_content(module_path)

                metadata: dict[str, object] = {
                    "chunk_type": "type_definition",
                    "class_name": typedef.name,
                    "module_path": module_path,
                    "line_start": typedef.line_start,
                    "line_end": typedef.line_end,
                }
                if typedef.fields:
                    metadata["fields"] = [
                        {"key": f.key, "value_type": f.value_type} for f in typedef.fields
                    ]
                elif typedef.alternatives:
                    # Flatten all alternative fields into a single list for search.
                    # Alternative grouping is intentionally discarded — the index
                    # treats all fields as equally valid keys for this type.
                    # Flatten all alternative fields for search
                    all_fields: list[dict[str, str]] = []
                    for alt in typedef.alternatives:
                        all_fields.extend({"key": f.key, "value_type": f.value_type} for f in alt)
                    metadata["fields"] = all_fields
                if typedef.rst_refs:
                    metadata["rst_refs"] = typedef.rst_refs

                typedef_record = ChunkedRecord(
                    chunk_id=chunk_id,
                    content=content,
                    content_type="source",
                    source_url=source_url,
                    repo=self._repo_slug,
                    path=rel_path,
                    commit_sha=commit_sha,
                    indexed_at=now,
                    metadata=metadata,
                )
                add([typedef_record], rst_file)

            logger.info(
                "RST type ingest (%s): file=%s types=%d",
                self._repo_slug,
                rel_path,
                len(type_defs),
            )

        # 4d. Index TypeScript source files
        if ts_files:
            logger.info(
                "Found %d TypeScript files in %s",
                len(ts_files),
                self._repo_slug,
            )
            total_files += len(ts_files)
            # Process shallower paths first: when byte-identical content is
            # later found at a deeper path (e.g. a registry component also
            # vendored into a demo app's src tree), the shallower/more-likely
            # canonical location is the one kept by the dedup check below,
            # not whichever happened to sort alphabetically first.
            for ts_file in sorted(
                ts_files, key=lambda p: (len(p.relative_to(clone_dir).parts), p.as_posix())
            ):
                try:
                    ts_file.resolve().relative_to(clone_dir.resolve())
                    # Skip oversized files (e.g. generated bundles)
                    if ts_file.stat().st_size > _TS_MAX_FILE_BYTES:
                        continue
                    ts_source = ts_file.read_text(encoding="utf-8", errors="replace")
                except Exception as exc:
                    rel = ts_file.relative_to(clone_dir).as_posix()
                    errors.append(f"Error reading TS file {rel}: {exc}")
                    continue

                # Skip files byte-identical to one already processed this run
                # (e.g. a shadcn-style registry component vendored,
                # byte-for-byte, into a demo app under the same repo).
                source_hash = hash_source(ts_source)
                if source_hash in seen_source_hashes:
                    duplicate_files_skipped += 1
                    continue
                seen_source_hashes.add(source_hash)

                declarations = parse_ts_source(
                    ts_source,
                    is_tsx=ts_file.suffix == ".tsx",
                )
                if not declarations:
                    continue

                rel_path = ts_file.relative_to(clone_dir).as_posix()
                # Module path: strip extension, keep / separator (TS convention)
                module_path = rel_path.removesuffix(ts_file.suffix)

                ts_records = _build_ts_chunks(
                    declarations=declarations,
                    source=ts_source,
                    rel_path=rel_path,
                    module_path=module_path,
                    commit_sha=commit_sha,
                    now=now,
                    repo_slug=self._repo_slug,
                )
                add(ts_records, ts_file)

            logger.info(
                "TypeScript source ingest (%s): files=%d chunks=%d",
                self._repo_slug,
                len(ts_files),
                sum(1 for r in records if r.metadata.get("language") == "typescript"),
            )

        if duplicate_files_skipped:
            logger.info(
                "Skipped %d byte-identical duplicate file(s) during source ingest (%s)",
                duplicate_files_skipped,
                self._repo_slug,
            )

        errors.extend(unlisted_errors(unlisted, clone_dir))

        # 5. Batch upsert
        upserted = 0
        if records:
            try:
                upserted = await self._writer.upsert(records)
            except FatalIndexError:
                # Corrupt index (post-write HNSW guard): abort the refresh
                # rather than keep writing into it. See DocsCrawler.ingest.
                raise
            except Exception as exc:
                errors.append(f"IndexWriter.upsert failed: {exc}")

        duration = round(time.monotonic() - start, 3)
        logger.info(
            "Source ingest (%s): files=%d chunks=%d upserted=%d errors=%d duration=%.1fs",
            self._repo_slug,
            total_files,
            len(records),
            upserted,
            len(errors),
            duration,
        )
        return IngestResult(
            source=f"source:{self._repo_slug}",
            records_upserted=upserted,
            errors=errors,
            duration_seconds=duration,
        )


def _find_python_files(src_dir: Path, unlisted: Unlisted | None = None) -> list[Path]:
    """Find all .py files under src_dir, skipping test dirs."""
    files: list[Path] = []
    for p in walk(src_dir, unlisted, skip=lambda d: d.name in _SKIP_DIRS):
        if not p.match("*.py") or not is_plain_file(p):
            continue
        if any(part in _SKIP_DIRS for part in p.relative_to(src_dir).parts):
            continue
        files.append(p)
    return files


def _has_ts_markers(clone_dir: Path, unlisted: Unlisted | None = None) -> bool:
    """Check if a repo contains TypeScript markers (package.json or tsconfig.json).

    Checks both the repo root and immediate subdirectories to handle
    nested-package repos like ``small-webrtc-prebuilt`` where TS source
    lives under ``client/``.
    """
    if not clone_dir.is_dir():
        return False

    def marked(entries: list[Path]) -> bool:
        return any(
            p.name in ("package.json", "tsconfig.json") and is_plain_file(p) for p in entries
        )

    entries = list_dir(clone_dir, unlisted)
    # Immediate subdirectories too (not recursive — avoids node_modules)
    return marked(entries) or any(
        marked(list_dir(child, unlisted))
        for child in entries
        if child.name not in _TS_SKIP_DIRS and is_plain_dir(child)
    )


def _find_ts_files(clone_dir: Path, unlisted: Unlisted | None = None) -> list[Path]:
    """Find TypeScript source files in a repo, skipping non-source dirs.

    Discovers ``.ts`` and ``.tsx`` files, excluding node_modules, dist,
    build, tests, and examples directories.  Also excludes ``.d.ts`` type
    declarations and ``*.stories.ts(x)`` Storybook fixtures, which are
    typically co-located next to the real component rather than under a
    skippable directory.
    """
    files: list[Path] = []
    entries = walk(clone_dir, unlisted, skip=lambda d: d.name in _TS_SKIP_DIRS)
    for ext in (".ts", ".tsx"):
        for p in entries:
            if not p.match(f"*{ext}") or not is_plain_file(p):
                continue
            rel_parts = p.relative_to(clone_dir).parts
            if any(part in _TS_SKIP_DIRS for part in rel_parts):
                continue
            # Skip .d.ts files (type declarations — usually boilerplate)
            if p.name.endswith(".d.ts"):
                continue
            # Skip Storybook CSF files (*.stories.ts / *.stories.tsx) — they're
            # fixture/demo code co-located next to the real component, not
            # excludable by directory like the examples/tests skip above.
            # Shared with github_ingest.py's independent file walk via
            # is_storybook_file() -- see ingest_filters.py's module docstring
            # for why this can't live as a local check in just one ingester.
            if is_storybook_file(p):
                continue
            files.append(p)
    return files


def _make_chunk_id(
    repo_slug: str,
    module_path: str,
    chunk_type: str,
    class_name: str,
    method_name: str,
    commit_sha: str,
    line_start: int = 0,
) -> str:
    """Deterministic chunk ID scoped to repo."""
    key = f"source:{repo_slug}:{module_path}:{chunk_type}:{class_name}:{method_name}:{commit_sha}:{line_start}"
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def _make_source_url(
    repo_slug: str, rel_path: str, commit_sha: str, line_start: int, line_end: int
) -> str:
    """Build GitHub source URL with line range.

    ``rel_path`` must be relative to the repo root (e.g. ``src/pipecat/foo.py``
    or ``daily.pyi``), not relative to ``src/``.
    """
    base = f"https://github.com/{repo_slug}/blob/{commit_sha}/{rel_path}"
    if line_start and line_end:
        return f"{base}#L{line_start}-L{line_end}"
    return base


def _build_chunks(
    *,
    module_info: ModuleInfo,
    source: str,
    rel_path: str,
    commit_sha: str,
    now: datetime,
    repo_slug: str,
    type_map: dict[str, list[str]] | None = None,
    is_stub: bool = False,
) -> list[ChunkedRecord]:
    """Build ChunkedRecord list from extracted module info."""
    records: list[ChunkedRecord] = []
    mp = module_info.module_path

    # Pipecat-internal imports for propagation to class/method chunks.
    # Module overview retains the full imports list unchanged.
    # Include both absolute pipecat imports and relative imports (from . / from ..)
    # since relative imports within pipecat packages are also pipecat-internal.
    pipecat_imports = [i for i in module_info.imports if "pipecat" in i or i.startswith("from .")]

    # --- Module overview chunk ---
    module_content = _build_module_overview(module_info)
    records.append(
        ChunkedRecord(
            chunk_id=_make_chunk_id(
                repo_slug, mp, "module_overview", "", "", commit_sha, line_start=1
            ),
            content=module_content,
            content_type="source",
            source_url=_make_source_url(
                repo_slug, rel_path, commit_sha, 1, len(source.splitlines())
            ),
            repo=repo_slug,
            path=rel_path,
            commit_sha=commit_sha,
            indexed_at=now,
            metadata={
                "module_path": mp,
                "chunk_type": "module_overview",
                "class_name": "",
                "method_name": "",
                "base_classes": [],
                "method_signature": "",
                "is_dataclass": False,
                "is_abstract": False,
                "language": "python",
                "line_start": 1,
                "line_end": len(source.splitlines()),
                "imports": module_info.imports,
            },
        )
    )

    # --- Class chunks ---
    for cls in module_info.classes:
        # Class overview
        class_content = _build_class_overview(cls, mp)
        records.append(
            ChunkedRecord(
                chunk_id=_make_chunk_id(
                    repo_slug,
                    mp,
                    "class_overview",
                    cls.name,
                    "",
                    commit_sha,
                    line_start=cls.line_start,
                ),
                content=class_content,
                content_type="source",
                source_url=_make_source_url(
                    repo_slug, rel_path, commit_sha, cls.line_start, cls.line_end
                ),
                repo=repo_slug,
                path=rel_path,
                commit_sha=commit_sha,
                indexed_at=now,
                metadata={
                    "module_path": mp,
                    "chunk_type": "class_overview",
                    "class_name": cls.name,
                    "method_name": "",
                    "base_classes": cls.base_classes,
                    "method_signature": "",
                    "is_dataclass": cls.is_dataclass,
                    "is_abstract": any(m.is_abstract for m in cls.methods),
                    "language": "python",
                    "line_start": cls.line_start,
                    "line_end": cls.line_end,
                    "imports": pipecat_imports,
                },
            )
        )

        # Method chunks (only for non-trivial methods; .pyi stubs are
        # always single-line and must be indexed for related_types linkage)
        for method in cls.methods:
            body_lines = method.line_end - method.line_start + 1
            if not is_stub and body_lines < _MIN_METHOD_LINES:
                continue
            method_content = _build_method_chunk(cls, method, mp)
            sig = build_signature(method.name, method.parameters, method.return_type)
            records.append(
                ChunkedRecord(
                    chunk_id=_make_chunk_id(
                        repo_slug,
                        mp,
                        "method",
                        cls.name,
                        method.name,
                        commit_sha,
                        line_start=method.line_start,
                    ),
                    content=method_content,
                    content_type="source",
                    source_url=_make_source_url(
                        repo_slug, rel_path, commit_sha, method.line_start, method.line_end
                    ),
                    repo=repo_slug,
                    path=rel_path,
                    commit_sha=commit_sha,
                    indexed_at=now,
                    metadata={
                        "module_path": mp,
                        "chunk_type": "method",
                        "class_name": cls.name,
                        "method_name": method.name,
                        "base_classes": cls.base_classes,
                        "method_signature": sig,
                        "return_type": method.return_type or "",
                        "is_dataclass": cls.is_dataclass,
                        "is_abstract": method.is_abstract,
                        "language": "python",
                        "line_start": method.line_start,
                        "line_end": method.line_end,
                        "yields": method.yields,
                        "calls": method.calls,
                        "imports": method.imports,
                        **(
                            {"related_types": type_map[method.name]}
                            if type_map and method.name in type_map
                            else {}
                        ),
                    },
                )
            )

    # --- Top-level function chunks ---
    for func in module_info.functions:
        body_lines = func.line_end - func.line_start + 1
        if not is_stub and body_lines < _MIN_METHOD_LINES:
            continue
        func_content = _build_function_chunk(func, mp)
        sig = build_signature(func.name, func.parameters, func.return_type)
        records.append(
            ChunkedRecord(
                chunk_id=_make_chunk_id(
                    repo_slug, mp, "function", "", func.name, commit_sha, line_start=func.line_start
                ),
                content=func_content,
                content_type="source",
                source_url=_make_source_url(
                    repo_slug, rel_path, commit_sha, func.line_start, func.line_end
                ),
                repo=repo_slug,
                path=rel_path,
                commit_sha=commit_sha,
                indexed_at=now,
                metadata={
                    "module_path": mp,
                    "chunk_type": "function",
                    "class_name": "",
                    "method_name": func.name,
                    "base_classes": [],
                    "method_signature": sig,
                    "return_type": func.return_type or "",
                    "is_dataclass": False,
                    "is_abstract": False,
                    "language": "python",
                    "line_start": func.line_start,
                    "line_end": func.line_end,
                    "yields": func.yields,
                    "calls": func.calls,
                    "imports": func.imports,
                    **(
                        {"related_types": type_map[func.name]}
                        if type_map and func.name in type_map
                        else {}
                    ),
                },
            )
        )

    return records


def _build_module_overview(info: ModuleInfo) -> str:
    """Build module overview content."""
    parts: list[str] = [f"# Module: {info.module_path}"]
    if info.docstring:
        parts.append(f"\n{info.docstring}")
    if info.classes:
        parts.append("\n## Classes")
        for cls in info.classes:
            bases = f"({', '.join(cls.base_classes)})" if cls.base_classes else ""
            marker = " [dataclass]" if cls.is_dataclass else ""
            parts.append(f"- {cls.name}{bases}{marker}")
    if info.functions:
        parts.append("\n## Functions")
        for func in info.functions:
            sig = build_signature(func.name, func.parameters, func.return_type)
            parts.append(f"- def {func.name}{sig}")
    return "\n".join(parts)


def _build_class_overview(cls: ClassInfo, module_path: str) -> str:
    """Build class overview content."""
    parts: list[str] = [f"# Class: {cls.name}"]
    parts.append(f"Module: {module_path}")
    if cls.base_classes:
        parts.append(f"Bases: {', '.join(cls.base_classes)}")
    if cls.is_dataclass:
        parts.append("Type: dataclass")
    if cls.docstring:
        parts.append(f"\n{cls.docstring}")

    # Constructor
    init_method = next((m for m in cls.methods if m.name == "__init__"), None)
    if init_method:
        sig = build_signature("__init__", init_method.parameters, init_method.return_type)
        parts.append(
            f"\n## Constructor\n```python\ndef __init__{sig}\n```"
        )  # sig is (params) -> ret
        if init_method.docstring:
            parts.append(init_method.docstring)

    # Methods listing
    other_methods = [m for m in cls.methods if m.name != "__init__"]
    if other_methods:
        parts.append("\n## Methods")
        for m in other_methods:
            sig = build_signature(m.name, m.parameters, m.return_type)
            markers: list[str] = []
            if m.is_abstract:
                markers.append("abstract")
            if any(d == "staticmethod" for d in m.decorators):
                markers.append("static")
            if any(d == "classmethod" for d in m.decorators):
                markers.append("classmethod")
            marker_str = f" [{', '.join(markers)}]" if markers else ""
            parts.append(f"- def {m.name}{sig}{marker_str}")
    return "\n".join(parts)


def _build_method_chunk(cls: ClassInfo, method: MethodInfo, module_path: str) -> str:
    """Build method chunk content with full source."""
    parts: list[str] = [f"# {cls.name}.{method.name}"]
    parts.append(f"Module: {module_path}")
    if method.docstring:
        parts.append(f"\n{method.docstring}")
    parts.append(f"\n```python\n{method.source}\n```")
    if method.yields:
        parts.append(f"\n## Yields\n{', '.join(method.yields)}")
    if method.calls:
        parts.append(f"\n## Calls\n{', '.join(method.calls)}")
    return "\n".join(parts)


def _build_function_chunk(func: FunctionInfo, module_path: str) -> str:
    """Build function chunk content with full source."""
    parts: list[str] = [f"# {func.name}"]
    parts.append(f"Module: {module_path}")
    if func.docstring:
        parts.append(f"\n{func.docstring}")
    parts.append(f"\n```python\n{func.source}\n```")
    if func.yields:
        parts.append(f"\n## Yields\n{', '.join(func.yields)}")
    if func.calls:
        parts.append(f"\n## Calls\n{', '.join(func.calls)}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# TypeScript chunk builders
# ---------------------------------------------------------------------------

# TS kind → index chunk_type mapping (mirrors plan's documented mapping)
_TS_KIND_TO_CHUNK_TYPE: dict[str, str] = {
    "interface": "class_overview",
    "class": "class_overview",
    "type_alias": "type_definition",
    "function": "function",
    "enum": "type_definition",
    "const": "function",
    "method": "method",
    "constructor": "method",
    "getter": "method",
    "setter": "method",
}

# TS kind → human-readable label for snippets
_TS_KIND_LABEL: dict[str, str] = {
    "interface": "Interface",
    "class": "Class",
    "type_alias": "Type",
    "function": "Function",
    "enum": "Enum",
    "const": "Const",
    "method": "Method",
    "constructor": "Constructor",
    "getter": "Getter",
    "setter": "Setter",
}


def _render_ts_snippet(decl: TsDeclaration, module_path: str) -> str:
    """Render a human-readable content string for a TS declaration."""
    kind_label = _TS_KIND_LABEL[decl.kind]

    # Method-specific heading: "Class.method" instead of just "method"
    if decl.class_name:
        heading = f"# {decl.class_name}.{decl.name}"
    else:
        heading = f"# {kind_label}: {decl.name}"

    parts: list[str] = [heading, f"Module: {module_path}"]

    if decl.class_name:
        parts.append(f"Class: {decl.class_name}")
        parts.append(f"Kind: {kind_label}")

    if decl.base_classes and not decl.class_name:
        parts.append(f"Extends: {', '.join(decl.base_classes)}")

    if decl.is_abstract:
        parts.append("Abstract: yes")

    if decl.method_signature:
        parts.append(f"\nSignature: `{decl.method_signature}`")

    if decl.jsdoc:
        parts.append(f"\n{decl.jsdoc}")

    parts.append(f"\n```typescript\n{decl.body}\n```")

    return "\n".join(parts)


def _build_ts_chunks(
    *,
    declarations: list[TsDeclaration],
    source: str,
    rel_path: str,
    module_path: str,
    commit_sha: str,
    now: datetime,
    repo_slug: str,
) -> list[ChunkedRecord]:
    """Build ChunkedRecord list from parsed TypeScript declarations."""
    records: list[ChunkedRecord] = []

    for decl in declarations:
        content = _render_ts_snippet(decl, module_path)
        chunk_type = _TS_KIND_TO_CHUNK_TYPE[decl.kind]

        # For methods: class_name from enclosing class, method_name is the method.
        # For class-like: class_name is the declaration name, no method_name.
        # For top-level functions/types: no class_name, method_name is the name.
        is_class_like = chunk_type == "class_overview"
        is_method = chunk_type == "method"
        if is_method:
            class_name = decl.class_name
            method_name = decl.name
        elif is_class_like:
            class_name = decl.name
            method_name = ""
        else:
            class_name = ""
            method_name = decl.name

        chunk_id = _make_chunk_id(
            repo_slug,
            module_path,
            chunk_type,
            class_name,
            method_name,
            commit_sha,
            line_start=decl.line_start,
        )
        source_url = _make_source_url(
            repo_slug,
            rel_path,
            commit_sha,
            decl.line_start,
            decl.line_end,
        )

        records.append(
            ChunkedRecord(
                chunk_id=chunk_id,
                content=content,
                content_type="source",
                source_url=source_url,
                repo=repo_slug,
                path=rel_path,
                commit_sha=commit_sha,
                indexed_at=now,
                metadata={
                    "module_path": module_path,
                    "chunk_type": chunk_type,
                    "class_name": class_name,
                    "method_name": method_name,
                    "base_classes": decl.base_classes,
                    "method_signature": decl.method_signature,
                    "return_type": decl.return_type,
                    "is_dataclass": False,
                    "is_abstract": decl.is_abstract,
                    "language": "typescript",
                    "line_start": decl.line_start,
                    "line_end": decl.line_end,
                    "imports": decl.imports,
                    "yields": [],
                    "calls": decl.calls,
                },
            )
        )

    return records
