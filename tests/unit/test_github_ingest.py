"""Unit tests for the GitHub repo ingester."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pipecat_context_hub.services.index.errors import IncompatibleIndexFormatError
from pipecat_context_hub.services.ingest import github_ingest, taxonomy
from pipecat_context_hub.services.ingest.github_ingest import (
    CloneResult,
    GitHubRepoIngester,
    TagNotFoundError,
    _cut_code,
    _discover_root_level_examples,
    _example_code_files,
    _find_example_dirs,
    _force_rmtree,
    _infer_domain,
    _is_valid_clone,
    _make_chunk_id,
    _resolve_origin_head_commit,
    repo_ref_is_tainted,
)
from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO, FrameworkVersion
from pipecat_context_hub.services.ingest.taxonomy import TaxonomyBuilder
from pipecat_context_hub.shared.code_chunks import (
    _chunk_by_boundaries,
    _chunk_by_lines,
    chunk_code,
    join_chunks,
)
from pipecat_context_hub.shared.config import ChunkingConfig, HubConfig, StorageConfig
from pipecat_context_hub.shared.types import ChunkedRecord
from tests.smoke.invariants import assert_no_example_dir_missed

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_writer() -> AsyncMock:
    """Create a mock IndexWriter."""
    writer = AsyncMock()
    writer.upsert = AsyncMock(side_effect=lambda records: len(records))
    writer.delete_by_source = AsyncMock(return_value=0)
    return writer


def _create_fake_repo(tmp_path: Path, repo_name: str, files: dict[str, str]) -> Path:
    """Create a fake git-like repo directory with files.

    ``files`` maps relative paths to content.
    """
    from git import Repo as GitRepo

    repo_dir = tmp_path / repo_name
    repo_dir.mkdir(parents=True, exist_ok=True)

    for rel_path, content in files.items():
        fpath = repo_dir / rel_path
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")

    git_repo = GitRepo.init(str(repo_dir))
    with git_repo.config_writer() as config:
        config.set_value("user", "name", "Test User")
        config.set_value("user", "email", "test@example.com")
    git_repo.index.add([str(repo_dir / p) for p in files])
    git_repo.index.commit("initial commit")
    return repo_dir


def _create_remote_and_clone(
    tmp_path: Path, repo_slug: str, files: dict[str, str]
) -> tuple[Path, Path]:
    """Create a source repo with a bare origin and return the local clone path."""
    from git import Repo as GitRepo

    source_dir = _create_fake_repo(tmp_path, "source_repo", files)
    source_repo = GitRepo(str(source_dir))
    bare_remote = tmp_path / "origin.git"
    GitRepo.clone_from(str(source_dir), str(bare_remote), bare=True)
    source_repo.create_remote("origin", str(bare_remote))
    branch = source_repo.active_branch.name
    source_repo.git.push("origin", branch, "--tags")

    safe_name = repo_slug.replace("/", "_")
    clone_dir = tmp_path / "data" / "repos" / safe_name
    clone_dir.parent.mkdir(parents=True, exist_ok=True)
    GitRepo.clone_from(str(bare_remote), str(clone_dir))
    return source_dir, clone_dir


def _commit_and_push(
    source_dir: Path,
    rel_path: str,
    content: str,
    *,
    tag: str | None = None,
) -> str:
    """Commit a change in the source repo and push it to origin."""
    from git import Repo as GitRepo

    repo = GitRepo(str(source_dir))
    file_path = source_dir / rel_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")
    repo.index.add([str(file_path)])
    repo.index.commit("update")
    if tag is not None:
        repo.git.update_ref(f"refs/tags/{tag}", "HEAD")
    branch = repo.active_branch.name
    repo.git.push("origin", branch, "--tags")
    return repo.head.commit.hexsha


# ---------------------------------------------------------------------------
# chunk_code tests
# ---------------------------------------------------------------------------


class TestChunkCode:
    """Tests for the chunk_code function."""

    def test_small_file_single_chunk(self):
        """A file smaller than max_tokens returns a single chunk."""
        source = "x = 1\ny = 2\n"
        chunks = chunk_code(source, max_tokens=256)
        assert len(chunks) == 1
        assert chunks[0] == source

    def test_function_boundary_splitting(self):
        """Large file with functions splits at boundaries."""
        funcs = []
        for i in range(10):
            body = "\n".join(f"    line_{i}_{j} = {j}" for j in range(20))
            funcs.append(f"def func_{i}():\n{body}\n\n")
        source = "\n".join(funcs)
        chunks = chunk_code(source, max_tokens=100, overlap_tokens=0, prefer_boundaries=True)
        assert len(chunks) > 1
        # Each chunk should contain at least one function definition.
        for chunk in chunks:
            assert "def func_" in chunk or "line_" in chunk

    def test_line_based_fallback(self):
        """When prefer_boundaries=False, falls back to line splitting."""
        source = "\n".join(f"line_{i} = {i}" for i in range(200))
        chunks = chunk_code(source, max_tokens=50, overlap_tokens=5, prefer_boundaries=False)
        assert len(chunks) > 1

    def test_no_boundaries_falls_back(self):
        """File with no function/class defs falls back to line-based."""
        source = "\n".join(f"x_{i} = {i}" for i in range(200))
        chunks = chunk_code(source, max_tokens=50, overlap_tokens=0, prefer_boundaries=True)
        assert len(chunks) > 1

    def test_overlap_present(self):
        """Chunks with overlap share content at boundaries."""
        funcs = []
        for i in range(5):
            body = "\n".join(f"    v_{i}_{j} = {j}" for j in range(30))
            funcs.append(f"def func_{i}():\n{body}\n\n")
        source = "\n".join(funcs)
        chunks = chunk_code(source, max_tokens=80, overlap_tokens=10, prefer_boundaries=True)
        if len(chunks) >= 2:
            # The end of chunk 0 should appear at the start of chunk 1.
            tail = chunks[0][-20:]
            assert tail in chunks[1]

    def test_empty_source(self):
        """Empty string returns single empty chunk."""
        chunks = chunk_code("", max_tokens=256)
        assert chunks == [""]

    @pytest.mark.parametrize("before", ["", "def", "class", "async def", "async", "@", "\n", "x"])
    @pytest.mark.parametrize("after", ["", "def f():", "f():", "\n", "\r\n"])
    def test_what_is_stored_is_what_postgres_can_hold(self, before: str, after: str):
        """Wherever a NUL is, its space leads to one cut, from which the file is rebuilt."""
        source = "".join(f"{before}\0{after}{'y' * (i % 90)}\n" for i in range(150))
        chunks = _cut_code(source, ChunkingConfig())
        assert len(chunks) > 2 and not any("\0" in chunk for chunk in chunks)
        pieces = join_chunks(chunks, max_tokens=256, overlap_tokens=25, prefer_boundaries=True)
        assert pieces is not None and "".join(pieces) == source.replace("\0", " ")


# ---------------------------------------------------------------------------
# _chunk_by_lines tests
# ---------------------------------------------------------------------------


class TestChunkByLines:
    """Tests for the line-based chunker."""

    def test_basic_splitting(self):
        lines = [f"line_{i}\n" for i in range(100)]
        chunks = _chunk_by_lines(lines, max_tokens=20, overlap_tokens=0)
        assert len(chunks) > 1
        # All lines should appear across chunks.
        joined = "".join(chunks)
        for line in lines:
            assert line in joined

    def test_single_line_chunk(self):
        lines = ["short\n"]
        chunks = _chunk_by_lines(lines, max_tokens=256, overlap_tokens=0)
        assert len(chunks) == 1


# ---------------------------------------------------------------------------
# _chunk_by_boundaries tests
# ---------------------------------------------------------------------------


class TestChunkByBoundaries:
    """Tests for the boundary-aware chunker."""

    def test_no_boundaries_returns_empty(self):
        lines = ["x = 1\n", "y = 2\n"]
        result = _chunk_by_boundaries(lines, max_tokens=256, overlap_tokens=0)
        assert result == []

    def test_single_function(self):
        lines = ["def foo():\n", "    return 1\n"]
        result = _chunk_by_boundaries(lines, max_tokens=256, overlap_tokens=0)
        assert len(result) == 1
        assert "def foo" in result[0]


# ---------------------------------------------------------------------------
# _make_chunk_id tests
# ---------------------------------------------------------------------------


class TestMakeChunkId:
    """Tests for deterministic chunk ID generation."""

    def test_deterministic(self):
        id1 = _make_chunk_id("pipecat-ai/pipecat", "examples/foo.py", "abc123", 0)
        id2 = _make_chunk_id("pipecat-ai/pipecat", "examples/foo.py", "abc123", 0)
        assert id1 == id2

    def test_different_index_different_id(self):
        id1 = _make_chunk_id("repo", "path.py", "sha", 0)
        id2 = _make_chunk_id("repo", "path.py", "sha", 1)
        assert id1 != id2

    def test_format(self):
        cid = _make_chunk_id("r", "p", "s", 0)
        assert len(cid) == 24
        # Should be valid hex.
        int(cid, 16)

    def test_matches_expected_sha256(self):
        key = "repo:path.py:sha:0"
        expected = hashlib.sha256(key.encode()).hexdigest()[:24]
        assert _make_chunk_id("repo", "path.py", "sha", 0) == expected


class TestRepoRefIsTainted:
    def test_matches_commit_prefix(self, tmp_path: Path):
        repo_dir = _create_fake_repo(tmp_path, "repo", {"main.py": "print('ok')\n"})
        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha
        assert repo_ref_is_tainted(repo_dir, commit_sha, {commit_sha[:8]})

    def test_matches_tag_name(self, tmp_path: Path):
        repo_dir = _create_fake_repo(tmp_path, "repo", {"main.py": "print('ok')\n"})
        from git import Repo as GitRepo

        git_repo = GitRepo(str(repo_dir))
        git_repo.git.update_ref("refs/tags/v1.2.3", "HEAD")
        commit_sha = git_repo.head.commit.hexsha
        assert repo_ref_is_tainted(repo_dir, commit_sha, {"v1.2.3"})

    def test_non_matching_tag_returns_false(self, tmp_path: Path):
        """A tainted tag that exists locally but names a different commit is
        genuinely not tainted — distinct from the tag being absent entirely,
        which is covered by ``test_missing_named_ref_fails_closed`` below.
        """
        repo_dir = _create_fake_repo(tmp_path, "repo", {"main.py": "print('ok')\n"})
        from git import Repo as GitRepo

        git_repo = GitRepo(str(repo_dir))
        first_commit_sha = git_repo.head.commit.hexsha
        (repo_dir / "main.py").write_text("print('second')\n", encoding="utf-8")
        git_repo.index.add([str(repo_dir / "main.py")])
        git_repo.index.commit("second commit")
        git_repo.git.update_ref("refs/tags/v9.9.9", "HEAD")

        assert not repo_ref_is_tainted(repo_dir, first_commit_sha, {"v9.9.9"})

    def test_missing_named_ref_fails_closed(self, tmp_path: Path):
        """Regression (Round 3 Finding #3): a named tainted ref configured but
        absent from the local tag set (e.g. deleted upstream and pruned)
        must fail closed — treated as tainted — matching this function's
        other two failure branches (can't-open-repo, can't-resolve-tag).
        Silently falling through to "not tainted" would let an operator's
        explicit exclusion slip back into the index.
        """
        repo_dir = _create_fake_repo(tmp_path, "repo", {"main.py": "print('ok')\n"})
        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha
        assert repo_ref_is_tainted(repo_dir, commit_sha, {"v9.9.9"})

    def test_repo_open_failure_fails_closed_for_named_refs(self, tmp_path: Path):
        missing_repo = tmp_path / "missing-repo"
        assert repo_ref_is_tainted(missing_repo, "deadbeef", {"v1.2.3"})


class TestCloneOrFetchCheckoutControl:
    def test_invalid_repo_slug_rejected(self, tmp_path: Path):
        config = HubConfig(storage=StorageConfig(data_dir=tmp_path / "data"))
        ingester = GitHubRepoIngester(config, _make_mock_writer())

        with pytest.raises(ValueError, match="Invalid repo slug"):
            ingester.clone_or_fetch("../evil")

    def test_invalid_repo_slug_error_echoes_the_slug_and_gets_no_access_hint(self, tmp_path: Path):
        """The rejection runs before git and its message is the configured slug,
        so a refusal phrase in the slug is not GitHub's answer."""
        from pipecat_context_hub.shared.repo_access import clone_failure_message

        config = HubConfig(storage=StorageConfig(data_dir=tmp_path / "data"))
        ingester = GitHubRepoIngester(config, _make_mock_writer())
        slug = "acme/Authentication Failed"

        with pytest.raises(ValueError) as caught:
            ingester.clone_or_fetch(slug)

        assert str(caught.value) == f"Invalid repo slug: {slug}"
        assert clone_failure_message(slug, caught.value) == (
            f"Failed to clone/fetch {slug}: {caught.value}"
        )

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="verified against POSIX git only (local-path URL rewrite, how git echoes "
        "the target); the matcher itself is platform-independent.",
    )
    def test_failed_clone_names_the_clone_target_last_in_its_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """`repo_access` strips the git command's last argument from stderr as the
        clone target; pin that against the real `clone_from` argv. The GitHub URL
        is rewritten to a missing local path, so no network is used."""
        import subprocess

        from git.exc import GitCommandError

        from pipecat_context_hub.shared.repo_access import clone_failure_message

        # Git only from this test's config: a global or system `insteadOf` for
        # https://github.com/ (say, to SSH) would otherwise outrank the rewrite
        # below. No prompt and no ssh, should anything still reach the network.
        empty_global = tmp_path / "gitconfig"
        empty_global.write_text("")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_global))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
        monkeypatch.setenv("GIT_SSH_COMMAND", "false")
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path / 'missing'}/.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
        # The isolation itself: the rewrite above is the only URL rule git sees.
        rules = subprocess.run(
            ["git", "config", "--get-regexp", r"^url\."],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.splitlines()
        assert rules == [f"url.{tmp_path / 'missing'}/.insteadof https://github.com/"]
        # A refusal phrase in the data dir: git repeats the target in its stderr.
        data_dir = tmp_path / "Authentication Failed"
        config = HubConfig(storage=StorageConfig(data_dir=data_dir))
        ingester = GitHubRepoIngester(config, _make_mock_writer())

        with pytest.raises(GitCommandError) as caught:
            ingester.clone_or_fetch("acme/private")

        exc = caught.value
        target = str(data_dir / "repos" / "acme_private")
        assert exc.command[-2:] == ["https://github.com/acme/private.git", target]
        assert target in str(exc.stderr)
        assert clone_failure_message("acme/private", exc) == (
            f"Failed to clone/fetch acme/private: {exc}"
        )

    def test_head_sentinel_tag_rejected(self, tmp_path: Path):
        """Regression: `tag="head"` must be rejected up front rather than
        attempted as a literal (nonexistent) tag lookup — callers requesting
        a default-branch checkout must pass `tag=None`."""
        config = HubConfig(storage=StorageConfig(data_dir=tmp_path / "data"))
        ingester = GitHubRepoIngester(config, _make_mock_writer())

        with pytest.raises(ValueError, match="must not be the 'head' sentinel"):
            ingester.clone_or_fetch("pipecat-ai/pipecat", tag="head")

    def test_malformed_tag_error_does_not_claim_available_tags(self, tmp_path: Path):
        from git import Repo as GitRepo

        repo_dir = _create_fake_repo(tmp_path, "test-repo", {"README.md": "# Test\n"})

        with pytest.raises(TagNotFoundError, match="Invalid tag format") as exc_info:
            GitHubRepoIngester._resolve_tag(GitRepo(str(repo_dir)), "bad tag!!")

        assert "Available tags" not in str(exc_info.value)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="GitPython worktree handle flake on Windows (WinError 6: invalid "
        "handle); unrelated to ingestion logic, which is covered on Linux/macOS.",
    )
    def test_checkout_false_keeps_existing_worktree_and_fetches_tags(self, tmp_path: Path):
        from git import Repo as GitRepo

        repo_slug = "test-org/test-repo"
        source_dir, clone_dir = _create_remote_and_clone(
            tmp_path,
            repo_slug,
            {"main.py": "print('old')\n"},
        )
        config = HubConfig(
            storage=StorageConfig(data_dir=tmp_path / "data"),
            sources=HubConfig().sources.model_copy(update={"repos": [repo_slug]}),
        )
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        local_repo = GitRepo(str(clone_dir))
        old_sha = local_repo.head.commit.hexsha
        new_sha = _commit_and_push(
            source_dir,
            "main.py",
            "print('new')\n",
            tag="v1.2.3",
        )

        repo_path, fetched_sha, _tag = ingester.clone_or_fetch(repo_slug, checkout=False)

        assert repo_path == clone_dir
        assert fetched_sha == new_sha
        assert GitRepo(str(clone_dir)).head.commit.hexsha == old_sha
        assert repo_ref_is_tainted(clone_dir, fetched_sha, {"v1.2.3"})

        ingester.checkout_commit(clone_dir, fetched_sha)
        assert GitRepo(str(clone_dir)).head.commit.hexsha == new_sha

    async def test_ingest_prefetched_repo_ensures_advertised_checkout(self, tmp_path: Path):
        from git import Repo as GitRepo

        repo_slug = "test-org/test-repo"
        source_dir, clone_dir = _create_remote_and_clone(
            tmp_path,
            repo_slug,
            {"main.py": "print('old')\n"},
        )
        new_sha = _commit_and_push(
            source_dir,
            "main.py",
            "print('new')\n",
        )
        config = HubConfig(
            storage=StorageConfig(data_dir=tmp_path / "data"),
            sources=HubConfig().sources.model_copy(update={"repos": [repo_slug]}),
        )
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        repo_path, prefetched_sha, _tag = ingester.clone_or_fetch(repo_slug, checkout=False)

        result = await ingester.ingest(
            repos=[repo_slug],
            prefetched={repo_slug: (repo_path, prefetched_sha)},
        )

        assert result.errors == []
        upserted_records = writer.upsert.call_args.args[0]
        assert upserted_records
        assert any("print('new')" in record.content for record in upserted_records)
        assert GitRepo(str(clone_dir)).head.commit.hexsha == new_sha


class TestIsValidClone:
    def test_missing_path_returns_false(self, tmp_path: Path):
        assert _is_valid_clone(tmp_path / "does_not_exist") is False

    def test_path_without_git_dir_returns_false(self, tmp_path: Path):
        (tmp_path / "file.txt").write_text("hi", encoding="utf-8")
        assert _is_valid_clone(tmp_path) is False

    def test_half_clone_pack_only_returns_false(self, tmp_path: Path):
        """Interrupted clone: .git/objects/pack/ only, no HEAD/config/refs."""
        git_dir = tmp_path / ".git"
        (git_dir / "objects" / "pack").mkdir(parents=True)
        assert _is_valid_clone(tmp_path) is False

    def test_valid_clone_returns_true(self, tmp_path: Path):
        _create_fake_repo(tmp_path, "good_repo", {"x.py": "print('hi')\n"})
        assert _is_valid_clone(tmp_path / "good_repo") is True


class TestForceRmtree:
    def test_removes_tree_containing_read_only_files(self, tmp_path: Path):
        """Git marks loose object files read-only on every platform; a plain
        shutil.rmtree over a real clone's .git/objects raises PermissionError
        on Windows even though the caller owns the whole tree (this is the
        exact failure _force_rmtree exists to avoid — see
        TestCloneOrFetchCorruptRecovery, which hit it for real via a genuine
        clone before this helper existed)."""
        target = tmp_path / "repo"
        obj_dir = target / ".git" / "objects" / "ab"
        obj_dir.mkdir(parents=True)
        obj_file = obj_dir / "deadbeef"
        obj_file.write_bytes(b"blob")
        obj_file.chmod(stat.S_IREAD)  # read-only, as git leaves loose objects

        _force_rmtree(target)

        assert not target.exists()

    def test_missing_path_still_raises(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            _force_rmtree(tmp_path / "does_not_exist")


class TestCloneOrFetchCorruptRecovery:
    def test_corrupt_clone_is_removed_and_recloned(self, tmp_path: Path):
        repo_slug = "test-org/test-repo"
        source_dir, clone_dir = _create_remote_and_clone(
            tmp_path,
            repo_slug,
            {"main.py": "print('hi')\n"},
        )
        # Corrupt the clone: drop HEAD/config/refs, keep only pack/. Git
        # marks loose object files read-only, so a plain rmtree of a real
        # clone's .git raises PermissionError on Windows — use the same
        # read-only-clearing helper production code uses for this.
        _force_rmtree(clone_dir / ".git")
        pack_dir = clone_dir / ".git" / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        assert _is_valid_clone(clone_dir) is False

        config = HubConfig(
            storage=StorageConfig(data_dir=tmp_path / "data"),
            sources=HubConfig().sources.model_copy(update={"repos": [repo_slug]}),
        )
        ingester = GitHubRepoIngester(config, _make_mock_writer())

        # Redirect cloning to our bare origin instead of real GitHub.
        bare_remote = tmp_path / "origin.git"
        from git import Repo as GitRepo

        real_clone_from = GitRepo.clone_from

        def fake_clone_from(url, to_path, **kwargs):
            return real_clone_from(str(bare_remote), to_path, **kwargs)

        with patch(
            "pipecat_context_hub.services.ingest.github_ingest.GitRepo.clone_from",
            side_effect=fake_clone_from,
        ) as mock_clone:
            repo_path, sha, _tag = ingester.clone_or_fetch(repo_slug, checkout=False)

        assert mock_clone.called, "expected re-clone after corrupt state"
        assert repo_slug in ingester.recovered_repos
        assert _is_valid_clone(repo_path) is True
        assert sha

    def test_failed_reclone_does_not_mark_repo_as_recovered(self, tmp_path: Path):
        """If re-clone after corrupt-state removal fails, the repo must NOT be
        listed as recovered — otherwise the summary misrepresents a failure
        as a success."""
        repo_slug = "test-org/test-repo"
        _, clone_dir = _create_remote_and_clone(
            tmp_path,
            repo_slug,
            {"main.py": "print('hi')\n"},
        )
        # Corrupt the clone so the recovery path triggers.
        _force_rmtree(clone_dir / ".git")
        (clone_dir / ".git" / "objects" / "pack").mkdir(parents=True)

        config = HubConfig(
            storage=StorageConfig(data_dir=tmp_path / "data"),
            sources=HubConfig().sources.model_copy(update={"repos": [repo_slug]}),
        )
        ingester = GitHubRepoIngester(config, _make_mock_writer())

        with (
            patch(
                "pipecat_context_hub.services.ingest.github_ingest.GitRepo.clone_from",
                side_effect=RuntimeError("simulated network failure"),
            ),
            pytest.raises(RuntimeError, match="simulated network failure"),
        ):
            ingester.clone_or_fetch(repo_slug, checkout=False)

        assert repo_slug not in ingester.recovered_repos, (
            "repo must not be flagged as recovered when re-clone fails"
        )


class TestResolveOriginHeadCommit:
    def test_empty_origin_refs_raise_clear_error(self):
        origin = MagicMock()
        origin.refs = []
        git_repo = MagicMock()
        git_repo.commit.side_effect = ValueError("origin/HEAD missing")
        git_repo.remotes.origin = origin

        with pytest.raises(ValueError, match="Remote origin has no refs"):
            _resolve_origin_head_commit(git_repo)


# ---------------------------------------------------------------------------
# _find_example_dirs tests
# ---------------------------------------------------------------------------


class TestFindExampleDirs:
    """Tests for example directory discovery."""

    def test_finds_direct_example_dirs(self, tmp_path: Path):
        """Finds example dirs that directly contain code files."""
        ex = tmp_path / "examples" / "bot1"
        ex.mkdir(parents=True)
        (ex / "main.py").write_text("print('hello')")

        result = _find_example_dirs(tmp_path)
        assert len(result) == 1
        assert result[0] == ex

    def test_finds_nested_example_dirs(self, tmp_path: Path):
        """Finds subdirs under category dirs (e.g. foundational/)."""
        cat = tmp_path / "examples" / "foundational" / "01-hello"
        cat.mkdir(parents=True)
        (cat / "bot.py").write_text("pass")

        result = _find_example_dirs(tmp_path)
        assert len(result) == 1
        assert result[0].name == "01-hello"

    def test_no_examples_dir_falls_back_to_root(self, tmp_path: Path):
        """Repo with no examples/ dir falls back to root as single example."""
        result = _find_example_dirs(tmp_path)
        assert result == [tmp_path]

    def test_flat_files_in_examples_dir(self, tmp_path: Path):
        """Flat .py files directly in examples/ cause examples/ to be returned."""
        ex = tmp_path / "examples"
        ex.mkdir(parents=True)
        (ex / "single_agent.py").write_text("print('agent')")
        (ex / "two_agents.py").write_text("print('agents')")

        result = _find_example_dirs(tmp_path)
        assert ex in result

    def test_flat_files_mixed_with_subdirs(self, tmp_path: Path):
        """Flat .py files in examples/ alongside subdirectory examples."""
        ex = tmp_path / "examples"
        ex.mkdir(parents=True)
        (ex / "standalone.py").write_text("print('standalone')")
        subdir = ex / "my-bot"
        subdir.mkdir()
        (subdir / "bot.py").write_text("print('bot')")

        result = _find_example_dirs(tmp_path)
        assert subdir in result
        assert ex in result

    def test_skips_pycache(self, tmp_path: Path):
        ex = tmp_path / "examples" / "__pycache__"
        ex.mkdir(parents=True)
        (ex / "cached.pyc").write_text("...")

        result = _find_example_dirs(tmp_path)
        assert result == []


# ---------------------------------------------------------------------------
# _example_code_files tests
# ---------------------------------------------------------------------------


class TestExampleCodeFiles:
    """Tests for code file iteration."""

    def test_finds_python_files(self, tmp_path: Path):
        (tmp_path / "main.py").write_text("pass")
        (tmp_path / "config.yaml").write_text("key: val")
        (tmp_path / "readme.md").write_text("# Hi")  # not a code extension

        result = _example_code_files(tmp_path, tmp_path, [tmp_path])
        extensions = {p.suffix for p in result}
        assert ".py" in extensions
        assert ".yaml" in extensions
        assert ".md" not in extensions

    def test_skips_pycache(self, tmp_path: Path):
        cache = tmp_path / "__pycache__"
        cache.mkdir()
        (cache / "mod.cpython-312.pyc").write_text("...")

        result = _example_code_files(tmp_path, tmp_path, [tmp_path])
        assert len(result) == 0

    def test_skips_large_files(self, tmp_path: Path):
        big = tmp_path / "big.py"
        big.write_text("x" * 600_000)

        result = _example_code_files(tmp_path, tmp_path, [tmp_path])
        assert len(result) == 0

    def test_skips_storybook_files(self, tmp_path: Path):
        """*.stories.ts / *.stories.tsx Storybook fixtures are skipped, even
        though they carry a code extension -- mirrors source_ingest.py's
        _find_ts_files exclusion (ingest_filters.is_storybook_file) so the
        search_examples corpus doesn't surface fixture/demo code alongside
        the real component it documents."""
        (tmp_path / "button.tsx").write_text("export const Button = () => null;")
        (tmp_path / "button.stories.tsx").write_text(
            "import type { Meta } from '@storybook/react';\nexport const meta: Meta = {};\n"
        )
        (tmp_path / "index.stories.ts").write_text("export const meta = {};")

        result = _example_code_files(tmp_path, tmp_path, [tmp_path])
        names = {p.name for p in result}
        assert "button.tsx" in names
        assert "button.stories.tsx" not in names
        assert "index.stories.ts" not in names

    @pytest.mark.parametrize(
        "lockfile",
        ["conda-lock.yaml", "pylock.toml", "packages.lock.json"]
        + ["pnpm-lock.feature-x.yaml", "packages.My.App.lock.json"]
        + ["superlock.conda-lock.yml", "conda-linux-64.lock.yml"],
    )
    def test_a_lockfile_does_not_displace_the_source_code(self, tmp_path: Path, lockfile: str):
        for path in (f"env/{lockfile}", "src/pkg/bot.py"):
            (tmp_path / path).parent.mkdir(parents=True)
            (tmp_path / path).write_text("{}")

        assert _find_example_dirs(tmp_path) == [tmp_path]

    def test_repo_root_excludes_top_level_tests_and_docs(self, tmp_path: Path):
        """If the repo root is the example, top-level tests/ and docs/ are excluded."""
        (tmp_path / "src" / "pkg").mkdir(parents=True)
        (tmp_path / "src" / "pkg" / "server.py").write_text("pass")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_server.py").write_text("pass")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "conf.py").write_text("pass")
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "ci.yml").write_text("on: push")

        result = _example_code_files(tmp_path, tmp_path, [tmp_path])
        paths = {p.relative_to(tmp_path).as_posix() for p in result}
        assert "src/pkg/server.py" in paths
        assert "tests/test_server.py" not in paths
        assert "docs/conf.py" not in paths
        assert ".github/workflows/ci.yml" not in paths

    def test_repo_root_keeps_src_and_lib(self, tmp_path: Path):
        """Root fallback intentionally keeps src/ and lib/ (source code)."""
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "mod.py").write_text("pass")
        (tmp_path / "lib").mkdir()
        (tmp_path / "lib" / "util.py").write_text("pass")

        result = _example_code_files(tmp_path, tmp_path, [tmp_path])
        names = {p.name for p in result}
        assert "mod.py" in names
        assert "util.py" in names

    def test_repo_root_keeps_nested_config_module(self, tmp_path: Path):
        """Nested config/ module is NOT excluded — only top-level config/ is."""
        (tmp_path / "src" / "pkg" / "config").mkdir(parents=True)
        (tmp_path / "src" / "pkg" / "config" / "settings.py").write_text("DB='postgres'")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "deploy.yaml").write_text("env: prod")

        result = _example_code_files(tmp_path, tmp_path, [tmp_path])
        paths = {p.relative_to(tmp_path).as_posix() for p in result}
        assert "src/pkg/config/settings.py" in paths
        assert "config/deploy.yaml" not in paths


# ---------------------------------------------------------------------------
# GitHubRepoIngester tests
# ---------------------------------------------------------------------------


class TestGitHubRepoIngester:
    """Tests for the main ingester class."""

    def _make_config(self, tmp_path: Path, repos: list[str] | None = None) -> HubConfig:
        return HubConfig(
            storage=StorageConfig(data_dir=tmp_path / "data"),
            sources=HubConfig().sources.model_copy(
                update={"repos": repos or ["test-org/test-repo"]}
            ),
        )

    async def test_ingest_propagates_index_corruption(self, tmp_path: Path):
        """The post-write HNSW guard must abort the refresh, not become an error row."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {"examples/bot1/main.py": "def run():\n    print('hello')\n"},
        )
        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        writer.upsert = AsyncMock(
            side_effect=IncompatibleIndexFormatError(tmp_path, reason="corrupt persisted HNSW")
        )
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha
        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            with pytest.raises(IncompatibleIndexFormatError, match="corrupt persisted HNSW"):
                await ingester.ingest()

    async def test_ingest_processes_example_code(self, tmp_path: Path):
        """Full integration-style test with a real git repo on disk."""
        # Set up a fake repo with an example directory.
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "examples/bot1/main.py": (
                    "import os\n\n"
                    "def run():\n"
                    "    print('hello')\n\n"
                    "if __name__ == '__main__':\n"
                    "    run()\n"
                ),
                "examples/bot1/config.yaml": "name: bot1\n",
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        # Patch clone_or_fetch to return our fake repo.
        from git import Repo as GitRepo

        git_repo = GitRepo(str(repo_dir))
        commit_sha = git_repo.head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        assert result.errors == []
        writer.upsert.assert_called_once()

        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        assert len(records) > 0

        # Verify record fields.
        for rec in records:
            assert rec.content_type == "code"
            assert rec.repo == "test-org/test-repo"
            assert rec.commit_sha == commit_sha
            assert rec.path.startswith("examples/")
            assert rec.metadata["repo"] == "test-org/test-repo"
            assert rec.metadata["commit_sha"] == commit_sha
            assert isinstance(rec.indexed_at, datetime)

    async def test_ingest_dedupes_byte_identical_vendored_file(self, tmp_path: Path):
        """A byte-identical file vendored at two paths within the same
        (root-fallback) example dir is only chunked once, keeping the
        shallower path -- mirrors source_ingest.py's dedup so a shadcn-style
        registry component also vendored into a demo app doesn't surface
        twice in search_examples results.

        No top-level examples/ dir and neither ``apps/`` nor ``packages/``
        has a code file *directly* in it (both are nested), so this repo
        hits the root-fallback path (the same layout as pipecat-ai/pipecat-ui)
        rather than being split into separate per-directory examples.
        """
        shared_source = "export function Widget() {\n  return null;\n}\n"
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "package.json": "{}",
                # Deeper, vendored-into-a-demo-app copy.
                "apps/example/src/components/pipecat/widget.tsx": shared_source,
                # Shallower, canonical registry copy.
                "packages/registry/src/components/widget.tsx": shared_source,
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        git_repo = GitRepo(str(repo_dir))
        commit_sha = git_repo.head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.errors == []
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        widget_paths = {r.path for r in records if "widget.tsx" in r.path}
        assert widget_paths == {"packages/registry/src/components/widget.tsx"}, (
            "expected only the shallower, canonical path to survive dedup; "
            f"got: {sorted(widget_paths)}"
        )

    async def test_pinned_framework_ingest_uses_resolved_tag_for_chunks(self, tmp_path: Path):
        """A same-commit tag alias must retain the selected release identity.

        ``refresh`` passes the output of ``exact_release_version()``, so this
        test does too, rather than the raw resolved tag.
        """
        from pipecat_context_hub.shared.versioning import exact_release_version

        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "pipecat-ai_pipecat",
            {"examples/bot1/main.py": "def run():\n    pass\n"},
        )

        from git import Repo as GitRepo

        git_repo = GitRepo(str(repo_dir))
        git_repo.git.update_ref("refs/tags/v1.10.0", "HEAD")
        git_repo.git.update_ref("refs/tags/1.10.0", "HEAD")
        selected_tag = GitHubRepoIngester._latest_version_tag(git_repo)
        commit_sha = git_repo.head.commit.hexsha

        config = self._make_config(tmp_path, repos=[_FRAMEWORK_REPO])
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            side_effect=AssertionError("pinned ingestion must not use git describe"),
        ):
            result = await ingester.ingest(
                repos=[_FRAMEWORK_REPO],
                prefetched={_FRAMEWORK_REPO: (repo_dir, commit_sha)},
                framework_version=FrameworkVersion(exact_release_version(selected_tag), 0),
            )

        assert result.errors == []
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        assert {record.metadata["pipecat_version_pin"] for record in records} == {"1.10.0"}

    async def test_ingest_idempotent(self, tmp_path: Path):
        """Same commit SHA produces identical chunk IDs."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {"examples/bot1/main.py": "def hello():\n    pass\n"},
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        git_repo = GitRepo(str(repo_dir))
        commit_sha = git_repo.head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            await ingester.ingest()
            await ingester.ingest()

        records1: list[ChunkedRecord] = writer.upsert.call_args_list[0][0][0]
        records2: list[ChunkedRecord] = writer.upsert.call_args_list[1][0][0]

        ids1 = [r.chunk_id for r in records1]
        ids2 = [r.chunk_id for r in records2]
        assert ids1 == ids2

    async def test_ingest_multiple_repos(self, tmp_path: Path):
        """Ingester processes all configured repos."""
        repos = ["org/repo-a", "org/repo-b"]
        config = self._make_config(tmp_path, repos=repos)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        repo_a = _create_fake_repo(
            tmp_path / "repos_a",
            "repo_a",
            {"examples/ex1/main.py": "a = 1\n"},
        )
        repo_b = _create_fake_repo(
            tmp_path / "repos_b",
            "repo_b",
            {"examples/ex1/main.py": "b = 2\n"},
        )

        from git import Repo as GitRepo

        sha_a = GitRepo(str(repo_a)).head.commit.hexsha
        sha_b = GitRepo(str(repo_b)).head.commit.hexsha

        def mock_clone(slug: str) -> CloneResult:
            if slug == "org/repo-a":
                return CloneResult(repo_a, sha_a, None)
            return CloneResult(repo_b, sha_b, None)

        with patch.object(ingester, "clone_or_fetch", side_effect=mock_clone):
            result = await ingester.ingest()

        assert result.source == "github"
        assert result.records_upserted > 0
        assert result.errors == []
        # upsert called once per repo.
        assert writer.upsert.call_count == 2

    async def test_ingest_clone_failure(self, tmp_path: Path):
        """Clone failure is reported as an error, not an exception."""
        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        with patch.object(ingester, "clone_or_fetch", side_effect=RuntimeError("network error")):
            result = await ingester.ingest()

        # Exactly the plain message: no access hint line.
        assert result.errors == ["Failed to clone/fetch test-org/test-repo: network error"]
        assert result.records_upserted == 0

    async def test_ingest_clone_access_failure_adds_the_private_repo_hint(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """The ingester's clone failure is the shared message, hint included for
        a 'Repository not found', both returned and logged; an unrelated failure
        (above) gets none. What the hint says is pinned in test_repo_access.py."""
        from git.exc import GitCommandError

        from pipecat_context_hub.shared.repo_access import clone_failure_message

        config = self._make_config(tmp_path)
        ingester = GitHubRepoIngester(config, _make_mock_writer())

        exc = GitCommandError(
            ["git", "clone", "--", "url", "/r"], 128, b"remote: Repository not found."
        )
        logger_name = GitHubRepoIngester.__module__
        with (
            patch.object(ingester, "clone_or_fetch", side_effect=exc),
            caplog.at_level("ERROR", logger=logger_name),
        ):
            result = await ingester.ingest()

        assert result.errors == [clone_failure_message("test-org/test-repo", exc)]
        # The log carries the same message, hint line included.
        logged = [
            r.getMessage()
            for r in caplog.records
            if r.name == logger_name and r.levelname == "ERROR"
        ]
        assert logged == result.errors
        # The hint line, without quoting it: one more indented line than the
        # first line has (`str(exc)` itself holds indented lines).
        first = f"Failed to clone/fetch test-org/test-repo: {exc}"
        assert result.errors[0].startswith(first + "\n  ")
        assert result.errors[0].count("\n  ") == first.count("\n  ") + 1

    async def test_a_readme_that_cannot_be_read_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Without one, the refresh would record the repo as complete without its README."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos", "test-org_test-repo", {"README.txt": "A repo."}
        )
        read_text = Path.read_text

        def fail(path: Path, *args, **kwargs):
            if path.name == "README.txt":
                raise OSError("disk error")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fail)
        ingester = GitHubRepoIngester(self._make_config(tmp_path), _make_mock_writer())
        from git import Repo as GitRepo

        sha = GitRepo(str(repo_dir)).head.commit.hexsha
        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, sha, None)
        ):
            result = await ingester.ingest()

        assert [e for e in result.errors if "README" in e and "disk error" in e]

    @pytest.mark.parametrize("layout", ["examples/a/bot.py", "a/bot.py"])
    @pytest.mark.parametrize("name", ["pyproject.toml", "requirements.txt", "package.json"])
    async def test_a_dependency_file_that_cannot_be_read_is_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, layout: str
    ):
        """Without one, the refresh would record the repo as complete without its version.

        The file at the root is read for each example, and is one error."""
        code = "from pipecat.pipeline.pipeline import Pipeline\n\nPipeline([])\n"
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {name: "", layout: code, layout.replace("a/", "b/"): code, "main.py": code},
        )
        read_bytes, read_text = Path.read_bytes, Path.read_text

        def failing(read):
            def wrapped(path: Path, *args, **kwargs):
                if path.name == name:
                    raise OSError("disk error")
                return read(path, *args, **kwargs)

            return wrapped

        monkeypatch.setattr(Path, "read_bytes", failing(read_bytes))
        monkeypatch.setattr(Path, "read_text", failing(read_text))
        ingester = GitHubRepoIngester(self._make_config(tmp_path), _make_mock_writer())
        from git import Repo as GitRepo

        sha = GitRepo(str(repo_dir)).head.commit.hexsha
        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, sha, None)
        ):
            result = await ingester.ingest()

        assert result.errors == [f"Error reading {name}: disk error"]
        assert result.unread == {repo_dir / name: result.errors[0]}

    async def test_ingest_upsert_failure_is_reported_as_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Regression (Round 5 Finding #2): a real `IndexStore` whose FTS
        index fails during `upsert` now re-raises (Part A) instead of
        swallowing the exception and silently returning only the vector
        count. `_ingest_repo`'s existing `except Exception as exc:` around
        `self._writer.upsert(records)` (Part B, unchanged) must catch that
        and report it via `IngestResult.errors`, leaving `records_upserted`
        at 0 rather than the vector-only count a swallowed exception would
        have produced.

        Uses the real `IndexStore` (not `_make_mock_writer`) with only its
        underlying FTS index's `upsert` faulted, so this exercises the actual
        `store.py` fix rather than a mocked-away substitute.
        """
        from pipecat_context_hub.services.index.store import IndexStore

        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {"examples/bot1/main.py": "def run():\n    pass\n"},
        )

        config = self._make_config(tmp_path)
        store = IndexStore(config.storage, create=True)
        monkeypatch.setattr(
            store._fts,
            "upsert",
            MagicMock(side_effect=RuntimeError("FTS upsert failed (disk full)")),
        )
        try:
            ingester = GitHubRepoIngester(config, store)

            from git import Repo as GitRepo

            git_repo = GitRepo(str(repo_dir))
            commit_sha = git_repo.head.commit.hexsha

            with patch.object(
                ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
            ):
                result = await ingester.ingest()

            assert result.records_upserted == 0
            assert len(result.errors) == 1
            assert "FTS upsert failed" in result.errors[0]
        finally:
            store.close()

    async def test_ingest_src_layout_repo(self, tmp_path: Path):
        """Repo with only src/ dir (no examples/) is indexed via root fallback."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {"src/main.py": "pass\n"},
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        assert result.errors == []
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        assert any(r.path == "src/main.py" for r in records)

    async def test_root_fallback_excludes_tests_and_docs(self, tmp_path: Path):
        """Root-fallback ingestion skips tests/, docs/, .github/ files."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "src/server.py": "def serve(): pass\n",
                "tests/test_server.py": "def test_it(): pass\n",
                "docs/conf.py": "project = 'x'\n",
                ".github/workflows/ci.yml": "on: push\n",
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        paths = {r.path for r in records}
        assert "src/server.py" in paths
        assert "tests/test_server.py" not in paths
        assert "docs/conf.py" not in paths
        assert ".github/workflows/ci.yml" not in paths

    async def test_root_fallback_chunks_have_taxonomy_metadata(self, tmp_path: Path):
        """Root-fallback repos (src/-layout) get execution_mode/capability_tags."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "src/pkg/server.py": (
                    "from pipecat.pipeline import Pipeline\n"
                    "from pipecat.services.deepgram import DeepgramSTTService\n"
                    "def main():\n"
                    "    Pipeline()\n"
                ),
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        assert result.errors == []
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]

        for rec in records:
            assert rec.metadata.get("execution_mode") is not None, (
                f"chunk {rec.path} missing execution_mode"
            )
            assert isinstance(rec.metadata.get("capability_tags"), list), (
                f"chunk {rec.path} missing capability_tags"
            )
        # deepgram is not a cloud tag → execution_mode should be "local"
        assert records[0].metadata["execution_mode"] == "local"
        tag_names = records[0].metadata["capability_tags"]
        assert "deepgram" in tag_names

    async def test_source_url_format(self, tmp_path: Path):
        """Records have correct GitHub blob URLs."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {"examples/bot1/app.py": "x = 1\n"},
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            await ingester.ingest()

        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        for rec in records:
            assert rec.source_url.startswith("https://github.com/test-org/test-repo/blob/")
            assert commit_sha in rec.source_url

    async def test_ingester_implements_protocol(self, tmp_path: Path):
        """GitHubRepoIngester satisfies the Ingester protocol."""
        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        assert hasattr(ingester, "ingest")
        assert callable(ingester.ingest)

    async def test_foundational_nested_examples(self, tmp_path: Path):
        """Discovers nested example dirs (foundational/01-hello pattern)."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "examples/foundational/01-hello/bot.py": "def hello(): pass\n",
                "examples/foundational/02-goodbye/bot.py": "def bye(): pass\n",
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted >= 2
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        paths = {r.path for r in records}
        assert any("01-hello" in p for p in paths)
        assert any("02-goodbye" in p for p in paths)

    async def test_taxonomy_metadata_enrichment(self, tmp_path: Path):
        """Records are enriched with taxonomy-derived metadata."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "examples/foundational/01-hello/bot.py": (
                    "from pipecat.transports.daily import DailyTransport\n"
                    "from pipecat.services.deepgram import DeepgramSTT\n\n"
                    "def main():\n"
                    "    transport = DailyTransport()\n"
                    "    stt = DeepgramSTT()\n"
                ),
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        rec = records[0]

        # Taxonomy should have populated these fields
        assert rec.metadata.get("language") == "python"
        assert rec.metadata.get("foundational_class") == "01-hello"
        assert isinstance(rec.metadata.get("capability_tags"), list)
        # Code imports daily + deepgram, so those tags should be present
        tags = rec.metadata["capability_tags"]
        assert "daily" in tags
        assert "deepgram" in tags
        # Line range metadata should be set
        assert rec.metadata.get("line_start") == 1
        assert isinstance(rec.metadata.get("line_end"), int)
        assert rec.metadata["line_end"] >= 1
        # execution_mode inferred from capability tags:
        # daily tag → cloud
        assert rec.metadata.get("execution_mode") == "cloud"

    async def test_execution_mode_local_when_no_cloud_tags(self, tmp_path: Path):
        """Examples without cloud transport tags get execution_mode='local'."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "examples/foundational/01-hello/bot.py": (
                    "from pipecat.pipeline import Pipeline\n"
                    "def main():\n"
                    "    pipeline = Pipeline([])\n"
                ),
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            await ingester.ingest()

        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        assert records[0].metadata.get("execution_mode") == "local"

    async def test_flat_foundational_files_get_taxonomy(self, tmp_path: Path):
        """Flat .py files in examples/foundational/ get per-file taxonomy metadata."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "examples/foundational/01-say-one-thing.py": (
                    "from pipecat.services.elevenlabs import ElevenLabsTTSService\n"
                    "from pipecat.pipeline.pipeline import Pipeline\n"
                    "async def main():\n"
                    "    pipeline = Pipeline()\n"
                ),
                "examples/foundational/07-interruptible.py": (
                    "from pipecat.transports.daily import DailyTransport\n"
                    "from pipecat.services.deepgram import DeepgramSTTService\n"
                    "class MyBot:\n"
                    "    pass\n"
                ),
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]

        # Build a lookup by path for verification.
        by_path: dict[str, ChunkedRecord] = {}
        for rec in records:
            by_path[rec.path] = rec

        # Flat file 01-say-one-thing.py should have taxonomy metadata.
        say = by_path.get("examples/foundational/01-say-one-thing.py")
        assert say is not None
        assert say.metadata.get("foundational_class") == "01-say-one-thing"
        assert isinstance(say.metadata.get("capability_tags"), list)
        assert "elevenlabs" in say.metadata["capability_tags"]

        # Flat file 07-interruptible.py should have cloud execution_mode.
        inter = by_path.get("examples/foundational/07-interruptible.py")
        assert inter is not None
        assert inter.metadata.get("foundational_class") == "07-interruptible"
        assert "daily" in inter.metadata.get("capability_tags", [])
        assert inter.metadata.get("execution_mode") == "cloud"

    async def test_root_level_example_dirs(self, tmp_path: Path):
        """Repos without examples/ dir discover root-level example dirs."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-examples",
            {
                "chatbot/main.py": (
                    "from pipecat.services.openai import OpenAILLMService\ndef run(): pass\n"
                ),
                "chatbot/README.md": "# Chatbot\n\nA conversational bot.\n",
                "storytelling/app.py": (
                    "from pipecat.services.anthropic import AnthropicLLMService\ndef run(): pass\n"
                ),
            },
        )

        config = self._make_config(tmp_path, repos=["test-org/test-examples"])
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        paths = {r.path for r in records}
        assert any("chatbot" in p for p in paths)
        assert any("storytelling" in p for p in paths)

    async def _records_of(self, tmp_path: Path, files: dict[str, str]) -> dict[str, ChunkedRecord]:
        """The record of each path, of files that are one chunk each."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-examples",
            {"solo/bot.py": "x = 1\n", **files},
        )
        writer = _make_mock_writer()
        config = self._make_config(tmp_path, repos=["test-org/test-examples"])
        ingester = GitHubRepoIngester(config, writer)
        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, "a" * 40, None)
        ):
            result = await ingester.ingest()
        assert result.errors == []
        return {r.path: r for r in writer.upsert.call_args[0][0]}

    async def test_an_example_in_a_group_has_metadata_of_its_own(self, tmp_path: Path):
        """Frozen from pipecat-examples: as one example, all of open-telemetry was "cloud",
        because one of its seven bots imports google."""
        records = await self._records_of(
            tmp_path,
            {
                "twilio-chatbot/README.md": "# Twilio\n\nA phone bot with Daily.\n",
                "twilio-chatbot/inbound/bot.py": "def inbound(): pass\n",
                "twilio-chatbot/outbound/bot.py": "def outbound(): pass\n",
                "twilio-chatbot/outbound/README.md": "# Outbound\n\nIt calls you.\n",
                "open-telemetry/arize/bot.py": "from pipecat.services.google import G\n",
                "open-telemetry/jaeger/bot.py": "from pipecat.services.openai import O\n",
            },
        )

        inbound = records["twilio-chatbot/inbound/bot.py"].metadata
        outbound = records["twilio-chatbot/outbound/bot.py"].metadata
        assert "twilio" in inbound["capability_tags"] and "twilio" in outbound["capability_tags"]
        assert "daily" not in inbound["capability_tags"]  # The README of the group says it.
        assert inbound["readme_content"].startswith("# Twilio")
        assert outbound["readme_content"].startswith("# Outbound")
        assert inbound["key_files"] == ["twilio-chatbot/inbound/bot.py"]
        assert records["open-telemetry/arize/bot.py"].metadata["execution_mode"] == "cloud"
        assert records["open-telemetry/jaeger/bot.py"].metadata["execution_mode"] == "local"

    async def test_equal_files_of_two_examples_in_a_group_are_both_indexed(self, tmp_path: Path):
        """Frozen from pipecat-examples: p2p-webrtc/voice-agent had no code in the index."""
        records = await self._records_of(
            tmp_path,
            {
                "p2p-webrtc/docker/bot.py": "def run(): pass\n",
                "p2p-webrtc/voice-agent/bot.py": "def run(): pass\n",
            },
        )

        assert {"p2p-webrtc/docker/bot.py", "p2p-webrtc/voice-agent/bot.py"} <= set(records)

    async def test_one_example_in_the_folders_of_its_parts(self, tmp_path: Path):
        records = await self._records_of(
            tmp_path,
            {
                "simple-chatbot/README.md": "# Simple\n\nA bot and its client.\n",
                "simple-chatbot/server/bot.py": "from pipecat.services.openai import O\n",
                "simple-chatbot/client/src/app.ts": "export const x = 1;\n",
            },
        )

        client = records["simple-chatbot/client/src/app.ts"].metadata
        assert "openai" in client["capability_tags"]
        assert client["readme_content"].startswith("# Simple")
        assert client["key_files"] == ["simple-chatbot/README.md", "simple-chatbot/server/bot.py"]

    async def test_a_nul_is_a_space_before_the_code_is_cut(self, tmp_path: Path):
        """Postgres stores a space for it. "def" and a space start a function, "def" and NUL
        do not, so cutting first would give the two storages texts that are cut differently."""
        source = "".join(f"def\0function_{i}():\n    return '\0{i}'\n\n\n" for i in range(100))
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-examples",
            {"chatbot/main.py": source, "sidekick.py": source + "# root\n"},
        )
        writer = _make_mock_writer()
        config = self._make_config(tmp_path, repos=["test-org/test-examples"])
        ingester = GitHubRepoIngester(config, writer)
        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, "sha", None)
        ):
            await ingester.ingest()

        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        for path, text in (("chatbot/main.py", source), ("sidekick.py", source + "# root\n")):
            chunks = [r.content for r in records if r.path == path]
            assert chunks == chunk_code(text.replace("\0", " ")) and len(chunks) > 2


# ---------------------------------------------------------------------------
# Root-level example discovery tests
# ---------------------------------------------------------------------------


class TestDiscoverRootLevelExamples:
    """Tests for _discover_root_level_examples."""

    def test_finds_code_dirs(self, tmp_path: Path):
        """Finds root-level dirs that contain code files."""
        chatbot = tmp_path / "chatbot"
        chatbot.mkdir()
        (chatbot / "main.py").write_text("pass")

        result = _discover_root_level_examples(tmp_path)
        assert len(result) == 1
        assert result[0].name == "chatbot"

    def test_skips_non_example_dirs_falls_back_to_root(self, tmp_path: Path):
        """Skips src, docs, tests, hidden dirs — falls back to repo root."""
        for name in ["src", "docs", "tests", ".github", "__pycache__"]:
            d = tmp_path / name
            d.mkdir()
            (d / "file.py").write_text("pass")

        result = _discover_root_level_examples(tmp_path)
        # Individual filtered dirs are not returned; root is the fallback.
        assert result == [tmp_path]
        assert not any(r.name in {"src", "docs", "tests"} for r in result)

    def test_skips_dirs_without_code_falls_back_to_root(self, tmp_path: Path):
        """Skips dirs that don't contain code files — falls back to repo root."""
        d = tmp_path / "images"
        d.mkdir()
        (d / "logo.png").write_bytes(b"\x89PNG")

        result = _discover_root_level_examples(tmp_path)
        assert result == [tmp_path]

    def test_empty_root_falls_back_to_root(self, tmp_path: Path):
        """Empty repo root falls back to root itself."""
        result = _discover_root_level_examples(tmp_path)
        assert result == [tmp_path]

    def test_no_fallback_when_code_dirs_found(self, tmp_path: Path):
        """Root is NOT included when qualifying subdirs are found and it has no code files."""
        bot = tmp_path / "bot"
        bot.mkdir()
        (bot / "main.py").write_text("pass")

        result = _discover_root_level_examples(tmp_path)
        assert result == [bot]
        assert tmp_path not in result


def _lay_out(root: Path, paths: list[str]) -> None:
    for path in paths:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("{}")


class TestRootLevelLayouts:
    """Every layout of a folder at the root of a repo without ``examples/``."""

    # The paths in the folder "x", and the examples they make beside another example.
    LAYOUTS: dict[str, tuple[list[str], list[str]]] = {
        "direct code": (["bot.py"], ["x"]),
        "direct config": (["pyproject.toml"], ["x"]),
        "direct code and nested": (["bot.py", "one/bot.py", "two/bot.py"], ["x"]),
        "group": (["README.md", "one/bot.py", "two/deep/app.ts"], ["x/one", "x/two"]),
        "group of one": (["one/bot.py"], ["x/one"]),
        "group with a config-only child": (["one/bot.py", "two/a.yaml"], ["x/one", "x/two"]),
        "group with a child without code": (["one/bot.py", "images/a.png"], ["x/one"]),
        "group with a lockfile": (["package-lock.json", "one/bot.py"], ["x/one"]),
        "group with a skipped child": (["one/bot.py", "node_modules/p/i.js"], ["x/one"]),
        "group with a hidden child": (["one/bot.py", ".claude/h.py"], ["x/one"]),
        **{
            f"part {part}": ([f"{part}/main.py", "other/main.py"], ["x"])
            for part in ("client", "server", "frontend", "backend")
            + ("src", "lib", "tests", "docs", "scripts")
        },
        "project with a requirements.txt": (["requirements.txt", "app/a.py", "tts/b.py"], ["x"]),
        "group whose children have a requirements.txt": (
            ["one/requirements.txt", "one/bot.py", "two/requirements.txt", "two/bot.py"],
            ["x/one", "x/two"],
        ),
        "part with only config": (["client/package.json", "bot/bot.py"], ["x"]),
        "part without code": (["docs/a.md", "one/bot.py"], ["x/one"]),
        **{
            f"part {part} without code": (
                [f"{part}/index.html", "bot/main.py", "web/app.ts"],
                ["x"],
            )
            for part in ("client", "server", "frontend", "backend")
        },
        **{
            f"{name} without code": (
                [f"{name}/a.md", "one/bot.py", "two/bot.py"],
                ["x/one", "x/two"],
            )
            for name in ("docs", "tests", "assets", "src", ".client", "node_modules", "clients")
        },
        "part that is a file": (["client", "one/bot.py"], ["x/one"]),
        "part without code beside config only": (["client/index.html", "one/a.yaml"], []),
        "part without code one level further down": (
            ["one/client/index.html", "one/bot.py", "two/bot.py"],
            ["x/one", "x/two"],
        ),
        "part one level further down": (["one/server/bot.py"], ["x/one"]),
        "hidden only": ([".claude/h.py"], ["x"]),
        "hidden source and a config-only child": ([".claude/h.py", "one/a.yaml"], ["x"]),
        "nested config only": (["spec/2.5.0/a.json", "prompts/a.yaml"], []),
        "lockfile only": (["package-lock.json"], []),
        "nested lockfile only": (["one/pnpm-lock.yaml"], []),
        "storybook only": (["a.stories.ts"], []),
        "too large only": (["large.js"], []),
        "skipped folders only": (["node_modules/p/i.js", "dist/i.js"], []),
        "no code": (["README.md", "images/a.png"], []),
    }

    @pytest.mark.parametrize("code_in_the_root", [True, False])
    @pytest.mark.parametrize("beside_an_example", [True, False])
    @pytest.mark.parametrize("layout", LAYOUTS)
    def test_discovery_and_taxonomy(
        self, tmp_path: Path, layout: str, beside_an_example: bool, code_in_the_root: bool
    ):
        paths, examples = self.LAYOUTS[layout]
        junk = ["src/p/m.py", "tests/t.py", "docs/conf.py", "scripts/s.py", ".github/w.yml"]
        _lay_out(tmp_path, [f"x/{path}" for path in paths] + junk)
        if "large.js" in paths:
            (tmp_path / "x/large.js").write_text("x" * 512_001)
        if beside_an_example:
            _lay_out(tmp_path, ["bot/bot.py"])
            expected = ["bot", *examples]
        else:
            # Only a folder with direct code ends the fallback to the repo root.
            expected = ["x"] if layout.startswith("direct") else ["."]
        if code_in_the_root:
            _lay_out(tmp_path, ["main.py"])
            expected = [*(path for path in expected if path != "."), "."]

        found = [d.relative_to(tmp_path).as_posix() for d in _find_example_dirs(tmp_path)]
        entries = TaxonomyBuilder().build_from_directory(tmp_path)

        assert found == expected
        assert [e.path for e in entries] == expected
        assert len({e.example_id for e in entries}) == len(entries)
        assert_no_example_dir_missed(tmp_path)

    def test_folders_that_differ_only_in_case_on_windows(self, monkeypatch: pytest.MonkeyPatch):
        """``kit`` has direct code, and equals ``Kit`` as a Windows path. ``Kit`` is a group."""
        root = PureWindowsPath("C:/clone")
        files = [root / p for p in ("kit/bot.py", "Kit/inbound/bot.py", "Kit/outbound/bot.py")]

        def below(folder: PureWindowsPath) -> list[PureWindowsPath]:
            return [f for f in files if f.parts[: len(folder.parts)] == folder.parts]

        def list_dir(folder: PureWindowsPath, unlisted: object = None) -> list[PureWindowsPath]:
            names = dict.fromkeys(f.parts[len(folder.parts)] for f in below(folder))
            return [folder / name for name in names]

        monkeypatch.setattr(github_ingest, "list_dir", list_dir)
        monkeypatch.setattr(github_ingest, "walk", lambda folder, *_, **__: below(folder))
        monkeypatch.setattr(github_ingest, "is_plain_dir", lambda p: not p.suffix)
        monkeypatch.setattr(github_ingest, "is_plain_file", lambda p: str(p) in map(str, files))
        monkeypatch.setattr(github_ingest, "_is_code_file", lambda p: p.suffix == ".py")

        found = _discover_root_level_examples(root)  # type: ignore[arg-type]
        assert [d.relative_to(root).as_posix() for d in found] == [
            "kit",
            "Kit/inbound",
            "Kit/outbound",
        ]

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("kit/requirements.txt", ["kit", "solo"]),
            ("kit/Requirements.txt", ["kit/one", "kit/two", "solo"]),
            ("kit/requirements.txt/a.md", ["kit/one", "kit/two", "solo"]),
            ("kit/client/index.html", ["kit", "solo"]),
            ("kit/Client/index.html", ["kit/one", "kit/two", "solo"]),
            ("kit/client", ["kit/one", "kit/two", "solo"]),
            ("examples/voice/bot.py", ["examples/voice"]),
            ("Examples/voice/bot.py", ["Examples/voice", "kit/one", "kit/two", "solo"]),
            ("examples", ["kit/one", "kit/two", "solo"]),
        ],
    )
    def test_the_case_of_a_name_counts_on_every_filesystem(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, expected: list[str]
    ):
        """Else one commit gives other examples on macOS and Windows than on Linux."""
        _lay_out(tmp_path, ["solo/bot.py", "kit/one/bot.py", "kit/two/bot.py", path])

        def ignoring_case(check: Callable[[Path], bool]) -> Callable[[Path], bool]:
            return lambda p: any(
                check(entry) for entry in p.parent.iterdir() if entry.name.lower() == p.name.lower()
            )

        for name in ("is_plain_file", "is_plain_dir"):
            monkeypatch.setattr(github_ingest, name, ignoring_case(getattr(github_ingest, name)))

        found = [d.relative_to(tmp_path).as_posix() for d in _find_example_dirs(tmp_path)]
        assert sorted(found) == expected
        assert_no_example_dir_missed(tmp_path)

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
    def test_a_symlinked_part_does_not_count(self, tmp_path: Path):
        (tmp_path / "outside").mkdir()
        repo = tmp_path / "repo"
        _lay_out(repo, ["bot/bot.py", "x/one/bot.py", "x/two/bot.py"])
        (repo / "x/client").symlink_to(tmp_path / "outside")

        found = [d.relative_to(repo).as_posix() for d in _find_example_dirs(repo)]
        assert found == ["bot", "x/one", "x/two"]

    @pytest.mark.parametrize("part", ["client", "server", "frontend", "backend"])
    def test_a_part_of_a_project_at_the_root_is_one_example(self, tmp_path: Path, part: str):
        """Its packages are no examples: ``app`` alone would not have the tags of ``services``."""
        _lay_out(tmp_path, ["bot/bot.py", f"{part}/app/main.py", f"{part}/services/tts.py"])

        assert _find_example_dirs(tmp_path) == sorted([tmp_path / "bot", tmp_path / part])
        entries = TaxonomyBuilder().build_from_directory(tmp_path)
        assert {e.path: e.key_files for e in entries} == {
            "bot": ["bot/bot.py"],
            part: [f"{part}/app/main.py", f"{part}/services/tts.py"],
        }
        assert_no_example_dir_missed(tmp_path)

    @pytest.mark.parametrize("name", ["package-lock.json", "a.stories.ts", "large.js"])
    def test_a_file_that_is_never_indexed_makes_no_example_under_examples(
        self, tmp_path: Path, name: str
    ):
        _lay_out(tmp_path, [f"examples/{name}", f"examples/topic/{name}", "examples/topic/a/b.py"])
        for path in tmp_path.rglob("large.js"):
            path.write_text("x" * 512_001)

        assert _find_example_dirs(tmp_path) == [tmp_path / "examples/topic/a"]


class TestTaxonomyReadsWhatIsIndexed:
    """The tags of a chunk come from the Python files that are indexed as its example.

    Each file imports a vendor of its own, so the tags tell which files were read.
    """

    VENDORS = ("deepgram", "openai", "anthropic", "cartesia", "whisper", "silero", "groq", "lmnt")

    # The Python files of each example, and those that no example has.
    LAYOUTS: dict[str, tuple[list[list[str]], list[str]]] = {
        "project at the root": (
            [["solo/bot.py"], ["kit/server/bot.py", "kit/tests/t.py", "kit/.hidden/h.py"]],
            ["kit/venv/stubs.py", "kit/server/node_modules/p.py", "kit/large.py"],
        ),
        "folder with direct code": (
            [["kit/bot.py", "kit/sub/deep/a.py"]],
            ["kit/dist/a.py", "kit/sub/large.py"],
        ),
        "group": (
            [["solo/bot.py"], ["kit/one/bot.py", "kit/one/sub/a.py"], ["kit/two/bot.py"]],
            ["kit/one/build/a.py", "kit/two/large.py", "kit/.hidden/h.py"],
        ),
        "repo root": (
            [["main.py", "src/pkg/bot.py", "src/pkg/tests/t.py"]],
            ["tests/t.py", "docs/conf.py", "venv/v.py", "src/large.py"],
        ),
        "files in the root beside examples": (
            [["main.py"], ["kit/bot.py"]],
            ["large.py", "src/pkg/a.py", "tests/t.py"],
        ),
        "topic examples": (
            [["examples/voice/a/bot.py", "examples/voice/a/sub/b.py"], ["examples/voice/b/bot.py"]],
            ["examples/voice/a/venv/v.py", "examples/voice/b/large.py"],
        ),
        "topic with direct code": (
            [["examples/voice/bot.py", "examples/voice/sub/b.py"]],
            ["examples/voice/dist/a.py", "examples/voice/large.py"],
        ),
        "files in examples beside examples": (
            [["examples/solo.py"], ["examples/voice/a/bot.py"]],
            ["examples/large.py", "examples/venv/v.py"],
        ),
        "only files in examples": (
            [["examples/solo.py", "examples/two.py"]],
            ["examples/large.py"],
        ),
        "foundational folders": (
            [
                ["examples/foundational/01-a/bot.py", "examples/foundational/01-a/sub/b.py"],
                ["examples/voice/bot.py"],
            ],
            ["examples/foundational/01-a/venv/v.py", "examples/foundational/01-a/large.py"],
        ),
        "foundational files": (
            [["examples/foundational/01-a.py"], ["examples/foundational/02-b.py"]],
            ["examples/foundational/large.py"],
        ),
        "a flat examples folder beside other folders": (
            [["examples/bot.py"]],
            ["solo/bot.py", "demo/cloud/bot.py", "main.py"],
        ),
    }

    @staticmethod
    async def _metadata(repo: Path) -> dict[str, dict[str, Any]]:
        writer = _make_mock_writer()
        config = HubConfig(storage=StorageConfig(data_dir=repo.parent))
        ingester = GitHubRepoIngester(config, writer)
        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo, "a" * 40, None)
        ):
            result = await ingester.ingest(["o/r"])
        assert result.errors == []
        return {r.path: r.metadata for r in writer.upsert.call_args[0][0]}

    @pytest.mark.parametrize("parent", ["clones", "build", "venv", "node_modules", "dist"])
    @pytest.mark.parametrize("layout", LAYOUTS)
    async def test_tags_and_key_files(self, tmp_path: Path, layout: str, parent: str):
        """Of the folders above the clone, no name matters: the data dir can be anywhere."""
        examples, never = self.LAYOUTS[layout]
        vendor_of = dict(zip([p for e in examples for p in e] + never, self.VENDORS, strict=False))
        assert len(vendor_of) == sum(map(len, examples)) + len(never)
        repo = tmp_path / parent / "repo"
        for path, vendor in vendor_of.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            padding = "#" * 512_001 if path.endswith("large.py") else ""
            (repo / path).write_text(f"import {vendor}\n{padding}")

        records = await self._metadata(repo)
        assert set(records) == {path for example in examples for path in example}
        for example in examples:
            for path in example:
                tags = set(records[path]["capability_tags"])
                assert tags & set(self.VENDORS) == {vendor_of[p] for p in example}
                assert {p for p in records[path].get("key_files", []) if p in vendor_of} <= set(
                    example
                )

    # The README that says "LiveKit", a file of the example beside it, and what else there is:
    # does that file take the tag? The README is its readme_content in any case.
    READMES: dict[str, tuple[str, str, list[str], bool]] = {
        "repo root": ("README.md", "src/bot.py", [], True),
        "root beside examples": ("README.md", "main.py", ["kit/bot.py"], False),
        "root beside a group": ("README.md", "main.py", ["solo/a.py", "kit/one/bot.py"], False),
        "folder": ("kit/README.md", "kit/bot.py", [], True),
        "project in parts": ("kit/README.md", "kit/server/bot.py", ["solo/bot.py"], True),
        "group of one": ("kit/README.md", "kit/one/bot.py", ["solo/bot.py"], True),
        "group of two": ("kit/README.md", "kit/one/bot.py", ["solo/a.py", "kit/two/b.ts"], False),
        "group with a config-only child": (
            "kit/README.md",
            "kit/one/bot.py",
            ["solo/bot.py", "kit/k8s/deploy.yaml"],
            True,
        ),
        "config-only child of a group of two": (
            "kit/README.md",
            "kit/k8s/deploy.yaml",
            ["solo/bot.py", "kit/one/bot.py", "kit/two/bot.py"],
            False,
        ),
        "root beside config": ("README.md", "main.py", ["k8s/deploy.yaml", "gradle/a.toml"], True),
        "root with config beside one example": (
            "README.md",
            "pyproject.toml",
            ["kit/bot.py", "k8s/deploy.yaml"],
            True,
        ),
        "root with config beside two examples": (
            "README.md",
            "pyproject.toml",
            ["kit/bot.py", "solo/bot.py"],
            False,
        ),
        # Frozen from pipecat-client-android-transports and pipecat-client-cxx-daily.
        "root with config beside config": ("README.md", "a.json", ["gradle/libs.toml"], True),
        "config only": ("examples/c++/README.md", "examples/c++/CMakePresets.json", [], True),
        "examples beside folders without code": (
            "examples/README.md",
            "examples/bot.py",
            ["examples/assets/img/a.png", "examples/k8s/deploy.yaml"],
            True,
        ),
        "child of a group": ("kit/one/README.md", "kit/one/bot.py", ["solo/bot.py"], True),
        "only files in examples": ("examples/README.md", "examples/bot.py", [], True),
        "files in examples beside examples": (
            "examples/README.md",
            "examples/bot.py",
            ["examples/voice/a/bot.py"],
            False,
        ),
        "topic example": ("examples/voice/a/README.md", "examples/voice/a/bot.py", [], True),
        "flat foundational folder": (
            "examples/foundational/README.md",
            "examples/foundational/compose.yaml",
            ["examples/foundational/01-a.py"],
            True,
        ),
        "foundational folder": (
            "examples/foundational/01-a/README.md",
            "examples/foundational/01-a/bot.py",
            ["examples/voice/bot.py"],
            True,
        ),
    }

    @pytest.mark.parametrize("layout", READMES)
    async def test_a_readme_gives_no_tags_if_it_describes_several_examples(
        self, tmp_path: Path, layout: str
    ):
        """Frozen from pipecat-examples: its README made the pyproject.toml in the root "cloud"."""
        readme, path, others, gives_tags = self.READMES[layout]
        repo = tmp_path / "repo"
        _lay_out(repo, [readme, path, *others])
        (repo / readme).write_text("# Bots\n\nThey run on LiveKit.\n")

        metadata = (await self._metadata(repo))[path]
        assert ("livekit" in metadata.get("capability_tags", [])) is gives_tags
        assert metadata["execution_mode"] == ("cloud" if gives_tags else "local")
        assert metadata["readme_content"].startswith("# Bots")

    async def test_a_config_file_beside_foundational_files_has_metadata(self, tmp_path: Path):
        """The folder is an example that only its Python files had entries for."""
        repo = tmp_path / "repo"
        folder = "examples/foundational"
        _lay_out(repo, [f"{folder}/01-a.py", f"{folder}/compose.yaml"])

        records = await self._metadata(repo)
        assert records[f"{folder}/compose.yaml"]["execution_mode"] == "local"
        assert records[f"{folder}/compose.yaml"]["key_files"] == [f"{folder}/01-a.py"]
        assert records[f"{folder}/01-a.py"]["foundational_class"] == "01-a"
        assert "foundational_class" not in records[f"{folder}/compose.yaml"]

    @pytest.mark.parametrize("folder", ["", "kit/", "examples/", "examples/voice/"])
    async def test_of_equal_files_in_one_example_one_is_indexed(self, tmp_path: Path, folder: str):
        """In the root, beside other examples, both were."""
        repo = tmp_path / "repo"
        _lay_out(repo, [f"{folder}a.py", f"{folder}b.py", "solo/c.py"])
        (repo / "solo/c.py").write_text("x = 1")

        records = await self._metadata(repo)
        assert f"{folder}a.py" in records and f"{folder}b.py" not in records

    async def test_examples_are_discovered_once(self, tmp_path: Path):
        repo = tmp_path / "repo"
        _lay_out(repo, ["main.py", "solo/bot.py", "kit/one/bot.py", "kit/two/bot.py"])
        with (
            patch.object(github_ingest, "_find_example_dirs", wraps=_find_example_dirs) as ingest,
            patch.object(taxonomy, "_find_example_dirs", wraps=_find_example_dirs) as builder,
        ):
            await self._metadata(repo)
        assert (ingest.call_count, builder.call_count) == (1, 0)

    @pytest.mark.parametrize("first", ["a.yaml", "a.json", "a.ts"])
    async def test_an_equal_file_with_another_suffix_is_no_copy(self, tmp_path: Path, first: str):
        """The Python file was dropped as a copy, and made the example "cloud" all the same."""
        repo = tmp_path / "repo"
        paths = [f"kit/client/{first}", "kit/server/bot.py", "kit/server/local.py"]
        _lay_out(repo, ["solo/bot.py", *paths, "kit/server/deep/bot.py"])
        for path in (paths[0], paths[1], "kit/server/deep/bot.py"):
            (repo / path).write_text("import daily")

        records = await self._metadata(repo)
        assert set(records) == {"solo/bot.py", *paths}
        assert records["kit/server/local.py"]["execution_mode"] == "cloud"

    async def test_a_skipped_file_does_not_make_an_example_cloud(self, tmp_path: Path):
        repo = tmp_path / "repo"
        _lay_out(repo, ["solo/bot.py", "kit/server/bot.py", "kit/venv/stubs.py"])
        (repo / "kit/venv/stubs.py").write_text("from pipecat.transports.daily import D\n")
        (repo / "kit/generated.py").write_text("#" * 512_001)

        records = await self._metadata(repo)
        assert records["kit/server/bot.py"]["execution_mode"] == "local"
        assert records["kit/server/bot.py"]["key_files"] == ["kit/server/bot.py"]


# ---------------------------------------------------------------------------
# Root-level file capture in Layout B ingestion
# ---------------------------------------------------------------------------


class TestRootLevelFileCapture:
    """Tests for root-level code file capture in Layout B repos."""

    def _make_config(self, tmp_path: Path, repos: list[str] | None = None) -> HubConfig:
        return HubConfig(
            storage=StorageConfig(data_dir=tmp_path / "data"),
            sources=HubConfig().sources.model_copy(
                update={"repos": repos or ["test-org/test-repo"]}
            ),
        )

    async def test_root_files_captured_alongside_subdirs(self, tmp_path: Path):
        """Root-level code files are indexed alongside subdirectory examples."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "main.py": "def entry(): pass\n",
                "config.yaml": "name: bot\n",
                "processors/video.py": "def process(): pass\n",
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        assert result.errors == []
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        paths = {r.path for r in records}
        # Root-level files captured.
        assert "main.py" in paths
        assert "config.yaml" in paths
        # Subdirectory files also captured.
        assert "processors/video.py" in paths

    async def test_root_files_have_taxonomy_metadata(self, tmp_path: Path):
        """Root-level code files get execution_mode/capability_tags from repo-root taxonomy."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "sidekick.py": (
                    "from pipecat.pipeline import Pipeline\n"
                    "from pipecat.services.deepgram import DeepgramSTTService\n"
                    "def main(): pass\n"
                ),
                "processors/video.py": (
                    "from pipecat.services.openai import OpenAILLMService\ndef process(): pass\n"
                ),
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        by_path = {r.path: r for r in records}

        # Root-level sidekick.py should have taxonomy metadata.
        root_rec = by_path["sidekick.py"]
        assert root_rec.metadata.get("execution_mode") is not None, (
            "root-level file missing execution_mode"
        )
        assert isinstance(root_rec.metadata.get("capability_tags"), list), (
            "root-level file missing capability_tags"
        )

    async def test_framework_root_files_use_chunk_version_fallback(self, tmp_path: Path):
        """Regression (Round 4 Finding #3): for the framework repo's Layout-B
        root-file fallback, when ``framework_version`` is None,
        ``root_version`` must fall back through ``chunk_version`` (git-describe) rather than staying None.

        Before the fix, ``root_version`` used ``framework_version``
        directly, so root-level framework files ended up with no
        ``pipecat_version_pin`` metadata whenever the checkout wasn't
        explicitly pinned (the common unpinned-refresh case).
        """
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "pipecat-ai_pipecat",
            {
                "setup.py": "pass\n",
                # Beside an example, so that the root is no fallback.
                "processors/video.py": "def process(): pass\n",
            },
        )

        config = self._make_config(tmp_path, repos=["pipecat-ai/pipecat"])
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with (
            patch.object(
                ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
            ),
            patch(
                "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
                return_value=FrameworkVersion("0.0.99", 3),
            ),
        ):
            # framework_version omitted (None) — the unpinned
            # default-branch refresh case.
            result = await ingester.ingest(repos=["pipecat-ai/pipecat"])

        assert result.records_upserted > 0
        assert result.errors == []
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        by_path = {r.path: r for r in records}

        root_rec = by_path["setup.py"]
        assert root_rec.metadata.get("pipecat_version_pin") is not None, (
            "root-level framework file should fall back to chunk_version "
            "(git-describe) when framework_version is None"
        )

    async def test_root_files_not_captured_for_examples_layout(self, tmp_path: Path):
        """Layout A repos (with examples/ dir) do NOT capture root-level files."""
        repo_dir = _create_fake_repo(
            tmp_path / "data" / "repos",
            "test-org_test-repo",
            {
                "setup.py": "pass\n",
                "examples/bot1/main.py": "def run(): pass\n",
            },
        )

        config = self._make_config(tmp_path)
        writer = _make_mock_writer()
        ingester = GitHubRepoIngester(config, writer)

        from git import Repo as GitRepo

        commit_sha = GitRepo(str(repo_dir)).head.commit.hexsha

        with patch.object(
            ingester, "clone_or_fetch", return_value=CloneResult(repo_dir, commit_sha, None)
        ):
            result = await ingester.ingest()

        assert result.records_upserted > 0
        records: list[ChunkedRecord] = writer.upsert.call_args[0][0]
        paths = {r.path for r in records}
        # Root-level setup.py should NOT be captured for Layout A.
        assert "setup.py" not in paths
        assert "examples/bot1/main.py" in paths


# ---------------------------------------------------------------------------
# Domain inference tests
# ---------------------------------------------------------------------------


class TestInferDomain:
    """Tests for _infer_domain heuristic."""

    def test_python_is_backend(self):
        assert _infer_domain("examples/bot.py", "python") == "backend"

    def test_typescript_is_frontend(self):
        assert _infer_domain("client/app/src/App.tsx", "typescript") == "frontend"

    def test_javascript_is_frontend(self):
        assert _infer_domain("client/index.js", "javascript") == "frontend"

    def test_yaml_is_config(self):
        assert _infer_domain("config.yaml", "yaml") == "config"

    def test_toml_is_config(self):
        assert _infer_domain("pyproject.toml", "toml") == "config"

    def test_json_is_config(self):
        assert _infer_domain("package.json", "json") == "config"

    def test_github_workflow_is_infra(self):
        assert _infer_domain(".github/workflows/ci.yml", "yaml") == "infra"

    def test_ci_directory_is_infra(self):
        assert _infer_domain("ci/deploy.yaml", "yaml") == "infra"

    def test_deploy_directory_is_infra(self):
        assert _infer_domain("deploy/k8s.yaml", "yaml") == "infra"

    def test_docker_compose_is_config(self):
        assert _infer_domain("docker-compose.yml", "yaml") == "config"

    def test_empty_path_defaults_to_backend(self):
        assert _infer_domain("", None) == "backend"

    def test_empty_path_with_python(self):
        assert _infer_domain("", "python") == "backend"

    def test_pcc_deploy_toml_is_config(self):
        assert _infer_domain("server/pcc-deploy.toml", "toml") == "config"


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges on Windows")
class TestSymlinkedExampleDirs:
    """A committed directory symlink must never be discovered as an example.

    It can point outside the clone, so following it would index (and, through the
    taxonomy, return) files that were never part of the repo.
    """

    @staticmethod
    def _outside(tmp_path: Path) -> Path:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "bot.py").write_text("SECRET = 1\n")
        return outside

    @staticmethod
    def _assert_confined(found: list[Path], repo: Path) -> None:
        for d in found:
            assert not d.is_symlink(), d
            assert d.resolve().is_relative_to(repo.resolve()), d

    def test_symlinked_example_under_examples(self, tmp_path: Path):
        repo = tmp_path / "repo"
        (repo / "examples" / "real").mkdir(parents=True)
        (repo / "examples" / "real" / "bot.py").write_text("x = 1\n")
        (repo / "examples" / "linked").symlink_to(self._outside(tmp_path))

        found = _find_example_dirs(repo)

        assert [d.name for d in found] == ["real"]
        self._assert_confined(found, repo)

    def test_symlinked_example_inside_a_topic_dir(self, tmp_path: Path):
        repo = tmp_path / "repo"
        topic = repo / "examples" / "voice"
        (topic / "real").mkdir(parents=True)
        (topic / "real" / "bot.py").write_text("x = 1\n")
        (topic / "linked").symlink_to(self._outside(tmp_path))

        found = _find_example_dirs(repo)

        assert [d.name for d in found] == ["real"]
        self._assert_confined(found, repo)

    def test_symlinked_topic_dir(self, tmp_path: Path):
        repo = tmp_path / "repo"
        (repo / "examples" / "real").mkdir(parents=True)
        (repo / "examples" / "real" / "bot.py").write_text("x = 1\n")
        outside = tmp_path / "outside-topic"
        (outside / "inner").mkdir(parents=True)
        (outside / "inner" / "bot.py").write_text("SECRET = 1\n")
        (repo / "examples" / "topic").symlink_to(outside)

        found = _find_example_dirs(repo)

        assert [d.name for d in found] == ["real"]
        self._assert_confined(found, repo)

    def test_symlinked_examples_dir_itself(self, tmp_path: Path):
        repo = tmp_path / "repo"
        repo.mkdir()
        outside = tmp_path / "outside-examples"
        (outside / "one").mkdir(parents=True)
        (outside / "one" / "bot.py").write_text("SECRET = 1\n")
        (repo / "examples").symlink_to(outside)

        found = _find_example_dirs(repo)

        # A linked ``examples/`` is refused and the root-level fallback finds no
        # other directory, so it returns the repo root itself (its single-project
        # fallback), never the link's target or ``examples/``.
        assert found == [repo]
        self._assert_confined(found, repo)

    def test_symlinked_root_level_example(self, tmp_path: Path):
        repo = tmp_path / "repo"
        (repo / "real").mkdir(parents=True)
        (repo / "real" / "bot.py").write_text("x = 1\n")
        (repo / "linked").symlink_to(self._outside(tmp_path))

        found = _discover_root_level_examples(repo)

        assert [d.name for d in found] == ["real"]
        self._assert_confined(found, repo)

    def test_symlinked_file_does_not_make_a_dir_look_like_an_example(self, tmp_path: Path):
        repo = tmp_path / "repo"
        (repo / "examples" / "only-a-link").mkdir(parents=True)
        outside = tmp_path / "outside.py"
        outside.write_text("SECRET = 1\n")
        (repo / "examples" / "only-a-link" / "bot.py").symlink_to(outside)

        assert _find_example_dirs(repo) == []

    def test_example_code_files_skips_links_before_stat(self, tmp_path: Path):
        """A link into an untraversable directory must not abort the walk."""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root can traverse any directory")
        ex = tmp_path / "ex"
        ex.mkdir()
        (ex / "bot.py").write_text("x = 1\n")
        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "t.py").write_text("y = 2\n")
        (ex / "linked.py").symlink_to(locked / "t.py")
        locked.chmod(0o000)
        try:
            assert [p.name for p in _example_code_files(ex, tmp_path, [ex])] == ["bot.py"]
        finally:
            locked.chmod(0o700)
