"""Taxonomy builder for Pipecat examples.

Scans local git clones of pipecat and pipecat-examples to automatically build
taxonomy manifests mapping each example to its foundational class and capability
tags. Fully automated — no manual curation file required.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pipecat_context_hub.services.ingest.github_ingest import (
    _SOURCE_EXTENSIONS,
    _example_files,
    _find_example_dirs,
    _is_code_file,
)
from pipecat_context_hub.services.ingest.ingest_filters import (
    Unlisted,
    is_plain_file,
    read_file,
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

# An example can have hundreds of files, and each search hit in it carries this list.
_MAX_KEY_FILES = 20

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
    if path.name in ("README.md", "requirements.txt"):  # Not indexed as code, but notable.
        return is_plain_file(path)
    return path.suffix == ".py" and _is_code_file(path)


def _find_key_files(files: list[Path], example_dir: Path, repo_root: Path) -> list[str]:
    """The notable ones of the *files* of an example, as POSIX paths from the repo root.

    These are the files directly in *example_dir*. If no Python file is among them, those
    in its subfolders follow, the shallowest first; of the repo root, never. Hidden
    subfolders count only if the other ones hold no Python file.

    At most ``_MAX_KEY_FILES`` are named. If that would leave out every Python file, the first
    one takes the last place, so a list that had one still does.
    """
    # As POSIX: Windows sorts paths without case, and an index must not depend on that.
    found = [p.relative_to(example_dir) for p in files if _is_key_file(p)]
    found.sort(key=lambda p: (len(p.parts), p.as_posix()))
    direct = [p for p in found if len(p.parts) == 1]
    if example_dir == repo_root or any(p.suffix == ".py" for p in direct):
        found = direct
    else:
        visible = [p for p in found if not any(part.startswith(".") for part in p.parts)]
        if any(p.suffix == ".py" for p in visible):
            found = visible
    named = found[:_MAX_KEY_FILES]
    code = [p for p in found if p.suffix == ".py"]
    if code and code[0] not in named:
        named[-1] = code[0]
    return [(example_dir / p).relative_to(repo_root).as_posix() for p in named]


def _example_id(path: str) -> str:
    """The id of the example at *path*, with its "/": ``a/b`` and ``a-b`` are two examples."""
    return f"example-{path}"


@dataclass(frozen=True)
class _Readme:
    """What an example gets from a README."""

    content: str | None
    summary: str
    tags: list[CapabilityTag]


def _is_in(path: Path, folder: Path) -> bool:
    """True if *path* is *folder* or below it. By name: see ``_discover_root_level_examples``."""
    return path.parts[: len(folder.parts)] == folder.parts


# ---------------------------------------------------------------------------
# TaxonomyBuilder
# ---------------------------------------------------------------------------


class TaxonomyBuilder:
    """Builds taxonomy entries by scanning local directory structures.

    ``github_ingest._find_example_dirs`` names the examples, and each one has an entry,
    whose ``path`` is its POSIX path from the repo root: the key by which the ingester looks
    it up. The path also says which layout the entry is from:
    - **pipecat main, legacy (pre-reorg)** (contains
      ``examples/foundational/NN-name/``): each numbered subdirectory
      becomes a foundational-class entry, and so does each Python file directly
      in ``examples/foundational/``, beside the entry of that folder.
      ``foundational_class`` is now deprecated but still populated for these
      legacy entries.
    - **pipecat main, topic-based (current)** (contains
      ``examples/<topic>/<example>/``): each discovered example dir becomes
      an entry; ``foundational_class`` stays ``None``. Capability tags are
      derived from the topic dir name (see ``_TOPIC_TAG_OVERRIDES``).
    - **pipecat-examples** (contains project-level examples):
      each top-level subdirectory becomes an entry with capability tags, or,
      if it only groups examples, each of its own subdirectories does. The repo
      root has the path ``.``.
    """

    def __init__(self, unlisted: Unlisted | None = None) -> None:
        """*unlisted* receives what cannot be listed or read (see ``list_dir``)."""
        self._entries: list[TaxonomyEntry] = []
        self._unlisted = unlisted

    # -- public API --------------------------------------------------------

    def build_from_directory(
        self,
        root: Path,
        *,
        repo: str = "unknown",
        commit_sha: str | None = None,
        example_dirs: list[Path] | None = None,
    ) -> list[TaxonomyEntry]:
        """Produce the entries of a repo.

        Args:
            root: Path to the repo root.
            repo: GitHub repo slug.
            commit_sha: Optional commit SHA for provenance.
            example_dirs: What ``_find_example_dirs`` returned for *root*, if the
                caller has it already.

        Returns:
            One TaxonomyEntry for each example, and one for each Python file directly
            in ``examples/foundational/``.
        """
        if example_dirs is None:
            example_dirs = _find_example_dirs(root, self._unlisted)
        examples = [
            (d, _example_files(d, root, example_dirs, self._unlisted)) for d in example_dirs
        ]
        with_source = [
            d
            for d, files in examples
            if any(f.suffix in _SOURCE_EXTENSIONS and _is_code_file(f) for f in files)
        ]
        group_readmes: dict[str, _Readme] = {}
        entries: list[TaxonomyEntry] = []
        for ex_dir, files in examples:
            readme = self._read_readme(ex_dir, with_source)
            parts = ex_dir.relative_to(root).parts
            # The README of a root-level group stands in for a missing one of an example in it.
            if readme.content is None and len(parts) == 2 and parts[0] != "examples":
                if parts[0] not in group_readmes:
                    group_readmes[parts[0]] = self._read_readme(ex_dir.parent, with_source)
                readme = group_readmes[parts[0]]
            entries.append(self._build_entry(ex_dir, root, files, readme, repo, commit_sha))
            if parts == ("examples", "foundational"):
                entries.extend(
                    self._build_entry_for_foundational_file(f, repo=repo, commit_sha=commit_sha)
                    for f in files
                    if f.parent == ex_dir and f.suffix == ".py" and _is_code_file(f)
                )
        self._entries.extend(entries)
        return entries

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

    def _read_readme(self, folder: Path, with_source: list[Path]) -> _Readme:
        """The README of *folder*, which gives tags unless it describes several examples.

        It describes the examples in *folder*, which can be one itself. Only those with
        source code count, which are *with_source*: ``k8s/`` beside ``main.py`` is no
        second example to a reader.
        """
        path = folder / "README.md"
        content = read_file(path, self._unlisted) if is_plain_file(path) else None
        if content is None:
            return _Readme(None, "", [])
        describes_several = sum(_is_in(ex_dir, folder) for ex_dir in with_source) > 1
        tags = [] if describes_several else _infer_tags_from_readme(content)
        return _Readme(content, _extract_summary_from_readme(content), tags)

    def _build_entry(
        self,
        ex_dir: Path,
        root: Path,
        files: list[Path],
        readme: _Readme,
        repo: str,
        commit_sha: str | None,
    ) -> TaxonomyEntry:
        """The entry of the example *ex_dir*, which has the *files*."""
        path = ex_dir.relative_to(root).as_posix()
        example_id = _example_id(path)
        foundational_class: str | None = None
        match path.split("/"):
            case ["examples", "foundational", dirname]:
                tags = _infer_tags_from_directory_name(dirname)
                example_id = f"foundational-{dirname}"
                foundational_class = dirname if _FOUNDATIONAL_DIR_RE.match(dirname) else None
            case ["examples", *below]:
                # Files directly in ``examples/`` have no topic but the folder itself.
                tags = _infer_tags_from_topic(below[0] if below else "examples")
                tags.extend(_infer_tags_from_directory_name(ex_dir.name))
            case ["."]:
                tags = _infer_tags_from_directory_name(root.name)
            case _:  # The names of a group and its example both give tags.
                tags = _infer_tags_from_directory_name(path)
        tags.extend(readme.tags)
        tags.extend(self._infer_tags_from_files(files))

        return TaxonomyEntry(
            example_id=example_id,
            repo=repo,
            path=path,
            foundational_class=foundational_class,
            capabilities=_dedup_tags(tags),
            key_files=_find_key_files(files, ex_dir, root),
            summary=readme.summary,
            readme_content=readme.content,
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

    def _infer_tags_from_files(self, files: list[Path]) -> list[CapabilityTag]:
        """The tags of the Python files that are indexed among the *files* of an example."""
        tags: list[CapabilityTag] = []
        for path in files:
            if path.suffix == ".py" and _is_code_file(path):
                tags.extend(_infer_tags_from_code(read_file(path, self._unlisted) or ""))
        return tags
