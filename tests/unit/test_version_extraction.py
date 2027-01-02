"""Unit tests for pipecat version extraction from dependency files."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
from git import Repo as GitRepo

from pipecat_context_hub.services.ingest.github_ingest import GitHubRepoIngester
from pipecat_context_hub.services.ingest.pipecat_versions import (
    _CLIENT_JS,
    _extract_pipecat_version,
    _parse_pipecat_version_from_package_json,
    _parse_pipecat_version_from_pyproject,
    _parse_pipecat_version_from_requirements,
    describe_framework_checkout,
)
from pipecat_context_hub.services.ingest.source_ingest import SourceIngester
from pipecat_context_hub.services.retrieval.rerank import compute_version_compatibility
from pipecat_context_hub.shared.config import HubConfig, StorageConfig
from tests._ingest_helpers import create_git_repo, make_mock_writer


class TestParsePyproject:
    """Test _parse_pipecat_version_from_pyproject."""

    def test_exact_pin(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "my-bot"\ndependencies = ["pipecat-ai==0.0.98"]\n')
        assert _parse_pipecat_version_from_pyproject(pyproject) == "==0.0.98"

    def test_minimum_version(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "my-bot"\ndependencies = ["pipecat-ai>=0.0.105"]\n')
        assert _parse_pipecat_version_from_pyproject(pyproject) == ">=0.0.105"

    def test_range(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "peekaboo"\ndependencies = ["pipecat-ai>=0.0.93,<1"]\n'
        )
        assert _parse_pipecat_version_from_pyproject(pyproject) == "<1,>=0.0.93"

    def test_extras_syntax(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "my-bot"\ndependencies = ["pipecat-ai[daily,runner]>=0.0.105"]\n'
        )
        assert _parse_pipecat_version_from_pyproject(pyproject) == ">=0.0.105"

    def test_no_version_constraint(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "my-bot"\ndependencies = ["pipecat-ai[webrtc,daily]"]\n'
        )
        assert _parse_pipecat_version_from_pyproject(pyproject) is None

    def test_no_pipecat_dep(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "unrelated"\ndependencies = ["requests>=2.0"]\n')
        assert _parse_pipecat_version_from_pyproject(pyproject) is None

    def test_empty_dependencies(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "monorepo-root"\ndependencies = []\n')
        assert _parse_pipecat_version_from_pyproject(pyproject) is None


class TestParseRequirements:
    """Test _parse_pipecat_version_from_requirements."""

    def test_basic_pin(self, tmp_path: Path) -> None:
        reqs = tmp_path / "requirements.txt"
        reqs.write_text("pipecat-ai[daily]>=0.0.100,<0.1\nfastapi>=0.100\n")
        assert _parse_pipecat_version_from_requirements(reqs) == "<0.1,>=0.0.100"

    def test_simple_requirement(self, tmp_path: Path) -> None:
        reqs = tmp_path / "requirements.txt"
        reqs.write_text("pipecat-ai==0.0.95\n")
        assert _parse_pipecat_version_from_requirements(reqs) == "==0.0.95"

    def test_no_pipecat(self, tmp_path: Path) -> None:
        reqs = tmp_path / "requirements.txt"
        reqs.write_text("fastapi>=0.100\nuvicorn\n")
        assert _parse_pipecat_version_from_requirements(reqs) is None

    def test_comments_and_blanks(self, tmp_path: Path) -> None:
        reqs = tmp_path / "requirements.txt"
        reqs.write_text("# deps\n\npipecat-ai>=0.0.90\n# end\n")
        assert _parse_pipecat_version_from_requirements(reqs) == ">=0.0.90"

    def test_dash_prefixed_lines_skipped(self, tmp_path: Path) -> None:
        """Lines starting with - (e.g. -r, -e) should be skipped."""
        reqs = tmp_path / "requirements.txt"
        reqs.write_text("-r base.txt\npipecat-ai>=0.0.100\n")
        assert _parse_pipecat_version_from_requirements(reqs) == ">=0.0.100"


class TestParsePackageJson:
    """Test _parse_pipecat_version_from_package_json."""

    def test_caret_range(self, tmp_path: Path) -> None:
        pkg = tmp_path / "package.json"
        pkg.write_text(json.dumps({"dependencies": {"@pipecat-ai/client-js": "^1.7.0"}}))
        assert _parse_pipecat_version_from_package_json(pkg) == "^1.7.0"

    def test_dev_dependency(self, tmp_path: Path) -> None:
        pkg = tmp_path / "package.json"
        pkg.write_text(json.dumps({"devDependencies": {"@pipecat-ai/client-js": "~2.0.0"}}))
        assert _parse_pipecat_version_from_package_json(pkg) == "~2.0.0"

    def test_no_pipecat(self, tmp_path: Path) -> None:
        pkg = tmp_path / "package.json"
        pkg.write_text(json.dumps({"dependencies": {"react": "^18.0.0"}}))
        assert _parse_pipecat_version_from_package_json(pkg) is None


class TestPythonRequirement:
    """Both Python files are read by the same rule."""

    @pytest.mark.parametrize(
        ("requirements", "expected"),
        [
            # Each spelling of the name is the same package.
            *(
                ([f"{name}>=1.19"], ">=1.19")
                for name in ("pipecat-ai", "Pipecat_AI", "pipecat.ai", "PIPECAT-ai", "pipecat--ai")
            ),
            (["Pipecat_AI[daily]>=1.19"], ">=1.19"),
            (["pipecat-ai-flows>=1.19"], None),
            (["pipecatai>=1.19"], None),
            # One that holds for some environments says nothing about the reader's.
            (["pipecat-ai>=1.19; python_version < '3.10'"], None),
            (["pipecat-ai>=1.19; python_version >= '3.10'"], None),
            (["pipecat-ai>=1.19; extra == 'voice'"], None),
            (["pipecat-ai>=1.19; python_version < '3.10'", "pipecat_ai>=1.0"], ">=1.0"),
            (["pipecat-ai>=1.0", "pipecat-ai>=1.19; sys_platform == 'win32'"], ">=1.0"),
            (["pipecat-ai==1.19.*"], "==1.19.*"),
            (["pipecat-ai"], None),
        ],
    )
    def test_version(self, tmp_path: Path, requirements: list[str], expected: str | None) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            f"[project]\nname = 'bot'\ndependencies = {json.dumps(requirements)}\n"
        )
        text = tmp_path / "requirements.txt"
        text.write_text("\n".join(requirements))
        assert _parse_pipecat_version_from_pyproject(pyproject) == expected
        assert _parse_pipecat_version_from_requirements(text) == expected


class TestUnusableFile:
    """A file that cannot be read is an error, because a retry can help. A malformed one
    has no version."""

    @pytest.mark.parametrize(
        ("parse", "name", "malformed"),
        [
            (
                _parse_pipecat_version_from_pyproject,
                "pyproject.toml",
                [
                    b"[project",
                    b"\xff",
                    b"project = 1",
                    b"[project]\ndependencies = 1",
                    b"[project]\ndependencies = [1]",
                ],
            ),
            (
                _parse_pipecat_version_from_requirements,
                "requirements.txt",
                [b"\xff", b"pipecat-ai >>1"],
            ),
            (
                _parse_pipecat_version_from_package_json,
                "package.json",
                [b"{", b"\xff", b"[]", b'{"dependencies": []}', b'{"devDependencies": 1}'],
            ),
        ],
        ids=["pyproject", "requirements", "package.json"],
    )
    def test_each_parser(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        parse: Callable[[Path], str | None],
        name: str,
        malformed: list[bytes],
    ) -> None:
        path = tmp_path / name
        for content in malformed:
            path.write_bytes(content)
            assert parse(path) is None, content
            assert _extract_pipecat_version(tmp_path, tmp_path, ((name, parse),)) is None, content

        def fail(*_: Any, **__: Any) -> Any:
            raise OSError("disk error")

        monkeypatch.setattr(Path, "open", fail)
        monkeypatch.setattr("io.open", fail)
        with pytest.raises(OSError, match="disk error"):
            parse(path)
        with pytest.raises(OSError, match="disk error"):
            _extract_pipecat_version(tmp_path, tmp_path, ((name, parse),))


class TestExtractPipecatVersion:
    """Test _extract_pipecat_version walk-upward."""

    def test_finds_version_in_example_dir(self, tmp_path: Path) -> None:
        """Version in the example directory itself."""
        repo_root = tmp_path / "repo"
        example = repo_root / "examples" / "my-bot"
        example.mkdir(parents=True)
        (example / "pyproject.toml").write_text(
            '[project]\ndependencies = ["pipecat-ai==0.0.98"]\n'
        )
        assert _extract_pipecat_version(example, repo_root) == "==0.0.98"

    def test_walks_up_to_find_version(self, tmp_path: Path) -> None:
        """Version in a parent directory, not the example dir itself."""
        repo_root = tmp_path / "repo"
        example = repo_root / "examples" / "subdir" / "my-bot"
        example.mkdir(parents=True)
        # Version at examples/ level
        (repo_root / "examples" / "subdir" / "pyproject.toml").write_text(
            '[project]\ndependencies = ["pipecat-ai>=0.0.100"]\n'
        )
        assert _extract_pipecat_version(example, repo_root) == ">=0.0.100"

    def test_monorepo_skips_empty_root(self, tmp_path: Path) -> None:
        """Root pyproject.toml with empty deps is skipped; subdir has pin."""
        repo_root = tmp_path / "repo"
        example = repo_root / "examples" / "my-bot"
        example.mkdir(parents=True)
        # Root has empty deps
        (repo_root / "pyproject.toml").write_text(
            '[project]\nname = "monorepo"\ndependencies = []\n'
        )
        # Example dir has the pin
        (example / "pyproject.toml").write_text(
            '[project]\ndependencies = ["pipecat-ai[daily]==0.0.105"]\n'
        )
        assert _extract_pipecat_version(example, repo_root) == "==0.0.105"

    def test_requirements_txt_fallback(self, tmp_path: Path) -> None:
        """Falls back to requirements.txt when pyproject has no pipecat dep."""
        repo_root = tmp_path / "repo"
        example = repo_root / "my-example"
        example.mkdir(parents=True)
        (example / "requirements.txt").write_text("pipecat-ai[daily]>=0.0.90\n")
        assert _extract_pipecat_version(example, repo_root) == ">=0.0.90"

    def test_package_json_ts(self, tmp_path: Path) -> None:
        """Finds TS version from package.json."""
        repo_root = tmp_path / "repo"
        example = repo_root / "frontend"
        example.mkdir(parents=True)
        (example / "package.json").write_text(
            json.dumps({"dependencies": {"@pipecat-ai/client-js": "^1.7.0"}})
        )
        assert _extract_pipecat_version(example, repo_root) is None
        assert _extract_pipecat_version(example, repo_root, _CLIENT_JS) == "^1.7.0"

    def test_no_version_anywhere(self, tmp_path: Path) -> None:
        """Returns None when no dependency file has pipecat-ai."""
        repo_root = tmp_path / "repo"
        example = repo_root / "examples" / "quickstart"
        example.mkdir(parents=True)
        assert _extract_pipecat_version(example, repo_root) is None

    def test_stops_at_repo_root(self, tmp_path: Path) -> None:
        """Doesn't walk above repo_root."""
        repo_root = tmp_path / "repo"
        example = repo_root / "examples" / "bot"
        example.mkdir(parents=True)
        # Put a pyproject above repo root — should not be found
        (tmp_path / "pyproject.toml").write_text(
            '[project]\ndependencies = ["pipecat-ai==0.0.1"]\n'
        )
        assert _extract_pipecat_version(example, repo_root) is None


_NESTED = "(" * 3_000 + "os_name == 'a'" + ")" * 3_000

# What a dependency file can ask for, and the pin that it gives.
_REQUIREMENTS = {
    "pipecat-ai": None,
    "pipecat-ai>=1.0,<2": "<2,>=1.0",
    "pipecat-ai==1.*": "==1.*",
    "pipecat-ai===x": "===x",
    "pipecat-ai==" + "1" * 198: "==" + "1" * 198,  # 200 characters
    "pipecat-ai==" + "1" * 199: None,
    "pipecat-ai==" + "1" * 5_000: None,
    "pipecat-ai" + ",".join(f"!=1.{n}" for n in range(100)): None,
    f"pipecat-ai==1.0; {_NESTED}": None,
    "pipecat-ai===1.0\u00e9": None,
    "pipecat-ai==1.0\0": None,
    "pipecat-ai==": None,
    "pipecat-ai @ https://example.com/a.whl": None,
}
_CLIENT_JS_VERSIONS = {
    "^1.7.0": "^1.7.0",
    ">=1.7.0 <2": ">=1.7.0 <2",
    "workspace:*": "workspace:*",
    "": None,
    "1" * 200: "1" * 200,
    "1" * 201: None,
    "1" * 5_000: None,
    "1.0\0": None,
    "1.0\ud800": None,
    "1.0\n": None,
    "1.0\u00e9": None,
    7: None,
    None: None,
    ("1.0",): None,
}


class TestAnyDependencyFile:
    """Anyone who can commit to an indexed repo writes these files. Whatever is in one, it
    gives a version that the index can hold and the scorer can read, or none."""

    @pytest.mark.parametrize(
        "name, content, expected",
        [
            *(
                pytest.param(name, text, pin, id=f"{name}-{n}")
                for n, (requirement, pin) in enumerate(_REQUIREMENTS.items())
                for name, text in (
                    ("requirements.txt", requirement),
                    ("pyproject.toml", f"project.dependencies = [{json.dumps(requirement)}]"),
                )
            ),
            *(
                pytest.param(
                    "package.json",
                    json.dumps({"devDependencies": {"@pipecat-ai/client-js": version}}),
                    pin,
                    id=f"package.json-{n}",
                )
                for n, (version, pin) in enumerate(_CLIENT_JS_VERSIONS.items())
            ),
            # The rest of the file is no reason to fail either.
            ("requirements.txt", f"x; {_NESTED}\nx=={'1' * 5_000}\npipecat-ai==1.0", "==1.0"),
            ("pyproject.toml", "a = " + "[" * 100_000, None),
            ("package.json", "[" * 100_000, None),
            ("package.json", '{"dependencies": ' + "1" * 5_000 + "}", None),
        ],
    )
    async def test_it_gives_a_usable_version_or_none(
        self, tmp_path: Path, name: str, content: str, expected: str | None
    ) -> None:
        slug = "org/repo"
        files = {"src/pkg/__init__.py": "x = 1\n", "examples/bot/bot.py": "y = 1\n"}
        repo_path = tmp_path / "repos/org_repo"
        create_git_repo(repo_path, files)
        for directory in ("src/pkg", "examples/bot"):
            (repo_path / directory / name).write_text(content, encoding="utf-8")
        config = HubConfig(storage=StorageConfig(data_dir=tmp_path))
        writer = make_mock_writer()

        source = await SourceIngester(config, writer, slug).ingest()
        examples = await GitHubRepoIngester(config, writer).ingest(
            repos=[slug], prefetched={slug: (repo_path, "HEAD")}
        )

        assert source.errors == examples.errors == []
        pins = {
            record.path: record.metadata.get("pipecat_version_pin")
            for call in writer.upsert.call_args_list
            for record in call.args[0]
        }
        assert pins["examples/bot/bot.py"] == expected
        assert pins["src/pkg/__init__.py"] == (None if name == "package.json" else expected)
        for pin in pins.values():
            assert compute_version_compatibility("1.2.0", pin)[0] in (
                "compatible",
                "newer_required",
                "older_targeted",
                "unknown",
            )

    @pytest.mark.parametrize(
        "declared, expected",
        [
            ({}, (None, None, None)),
            # As in the repo pipecat-examples: the example itself asks for nothing.
            ({"server/pyproject.toml": "1"}, ("==1", None, None)),
            ({"server/requirements.txt": "1"}, ("==1", None, None)),
            ({"pyproject.toml": "1"}, ("==1", "==1", "==1")),
            ({"pyproject.toml": "1", "server/pyproject.toml": "2"}, ("==2", "==1", "==1")),
            ({"../../pyproject.toml": "1", "server/pyproject.toml": "2"}, ("==2", "==1", "==1")),
            ({"package.json": "^3"}, ("^3", "^3", "^3")),
            ({"package.json": "^3", "server/pyproject.toml": "2"}, ("==2", "^3", "^3")),
            # That of a Python package says more, however far up it is.
            ({"package.json": "^3", "../../pyproject.toml": "1"}, ("==1", "==1", "==1")),
            ({"client/package.json": "^3", "pyproject.toml": "1"}, ("==1", "==1", "==1")),
            # One of only a part of the example is not the example's.
            ({"client/package.json": "^3"}, (None, None, None)),
        ],
    )
    async def test_the_nearest_file_counts(
        self, tmp_path: Path, declared: dict[str, str], expected: tuple[str | None, ...]
    ) -> None:
        repo_path = tmp_path / "repos/org_repo"
        example = repo_path / "examples/bot"
        code = ("server/bot.py", "client/app.ts", "main.py")
        create_git_repo(repo_path, {f"examples/bot/{file}": f"// {file}" for file in code})
        for name, version in declared.items():
            if name.endswith("json"):
                text = json.dumps({"dependencies": {"@pipecat-ai/client-js": version}})
            elif name.endswith("toml"):
                text = f'project.dependencies = ["pipecat-ai=={version}"]'
            else:
                text = f"pipecat-ai=={version}"
            (example / name).write_text(text)
        writer = make_mock_writer()
        config = HubConfig(storage=StorageConfig(data_dir=tmp_path))
        result = await GitHubRepoIngester(config, writer).ingest(
            repos=["org/repo"], prefetched={"org/repo": (repo_path, "HEAD")}
        )
        assert result.errors == []
        pins = {
            record.path: record.metadata.get("pipecat_version_pin")
            for record in writer.upsert.call_args[0][0]
        }
        assert tuple(pins[f"examples/bot/{file}"] for file in code) == expected


class TestDescribeFrameworkCheckout:
    """Test describe_framework_checkout, on a repo that git made."""

    # From the oldest commit to the described one: the tags of each, "a:" for an annotated one.
    @pytest.mark.parametrize(
        "commits, expected",
        [
            ([[]], (None, None)),
            ([["v1.5.0"]], ("1.5.0", 0)),
            ([["a:v1.5.0"]], ("1.5.0", 0)),
            ([["1.5.0"], []], ("1.5.0", 1)),
            ([["a:v1.5.0"], [], []], ("1.5.0", 2)),
            ([["v1.4.0"], ["v1.5.0"], []], ("1.5.0", 1)),
            ([["a:v1.4.0"], ["v1.5.0"], []], ("1.5.0", 1)),
            # The nearest one, not the highest.
            ([["v2.0.0"], ["v1.5.1"], []], ("1.5.1", 1)),
            # A tag that names no release.
            ([["nightly"], []], (None, None)),
            ([["a:nightly"]], (None, None)),
            ([["v1"], ["release-1.5.0"]], ("1", 1)),
            ([["v1.5.0", "nightly"]], ("1.5.0", 0)),
            ([["v1.5.0", "a:nightly"]], ("1.5.0", 0)),
            ([["a:v1.5.0", "a:zzz"]], ("1.5.0", 0)),
            ([["v1.5.0"], ["nightly"], []], ("1.5.0", 2)),
            ([["v1.5.0"], ["a:nightly"], ["a:backup/v1.6.0-1"]], ("1.5.0", 2)),
            ([["v1.5.0"], *([f"a:v1.6.0-try-{n}"] for n in range(12))], ("1.5.0", 12)),
            # A release candidate is a release. It is older than the final one.
            ([["v1.0.0-rc1"], []], ("1.0.0rc1", 1)),
            ([["v1.5.0"], ["a:v1.6.0rc1"], []], ("1.6.0rc1", 1)),
            ([["v1.5.0", "a:v1.5.0rc1"]], ("1.5.0", 0)),
            ([["a:v1.5.0", "v1.5.0rc1", "a:nightly"], []], ("1.5.0", 1)),
            ([["v1.9.0", "a:v1.10.0"]], ("1.10.0", 0)),
            ([["a:v1.9.0", "v1.10.0"]], ("1.10.0", 0)),
        ],
    )
    def test_the_nearest_release_counts(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        commits: list[list[str]],
        expected: tuple[str | None, int | None],
    ) -> None:
        with GitRepo.init(tmp_path) as repo:
            with repo.config_writer() as config:  # an annotated tag names its author
                config.set_value("user", "name", "Test User")
                config.set_value("user", "email", "test@example.com")
            for number, tags in enumerate(commits):
                repo.index.commit(str(number))
                for tag in tags:
                    kind, _, name = tag.rpartition(":")
                    annotated = ("-a", "-m", "x") if kind else ()
                    repo.git.tag("--no-sign", *annotated, name)
            described = repo.head.commit.hexsha
            # Not in the described commit, so it does not count.
            repo.index.commit("later")
            repo.git.tag("--no-sign", "v3.0.0")
        with caplog.at_level("WARNING"):
            assert describe_framework_checkout(tmp_path, described) == expected
        assert caplog.records == []
        assert describe_framework_checkout(tmp_path) == ("3.0.0", 0)

    def test_only_the_wanted_tags_count(self, tmp_path: Path, monkeypatch) -> None:
        """A tag that is added later does not change what a commit was said to be, and a tag that
        only this clone still has is none."""
        monkeypatch.setenv("GIT_COMMITTER_NAME", "test")  # CI has no identity for a tag
        monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
        with GitRepo.init(tmp_path) as repo:
            for number, tag in enumerate(("v1.5.0", "v1.6.0", "")):
                made = f"2027-01-0{number + 1}T00:00:00 +0000"
                repo.index.commit(str(number), author_date=made, commit_date=made)
                if tag:
                    monkeypatch.setenv("GIT_COMMITTER_DATE", made)
                    repo.git.tag("--no-sign", *(("-a", "-m", "x") if number else ()), tag)
        assert describe_framework_checkout(tmp_path) == ("1.6.0", 1)
        assert describe_framework_checkout(tmp_path, "HEAD", "1.5.0") == ("1.5.0", 2)
        assert describe_framework_checkout(tmp_path, "HEAD", "1.7.0") == (None, None)
        assert describe_framework_checkout(tmp_path, tags={"v1.5.0", "v1.6.0", "v1.7.0"}) == (
            "1.6.0",
            1,
        )
        assert describe_framework_checkout(tmp_path, tags=["v1.5.0"]) == ("1.5.0", 2)
        assert describe_framework_checkout(tmp_path, tags=()) == (None, None)

    def test_a_failure_of_git_is_logged(self, tmp_path: Path, caplog) -> None:
        """No release is known then either, but that must not look like a repo without tags."""
        with GitRepo.init(tmp_path) as repo:
            repo.index.commit("x")
        for path, commit in ((tmp_path / "none", "HEAD"), (tmp_path, "no-such-commit")):
            caplog.clear()
            with caplog.at_level("WARNING"):
                assert describe_framework_checkout(path, commit) == (None, None)
            assert "Unexpected error describing checkout" in caplog.text


class TestBuildChunkMetadataVersion:
    """Test that _build_chunk_metadata includes pipecat_version_pin."""

    def test_version_included_when_provided(self) -> None:
        from pipecat_context_hub.services.ingest.github_ingest import _build_chunk_metadata

        meta = _build_chunk_metadata(
            repo_slug="test/repo",
            commit_sha="abc123",
            chunk_index=0,
            language="python",
            line_start=1,
            line_end=10,
            taxonomy_entry=None,
            pipecat_version=">=0.0.105",
        )
        assert meta["pipecat_version_pin"] == ">=0.0.105"

    def test_version_omitted_when_none(self) -> None:
        from pipecat_context_hub.services.ingest.github_ingest import _build_chunk_metadata

        meta = _build_chunk_metadata(
            repo_slug="test/repo",
            commit_sha="abc123",
            chunk_index=0,
            language="python",
            line_start=1,
            line_end=10,
            taxonomy_entry=None,
            pipecat_version=None,
        )
        assert "pipecat_version_pin" not in meta


class TestVectorRoundTrip:
    """Test that pipecat_version_pin survives ChromaDB round-trip."""

    def test_version_pin_round_trip(self) -> None:
        from datetime import datetime

        from pipecat_context_hub.services.index.vector import (
            _metadata_to_record_fields,
            _record_to_metadata,
        )
        from pipecat_context_hub.shared.types import ChunkedRecord

        record = ChunkedRecord(
            chunk_id="test-001",
            content="test content",
            content_type="code",
            source_url="https://example.com",
            path="test.py",
            indexed_at=datetime.now(tz=UTC),
            metadata={"pipecat_version_pin": ">=0.0.105"},
        )

        meta = _record_to_metadata(record)
        assert meta["pipecat_version_pin"] == ">=0.0.105"

        reconstructed = _metadata_to_record_fields("test-001", "test content", meta)
        assert reconstructed.metadata["pipecat_version_pin"] == ">=0.0.105"

    def test_version_pin_absent(self) -> None:
        from datetime import datetime

        from pipecat_context_hub.services.index.vector import (
            _metadata_to_record_fields,
            _record_to_metadata,
        )
        from pipecat_context_hub.shared.types import ChunkedRecord

        record = ChunkedRecord(
            chunk_id="test-002",
            content="test content",
            content_type="code",
            source_url="https://example.com",
            path="test.py",
            indexed_at=datetime.now(tz=UTC),
            metadata={},
        )

        meta = _record_to_metadata(record)
        assert "pipecat_version_pin" not in meta

        reconstructed = _metadata_to_record_fields("test-002", "test content", meta)
        assert "pipecat_version_pin" not in reconstructed.metadata
