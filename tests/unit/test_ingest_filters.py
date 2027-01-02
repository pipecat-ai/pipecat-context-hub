"""Tests for ingest_filters: the per-file filters shared by SourceIngester
and GitHubRepoIngester (see the module docstring for why they're shared)."""

from __future__ import annotations

import ast
import asyncio
import errno
import os
from collections.abc import Callable, Iterator
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from git import Repo as GitRepo

from pipecat_context_hub.services.ingest import ingest_filters
from pipecat_context_hub.services.ingest.github_ingest import (
    _CODE_EXTENSIONS,
    GitHubRepoIngester,
)
from pipecat_context_hub.services.ingest.ingest_filters import (
    DATA_SUFFIXES,
    Unlisted,
    hash_source,
    is_lockfile,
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


# The stems of lockfiles: fixed ones, and forms with a variable part, which can contain a dot or not.
_FIXED_LOCKS = ["package-lock", "npm-shrinkwrap", "shrinkwrap", "pnpm-lock", "packages.lock"]
_FIXED_LOCKS += ["conda-lock", "pylock"]
_DOTTED_FORMS = ["pnpm-lock.{}", "packages.{}.lock", "{}.conda-lock"]
_UNDOTTED_FORMS = ["conda-{}.lock", "pylock.{}"]
_UNDOTTED_PARTS = ["dev", "linux-64", "My_App"]
_DOTTED_PARTS = ["a.b", "release.1.0"]
_LOCKS = {
    *_FIXED_LOCKS,
    *(form.format(part) for form in _DOTTED_FORMS for part in _UNDOTTED_PARTS + _DOTTED_PARTS),
    *(form.format(part) for form in _UNDOTTED_FORMS for part in _UNDOTTED_PARTS),
}
_NO_LOCKS = {
    *(form.format("") for form in _DOTTED_FORMS + _UNDOTTED_FORMS),
    *(form.format(part) for form in _UNDOTTED_FORMS for part in _DOTTED_PARTS),
    *(f"my-{stem}" for stem in _FIXED_LOCKS),
    *(f"{stem}-notes" for stem in _FIXED_LOCKS),
    *("package-lock.foo", "npm-shrinkwrap.foo", "shrinkwrap.foo", "conda-lock.foo"),
    *("lock", "package", "packages", "packages.foo", "pylocks", "conda", "conda-env"),
    *("versions.lock", "my-package-lock-notes", "my-conda-linux-64.lock", "Package-Lock"),
}


class TestIsLockfile:
    @pytest.mark.parametrize("suffix", [*sorted(_CODE_EXTENSIONS), ".lock", ".JSON", ""])
    @pytest.mark.parametrize("stem", sorted(_LOCKS | _NO_LOCKS))
    def test_every_form_with_every_suffix(self, stem: str, suffix: str):
        suffixes = {".toml"} if stem.startswith("pylock") else DATA_SUFFIXES
        expected = stem in _LOCKS and suffix in suffixes
        assert is_lockfile(Path("env", stem + suffix)) is expected

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("pnpm-lock.feature-x.yaml", True),
            ("packages.My.App.lock.json", True),
            ("superlock.conda-lock.yml", True),
            ("conda-linux-64.lock.yml", True),
            ("pylock.dev.toml", True),
            ("pylock.a.b.toml", False),
            ("pnpm-lock..yaml", False),
            ("packages..lock.json", False),
            ("conda-.lock.yml", False),
            (".conda-lock.yml", False),
            ("versions.lock.json", False),
        ],
    )
    def test_names_written_out(self, name: str, expected: bool):
        assert is_lockfile(Path(name)) is expected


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


@pytest.fixture
def looking_fails(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path, int], None]:
    """Make every look at one path fail, however it is written."""

    def fail(lost: Path, code: int) -> None:
        for name in ("stat", "lstat"):
            look = getattr(os, name)

            def looked(path: Any, *args: Any, look: Any = look, **options: Any) -> Any:
                if not isinstance(path, int) and os.fspath(path) == str(lost):
                    raise OSError(code, os.strerror(code), str(lost))
                return look(path, *args, **options)

            monkeypatch.setattr(os, name, looked)

    return fail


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

    def test_git_is_left_out_at_every_depth(self, tmp_path: Path):
        for folder in (".git/objects", "sub", "nested/.git", ".github"):
            (tmp_path / folder).mkdir(parents=True)
        (tmp_path / "sub/.git").write_text("gitdir: ../.git/modules/sub\n")
        (tmp_path / "sub/.gitignore").touch()
        assert [p.name for p in list_dir(tmp_path)] == [".github", "nested", "sub"]
        found = [p.relative_to(tmp_path).as_posix() for p in walk(tmp_path)]
        assert found == [".github", "nested", "sub", "sub/.gitignore"]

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
        assert unlisted_errors(unlisted, tmp_path)[tmp_path / "shut"].startswith(
            "Error reading shut: "
        )
        with pytest.raises(PermissionError):
            walk(tmp_path)
        with pytest.raises(PermissionError):
            list_dir(tmp_path / "shut")

    @pytest.mark.parametrize("list_all", [list_dir, walk])
    @pytest.mark.parametrize("code", [None, errno.EIO, errno.EACCES, errno.ENOENT])
    @pytest.mark.parametrize("name", ["folder", "file.py", "link.py"])
    def test_what_cannot_be_looked_at_is_named(
        self,
        tmp_path: Path,
        looking_fails: Callable[[Path, int], None],
        name: str,
        code: int | None,
        list_all: Callable[..., list[Path]],
    ):
        """The directory lists it, and then ``lstat`` fails. ENOENT: it vanished meanwhile."""
        (tmp_path / "folder").mkdir()
        for file in ("folder/inner.py", "file.py", "other.py"):
            (tmp_path / file).touch()
        (tmp_path / "link.py").symlink_to(tmp_path / "other.py")
        everything = list_all(tmp_path)
        unlisted: Unlisted = {}
        if code is None:
            assert list_all(tmp_path, unlisted) == everything
            assert unlisted == {}
            return
        lost = tmp_path / name
        looking_fails(lost, code)
        expected = [p for p in everything if p != lost and lost not in p.parents]
        assert list_all(tmp_path, unlisted) == expected
        assert {path: getattr(exc, "errno", None) for path, exc in unlisted.items()} == {lost: code}
        assert unlisted_errors(unlisted, tmp_path)[tmp_path / name].startswith(
            f"Error reading {name}: "
        )
        with pytest.raises(OSError) as raised:
            list_all(tmp_path)
        assert raised.value.errno == code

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
                return any(error.startswith(f"Error reading {folder}: ") for error in errors)

            assert named(source) is (folder in read_as_source), (folder, source)
            assert (named(code) or named(source)) is (folder in read), (folder, code)

    @pytest.mark.parametrize("lost", ["src/pkg/sub", "src/pkg/sub/a.py"])
    def test_an_entry_that_cannot_be_looked_at(
        self, tmp_path: Path, looking_fails: Callable[[Path, int], None], lost: str
    ):
        repo = tmp_path / "repos" / "org_repo"
        for file in _LAYOUTS["package"][0]:
            (repo / file).parent.mkdir(parents=True, exist_ok=True)
            (repo / file).write_text("x = 1\n" if file.endswith("py") else "")
        with GitRepo.init(repo) as git:
            sha = git.index.commit("made").hexsha
        config = HubConfig(storage=StorageConfig(data_dir=tmp_path))
        assert self._ingest(config, repo, sha) == ([], [])
        looking_fails(repo / lost, errno.EIO)
        for errors in self._ingest(config, repo, sha):
            assert [error.split(": ")[0] for error in errors] == [f"Error reading {lost}"]

    @pytest.mark.parametrize(
        "files",
        [
            ["bot.py"],  # the root is the example
            ["src/pkg/__init__.py", "docs/a.rst", "a.pyi"],
            ["package.json", "lib/a.ts"],
            ["examples/foundational/01-x.py"],
            ["examples/voice/bot/bot.py"],
        ],
        ids=lambda files: files[0],
    )
    def test_git_is_never_listed(
        self, tmp_path: Path, files: list[str], lock: Callable[[Path, int], None]
    ):
        """What git does there says nothing about the files of the commit. Every folder has a
        ``.git``, as one with a repository of its own would."""
        repo = tmp_path / "repos" / "org_repo"
        for file in files:
            (repo / file).parent.mkdir(parents=True, exist_ok=True)
            (repo / file).write_text("x = 1\n" if file.endswith("py") else "")
        with GitRepo.init(repo) as git:
            sha = git.index.commit("made").hexsha
        folders = {repo, *(parent for file in files for parent in (repo / file).parents)}
        for folder in folders:
            if folder.is_relative_to(repo):
                shut = folder / ".git/objects/shut"
                shut.mkdir(parents=True)
                (shut / "in_git.py").touch()
                lock(shut, 0)
        config = HubConfig(storage=StorageConfig(data_dir=tmp_path))
        assert self._ingest(config, repo, sha) == ([], [])
