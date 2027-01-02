"""Taxonomy builder for Pipecat examples.

Scans local git clones of pipecat and pipecat-examples to automatically build
taxonomy manifests mapping each example to its foundational class and capability
tags. Fully automated — no manual curation file required.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from pipecat_context_hub.services.ingest.github_ingest import (
    _SKIP_DIRS,
    _discover_root_level_examples,
    _discover_under_examples,
)
from pipecat_context_hub.services.ingest.ingest_filters import (
    Unlisted,
    is_plain_dir,
    is_plain_file,
    list_dir,
    read_file,
    walk,
)
from pipecat_context_hub.shared.types import CapabilityTag, TaxonomyEntry

# ---------------------------------------------------------------------------
# Capability inference patterns
# ---------------------------------------------------------------------------

# Maps import substrings → tag name.  Checked against Python import lines.
_IMPORT_TAG_MAP: dict[str, str] = {
    "daily": "daily",
    "deepgram": "deepgram",
    "openai": "openai",
    "anthropic": "anthropic",
    "elevenlabs": "elevenlabs",
    "cartesia": "cartesia",
    "whisper": "whisper",
    "silero": "silero",
    "langchain": "langchain",
    "riva": "riva",
    "azure": "azure",
    "google": "google",
    "aws": "aws",
    "lmnt": "lmnt",
    "playht": "playht",
    "xtts": "xtts",
    "moondream": "moondream",
    "together": "together",
    "fal": "fal",
    "fastagent": "fastagent",
    "websocket": "websocket",
    "rtvi": "rtvi",
    "twilio": "twilio",
    "vonage": "vonage",
    "gstreamer": "gstreamer",
    "local": "local",
    "livekit": "livekit",
    "gemini": "gemini",
    "groq": "groq",
    "fireworks": "fireworks",
    "noisereduce": "noise-reduction",
    "krisp": "noise-reduction",
}

# Maps class-name substrings → tag name.  Checked against class Foo(...) lines.
_CLASS_TAG_MAP: dict[str, str] = {
    "Pipeline": "pipeline",
    "Transport": "transport",
    "STT": "stt",
    "TTS": "tts",
    "LLM": "llm",
    "ImageGen": "image-generation",
    "Vision": "vision",
    "VAD": "vad",
    "Bot": "bot",
    "Agent": "agent",
}

# Keyword patterns matched against README text (case-insensitive).
_README_TAG_PATTERNS: list[tuple[str, str]] = [
    (r"\binterrupt", "interruptible"),
    (r"\bfunction.?call", "function-calling"),
    (r"\btool.?use", "function-calling"),
    (r"\bvision", "vision"),
    (r"\bimage", "image-generation"),
    (r"\bvoice.?activity", "vad"),
    (r"\bwebsocket", "websocket"),
    (r"\brtvi", "rtvi"),
    (r"\btranscri", "stt"),
    (r"\bspeech.?to.?text", "stt"),
    (r"\btext.?to.?speech", "tts"),
    (r"\bllm\b", "llm"),
    (r"\bpipeline", "pipeline"),
    (r"\btransport", "transport"),
    (r"\bagent", "agent"),
    (r"\bwake.?word", "wake-word"),
    (r"\bdaily\b", "daily"),
    (r"\btwilio\b", "twilio"),
    (r"\blivekit\b", "livekit"),
]

# Directory-name fragments → tag name.
_DIR_TAG_MAP: dict[str, str] = {
    "interruptible": "interruptible",
    "stt": "stt",
    "tts": "tts",
    "llm": "llm",
    "vad": "vad",
    "vision": "vision",
    "websocket": "websocket",
    "rtvi": "rtvi",
    "image": "image-generation",
    "whisper": "whisper",
    "daily": "daily",
    "twilio": "twilio",
    "livekit": "livekit",
    "pipeline": "pipeline",
    "transport": "transport",
    "agent": "agent",
    "wake": "wake-word",
    "function": "function-calling",
    "tool": "function-calling",
    "noise": "noise-reduction",
    "chatbot": "chatbot",
    "storytelling": "storytelling",
}

# An example can have hundreds of nested files, and each of its chunks carries this list.
_MAX_NESTED_KEY_FILES = 20

# Regex to detect a numbered foundational directory like "07-interruptible".
_FOUNDATIONAL_DIR_RE = re.compile(r"^\d{2,}-")

# Override map for compound capability tags derived from topic-directory names.
# Topic layout (pipecat-ai/pipecat post-reorg) uses ``examples/<topic>/<example>/``;
# the topic dir name is a coarse capability label. Most topics pass through
# unchanged, but a handful need an extra synonym/related tag for better recall.
# Keep this map small and documented — do NOT enumerate every topic here.
_TOPIC_TAG_OVERRIDES: dict[str, list[str]] = {
    "function-calling": ["function-calling", "tools"],
    "realtime": ["realtime", "voice-ai"],
}


def _infer_tags_from_topic(topic_name: str) -> list[CapabilityTag]:
    """Derive capability tags from a topic directory name.

    New-layout pipecat examples group code under ``examples/<topic>/``, where
    the topic is a coarse capability label (e.g. ``function-calling``,
    ``realtime``, ``transports``). We expose the topic itself as a tag, and a
    small explicit override map adds related synonyms for a handful of
    compound topics. Unknown topics pass through as a single-tag entry.
    """
    tags_names = _TOPIC_TAG_OVERRIDES.get(topic_name, [topic_name])
    return [_make_tag(name, 1.0, "directory") for name in tags_names]


CapabilitySource = Literal["directory", "readme", "code", "manual"]


def _make_tag(name: str, confidence: float, source: CapabilitySource) -> CapabilityTag:
    return CapabilityTag(name=name, confidence=confidence, source=source)


def _scannable_py_files(
    directory: Path, unlisted: Unlisted | None = None, *, recursive: bool = False
) -> list[Path]:
    """Python files under *directory* that are safe to read, in sorted order.

    Non-regular entries (symlinks, FIFOs, devices) are skipped by ``is_plain_file``,
    the shared discovery rule: a committed symlink can dangle (an absolute path that exists only on the author's machine,
    which makes ``read_text`` raise and abort the whole refresh) or point outside
    the clone. The same rule applies to the README and ``key_files`` listing.
    """
    found = walk(directory, unlisted) if recursive else list_dir(directory, unlisted)
    return [p for p in found if p.match("*.py") and is_plain_file(p)]


def _dedup_tags(tags: list[CapabilityTag]) -> list[CapabilityTag]:
    """Keep highest-confidence tag per name, prefer code > readme > directory."""
    source_priority: dict[str, int] = {"manual": 4, "code": 3, "readme": 2, "directory": 1}
    best: dict[str, CapabilityTag] = {}
    for tag in tags:
        existing = best.get(tag.name)
        if existing is None:
            best[tag.name] = tag
        else:
            # Higher confidence wins; on tie, prefer higher-priority source.
            if tag.confidence > existing.confidence or (
                tag.confidence == existing.confidence
                and source_priority.get(tag.source, 0) > source_priority.get(existing.source, 0)
            ):
                best[tag.name] = tag
    return sorted(best.values(), key=lambda t: (-t.confidence, t.name))


# ---------------------------------------------------------------------------
# Inference helpers
# ---------------------------------------------------------------------------


def _infer_tags_from_directory_name(dirname: str) -> list[CapabilityTag]:
    """Extract tags from a directory name like '07-interruptible' or 'chatbot'."""
    tags: list[CapabilityTag] = []
    lower = dirname.lower()
    for fragment, tag_name in _DIR_TAG_MAP.items():
        if fragment in lower:
            tags.append(_make_tag(tag_name, 1.0, "directory"))
    return tags


def _infer_tags_from_readme(readme_text: str) -> list[CapabilityTag]:
    """Extract tags from README content using keyword patterns."""
    tags: list[CapabilityTag] = []
    lower = readme_text.lower()
    for pattern, tag_name in _README_TAG_PATTERNS:
        if re.search(pattern, lower):
            tags.append(_make_tag(tag_name, 0.8, "readme"))
    return tags


def _infer_tags_from_code(code_text: str) -> list[CapabilityTag]:
    """Extract tags from Python source via imports and class names."""
    tags: list[CapabilityTag] = []
    seen: set[str] = set()
    for line in code_text.splitlines():
        stripped = line.strip()
        # Check imports
        if stripped.startswith(("import ", "from ")):
            for fragment, tag_name in _IMPORT_TAG_MAP.items():
                if fragment in stripped and tag_name not in seen:
                    tags.append(_make_tag(tag_name, 0.9, "code"))
                    seen.add(tag_name)
        # Check class references (both definitions and instantiations)
        for class_fragment, tag_name in _CLASS_TAG_MAP.items():
            if class_fragment in stripped and tag_name not in seen:
                tags.append(_make_tag(tag_name, 0.85, "code"))
                seen.add(tag_name)
    return tags


def _extract_summary_from_readme(readme_text: str) -> str:
    """Extract first non-heading, non-empty paragraph from README as summary."""
    lines = readme_text.strip().splitlines()
    summary_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        # Skip headings and empty lines at the beginning
        if not stripped:
            if summary_lines:
                break
            continue
        if stripped.startswith("#"):
            if summary_lines:
                break
            continue
        summary_lines.append(stripped)
    summary = " ".join(summary_lines)
    # Truncate to a reasonable length
    if len(summary) > 200:
        summary = summary[:197] + "..."
    return summary


def _is_key_file(path: Path) -> bool:
    return (path.suffix == ".py" or path.name in ("README.md", "requirements.txt")) and (
        is_plain_file(path)
    )


def _find_key_files(
    example_dir: Path, path: str, unlisted: Unlisted | None = None, *, nested: bool = True
) -> list[str]:
    """The notable files of an example, as POSIX paths from the repo root.

    *path* is that of *example_dir*, as the entry of the example gives it.

    These are the files directly in it. If no Python file is among them and *nested*
    is set, those in its subfolders follow, the shallowest first. Hidden subfolders
    count only if the other ones hold no Python file.
    """
    direct = [p for p in list_dir(example_dir, unlisted) if _is_key_file(p)]
    if not nested or any(p.suffix == ".py" for p in direct):
        # Windows sorts paths without case, and an index must not depend on that.
        return [(PurePosixPath(path) / n).as_posix() for n in sorted(p.name for p in direct)]

    found = [
        p.relative_to(example_dir)
        for p in walk(example_dir, unlisted, skip=lambda entered: entered.name in _SKIP_DIRS)
        if _is_key_file(p)
    ]
    visible = [p for p in found if not any(part.startswith(".") for part in p.parts)]
    if any(p.suffix == ".py" for p in visible):
        found = visible
    found.sort(key=lambda p: (len(p.parts), p.as_posix()))
    return [(PurePosixPath(path) / p).as_posix() for p in found[:_MAX_NESTED_KEY_FILES]]


@dataclass(frozen=True)
class _Group:
    """What the examples in a root-level folder share. Its README is read once for all."""

    readme_content: str | None
    summary: str


# ---------------------------------------------------------------------------
# TaxonomyBuilder
# ---------------------------------------------------------------------------


class TaxonomyBuilder:
    """Builds taxonomy entries by scanning local directory structures.

    Operates on three layouts:
    - **pipecat main, legacy (pre-reorg)** (contains
      ``examples/foundational/NN-name/``): each numbered subdirectory
      becomes a foundational-class entry. ``foundational_class`` is now
      deprecated but still populated for these legacy entries.
    - **pipecat main, topic-based (current)** (contains
      ``examples/<topic>/<example>/``): each discovered example dir becomes
      an entry; ``foundational_class`` stays ``None``. Capability tags are
      derived from the topic dir name (see ``_TOPIC_TAG_OVERRIDES``).
    - **pipecat-examples** (contains project-level examples):
      each top-level subdirectory becomes an entry with capability tags, or,
      if it only groups examples, each of its own subdirectories does.
    """

    def __init__(self, unlisted: Unlisted | None = None) -> None:
        """*unlisted* receives what cannot be listed or read (see ``list_dir``)."""
        self._entries: list[TaxonomyEntry] = []
        self._unlisted = unlisted

    # -- public API --------------------------------------------------------

    def build_from_foundational(
        self,
        root: Path,
        *,
        repo: str = "pipecat-ai/pipecat",
        commit_sha: str | None = None,
    ) -> list[TaxonomyEntry]:
        """Scan a ``examples/foundational/`` tree and produce entries.

        Handles two layouts:
        - **Subdirectory-per-example**: ``01-say-one-thing/bot.py``
        - **Flat file-per-example**: ``01-say-one-thing.py``

        Args:
            root: Path to the ``examples/foundational/`` directory.
            repo: GitHub repo slug.
            commit_sha: Optional commit SHA for provenance.

        Returns:
            List of TaxonomyEntry objects, one per subdirectory or flat file.
        """
        entries: list[TaxonomyEntry] = []
        if not is_plain_dir(root):
            return entries
        for child in list_dir(root, self._unlisted):
            if is_plain_dir(child):
                entry = self._build_entry_for_foundational(child, repo=repo, commit_sha=commit_sha)
                entries.append(entry)
            elif child.suffix == ".py" and is_plain_file(child):
                entry = self._build_entry_for_foundational_file(
                    child, repo=repo, commit_sha=commit_sha
                )
                entries.append(entry)
        self._entries.extend(entries)
        return entries

    def build_entry_for_repo_root(
        self,
        root: Path,
        *,
        repo: str = "unknown",
        commit_sha: str | None = None,
    ) -> TaxonomyEntry:
        """Build a single TaxonomyEntry treating the repo root as the example.

        Used for single-project repos where the root IS the example (e.g.
        ``src/``-layout packages).  The returned entry uses ``path="."`` so the
        ingester's taxonomy lookup succeeds when
        ``_discover_root_level_examples`` falls back to repo root.
        """
        entry = self._build_entry_for_example(
            root,
            repo_root=root,
            repo=repo,
            commit_sha=commit_sha,
        )
        self._entries.append(entry)
        return entry

    def build_from_examples_repo(
        self,
        root: Path,
        *,
        repo: str = "pipecat-ai/pipecat-examples",
        commit_sha: str | None = None,
    ) -> list[TaxonomyEntry]:
        """Scan a pipecat-examples repo root and produce entries.

        ``github_ingest._discover_root_level_examples`` names the examples, so
        that each one it returns has an entry. Of its fallback, the repo root
        itself, there is no entry here: see ``build_entry_for_repo_root``.

        Args:
            root: Path to the repo root directory.
            repo: GitHub repo slug.
            commit_sha: Optional commit SHA for provenance.

        Returns:
            List of TaxonomyEntry objects, one per example.
        """
        if not is_plain_dir(root):
            return []
        examples = [d for d in _discover_root_level_examples(root, self._unlisted) if d != root]
        groups = {
            folder: self._read_group(folder) for folder in {d.parent for d in examples} - {root}
        }
        entries = [
            self._build_entry_for_example(
                ex_dir,
                repo_root=root,
                repo=repo,
                commit_sha=commit_sha,
                group=groups.get(ex_dir.parent),
            )
            for ex_dir in examples
        ]
        self._entries.extend(entries)
        return entries

    def build_from_topic_dirs(
        self,
        examples_dir: Path,
        *,
        repo: str = "pipecat-ai/pipecat",
        commit_sha: str | None = None,
    ) -> list[TaxonomyEntry]:
        """Scan a topic-based ``examples/<topic>/<example>/`` tree.

        Mirrors ``github_ingest._discover_under_examples`` exactly: if
        ``<topic>`` contains direct code files, emit one entry for
        ``<topic>``; otherwise emit one entry per subdirectory under
        ``<topic>``. Every emitted entry has
        ``path == ex_dir.relative_to(repo_root).as_posix()`` where
        ``repo_root`` is the parent of ``examples_dir``.

        Args:
            examples_dir: Path to the ``examples/`` directory.
            repo: GitHub repo slug.
            commit_sha: Optional commit SHA for provenance.
        """
        repo_root = examples_dir.parent
        entries = self._scan_topic_tree(
            examples_dir, repo_root=repo_root, repo=repo, commit_sha=commit_sha
        )
        self._entries.extend(entries)
        return entries

    def build_from_directory(
        self,
        root: Path,
        *,
        repo: str = "unknown",
        commit_sha: str | None = None,
    ) -> list[TaxonomyEntry]:
        """Generic scan: auto-detects layout by sniffing the tree.

        Dispatch order:

        1. If ``examples/foundational/`` is a real directory (a symlink or
           junction is treated as absent), scan the legacy foundational tree
           **and** walk any non-foundational sibling dirs under ``examples/``
           as topic-layout entries (preserves the ``v0.0.96``-era mixed layout
           where ``examples/foundational/`` lives alongside
           ``examples/simple-chatbot/``).
        2. Else if ``examples/`` is a real directory (a symlink or junction is
           treated as absent) with any real subdirs, treat as a pure
           topic-based layout (current pipecat main).
        3. Else fall back to ``build_from_examples_repo(root)`` for the
           ``pipecat-examples`` layout where each top-level dir is an
           example or a group of them.

        Args:
            root: Path to the repo root.
            repo: GitHub repo slug.
            commit_sha: Optional commit SHA for provenance.

        Returns:
            List of TaxonomyEntry objects.
        """
        examples_dir = root / "examples"
        foundational_dir = examples_dir / "foundational"
        # ``examples/`` must itself be a real directory before anything under it
        # is trusted: ``is_plain_dir`` only inspects the last path component, so
        # with ``examples -> /elsewhere`` the check on ``examples/foundational``
        # would resolve through the link and pass.
        examples_is_real = is_plain_dir(examples_dir)
        if examples_is_real and is_plain_dir(foundational_dir):
            entries = self.build_from_foundational(
                foundational_dir, repo=repo, commit_sha=commit_sha
            )
            # Also scan non-foundational sibling dirs under examples/ using
            # the shared topic-tree helper so foundational + topic branches
            # cannot drift apart.
            sibling_entries = self._scan_topic_tree(
                examples_dir,
                repo_root=root,
                repo=repo,
                commit_sha=commit_sha,
                skip_names={"foundational"},
            )
            entries.extend(sibling_entries)
            self._entries.extend(sibling_entries)
            return entries
        if examples_is_real and any(
            is_plain_dir(p) for p in list_dir(examples_dir, self._unlisted)
        ):
            return self.build_from_topic_dirs(examples_dir, repo=repo, commit_sha=commit_sha)
        return self.build_from_examples_repo(root, repo=repo, commit_sha=commit_sha)

    @property
    def entries(self) -> list[TaxonomyEntry]:
        """All entries accumulated across build calls."""
        return list(self._entries)

    def query_by_class(self, foundational_class: str) -> list[TaxonomyEntry]:
        """Return entries matching a foundational class name."""
        return [e for e in self._entries if e.foundational_class == foundational_class]

    def query_by_tag(self, tag_name: str) -> list[TaxonomyEntry]:
        """Return entries that have a capability tag with the given name."""
        return [e for e in self._entries if any(t.name == tag_name for t in e.capabilities)]

    def query_by_example_id(self, example_id: str) -> TaxonomyEntry | None:
        """Return the entry with the given example_id, or None."""
        for e in self._entries:
            if e.example_id == example_id:
                return e
        return None

    def clear(self) -> None:
        """Remove all accumulated entries."""
        self._entries.clear()

    # -- private helpers ---------------------------------------------------

    def _build_entry_for_foundational(
        self,
        example_dir: Path,
        *,
        repo: str,
        commit_sha: str | None,
    ) -> TaxonomyEntry:
        """Build a TaxonomyEntry for a single foundational example directory."""
        dirname = example_dir.name
        rel_path = f"examples/foundational/{dirname}"
        example_id = f"foundational-{dirname}"
        foundational_class: str | None = dirname if _FOUNDATIONAL_DIR_RE.match(dirname) else None

        tags: list[CapabilityTag] = []
        tags.extend(_infer_tags_from_directory_name(dirname))

        readme_content: str | None = None
        summary = ""
        readme_path = example_dir / "README.md"
        if is_plain_file(readme_path):
            readme_content = read_file(readme_path, self._unlisted)
        if readme_content is not None:
            tags.extend(_infer_tags_from_readme(readme_content))
            summary = _extract_summary_from_readme(readme_content)

        # Scan Python files for code-level tags
        for py_file in _scannable_py_files(example_dir, self._unlisted):
            code = read_file(py_file, self._unlisted)
            tags.extend(_infer_tags_from_code(code or ""))

        return TaxonomyEntry(
            example_id=example_id,
            repo=repo,
            path=rel_path,
            foundational_class=foundational_class,
            capabilities=_dedup_tags(tags),
            key_files=_find_key_files(example_dir, rel_path, self._unlisted),
            summary=summary,
            readme_content=readme_content,
            commit_sha=commit_sha,
            indexed_at=datetime.now(UTC),
        )

    def _build_entry_for_foundational_file(
        self,
        py_file: Path,
        *,
        repo: str,
        commit_sha: str | None,
    ) -> TaxonomyEntry:
        """Build a TaxonomyEntry for a single flat foundational ``.py`` file.

        For repos where foundational examples are flat files rather than
        subdirectories (e.g. ``examples/foundational/01-say-one-thing.py``).
        """
        stem = py_file.stem  # e.g. "01-say-one-thing"
        example_id = f"foundational-{stem}"
        foundational_class: str | None = stem if _FOUNDATIONAL_DIR_RE.match(stem) else None

        tags: list[CapabilityTag] = []
        tags.extend(_infer_tags_from_directory_name(stem))

        code = read_file(py_file, self._unlisted)
        tags.extend(_infer_tags_from_code(code or ""))

        return TaxonomyEntry(
            example_id=example_id,
            repo=repo,
            path=f"examples/foundational/{py_file.name}",
            foundational_class=foundational_class,
            capabilities=_dedup_tags(tags),
            key_files=[f"examples/foundational/{py_file.name}"],
            summary="",
            readme_content=None,
            commit_sha=commit_sha,
            indexed_at=datetime.now(UTC),
        )

    def _scan_topic_tree(
        self,
        examples_dir: Path,
        *,
        repo_root: Path,
        repo: str,
        commit_sha: str | None,
        skip_names: frozenset[str] | set[str] | None = None,
    ) -> list[TaxonomyEntry]:
        """Walk an ``examples/`` dir in topic-layout style and emit entries.

        Delegates directory discovery to
        ``github_ingest._discover_under_examples`` so the Seam 1 contract
        (``taxonomy_lookup[rel]`` has an entry for every discovered dir)
        holds by construction — one walk, not two. Every emitted entry has
        ``path == ex_dir.relative_to(repo_root).as_posix()``.

        ``skip_names`` excludes discovered dirs whose first path component
        under ``examples_dir`` is listed (used to skip ``foundational`` on
        mixed legacy layouts where the caller handles it separately).
        """
        entries: list[TaxonomyEntry] = []
        if not is_plain_dir(examples_dir):
            return entries
        skip = set(skip_names) if skip_names else set()
        for ex_dir in _discover_under_examples(examples_dir, self._unlisted):
            # ``_discover_under_examples`` only yields real directories (never a
            # symlink or junction, as the example dir or as its enclosing topic
            # dir), so nothing here needs to re-check for links. See its
            # docstring for the guarantee and the ``examples_dir`` precondition
            # (checked by the ``is_plain_dir`` guard above).
            try:
                rel_parts = ex_dir.relative_to(examples_dir).parts
            except ValueError:
                continue
            # ``rel_parts == ()`` → ex_dir IS examples_dir itself (the flat-
            # code-in-examples fallback). Use the dir name as topic so the
            # entry still has a meaningful capability tag.
            topic_name = rel_parts[0] if rel_parts else examples_dir.name
            if topic_name in skip:
                continue
            entries.append(
                self._build_entry_for_topic_example(
                    ex_dir,
                    repo_root=repo_root,
                    repo=repo,
                    commit_sha=commit_sha,
                    topic_name=topic_name,
                )
            )
        return entries

    def _build_entry_for_topic_example(
        self,
        example_dir: Path,
        *,
        repo_root: Path,
        repo: str,
        commit_sha: str | None,
        topic_name: str,
    ) -> TaxonomyEntry:
        """Build a TaxonomyEntry for an example discovered under a topic dir.

        The ``path`` is ``example_dir.relative_to(repo_root).as_posix()`` — this is
        the load-bearing invariant: ``github_ingest._build_taxonomy_lookup``
        keys entries by the same relative path that
        ``_discover_under_examples`` produces. ``foundational_class`` stays
        ``None`` for all topic-layout entries (deprecated legacy field).
        """
        dirname = example_dir.name
        example_id = f"example-{dirname}"
        rel_path = example_dir.relative_to(repo_root).as_posix()

        tags: list[CapabilityTag] = []
        # Primary source: the topic dir name (with compound-topic overrides).
        tags.extend(_infer_tags_from_topic(topic_name))
        # Keep the existing dir-name heuristics as a secondary signal.
        tags.extend(_infer_tags_from_directory_name(dirname))

        readme_content: str | None = None
        summary = ""
        readme_path = example_dir / "README.md"
        if is_plain_file(readme_path):
            readme_content = read_file(readme_path, self._unlisted)
        if readme_content is not None:
            tags.extend(_infer_tags_from_readme(readme_content))
            summary = _extract_summary_from_readme(readme_content)

        # Scan Python files (including subdirectories) for code-level tags.
        for py_file in _scannable_py_files(example_dir, self._unlisted, recursive=True):
            code = read_file(py_file, self._unlisted)
            tags.extend(_infer_tags_from_code(code or ""))

        return TaxonomyEntry(
            example_id=example_id,
            repo=repo,
            path=rel_path,
            foundational_class=None,
            capabilities=_dedup_tags(tags),
            # The subfolders of ``examples/`` are examples of their own.
            key_files=_find_key_files(
                example_dir, rel_path, self._unlisted, nested=rel_path != "examples"
            ),
            summary=summary,
            readme_content=readme_content,
            commit_sha=commit_sha,
            indexed_at=datetime.now(UTC),
        )

    def _read_group(self, folder: Path) -> _Group:
        readme_path = folder / "README.md"
        readme = read_file(readme_path, self._unlisted) if is_plain_file(readme_path) else None
        summary = "" if readme is None else _extract_summary_from_readme(readme)
        return _Group(readme, summary)

    def _build_entry_for_example(
        self,
        example_dir: Path,
        *,
        repo_root: Path,
        repo: str,
        commit_sha: str | None,
        group: _Group | None = None,
    ) -> TaxonomyEntry:
        """Build a TaxonomyEntry for an example in a repo without ``examples/``.

        ``path`` is relative to *repo_root*, as in ``_build_entry_for_topic_example``.

        Args:
            example_dir: The example directory to scan, or *repo_root* itself. Of that,
                only the files directly in it are key files.
            repo: GitHub repo slug.
            commit_sha: Optional commit SHA for provenance.
            group: The root-level folder that holds this example and its siblings.
                Its README stands in for a missing one.
                That README gives no tags, because it describes the siblings as well.
        """
        rel_path = example_dir.relative_to(repo_root).as_posix()
        # The names of a group and its example both give tags. The root has only its own.
        name = example_dir.name if example_dir == repo_root else rel_path
        # With the "/": ``a/b`` and ``a-b`` are two examples.
        example_id = f"example-{name}"

        tags: list[CapabilityTag] = []
        tags.extend(_infer_tags_from_directory_name(name))

        readme_content: str | None = None
        summary = ""
        readme_path = example_dir / "README.md"
        if is_plain_file(readme_path):
            readme_content = read_file(readme_path, self._unlisted)
        if readme_content is not None:
            tags.extend(_infer_tags_from_readme(readme_content))
            summary = _extract_summary_from_readme(readme_content)
        elif group is not None:
            readme_content, summary = group.readme_content, group.summary

        # Scan Python files (including subdirectories) for code-level tags
        for py_file in _scannable_py_files(example_dir, self._unlisted, recursive=True):
            code = read_file(py_file, self._unlisted)
            tags.extend(_infer_tags_from_code(code or ""))

        return TaxonomyEntry(
            example_id=example_id,
            repo=repo,
            path=rel_path,
            foundational_class=None,
            capabilities=_dedup_tags(tags),
            key_files=_find_key_files(
                example_dir, rel_path, self._unlisted, nested=example_dir != repo_root
            ),
            summary=summary,
            readme_content=readme_content,
            commit_sha=commit_sha,
            indexed_at=datetime.now(UTC),
        )
