"""Tests for the TaxonomyBuilder — automatic taxonomy extraction from example dirs."""

from __future__ import annotations

import os
import sys
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import pytest

from pipecat_context_hub.services.ingest import taxonomy
from pipecat_context_hub.services.ingest.github_ingest import _example_files
from pipecat_context_hub.services.ingest.ingest_filters import read_file
from pipecat_context_hub.services.ingest.taxonomy import (
    TaxonomyBuilder,
    _dedup_tags,
    _extract_summary_from_readme,
    _find_key_files,
    _infer_tags_from_code,
    _infer_tags_from_directory_name,
    _infer_tags_from_readme,
)
from pipecat_context_hub.shared.types import CapabilityTag, TaxonomyEntry

# ---------------------------------------------------------------------------
# Fixtures — temp directory structures mimicking real repos
# ---------------------------------------------------------------------------


@pytest.fixture
def foundational_dir(tmp_path: Path) -> Path:
    """Create a mock ``examples/foundational/`` tree with several examples."""
    base = tmp_path / "examples" / "foundational"

    # 01-say-one-thing: minimal example with a Python file
    ex01 = base / "01-say-one-thing"
    ex01.mkdir(parents=True)
    (ex01 / "bot.py").write_text(
        "from pipecat.services.elevenlabs import ElevenLabsTTSService\n"
        "from pipecat.pipeline.pipeline import Pipeline\n"
        "async def main():\n"
        "    pipeline = Pipeline()\n"
    )
    (ex01 / "README.md").write_text(
        "# Say One Thing\n\nA minimal example that says a single phrase via text-to-speech.\n"
    )

    # 07-interruptible: example with interruptible keyword
    ex07 = base / "07-interruptible"
    ex07.mkdir(parents=True)
    (ex07 / "bot.py").write_text(
        "from pipecat.transports.daily import DailyTransport\n"
        "from pipecat.services.deepgram import DeepgramSTTService\n"
        "from pipecat.services.openai import OpenAILLMService\n"
        "class MyBot:\n"
        "    pass\n"
    )
    (ex07 / "README.md").write_text(
        "# Interruptible Bot\n\n"
        "Demonstrates how to handle user interrupts during speech.\n"
        "Uses voice activity detection.\n"
    )

    # 13-whisper: example showcasing whisper
    ex13 = base / "13-whisper"
    ex13.mkdir(parents=True)
    (ex13 / "bot.py").write_text(
        "from pipecat.services.whisper import WhisperSTTService\nstt = WhisperSTTService()\n"
    )

    return base


@pytest.fixture
def examples_repo_dir(tmp_path: Path) -> Path:
    """Create a mock pipecat-examples repo root.

    Uses a subdirectory of tmp_path so it can coexist with foundational_dir
    in the same test without directory collisions.
    """
    root = tmp_path / "pipecat-examples"
    root.mkdir()

    # chatbot example
    chatbot = root / "chatbot"
    chatbot.mkdir()
    (chatbot / "main.py").write_text(
        "from pipecat.services.openai import OpenAILLMService\n"
        "from pipecat.services.cartesia import CartesiaTTSService\n"
    )
    (chatbot / "README.md").write_text(
        "# Chatbot\n\nA conversational chatbot using LLM and TTS pipeline.\n"
    )
    (chatbot / "requirements.txt").write_text("pipecat-ai\n")

    # storytelling example (no README)
    story = root / "storytelling"
    story.mkdir()
    (story / "app.py").write_text(
        "from pipecat.pipeline.pipeline import Pipeline\n"
        "from pipecat.services.anthropic import AnthropicLLMService\n"
    )

    # hidden dir — should be skipped
    hidden = root / ".git"
    hidden.mkdir()
    (hidden / "config").write_text("core.bare=false\n")

    # __pycache__ — should be skipped
    pycache = root / "__pycache__"
    pycache.mkdir()

    return root


@pytest.fixture
def full_repo_dir(tmp_path: Path) -> Path:
    """Create a mock pipecat main repo root with examples/foundational/ inside."""
    base = tmp_path / "examples" / "foundational"
    ex = base / "01-hello"
    ex.mkdir(parents=True)
    (ex / "bot.py").write_text("from pipecat.pipeline.pipeline import Pipeline\nPipeline()\n")
    return tmp_path


# ---------------------------------------------------------------------------
# Helper function unit tests
# ---------------------------------------------------------------------------


class TestInferTagsFromDirectoryName:
    def test_interruptible(self):
        tags = _infer_tags_from_directory_name("07-interruptible")
        names = {t.name for t in tags}
        assert "interruptible" in names
        assert all(t.source == "directory" for t in tags)
        assert all(t.confidence == 1.0 for t in tags)

    def test_whisper(self):
        tags = _infer_tags_from_directory_name("13-whisper")
        names = {t.name for t in tags}
        assert "whisper" in names

    def test_no_match(self):
        tags = _infer_tags_from_directory_name("01-say-one-thing")
        # "say-one-thing" doesn't match any fragment
        assert tags == []

    def test_multiple_matches(self):
        tags = _infer_tags_from_directory_name("stt-whisper-pipeline")
        names = {t.name for t in tags}
        assert "stt" in names
        assert "whisper" in names
        assert "pipeline" in names


class TestInferTagsFromReadme:
    def test_interrupt_and_vad(self):
        text = "This example handles user interrupts using voice activity detection."
        tags = _infer_tags_from_readme(text)
        names = {t.name for t in tags}
        assert "interruptible" in names
        assert "vad" in names
        assert all(t.source == "readme" for t in tags)
        assert all(t.confidence == 0.8 for t in tags)

    def test_no_match(self):
        tags = _infer_tags_from_readme("Just a simple hello world example.")
        assert tags == []

    def test_function_calling(self):
        text = "Demonstrates function calling with the LLM."
        tags = _infer_tags_from_readme(text)
        names = {t.name for t in tags}
        assert "function-calling" in names
        assert "llm" in names


class TestInferTagsFromCode:
    def test_imports(self):
        code = (
            "from pipecat.services.elevenlabs import ElevenLabsTTSService\n"
            "from pipecat.services.deepgram import DeepgramSTTService\n"
        )
        tags = _infer_tags_from_code(code)
        names = {t.name for t in tags}
        assert "elevenlabs" in names
        assert "deepgram" in names
        assert all(t.source == "code" for t in tags)
        assert all(
            t.confidence == 0.9
            for t in tags
            if t.source == "code" and t.name in ("elevenlabs", "deepgram")
        )

    def test_class_references(self):
        code = "pipeline = Pipeline()\ntts = SomeTTSService()\n"
        tags = _infer_tags_from_code(code)
        names = {t.name for t in tags}
        assert "pipeline" in names
        assert "tts" in names

    def test_dedup_within_code(self):
        code = (
            "from pipecat.services.openai import OpenAILLMService\n"
            "from pipecat.services.openai import OpenAITTSService\n"
        )
        tags = _infer_tags_from_code(code)
        openai_tags = [t for t in tags if t.name == "openai"]
        # Should be deduped within _infer_tags_from_code
        assert len(openai_tags) == 1


class TestExtractSummaryFromReadme:
    def test_basic(self):
        text = "# Hello\n\nThis is a summary paragraph.\n\nMore text.\n"
        summary = _extract_summary_from_readme(text)
        assert summary == "This is a summary paragraph."

    def test_multi_line_paragraph(self):
        text = "# Title\n\nFirst line.\nSecond line.\n\nAnother paragraph.\n"
        summary = _extract_summary_from_readme(text)
        assert summary == "First line. Second line."

    def test_truncation(self):
        text = "# Title\n\n" + "A" * 300 + "\n"
        summary = _extract_summary_from_readme(text)
        assert len(summary) <= 200
        assert summary.endswith("...")

    def test_empty(self):
        summary = _extract_summary_from_readme("")
        assert summary == ""

    def test_headings_only(self):
        text = "# Heading\n## Subheading\n"
        summary = _extract_summary_from_readme(text)
        assert summary == ""


class TestDedupTags:
    def test_keeps_highest_confidence(self):
        tags = [
            CapabilityTag(name="tts", confidence=0.8, source="readme"),
            CapabilityTag(name="tts", confidence=0.9, source="code"),
        ]
        result = _dedup_tags(tags)
        assert len(result) == 1
        assert result[0].confidence == 0.9
        assert result[0].source == "code"

    def test_same_confidence_prefers_code(self):
        tags = [
            CapabilityTag(name="pipeline", confidence=1.0, source="directory"),
            CapabilityTag(name="pipeline", confidence=1.0, source="code"),
        ]
        result = _dedup_tags(tags)
        assert len(result) == 1
        assert result[0].source == "code"

    def test_preserves_distinct_tags(self):
        tags = [
            CapabilityTag(name="tts", confidence=0.9, source="code"),
            CapabilityTag(name="stt", confidence=0.8, source="readme"),
        ]
        result = _dedup_tags(tags)
        assert len(result) == 2

    def test_sorted_by_confidence_then_name(self):
        tags = [
            CapabilityTag(name="zzz", confidence=1.0, source="code"),
            CapabilityTag(name="aaa", confidence=1.0, source="code"),
            CapabilityTag(name="mmm", confidence=0.5, source="readme"),
        ]
        result = _dedup_tags(tags)
        assert [t.name for t in result] == ["aaa", "zzz", "mmm"]


# ---------------------------------------------------------------------------
# TaxonomyBuilder integration tests (with mock directories)
# ---------------------------------------------------------------------------


class TestTaxonomyBuilderFoundational:
    def test_builds_entries_from_foundational(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            foundational_dir.parents[1], repo="pipecat-ai/pipecat"
        )
        assert len(entries) == 3

    def test_entry_ids(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        ids = {e.example_id for e in entries}
        assert "foundational-01-say-one-thing" in ids
        assert "foundational-07-interruptible" in ids
        assert "foundational-13-whisper" in ids

    def test_foundational_class_set(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        for entry in entries:
            assert entry.foundational_class is not None
            # foundational_class should be the directory name for numbered dirs
            assert entry.foundational_class == entry.path.split("/")[-1]

    def test_path_format(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        for entry in entries:
            assert entry.path.startswith("examples/foundational/")

    def test_capabilities_inferred(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        entry_map = {e.example_id: e for e in entries}

        # 07-interruptible should have interruptible, daily, deepgram, openai
        e07 = entry_map["foundational-07-interruptible"]
        tag_names = {t.name for t in e07.capabilities}
        assert "interruptible" in tag_names
        assert "daily" in tag_names
        assert "deepgram" in tag_names

        # 13-whisper should have whisper
        e13 = entry_map["foundational-13-whisper"]
        tag_names = {t.name for t in e13.capabilities}
        assert "whisper" in tag_names

    def test_summary_extracted(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        entry_map = {e.example_id: e for e in entries}

        assert "minimal" in entry_map["foundational-01-say-one-thing"].summary.lower()

    def test_readme_content_stored(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        entry_map = {e.example_id: e for e in entries}

        assert entry_map["foundational-01-say-one-thing"].readme_content is not None
        assert "Say One Thing" in (entry_map["foundational-01-say-one-thing"].readme_content or "")
        assert entry_map["foundational-13-whisper"].readme_content is None

    def test_key_files_detected(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        entry_map = {e.example_id: e for e in entries}

        assert (
            "examples/foundational/01-say-one-thing/bot.py"
            in entry_map["foundational-01-say-one-thing"].key_files
        )
        assert (
            "examples/foundational/01-say-one-thing/README.md"
            in entry_map["foundational-01-say-one-thing"].key_files
        )

    def test_commit_sha_propagated(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1], commit_sha="abc123")
        for entry in entries:
            assert entry.commit_sha == "abc123"

    def test_indexed_at_set(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        for entry in entries:
            assert entry.indexed_at is not None

    def test_empty_dir(self, tmp_path: Path):
        (tmp_path / "examples" / "foundational").mkdir(parents=True)
        assert TaxonomyBuilder().build_from_directory(tmp_path) == []

    def test_entries_are_taxonomy_entry(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        for entry in entries:
            assert isinstance(entry, TaxonomyEntry)

    def test_repo_field(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1], repo="my/repo")
        for entry in entries:
            assert entry.repo == "my/repo"


class TestTaxonomyBuilderFlatFoundational:
    """Tests for flat .py file foundational examples (not subdirectories)."""

    @pytest.fixture
    def flat_foundational_dir(self, tmp_path: Path) -> Path:
        """Create a mock foundational dir with flat .py files (no subdirs)."""
        base = tmp_path / "examples" / "foundational"
        base.mkdir(parents=True)

        (base / "01-say-one-thing.py").write_text(
            "from pipecat.services.elevenlabs import ElevenLabsTTSService\n"
            "from pipecat.pipeline.pipeline import Pipeline\n"
            "async def main():\n"
            "    pipeline = Pipeline()\n"
        )
        (base / "07-interruptible.py").write_text(
            "from pipecat.transports.daily import DailyTransport\n"
            "from pipecat.services.deepgram import DeepgramSTTService\n"
            "class MyBot:\n"
            "    pass\n"
        )
        (base / "13-whisper.py").write_text(
            "from pipecat.services.whisper import WhisperSTTService\nstt = WhisperSTTService()\n"
        )
        return base

    @staticmethod
    def _file_entries(foundational_dir: Path) -> list[TaxonomyEntry]:
        """The entries beside the one of the folder itself."""
        folder, *files = TaxonomyBuilder().build_from_directory(foundational_dir.parents[1])
        assert (folder.path, folder.foundational_class) == ("examples/foundational", None)
        return files

    def test_builds_entries_from_flat_files(self, flat_foundational_dir: Path):
        assert len(self._file_entries(flat_foundational_dir)) == 3

    def test_entry_ids(self, flat_foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(flat_foundational_dir.parents[1])
        ids = {e.example_id for e in entries}
        assert "foundational-01-say-one-thing" in ids
        assert "foundational-07-interruptible" in ids
        assert "foundational-13-whisper" in ids

    def test_foundational_class_set(self, flat_foundational_dir: Path):
        entries = self._file_entries(flat_foundational_dir)
        for entry in entries:
            assert entry.foundational_class is not None

    def test_path_includes_extension(self, flat_foundational_dir: Path):
        entries = self._file_entries(flat_foundational_dir)
        for entry in entries:
            assert entry.path.startswith("examples/foundational/")
            assert entry.path.endswith(".py")

    def test_capabilities_inferred_from_code(self, flat_foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(flat_foundational_dir.parents[1])
        entry_map = {e.example_id: e for e in entries}

        e07 = entry_map["foundational-07-interruptible"]
        tag_names = {t.name for t in e07.capabilities}
        assert "daily" in tag_names
        assert "deepgram" in tag_names

        e13 = entry_map["foundational-13-whisper"]
        tag_names = {t.name for t in e13.capabilities}
        assert "whisper" in tag_names

    def test_no_readme_for_flat_files(self, flat_foundational_dir: Path):
        entries = self._file_entries(flat_foundational_dir)
        for entry in entries:
            assert entry.readme_content is None
            assert entry.summary == ""

    def test_key_files_is_the_file(self, flat_foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(flat_foundational_dir.parents[1])
        entry_map = {e.example_id: e for e in entries}
        assert entry_map["foundational-01-say-one-thing"].key_files == [
            "examples/foundational/01-say-one-thing.py"
        ]

    def test_build_from_directory_auto_detects_flat(self, tmp_path: Path):
        """build_from_directory handles flat foundational layout."""
        base = tmp_path / "examples" / "foundational"
        base.mkdir(parents=True)
        (base / "01-hello.py").write_text("from pipecat.pipeline import Pipeline\n")

        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(tmp_path, repo="pipecat-ai/pipecat")
        assert [(e.path, e.foundational_class) for e in entries] == [
            ("examples/foundational", None),
            ("examples/foundational/01-hello.py", "01-hello"),
        ]


class TestTaxonomyBuilderExamplesRepo:
    def test_builds_entries(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(examples_repo_dir)
        # Should include chatbot and storytelling, not .git or __pycache__
        assert len(entries) == 2

    def test_skips_hidden_and_pycache(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(examples_repo_dir)
        ids = {e.example_id for e in entries}
        assert "example-.git" not in ids
        assert "example-__pycache__" not in ids

    def test_no_foundational_class(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(examples_repo_dir)
        for entry in entries:
            assert entry.foundational_class is None

    def test_capabilities_from_code(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(examples_repo_dir)
        entry_map = {e.example_id: e for e in entries}

        chatbot = entry_map["example-chatbot"]
        tag_names = {t.name for t in chatbot.capabilities}
        assert "openai" in tag_names
        assert "cartesia" in tag_names

    def test_capabilities_from_directory(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(examples_repo_dir)
        entry_map = {e.example_id: e for e in entries}

        chatbot = entry_map["example-chatbot"]
        tag_names = {t.name for t in chatbot.capabilities}
        assert "chatbot" in tag_names

    def test_summary_from_readme(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(examples_repo_dir)
        entry_map = {e.example_id: e for e in entries}

        assert "conversational" in entry_map["example-chatbot"].summary.lower()
        assert entry_map["example-storytelling"].summary == ""

    def test_key_files(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(examples_repo_dir)
        entry_map = {e.example_id: e for e in entries}

        assert "chatbot/main.py" in entry_map["example-chatbot"].key_files
        assert "chatbot/requirements.txt" in entry_map["example-chatbot"].key_files

    def test_empty_dir(self, tmp_path: Path):
        (entry,) = TaxonomyBuilder().build_from_directory(tmp_path)
        assert (entry.path, entry.key_files) == (".", [])


class TestRepoRootEntry:
    """Tests for the entry of the repo root (single-project repos)."""

    def test_path_is_dot(self, tmp_path: Path):
        """Root entry uses path '.' for ingester lookup compatibility."""
        (tmp_path / "main.py").write_text("from pipecat.pipeline import Pipeline\n")
        builder = TaxonomyBuilder()
        (entry,) = builder.build_from_directory(tmp_path, repo="org/repo")
        assert entry.path == "."

    def test_capabilities_inferred_from_code(self, tmp_path: Path):
        """Root entry scans all .py files recursively for tags."""
        src = tmp_path / "src" / "pkg"
        src.mkdir(parents=True)
        (src / "server.py").write_text(
            "from pipecat.transports.daily import DailyTransport\n"
            "from pipecat.services.deepgram import DeepgramSTTService\n"
        )
        builder = TaxonomyBuilder()
        (entry,) = builder.build_from_directory(tmp_path, repo="org/repo")
        tag_names = {t.name for t in entry.capabilities}
        assert "daily" in tag_names
        assert "deepgram" in tag_names

    def test_readme_captured(self, tmp_path: Path):
        """Root README is captured in the entry."""
        (tmp_path / "main.py").write_text("pass\n")
        (tmp_path / "README.md").write_text("# My Bot\n\nA voice agent for local use.\n")
        builder = TaxonomyBuilder()
        (entry,) = builder.build_from_directory(tmp_path, repo="org/repo")
        assert entry.readme_content is not None
        assert "voice agent" in entry.summary.lower()

    def test_accumulated_in_entries(self, tmp_path: Path):
        """Root entry is added to builder.entries."""
        (tmp_path / "main.py").write_text("pass\n")
        builder = TaxonomyBuilder()
        builder.build_from_directory(tmp_path, repo="org/repo")
        assert len(builder.entries) == 1
        assert builder.entries[0].path == "."

    def test_commit_sha_propagated(self, tmp_path: Path):
        (tmp_path / "main.py").write_text("pass\n")
        builder = TaxonomyBuilder()
        (entry,) = builder.build_from_directory(tmp_path, repo="org/repo", commit_sha="abc123")
        assert entry.commit_sha == "abc123"


class TestTaxonomyBuilderBuildFromDirectory:
    def test_auto_detects_foundational(self, full_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(full_repo_dir, repo="pipecat-ai/pipecat")
        assert len(entries) == 1
        assert entries[0].foundational_class == "01-hello"

    def test_falls_back_to_examples(self, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            examples_repo_dir, repo="pipecat-ai/pipecat-examples"
        )
        assert len(entries) == 2
        for entry in entries:
            assert entry.foundational_class is None


class TestTaxonomyBuilderMixedLayout:
    """Tests for repos with both examples/foundational/ and sibling example dirs."""

    @pytest.fixture
    def mixed_repo_dir(self, tmp_path: Path) -> Path:
        """Create a repo with examples/foundational/ + examples/quickstart/."""
        # Foundational example
        foundational = tmp_path / "examples" / "foundational" / "01-hello"
        foundational.mkdir(parents=True)
        (foundational / "bot.py").write_text(
            "from pipecat.pipeline.pipeline import Pipeline\nPipeline()\n"
        )
        (foundational / "README.md").write_text("# Hello\n\nA hello example.\n")

        # Non-foundational sibling: quickstart
        quickstart = tmp_path / "examples" / "quickstart"
        quickstart.mkdir(parents=True)
        (quickstart / "main.py").write_text(
            "from pipecat.services.openai import OpenAILLMService\n"
            "from pipecat.services.deepgram import DeepgramSTTService\n"
        )
        (quickstart / "README.md").write_text("# Quickstart\n\nGet started quickly with Pipecat.\n")

        # Non-foundational sibling: websocket-demo
        ws = tmp_path / "examples" / "websocket-demo"
        ws.mkdir(parents=True)
        (ws / "server.py").write_text(
            "from pipecat.transports.websocket import WebSocketTransport\n"
        )

        # Dirs that should be skipped
        (tmp_path / "examples" / ".hidden").mkdir()
        (tmp_path / "examples" / "__pycache__").mkdir()

        return tmp_path

    def test_returns_both_foundational_and_non_foundational(self, mixed_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(mixed_repo_dir, repo="pipecat-ai/pipecat")
        # 1 foundational + 2 non-foundational
        assert len(entries) == 3

    def test_foundational_entries_have_foundational_class(self, mixed_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(mixed_repo_dir, repo="pipecat-ai/pipecat")
        foundational = [e for e in entries if e.foundational_class is not None]
        assert len(foundational) == 1
        assert foundational[0].foundational_class == "01-hello"
        assert foundational[0].path == "examples/foundational/01-hello"

    def test_non_foundational_paths_include_examples_prefix(self, mixed_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(mixed_repo_dir, repo="pipecat-ai/pipecat")
        non_foundational = [e for e in entries if e.foundational_class is None]
        paths = {e.path for e in non_foundational}
        assert "examples/quickstart" in paths
        assert "examples/websocket-demo" in paths

    def test_non_foundational_capabilities_inferred(self, mixed_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(mixed_repo_dir, repo="pipecat-ai/pipecat")
        entry_map = {e.path: e for e in entries}

        qs = entry_map["examples/quickstart"]
        qs_tags = {t.name for t in qs.capabilities}
        assert "openai" in qs_tags
        assert "deepgram" in qs_tags

        ws = entry_map["examples/websocket-demo"]
        ws_tags = {t.name for t in ws.capabilities}
        assert "websocket" in ws_tags

    def test_skips_hidden_and_pycache(self, mixed_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(mixed_repo_dir, repo="pipecat-ai/pipecat")
        paths = {e.path for e in entries}
        assert "examples/.hidden" not in paths
        assert "examples/__pycache__" not in paths

    def test_entries_accumulated(self, mixed_repo_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(mixed_repo_dir, repo="pipecat-ai/pipecat")
        assert len(builder.entries) == 3

    def test_taxonomy_lookup_matches_find_example_dirs(self, mixed_repo_dir: Path):
        """Verify taxonomy paths match what _find_example_dirs produces.

        This is the integration seam that caused the P1 bug — the ingester
        discovers dirs via _find_example_dirs and looks them up by relative
        path in the taxonomy. Both sides must agree on path format.
        """
        from pipecat_context_hub.services.ingest.github_ingest import _find_example_dirs

        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            mixed_repo_dir, repo="pipecat-ai/pipecat", commit_sha="abc123"
        )
        lookup = {e.path: e for e in entries}

        example_dirs = _find_example_dirs(mixed_repo_dir)
        for ex_dir in example_dirs:
            rel_path = ex_dir.relative_to(mixed_repo_dir).as_posix()
            assert rel_path in lookup, (
                f"Taxonomy has no entry for {rel_path!r}; available: {sorted(lookup.keys())}"
            )


class TestTaxonomyBuilderQueryMethods:
    def test_query_by_class(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])

        results = builder.query_by_class("07-interruptible")
        assert len(results) == 1
        assert results[0].example_id == "foundational-07-interruptible"

    def test_query_by_class_no_match(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])

        results = builder.query_by_class("99-nonexistent")
        assert results == []

    def test_query_by_tag(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])

        results = builder.query_by_tag("whisper")
        assert len(results) >= 1
        assert any(e.example_id == "foundational-13-whisper" for e in results)

    def test_query_by_tag_no_match(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])

        results = builder.query_by_tag("nonexistent-tag")
        assert results == []

    def test_query_by_example_id(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])

        result = builder.query_by_example_id("foundational-07-interruptible")
        assert result is not None
        assert result.foundational_class == "07-interruptible"

    def test_query_by_example_id_not_found(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])

        result = builder.query_by_example_id("nonexistent")
        assert result is None

    def test_entries_property(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        assert builder.entries == entries

    def test_entries_property_returns_copy(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])
        entries = builder.entries
        entries.clear()
        # Original should be unaffected
        assert len(builder.entries) == 3

    def test_clear(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])
        assert len(builder.entries) > 0
        builder.clear()
        assert builder.entries == []

    def test_accumulates_across_builds(self, foundational_dir: Path, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1])
        builder.build_from_directory(examples_repo_dir)
        # 3 foundational + 2 examples
        assert len(builder.entries) == 5

    def test_query_by_tag_across_repos(self, foundational_dir: Path, examples_repo_dir: Path):
        builder = TaxonomyBuilder()
        builder.build_from_directory(foundational_dir.parents[1], repo="pipecat-ai/pipecat")
        builder.build_from_directory(examples_repo_dir, repo="pipecat-ai/pipecat-examples")

        # "openai" should appear in both repos
        results = builder.query_by_tag("openai")
        repos = {e.repo for e in results}
        assert "pipecat-ai/pipecat" in repos
        assert "pipecat-ai/pipecat-examples" in repos


class TestTaxonomyBuilderTopicLayout:
    """Phase 1: topic-based examples layout (post-foundational reorg).

    Covers:
    (a) topic-based tree with subdir examples under multiple topics
    (b) topic-based tree where one topic contains flat ``.py`` files
    (c) legacy ``foundational/`` tree still works unchanged
    (d) mixed layout: ``foundational/`` + ``simple-chatbot/`` siblings (v0.0.96)
    (e) ``pipecat-examples``-style root-level layout still works
    (f) repo root with no ``examples/`` dir falls back correctly
    (g) Lookup-key parity vs ``_discover_under_examples``
    """

    # -- fixtures ----------------------------------------------------------

    @pytest.fixture
    def topic_repo_dir(self, tmp_path: Path) -> Path:
        """Topic-based layout: ``examples/<topic>/<example>/``.

        Mirrors post-reorg pipecat main: multiple topic dirs, each with
        one or more example subdirs.
        """
        examples = tmp_path / "examples"

        # function-calling/weather — subdir example
        fc = examples / "function-calling" / "weather"
        fc.mkdir(parents=True)
        (fc / "bot.py").write_text(
            "from pipecat.services.openai import OpenAILLMService\n"
            "from pipecat.services.deepgram import DeepgramSTTService\n"
        )
        (fc / "README.md").write_text(
            "# Weather\n\nFunction-calling example that reports weather.\n"
        )

        # function-calling/calendar — second subdir example under same topic
        cal = examples / "function-calling" / "calendar"
        cal.mkdir(parents=True)
        (cal / "bot.py").write_text("from pipecat.services.openai import OpenAILLMService\n")

        # transports/daily-demo — subdir example under a different topic
        tr = examples / "transports" / "daily-demo"
        tr.mkdir(parents=True)
        (tr / "bot.py").write_text("from pipecat.transports.daily import DailyTransport\n")

        # realtime/voice-agent — yet another topic
        rt = examples / "realtime" / "voice-agent"
        rt.mkdir(parents=True)
        (rt / "main.py").write_text("from pipecat.services.cartesia import CartesiaTTSService\n")

        return tmp_path

    @pytest.fixture
    def topic_repo_with_flat_topic_dir(self, tmp_path: Path) -> Path:
        """Topic-based layout where one topic contains flat ``.py`` files.

        The flat topic dir itself is the example (matches
        ``_discover_under_examples`` behaviour when a topic dir directly
        contains code files).
        """
        examples = tmp_path / "examples"

        # getting-started/ with flat code files at its root — topic is the example
        gs = examples / "getting-started"
        gs.mkdir(parents=True)
        (gs / "hello.py").write_text("from pipecat.pipeline.pipeline import Pipeline\nPipeline()\n")
        (gs / "README.md").write_text("# Getting Started\n\nQuickstart snippets.\n")

        # audio/echo-bot — standard subdir-style example under a sibling topic
        au = examples / "audio" / "echo-bot"
        au.mkdir(parents=True)
        (au / "bot.py").write_text("from pipecat.services.deepgram import DeepgramSTTService\n")

        return tmp_path

    @pytest.fixture
    def pipecat_examples_root(self, tmp_path: Path) -> Path:
        """pipecat-examples-style root-level layout (no ``examples/`` dir)."""
        root = tmp_path / "pipecat-examples"
        root.mkdir()

        chatbot = root / "chatbot"
        chatbot.mkdir()
        (chatbot / "main.py").write_text("from pipecat.services.openai import OpenAILLMService\n")
        (chatbot / "README.md").write_text("# Chatbot\n\nA chatbot.\n")

        story = root / "storytelling"
        story.mkdir()
        (story / "app.py").write_text(
            "from pipecat.services.anthropic import AnthropicLLMService\n"
        )

        return root

    @pytest.fixture
    def bare_repo_root(self, tmp_path: Path) -> Path:
        """Repo root with no ``examples/`` dir — must fall back safely."""
        root = tmp_path / "bare-repo"
        root.mkdir()
        # Some code lives at the root, but there is no examples/ dir.
        (root / "main.py").write_text(
            "from pipecat.pipeline.pipeline import Pipeline\nPipeline()\n"
        )
        return root

    # -- (a) topic-based tree with subdir examples under multiple topics ---

    def test_topic_layout_produces_entries_for_each_subdir(self, topic_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(topic_repo_dir, repo="pipecat-ai/pipecat")
        paths = {e.path for e in entries}
        # One entry per example dir under each topic.
        assert "examples/function-calling/weather" in paths
        assert "examples/function-calling/calendar" in paths
        assert "examples/transports/daily-demo" in paths
        assert "examples/realtime/voice-agent" in paths

    def test_topic_layout_paths_are_relative_to_repo_root(self, topic_repo_dir: Path):
        """Every entry.path must equal ex_dir.relative_to(repo_root).as_posix()."""
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(topic_repo_dir, repo="pipecat-ai/pipecat")
        for entry in entries:
            full = topic_repo_dir / entry.path
            assert full.is_dir(), f"entry.path {entry.path!r} does not resolve"
            assert entry.path == full.relative_to(topic_repo_dir).as_posix()

    def test_topic_layout_foundational_class_is_none(self, topic_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(topic_repo_dir, repo="pipecat-ai/pipecat")
        for entry in entries:
            assert entry.foundational_class is None

    def test_topic_layout_capability_tags_non_empty(self, topic_repo_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(topic_repo_dir, repo="pipecat-ai/pipecat")
        for entry in entries:
            assert entry.capabilities, (
                f"Entry {entry.path!r} must carry at least one capability tag"
            )

    def test_topic_layout_tag_includes_topic_name(self, topic_repo_dir: Path):
        """Capability tags start from topic dir name.

        Unknown topics (without an override map entry) should pass through
        as a single-tag value. Known compound topics may expand.
        """
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(topic_repo_dir, repo="pipecat-ai/pipecat")
        by_path = {e.path: e for e in entries}

        tr_tags = {t.name for t in by_path["examples/transports/daily-demo"].capabilities}
        assert "transports" in tr_tags

        # function-calling is one of the documented override-map entries
        fc_tags = {t.name for t in by_path["examples/function-calling/weather"].capabilities}
        assert "function-calling" in fc_tags

    # -- (b) topic-based tree where a topic contains flat .py files --------

    def test_flat_topic_dir_itself_becomes_the_example(self, topic_repo_with_flat_topic_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            topic_repo_with_flat_topic_dir, repo="pipecat-ai/pipecat"
        )
        paths = {e.path for e in entries}
        # getting-started has flat code files → topic dir itself is the example
        assert "examples/getting-started" in paths
        # audio/echo-bot is a nested subdir example
        assert "examples/audio/echo-bot" in paths

    def test_flat_topic_dir_entry_has_capabilities(self, topic_repo_with_flat_topic_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            topic_repo_with_flat_topic_dir, repo="pipecat-ai/pipecat"
        )
        by_path = {e.path: e for e in entries}
        gs = by_path["examples/getting-started"]
        assert gs.capabilities
        tag_names = {t.name for t in gs.capabilities}
        assert "getting-started" in tag_names

    # -- (c) legacy foundational/ tree still works unchanged ---------------

    def test_legacy_foundational_layout_unchanged(self, foundational_dir: Path):
        """Legacy ``examples/foundational/`` tree keeps producing the same
        foundational-class entries with unchanged path prefix and metadata.
        """
        repo_root = foundational_dir.parent.parent
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(repo_root, repo="pipecat-ai/pipecat")
        assert len(entries) == 3
        for entry in entries:
            assert entry.path.startswith("examples/foundational/")
            assert entry.foundational_class is not None

    # -- (d) mixed layout: foundational/ + simple-chatbot sibling (v0.0.96) -

    def test_mixed_v0096_layout_foundational_plus_sibling(self, tmp_path: Path):
        """At pins like ``v0.0.96``, ``examples/foundational/`` coexists with
        non-numbered sibling dirs such as ``simple-chatbot/``. Both must
        produce taxonomy entries.
        """
        # Foundational numbered example
        f = tmp_path / "examples" / "foundational" / "01-hello"
        f.mkdir(parents=True)
        (f / "bot.py").write_text("from pipecat.pipeline.pipeline import Pipeline\nPipeline()\n")
        (f / "README.md").write_text("# Hello\n\nHello example.\n")

        # v0.0.96-era sibling: simple-chatbot
        sc = tmp_path / "examples" / "simple-chatbot"
        sc.mkdir(parents=True)
        (sc / "bot.py").write_text("from pipecat.services.openai import OpenAILLMService\n")
        (sc / "README.md").write_text("# Simple Chatbot\n\nA simple chatbot.\n")

        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(tmp_path, repo="pipecat-ai/pipecat")

        paths = {e.path for e in entries}
        assert "examples/foundational/01-hello" in paths
        assert "examples/simple-chatbot" in paths

        by_path = {e.path: e for e in entries}
        assert by_path["examples/foundational/01-hello"].foundational_class == "01-hello"
        assert by_path["examples/simple-chatbot"].foundational_class is None

    # -- (e) pipecat-examples-style root-level layout still works ----------

    def test_root_level_layout_unchanged(self, pipecat_examples_root: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            pipecat_examples_root, repo="pipecat-ai/pipecat-examples"
        )
        ids = {e.example_id for e in entries}
        assert "example-chatbot" in ids
        assert "example-storytelling" in ids
        for entry in entries:
            assert entry.foundational_class is None

    # -- (f) repo root with no examples/ dir falls back correctly ---------

    def test_no_examples_dir_fallback(self, bare_repo_root: Path):
        """Repo with no ``examples/`` dir must not raise and must not emit
        entries with a stale ``examples/...`` path prefix.
        """
        builder = TaxonomyBuilder()
        # Must not raise
        entries = builder.build_from_directory(bare_repo_root, repo="org/bare-repo")
        # Whichever example is found, no entry should claim an ``examples/`` path.
        for entry in entries:
            assert not entry.path.startswith("examples/"), (
                f"Fallback emitted an entry with stale examples/ prefix: {entry.path!r}"
            )

    # -- (g) Lookup-key parity: _discover_under_examples ↔ taxonomy keys ---

    def test_lookup_key_parity_topic_layout(self, topic_repo_dir: Path):
        """Seam 1 contract: every dir returned by ``_discover_under_examples``
        must have a matching ``taxonomy_lookup[rel]`` entry built from the
        builder output. This is the unit contract for Seam 1 on the topic-layout
        walk; the smoke invariants check the same contract over ``_find_example_dirs``.
        """
        from pipecat_context_hub.services.ingest.github_ingest import (
            _discover_under_examples,
        )

        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            topic_repo_dir, repo="pipecat-ai/pipecat", commit_sha="abc123"
        )
        taxonomy_lookup = {e.path: e for e in entries}

        discovered = _discover_under_examples(topic_repo_dir / "examples")
        assert discovered, "fixture must produce at least one discovered dir"
        for ex_dir in discovered:
            rel = ex_dir.relative_to(topic_repo_dir).as_posix()
            assert rel in taxonomy_lookup, (
                f"No taxonomy entry for discovered dir {rel!r}; "
                f"available keys: {sorted(taxonomy_lookup.keys())}"
            )

    def test_lookup_key_parity_flat_topic_layout(self, topic_repo_with_flat_topic_dir: Path):
        """Parity test (g) also covers the flat-topic-dir case."""
        from pipecat_context_hub.services.ingest.github_ingest import (
            _discover_under_examples,
        )

        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(
            topic_repo_with_flat_topic_dir, repo="pipecat-ai/pipecat"
        )
        taxonomy_lookup = {e.path: e for e in entries}

        discovered = _discover_under_examples(topic_repo_with_flat_topic_dir / "examples")
        assert discovered
        for ex_dir in discovered:
            rel = ex_dir.relative_to(topic_repo_with_flat_topic_dir).as_posix()
            assert rel in taxonomy_lookup, (
                f"No taxonomy entry for discovered dir {rel!r}; "
                f"available keys: {sorted(taxonomy_lookup.keys())}"
            )

    def test_lookup_key_parity_mixed_v0096_layout(self, tmp_path: Path):
        """Parity test (g) extended to the v0.0.96 mixed layout."""
        from pipecat_context_hub.services.ingest.github_ingest import (
            _discover_under_examples,
        )

        f = tmp_path / "examples" / "foundational" / "01-hello"
        f.mkdir(parents=True)
        (f / "bot.py").write_text("from pipecat.pipeline.pipeline import Pipeline\nPipeline()\n")
        sc = tmp_path / "examples" / "simple-chatbot"
        sc.mkdir(parents=True)
        (sc / "bot.py").write_text("from pipecat.services.openai import OpenAILLMService\n")

        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(tmp_path, repo="pipecat-ai/pipecat")
        taxonomy_lookup = {e.path: e for e in entries}

        discovered = _discover_under_examples(tmp_path / "examples")
        assert discovered
        for ex_dir in discovered:
            rel = ex_dir.relative_to(tmp_path).as_posix()
            assert rel in taxonomy_lookup, (
                f"No taxonomy entry for discovered dir {rel!r}; "
                f"available keys: {sorted(taxonomy_lookup.keys())}"
            )


def test_no_junk_entries_from_repo_root(tmp_path: Path):
    """Phase 2: ``build_from_directory`` on a packaged-repo root with
    ``src/``, ``tests/``, ``docs/`` and a real ``examples/foo/bot.py`` must
    yield exactly one entry for ``examples/foo`` and zero entries for the
    non-example root siblings.
    """
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'pkg'\n")

    src = tmp_path / "src" / "pkg"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("")
    (src / "module.py").write_text("from pipecat.pipeline.pipeline import Pipeline\nPipeline()\n")

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_something.py").write_text("def test_ok():\n    assert True\n")

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text("# Docs\n")

    foo = tmp_path / "examples" / "foo"
    foo.mkdir(parents=True)
    (foo / "bot.py").write_text("from pipecat.services.openai import OpenAILLMService\n")
    (foo / "README.md").write_text("# Foo\n\nFoo example.\n")

    builder = TaxonomyBuilder()
    entries = builder.build_from_directory(
        tmp_path, repo="org/packaged-project", commit_sha="abc123"
    )

    paths = {e.path for e in entries}

    # Exactly one entry for examples/foo.
    foo_entries = [e for e in entries if e.path == "examples/foo"]
    assert len(foo_entries) == 1, (
        f"Expected exactly one entry for 'examples/foo'; got paths={sorted(paths)}"
    )

    # No junk entries for packaged-project sibling dirs.
    for junk in ("src", "tests", "docs"):
        assert junk not in paths, f"Fallback emitted junk entry for {junk!r}; paths={sorted(paths)}"


@pytest.mark.parametrize("packaged", [True, False])
def test_examples_repo_has_no_junk_entries(tmp_path: Path, packaged: bool):
    """Folders that discovery leaves out have no entry, in a packaged project or not."""
    junk = ("src", "tests", "docs", "scripts", ".github", ".claude")
    for name in ("real-example", *junk):
        (tmp_path / name).mkdir()
        (tmp_path / name / "main.py").write_text("x = 1\n")
    if packaged:
        (tmp_path / "pyproject.toml").write_text("[project]\nname = 'pkg'\n")

    # ``pyproject.toml`` is a code file in the root, which is then indexed too.
    expected = ["real-example", "."] if packaged else ["real-example"]
    assert [e.path for e in TaxonomyBuilder().build_from_directory(tmp_path)] == expected


def test_examples_repo_root_fallback_has_one_entry(tmp_path: Path):
    """The ingester indexes the root as one example, so an entry for a folder is junk."""
    for path in ("src/pkg/main.py", "clients/web/app.ts", "tests/unit/test_a.py"):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text("x = 1\n")

    assert [e.path for e in TaxonomyBuilder().build_from_directory(tmp_path)] == ["."]


def test_a_flat_examples_dir_has_the_only_entry(tmp_path: Path):
    """The ingester reads no folder beside ``examples/``, so an entry for one is junk."""
    for path in ("examples/bot.py", "solo/bot.py", "demo/cloud/bot.py", "demo/local/bot.py"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("x = 1\n")

    assert [e.path for e in TaxonomyBuilder().build_from_directory(tmp_path)] == ["examples"]


@pytest.mark.parametrize(
    ("path", "folder", "expected"),
    [
        ("kit", "kit", True),
        ("kit/one", "kit", True),
        ("Kit/one", "kit", False),
        ("kit-two", "kit", False),
        ("kit", "kit/one", False),
        ("kit", "", True),
    ],
)
def test_is_in_compares_names_on_windows_too(path: str, folder: str, expected: bool):
    root = PureWindowsPath("C:/clone")
    assert taxonomy._is_in(root / path, root / folder) is expected  # type: ignore[arg-type]


class TestExampleInAGroup:
    def _entries(self, root: Path, files: dict[str, str]) -> dict[str, TaxonomyEntry]:
        for path, text in {"solo/bot.py": "x = 1\n", **files}.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text)
        return {e.path: e for e in TaxonomyBuilder().build_from_directory(root)}

    def test_readme_and_summary_of_the_group_stand_in(self, tmp_path: Path):
        entries = self._entries(
            tmp_path,
            {
                "twilio-chatbot/README.md": "# Twilio\n\nPhone bots on LiveKit.\n",
                "twilio-chatbot/inbound/bot.py": "x = 1\n",
                "twilio-chatbot/outbound/bot.py": "x = 1\n",
                "twilio-chatbot/outbound/README.md": "# Out\n\nIt calls you.\n",
            },
        )

        inbound = entries["twilio-chatbot/inbound"]
        outbound = entries["twilio-chatbot/outbound"]
        assert inbound.summary == "Phone bots on LiveKit."
        assert outbound.summary == "It calls you."
        for entry in (inbound, outbound):
            assert {t.name for t in entry.capabilities} == {"twilio", "chatbot"}

    def test_the_readme_of_the_group_is_read_once(self, tmp_path: Path):
        files = {f"group/{i}/bot.py": "x = 1\n" for i in range(3)}
        with patch.object(taxonomy, "read_file", wraps=read_file) as read:
            entries = self._entries(tmp_path, {"group/README.md": "# G\n\nAll.\n", **files})

        assert [e.summary for p, e in entries.items() if p != "solo"] == ["All."] * 3
        readme = tmp_path / "group" / "README.md"
        assert [c.args[0] for c in read.call_args_list].count(readme) == 1

    def test_a_group_without_a_readme(self, tmp_path: Path):
        entries = self._entries(tmp_path, {"moq/agent-server/bot.py": "x = 1\n"})
        entry = entries["moq/agent-server"]
        assert (entry.readme_content, entry.summary) == (None, "")


@pytest.mark.parametrize(
    "paths",
    [
        ["a-b", "a/b", "a/b-c", "a-b-c"],
        # Frozen from guidance-for-voice-agents-on-aws: both were "example-src".
        ["examples/TEMPLATE/src", "examples/nova-sonic-webrtc/src", "examples/src", "examples"],
    ],
)
def test_every_example_has_an_id_of_its_own(tmp_path: Path, paths: list[str]):
    for path in paths:
        (tmp_path / path).mkdir(parents=True, exist_ok=True)
        (tmp_path / path / "bot.py").write_text("x = 1\n")
    builder = TaxonomyBuilder()
    builder.build_from_directory(tmp_path)

    assert {e.example_id: e.path for e in builder.entries} == {f"example-{p}": p for p in paths}
    for path in paths:
        entry = builder.query_by_example_id(f"example-{path}")
        assert entry is not None and entry.path == path


class TestKeyFiles:
    @staticmethod
    def _lay_out(root: Path, *paths: str) -> None:
        for path in paths:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text("x = 1\n")

    @staticmethod
    def _key_files(root: Path, example: str) -> list[str]:
        files = _example_files(root / example, root, [root / example])
        return _find_key_files(files, root / example, root)

    def test_direct_python_files_are_enough(self, tmp_path: Path):
        self._lay_out(tmp_path / "x/ex", "b.py", "README.md", "a.py", "app.ts", "sub/c.py")
        assert self._key_files(tmp_path, "x/ex") == ["x/ex/README.md", "x/ex/a.py", "x/ex/b.py"]

    def test_nested_files_the_shallowest_first(self, tmp_path: Path):
        self._lay_out(
            tmp_path / "ex",
            "README.md",
            "a/deep/z.py",
            "server/bot.py",
            "server/requirements.txt",
            "client/README.md",
            "client/app.ts",
            "node_modules/p/i.py",
            ".claude/h.py",
            "server/venv/v.py",
        )
        assert self._key_files(tmp_path, "ex") == [
            "ex/README.md",
            "ex/client/README.md",
            "ex/server/bot.py",
            "ex/server/requirements.txt",
            "ex/a/deep/z.py",
        ]

    def test_at_most_twenty(self, tmp_path: Path):
        self._lay_out(tmp_path / "ex", *(f"a/{i:02}.py" for i in range(30)), "z.txt", "z/0.py")
        assert self._key_files(tmp_path, "ex") == [f"ex/a/{i:02}.py" for i in range(20)]

    # The files of an example that come before its Python files, in the order of the list, and
    # the folder of the Python files. "" is the example's own folder.
    PLACES: dict[str, tuple[str, list[str], str]] = {
        "direct": ("ex", ["README.md", "requirements.txt"], ""),
        "nested": ("ex", ["README.md"], "z/"),
        "nested, after many files that are no code": (
            "ex",
            [f"{i:02}/{name}" for i in range(15) for name in ("README.md", "requirements.txt")],
            "z/",
        ),
        "hidden": ("ex", ["README.md"], ".h/"),
        "hidden, after many files that are no code": (
            "ex",
            [f"{i:02}/README.md" for i in range(30)],
            "z/.h/",
        ),
        "repo root": (".", ["README.md", "requirements.txt"], ""),
    }

    @pytest.mark.parametrize("python_files", [0, 1, 17, 18, 19, 20, 21, 90])
    @pytest.mark.parametrize("place", PLACES)
    def test_the_first_twenty_with_a_python_file(
        self, tmp_path: Path, place: str, python_files: int
    ):
        """Of ``examples/voice`` of pipecat, 90 files were in every search hit."""
        example, before, folder = self.PLACES[place]
        code = [f"{folder}z{i:02}.py" for i in range(python_files)]
        self._lay_out(tmp_path / example, *before, *code)
        names = [p if example == "." else f"{example}/{p}" for p in before + code]

        expected = names[:20]
        if code and len(before) >= 20:
            expected = [*names[:19], names[len(before)]]
        found = self._key_files(tmp_path, example)
        assert found == expected
        assert any(name.endswith(".py") for name in found) is (python_files > 0)

    def test_hidden_files_if_no_other_folder_has_python(self, tmp_path: Path):
        self._lay_out(tmp_path / "ex", "README.md", "web/app.ts", ".claude/server/bot.py")
        assert self._key_files(tmp_path, "ex") == ["ex/README.md", "ex/.claude/server/bot.py"]

    def test_the_examples_folder_lists_no_files_of_the_examples_in_it(self, tmp_path: Path):
        self._lay_out(tmp_path, "examples/compose.yaml", "examples/README.md", "examples/a/bot.py")
        entries = TaxonomyBuilder().build_from_directory(tmp_path)
        assert {e.path: e.key_files for e in entries} == {
            "examples": ["examples/README.md"],
            "examples/a": ["examples/a/bot.py"],
        }

    def test_the_repo_root_lists_only_its_own_files(self, tmp_path: Path):
        self._lay_out(tmp_path, "README.md", "src/pkg/main.py")
        (entry,) = TaxonomyBuilder().build_from_directory(tmp_path)
        assert entry.key_files == ["README.md"]


class TestTaxonomyEntryRoundTrip:
    """Verify that taxonomy entries produced by the builder round-trip through JSON."""

    def test_round_trip(self, foundational_dir: Path):
        builder = TaxonomyBuilder()
        entries = builder.build_from_directory(foundational_dir.parents[1])
        for entry in entries:
            json_str = entry.model_dump_json()
            rebuilt = TaxonomyEntry.model_validate_json(json_str)
            assert rebuilt == entry


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges on Windows")
class TestSymlinkedPythonFiles:
    """A committed symlink must never be read, and a dangling one must never abort a refresh.

    Frozen from a live failure: an indexed repo committed
    ``reports/.../diagnostic-candidate/model_config.py ->
    /models/derived/model_config.py``, an absolute path that exists only on the
    author's machine. ``read_text`` on it raised ``FileNotFoundError`` and took the
    whole ``refresh`` down.
    """

    _CODE = "from pipecat.services.elevenlabs import ElevenLabsTTSService\n"

    def _dangling(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "model_config.py").symlink_to("/models/derived/model_config.py")

    def _code_tags(self, entry: TaxonomyEntry) -> set[str]:
        return {t.name for t in entry.capabilities if t.source == "code"}

    def test_dangling_symlink_in_a_root_level_example_does_not_abort(self, tmp_path: Path):
        example = tmp_path / "my-example"
        example.mkdir()
        (example / "bot.py").write_text(
            "from pipecat.services.deepgram import DeepgramSTTService\n"
        )
        self._dangling(example / "reports" / "diagnostic-candidate")

        entries = TaxonomyBuilder().build_from_directory(tmp_path, repo="o/r", commit_sha="abc")

        (entry,) = [e for e in entries if e.example_id == "example-my-example"]
        assert "deepgram" in self._code_tags(entry)  # the real file is still scanned

    def test_dangling_symlink_in_a_topic_example_does_not_abort(self, tmp_path: Path):
        topic = tmp_path / "examples" / "voice"
        example = topic / "agent"
        example.mkdir(parents=True)
        (example / "bot.py").write_text(
            "from pipecat.services.deepgram import DeepgramSTTService\n"
        )
        self._dangling(example / "nested")

        entries = TaxonomyBuilder().build_from_directory(tmp_path, repo="o/r")

        assert any("deepgram" in self._code_tags(e) for e in entries)

    def test_dangling_symlink_in_a_foundational_example_does_not_abort(self, tmp_path: Path):
        example = tmp_path / "examples" / "foundational" / "01-hello"
        example.mkdir(parents=True)
        (example / "bot.py").write_text(self._CODE)
        self._dangling(example)

        (entry,) = TaxonomyBuilder().build_from_directory(tmp_path, repo="o/r")

        assert "elevenlabs" in self._code_tags(entry)

    def test_a_valid_symlink_is_not_followed_either(self, tmp_path: Path):
        outside = tmp_path / "outside.py"
        outside.write_text(self._CODE)
        example = tmp_path / "repo" / "my-example"
        example.mkdir(parents=True)
        (example / "bot.py").write_text("x = 1\n")
        (example / "linked.py").symlink_to(outside)

        entries = TaxonomyBuilder().build_from_directory(tmp_path / "repo", repo="o/r")

        (entry,) = [e for e in entries if e.example_id == "example-my-example"]
        assert "elevenlabs" not in self._code_tags(entry)

    def test_a_symlink_into_an_untraversable_directory_does_not_abort(self, tmp_path: Path):
        """``Path.is_file()`` follows the link and raises ``PermissionError`` on 3.11-3.13.

        3.14 returns False; ``lstat`` never raises.
        """
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root can traverse any directory")
        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "secret.py").write_text(self._CODE)
        example = tmp_path / "repo" / "my-example"
        example.mkdir(parents=True)
        (example / "bot.py").write_text("from pipecat.services.deepgram import X\n")
        (example / "linked.py").symlink_to(locked / "secret.py")
        (example / "README.md").symlink_to(locked / "secret.py")
        locked.chmod(0)
        try:
            entries = TaxonomyBuilder().build_from_directory(tmp_path / "repo", repo="o/r")
        finally:
            locked.chmod(0o700)

        (entry,) = [e for e in entries if e.example_id == "example-my-example"]
        assert "deepgram" in self._code_tags(entry)
        assert entry.readme_content is None
        assert entry.key_files == [f"{entry.path}/bot.py"]

    @pytest.mark.parametrize("layout", ["root", "topic", "foundational"])
    def test_a_symlinked_readme_is_not_read(self, tmp_path: Path, layout: str):
        """A README symlink would otherwise copy an outside file into ``readme_content``."""
        outside = tmp_path / "outside.txt"
        outside.write_text("# stolen\n\nlocal secret\n")
        repo = tmp_path / "repo"
        builder = TaxonomyBuilder()
        if layout == "root":
            example = repo / "my-example"
        elif layout == "topic":
            example = repo / "examples" / "voice" / "agent"
        else:
            example = repo / "examples" / "foundational" / "01-hello"
        example.mkdir(parents=True)
        (example / "bot.py").write_text("x = 1\n")
        (example / "README.md").symlink_to(outside)

        (entry,) = builder.build_from_directory(repo, repo="o/r")
        assert entry.readme_content is None
        assert entry.summary == ""
        assert not any(name.endswith("README.md") for name in entry.key_files)

    def test_a_symlinked_flat_foundational_file_is_skipped(self, tmp_path: Path):
        outside = tmp_path / "outside.py"
        outside.write_text(self._CODE)
        foundational = tmp_path / "repo" / "examples" / "foundational"
        foundational.mkdir(parents=True)
        (foundational / "01-real.py").write_text("x = 1\n")
        (foundational / "02-linked.py").symlink_to(outside)

        entries = TaxonomyBuilder().build_from_directory(tmp_path / "repo", repo="o/r")

        assert [e.path for e in entries] == [
            "examples/foundational",
            "examples/foundational/01-real.py",
        ]


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges on Windows")
class TestSymlinkedExampleDirectories:
    """A committed directory symlink is never an example: its README and code stay unread.

    Frozen from a security review: ``my-example -> /somewhere/outside`` was followed
    by two layouts of the taxonomy builder, so the outside
    directory's ``README.md`` reached ``readme_content`` (returned by
    ``get_example``) and its ``.py`` files fed the capability tags.
    """

    _SECRET = "TOP-SECRET-OUTSIDE-THE-CLONE"

    def _outside(self, tmp_path: Path) -> Path:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "README.md").write_text(self._SECRET + "\n")
        (outside / "bot.py").write_text("from pipecat.services.elevenlabs import X\n")
        return outside

    def _assert_unread(self, entries: list[TaxonomyEntry], linked_id: str) -> None:
        assert linked_id not in {e.example_id for e in entries}
        for e in entries:
            assert self._SECRET not in (e.readme_content or "")
            assert "elevenlabs" not in {t.name for t in e.capabilities}

    def test_examples_repo_layout(self, tmp_path: Path):
        repo = tmp_path / "repo"
        (repo / "real").mkdir(parents=True)
        (repo / "real" / "bot.py").write_text("x = 1\n")
        (repo / "linked").symlink_to(self._outside(tmp_path))

        entries = TaxonomyBuilder().build_from_directory(repo, repo="o/r")

        assert [e.example_id for e in entries] == ["example-real"]
        self._assert_unread(entries, "example-linked")

    def test_foundational_layout(self, tmp_path: Path):
        foundational = tmp_path / "repo" / "examples" / "foundational"
        (foundational / "01-real").mkdir(parents=True)
        (foundational / "01-real" / "bot.py").write_text("x = 1\n")
        (foundational / "02-linked").symlink_to(self._outside(tmp_path))

        entries = TaxonomyBuilder().build_from_directory(tmp_path / "repo", repo="o/r")

        assert [e.example_id for e in entries] == ["foundational-01-real"]
        self._assert_unread(entries, "foundational-02-linked")

    def test_topic_layout_through_build_from_directory(self, tmp_path: Path):
        repo = tmp_path / "repo"
        topic = repo / "examples" / "voice"
        (topic / "real").mkdir(parents=True)
        (topic / "real" / "bot.py").write_text("x = 1\n")
        (topic / "linked").symlink_to(self._outside(tmp_path))

        entries = TaxonomyBuilder().build_from_directory(repo, repo="o/r")

        assert {e.example_id for e in entries if "linked" in e.example_id} == set()
        self._assert_unread(entries, "voice-linked")

    def test_symlinked_foundational_root_is_not_scanned(self, tmp_path: Path):
        repo = tmp_path / "repo"
        (repo / "examples").mkdir(parents=True)
        outside = tmp_path / "outside-foundational"
        (outside / "01-x").mkdir(parents=True)
        (outside / "01-x" / "README.md").write_text(self._SECRET + "\n")
        (repo / "examples" / "foundational").symlink_to(outside)

        entries = TaxonomyBuilder().build_from_directory(repo, repo="o/r")

        assert all(self._SECRET not in (e.readme_content or "") for e in entries)
        assert not any(e.example_id.startswith("foundational-") for e in entries)

    def test_symlinked_examples_dir_holding_foundational_is_not_scanned(self, tmp_path: Path):
        """``examples/foundational`` is a real directory only *through* the link.

        ``is_plain_dir`` inspects the last component alone, so ``examples`` itself must
        be vetted first; otherwise its outside ``foundational/`` was scanned and read.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        outside = tmp_path / "outside-examples"
        (outside / "foundational" / "01-x").mkdir(parents=True)
        (outside / "foundational" / "01-x" / "README.md").write_text(self._SECRET + "\n")
        (outside / "foundational" / "01-x" / "bot.py").write_text(
            "from pipecat.services.elevenlabs import X\n"
        )
        (repo / "examples").symlink_to(outside)

        entries = TaxonomyBuilder().build_from_directory(repo, repo="o/r")

        assert not any(e.example_id.startswith("foundational-") for e in entries)
        self._assert_unread(entries, "foundational-01-x")

    def test_symlinked_examples_dir_holding_topics_is_not_scanned(self, tmp_path: Path):
        repo = tmp_path / "repo"
        repo.mkdir()
        outside = tmp_path / "outside-examples"
        (outside / "voice" / "one").mkdir(parents=True)
        (outside / "voice" / "one" / "README.md").write_text(self._SECRET + "\n")
        (repo / "examples").symlink_to(outside)

        entries = TaxonomyBuilder().build_from_directory(repo, repo="o/r")

        assert not any(e.example_id.startswith("voice-") for e in entries)
        self._assert_unread(entries, "voice-one")

    def test_marker_links_in_the_repo_root_do_not_abort(self, tmp_path: Path):
        """The builder must not stat through ``src`` / ``pyproject.toml`` links."""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root can traverse any directory")
        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "pyproject.toml").write_text("[project]\n")
        (locked / "src").mkdir()
        repo = tmp_path / "repo"
        (repo / "real").mkdir(parents=True)
        (repo / "real" / "bot.py").write_text("x = 1\n")
        (repo / "pyproject.toml").symlink_to(locked / "pyproject.toml")
        (repo / "src").symlink_to(locked / "src")
        locked.chmod(0)
        try:
            entries = TaxonomyBuilder().build_from_directory(repo, repo="o/r")
        finally:
            locked.chmod(0o700)

        assert [e.example_id for e in entries] == ["example-real"]
