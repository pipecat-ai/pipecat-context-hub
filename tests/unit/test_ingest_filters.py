"""Tests for ingest_filters: the per-file filters shared by SourceIngester
and GitHubRepoIngester (see the module docstring for why they're shared)."""

from __future__ import annotations

import ast
import asyncio
import os
from collections.abc import Callable, Iterator
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from git import Repo as GitRepo

from pipecat_context_hub.services.ingest import ingest_filters
from pipecat_context_hub.services.ingest.github_ingest import GitHubRepoIngester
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
from pipecat_context_hub.services.ingest.source_ingest import SourceIngester
from pipecat_context_hub.shared.config import HubConfig, StorageConfig


class TestHashSource:
    """Tests for hash_source."""

    def test_identical_text_hashes_equal(self):
        assert hash_source("export const x = 1;\n") == hash_source("export const x = 1;\n")

    def test_different_text_hashes_differ(self):
        assert hash_source("export const x = 1;\n") != hash_source("export const x = 2;\n")


class TestIsStorybookFile:
    """Tests for is_storybook_file."""

    def test_stories_tsx_is_storybook(self):
        assert is_storybook_file(Path("connect-button.stories.tsx"))

    def test_stories_ts_is_storybook(self):
        assert is_storybook_file(Path("index.stories.ts"))

    def test_regular_tsx_is_not_storybook(self):
        assert not is_storybook_file(Path("connect-button.tsx"))

    def test_test_file_is_not_storybook(self):
        assert not is_storybook_file(Path("connect-button.test.tsx"))


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges on Windows")
class TestPlainPathPredicates:
    """``is_plain_dir`` / ``is_plain_file``: real entries only, never raising."""

    def test_real_entries(self, tmp_path: Path):
        (tmp_path / "d").mkdir()
        (tmp_path / "f.py").write_text("x = 1\n")

        assert is_plain_dir(tmp_path / "d") and not is_plain_file(tmp_path / "d")
        assert is_plain_file(tmp_path / "f.py") and not is_plain_dir(tmp_path / "f.py")

    def test_links_are_neither(self, tmp_path: Path):
        (tmp_path / "real").mkdir()
        (tmp_path / "real.py").write_text("x = 1\n")
        (tmp_path / "dir_link").symlink_to(tmp_path / "real")
        (tmp_path / "file_link").symlink_to(tmp_path / "real.py")
        (tmp_path / "dangling").symlink_to("/nonexistent/target")

        for name in ("dir_link", "file_link", "dangling"):
            assert not is_plain_dir(tmp_path / name)
            assert not is_plain_file(tmp_path / name)

    def test_missing_path_is_neither(self, tmp_path: Path):
        assert not is_plain_dir(tmp_path / "nope")
        assert not is_plain_file(tmp_path / "nope")

    def test_link_into_an_untraversable_directory_does_not_raise(self, tmp_path: Path):
        """``Path.is_dir()`` / ``is_file()`` follow the link and raise ``PermissionError`` on 3.11-3.13.

        3.14 returns False, so this guards the older interpreters.
        """
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root can traverse any directory")
        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "inner").mkdir()
        (tmp_path / "link").symlink_to(locked / "inner")
        locked.chmod(0o000)
        try:
            assert not is_plain_dir(tmp_path / "link")
            assert not is_plain_file(tmp_path / "link")
        finally:
            locked.chmod(0o700)


def _skip_if_permissions_do_not_apply() -> None:
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("chmod does not lock this user out")


@pytest.fixture
def lock() -> Iterator[Callable[[Path, int], None]]:
    """Take rights on a directory away until the test ends."""
    _skip_if_permissions_do_not_apply()
    locked: list[Path] = []

    def take(directory: Path, mode: int) -> None:
        locked.append(directory)
        directory.chmod(mode)

    yield take
    for directory in locked:
        directory.chmod(0o755)


class TestListing:
    def test_same_as_pathlib(self, tmp_path: Path):
        for folder in ("a/b/c", "a-b", "a/.hidden", "skipped/x"):
            (tmp_path / folder).mkdir(parents=True)
        for file in ("a/b/c/1.py", "a/b/2.PY", "a.py", "a-b/3.py", "a/.hidden/4", "skipped/x/5"):
            (tmp_path / file).touch()
        (tmp_path / "a/link").symlink_to(tmp_path / "skipped")
        (tmp_path / "a/loop").symlink_to(tmp_path)
        (tmp_path / "dangling").symlink_to("/nonexistent")
        assert walk(tmp_path) == sorted(tmp_path.rglob("*"))
        assert list_dir(tmp_path) == sorted(tmp_path.iterdir())
        kept = [p for p in sorted(tmp_path.rglob("*")) if "x" not in p.relative_to(tmp_path).parts]
        found = walk(tmp_path, skip=lambda d: d.name == "skipped")
        assert found == [p for p in kept if p.name != "5"]

    @pytest.mark.parametrize("mode", [0o000, 0o111, 0o444], ids=oct)
    def test_what_cannot_be_listed_is_named(
        self, tmp_path: Path, mode: int, lock: Callable[[Path, int], None]
    ):
        """Also a directory whose entries have names but cannot be looked at."""
        (tmp_path / "open").mkdir()
        (tmp_path / "open/1.py").touch()
        (tmp_path / "shut").mkdir()
        (tmp_path / "shut/2.py").touch()
        lock(tmp_path / "shut", mode)
        unlisted: Unlisted = {}
        found = walk(tmp_path, unlisted)
        assert [p.name for p in found] == ["open", "1.py", "shut"]
        assert list(unlisted) == [tmp_path / "shut"]
        assert unlisted_errors(unlisted, tmp_path)[0].startswith("Error listing shut: ")
        with pytest.raises(PermissionError):
            walk(tmp_path)
        with pytest.raises(PermissionError):
            list_dir(tmp_path / "shut")

    def test_nothing_else_lists_a_directory(self):
        """`rglob` and `glob` leave out what they cannot list without a word."""
        names = {"rglob", "glob", "iterdir", "walk", "scandir", "listdir"}
        found = {
            (path.name, ast.unparse(node.func))
            for path in Path(ingest_filters.__file__).parent.glob("*.py")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in names
            and ast.unparse(node.func) != "ast.walk"
        }
        assert found == {
            ("ingest_filters.py", "os.listdir"),
            # Clears read-only flags before a clone is deleted.
            ("github_ingest.py", "os.walk"),
        }


# A repo of each layout: its files, the directories that an ingest reads, those of them
# that the source ingester reads, and those that both leave out.
_LAYOUTS: dict[str, tuple[list[str], list[str], list[str], list[str]]] = {
    "topics": (
        ["examples/voice/bot/bot.py", "examples/voice/bot/lib/a.py", "examples/flat/b.py"],
        [
            ".",
            "examples",
            "examples/voice",
            "examples/voice/bot",
            "examples/voice/bot/lib",
            "examples/flat",
        ],
        ["."],
        ["tests"],
    ),
    "foundational": (
        ["examples/foundational/01-hello/bot.py", "examples/foundational/02-x.py"],
        ["examples/foundational", "examples/foundational/01-hello"],
        [],
        [],
    ),
    "examples at the root": (
        ["one/bot.py", "one/lib/a.py", "two/deep/c.py"],
        [".", "one", "one/lib", "two"],
        [".", "one", "two"],
        [],
    ),
    "package": (
        ["pyproject.toml", "src/pkg/__init__.py", "src/pkg/sub/a.py", "src/other/data.txt"],
        [".", "src", "src/pkg", "src/pkg/sub", "src/other"],
        [".", "src", "src/pkg", "src/pkg/sub", "src/other"],
        [],
    ),
    "docs only": (
        ["docs/types/device.rst", "docs/index.md"],
        [".", "docs", "docs/types"],
        [".", "docs", "docs/types"],
        [],
    ),
    "typescript": (
        ["client/package.json", "client/lib/a.ts", "client/lib/deep/b.tsx"],
        [".", "client", "client/lib", "client/lib/deep"],
        [".", "client", "client/lib", "client/lib/deep"],
        [],
    ),
}


class TestUnlistedDirectories:
    """An ingest that could not list a directory it reads says so. Otherwise the repo counts
    as complete at its commit, and nothing tries again once the directory can be read."""

    @staticmethod
    def _ingest(config: HubConfig, repo: Path, sha: str) -> tuple[list[str], list[str]]:
        writer = AsyncMock()
        writer.upsert.side_effect = lambda records: len(records)

        async def both() -> tuple[list[str], list[str]]:
            github = GitHubRepoIngester(config, writer)
            code = await github.ingest(repos=["org/repo"], prefetched={"org/repo": (repo, sha)})
            source = await SourceIngester(config, writer, "org/repo").ingest()
            return code.errors, source.errors

        return asyncio.run(both())

    @pytest.mark.parametrize("mode", [0o000, 0o111, 0o444], ids=oct)
    @pytest.mark.parametrize("layout", _LAYOUTS)
    def test_every_directory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        layout: str,
        mode: int,
        lock: Callable[[Path, int], None],
    ):
        files, read, read_as_source, left_out = _LAYOUTS[layout]
        repo = tmp_path / "repos" / "org_repo"
        for file in files:
            (repo / file).parent.mkdir(parents=True, exist_ok=True)
            (repo / file).write_text("x = 1\n" if file.endswith("py") else "")
        for folder in left_out:
            (repo / folder).mkdir()
        git = GitRepo.init(repo)
        sha = git.index.commit("made").hexsha
        git.close()
        monkeypatch.setattr(GitHubRepoIngester, "ensure_checkout", lambda *_: None)
        # The commit is read inside `.git`, which a locked root hides as well.
        opened = MagicMock()
        opened.return_value.head.commit.hexsha = sha
        monkeypatch.setattr("pipecat_context_hub.services.ingest.source_ingest.GitRepo", opened)
        config = HubConfig(storage=StorageConfig(data_dir=tmp_path))
        assert self._ingest(config, repo, sha) == ([], [])
        for folder in [*read, *left_out]:
            lock(repo / folder, mode)
            code, source = self._ingest(config, repo, sha)
            (repo / folder).chmod(0o755)

            def named(errors: list[str], folder: str = folder) -> bool:
                return any(error.startswith(f"Error listing {folder}: ") for error in errors)

            assert named(source) is (folder in read_as_source), (folder, source)
            assert (named(code) or named(source)) is (folder in read), (folder, code)
