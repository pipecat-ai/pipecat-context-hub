"""Unit tests for smoke-test scaffolding: fixture refresh, clone argv, symlink safety.

Covers three narrow behaviours that are hard to exercise end-to-end without
network:

* ``tests.smoke.refresh_fixtures._rebuild_fixture`` — root-layout branch must
  copy every top-level example dir (pipecat-examples style) and skip
  packaged-project dirs (``src``/``tests``/``docs``/…). Regression guard for
  the Codex P2 finding where the old implementation wiped the fixture.
* ``_clone_repo`` / ``_shallow_clone`` — SHA refs use init+fetch+checkout;
  named refs use ``git clone --branch``. Mocks ``subprocess.run`` and asserts
  on the captured argv sequences.
* Symlink handling — ``_copy_filtered`` and ``TaxonomyBuilder`` must refuse
  to follow symlinks inside untrusted upstream clones.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from unittest.mock import MagicMock

import pytest

from pipecat_context_hub.services.ingest import taxonomy
from pipecat_context_hub.services.ingest.github_ingest import (
    _example_code_files,
    _find_example_dirs,
)
from pipecat_context_hub.services.ingest.taxonomy import TaxonomyBuilder
from tests.smoke import invariants

# ``tests/`` is not a package on sys.path outside pytest, but pytest's rootdir
# handling makes ``tests.smoke`` importable here.
from tests.smoke import refresh_fixtures  # noqa: E402

# The drift script lives under ``scripts/`` and is not a package; add the repo
# root to sys.path so ``scripts.check_pipecat_drift`` resolves.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import check_pipecat_drift  # noqa: E402


# ---------------------------------------------------------------------------
# _rebuild_fixture: root-layout branch
# ---------------------------------------------------------------------------


def _make_root_layout_clone(root: Path) -> None:
    """Build a synthetic ``pipecat-examples``-style clone tree."""
    (root / "pyproject.toml").write_text('[project]\nname = "pipecat-examples"\n')
    (root / "README.md").write_text("# pipecat-examples\n")
    for example in ("simple-chatbot", "storytelling", "voice-bot"):
        ex_dir = root / example
        ex_dir.mkdir()
        (ex_dir / "README.md").write_text(f"# {example}\n")
        (ex_dir / "bot.py").write_text("# synthetic\n")
    # Packaged-project dirs that must be skipped.
    for skip in ("src", "tests", "docs", "scripts", "dashboard"):
        (root / skip).mkdir()
        (root / skip / "placeholder.py").write_text("# should not be vendored\n")
    (root / ".github").mkdir()
    (root / ".github" / "workflow.yml").write_text("---\n")


def test_rebuild_fixture_root_layout_preserves_top_level_examples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_root = tmp_path / "clone"
    clone_root.mkdir()
    _make_root_layout_clone(clone_root)

    fixtures_root = tmp_path / "fixtures"
    monkeypatch.setattr(refresh_fixtures, "_FIXTURES_ROOT", fixtures_root)

    refresh_fixtures._rebuild_fixture("pipecat-ai/pipecat-examples", "pipecat-examples", clone_root)

    fixture_dir = fixtures_root / "pipecat-examples"
    assert (fixture_dir / "pyproject.toml").is_file()
    assert (fixture_dir / "README.md").is_file()
    for example in ("simple-chatbot", "storytelling", "voice-bot"):
        assert (fixture_dir / example / "bot.py").is_file(), (
            f"root-layout refresh dropped example {example!r}"
        )
        assert (fixture_dir / example / "README.md").is_file()
    # Packaged-project dirs must be excluded.
    for skip in ("src", "tests", "docs", "scripts", "dashboard", ".github"):
        assert not (fixture_dir / skip).exists(), (
            f"root-layout refresh vendored forbidden dir {skip!r}"
        )


def test_rebuild_fixture_topic_layout_uses_examples_subtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_root = tmp_path / "clone"
    (clone_root / "examples" / "voice" / "cartesia").mkdir(parents=True)
    (clone_root / "examples" / "voice" / "cartesia" / "bot.py").write_text("# code\n")
    (clone_root / "pyproject.toml").write_text("[project]\nname = 'pipecat'\n")
    # A stray non-examples tree that must be ignored in topic layout.
    (clone_root / "src").mkdir()
    (clone_root / "src" / "mod.py").write_text("# source\n")

    fixtures_root = tmp_path / "fixtures"
    monkeypatch.setattr(refresh_fixtures, "_FIXTURES_ROOT", fixtures_root)

    refresh_fixtures._rebuild_fixture("pipecat-ai/pipecat", "pipecat", clone_root)

    fixture_dir = fixtures_root / "pipecat"
    assert (fixture_dir / "examples" / "voice" / "cartesia" / "bot.py").is_file()
    assert (fixture_dir / "pyproject.toml").is_file()
    # Topic-layout branch must not walk past ``examples/`` into ``src/``.
    assert not (fixture_dir / "src").exists()


# ---------------------------------------------------------------------------
# Clone argv: SHA ref vs named ref
# ---------------------------------------------------------------------------


class _FakeCompleted:
    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


def _capture_subprocess(monkeypatch: pytest.MonkeyPatch, module_path: str) -> list[list[str]]:
    """Replace ``<module_path>.subprocess.run`` with a recorder. Returns the call log."""
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], *args: object, **kwargs: object) -> _FakeCompleted:
        calls.append(list(cmd))
        return _FakeCompleted()

    monkeypatch.setattr(f"{module_path}.subprocess.run", _fake_run)
    return calls


def test_clone_repo_named_ref_uses_clone_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_subprocess(monkeypatch, "scripts.check_pipecat_drift")
    dest = tmp_path / "clone"
    check_pipecat_drift._clone_repo("pipecat-ai/pipecat", "main", dest)
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[:5] == ["git", "clone", "--depth", "1", "--branch"]
    assert cmd[5] == "main"
    assert cmd[6] == "--"
    assert cmd[7] == "https://github.com/pipecat-ai/pipecat.git"
    assert cmd[8] == str(dest)


def test_clone_repo_sha_ref_uses_init_fetch_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_subprocess(monkeypatch, "scripts.check_pipecat_drift")
    dest = tmp_path / "clone"
    sha = "ef7fa07bf7ce2c18d368a070c095e15ff1a92292"
    check_pipecat_drift._clone_repo("pipecat-ai/pipecat", sha, dest)

    # init, remote add, fetch --depth 1 <sha>, checkout FETCH_HEAD
    assert len(calls) == 4
    assert calls[0][:3] == ["git", "init", "--quiet"]
    assert calls[0][-1] == str(dest)
    assert calls[1][:5] == ["git", "-C", str(dest), "remote", "add"]
    assert calls[1][5:] == [
        "origin",
        "--",
        "https://github.com/pipecat-ai/pipecat.git",
    ]
    assert calls[2][:6] == ["git", "-C", str(dest), "fetch", "--depth", "1"]
    assert calls[2][-2:] == ["origin", sha]
    assert calls[3][:3] == ["git", "-C", str(dest)]
    assert calls[3][3:] == ["checkout", "--quiet", "FETCH_HEAD"]


def test_clone_repo_rejects_ref_starting_with_dash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_subprocess(monkeypatch, "scripts.check_pipecat_drift")
    with pytest.raises(ValueError, match="Invalid git ref"):
        check_pipecat_drift._clone_repo(
            "pipecat-ai/pipecat", "--upload-pack=whoops", tmp_path / "c"
        )
    assert calls == []


def test_clone_repo_rejects_malformed_slug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_subprocess(monkeypatch, "scripts.check_pipecat_drift")
    with pytest.raises(ValueError, match="Invalid repo slug"):
        check_pipecat_drift._clone_repo("not-a-valid-slug", "main", tmp_path / "c")
    assert calls == []


def test_shallow_clone_sha_branches_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], cwd: Path | None = None, timeout: int | None = None) -> str:
        calls.append(list(cmd))
        if cmd[:2] == ["git", "rev-parse"]:
            return "deadbeef" * 5
        return ""

    monkeypatch.setattr(refresh_fixtures, "_run", _fake_run)
    dest = tmp_path / "clone"
    sha = "ef7fa07bf7ce2c18d368a070c095e15ff1a92292"
    result = refresh_fixtures._shallow_clone("pipecat-ai/pipecat", dest, ref=sha)

    assert result == "deadbeef" * 5
    # init, remote add, fetch, checkout, rev-parse HEAD → 5 calls.
    assert len(calls) == 5
    assert calls[0][:3] == ["git", "init", "--quiet"]
    assert calls[2][:6] == ["git", "-C", str(dest), "fetch", "--depth", "1"]
    assert calls[2][-1] == sha
    assert calls[3][3:] == ["checkout", "--quiet", "FETCH_HEAD"]
    assert calls[4][:3] == ["git", "rev-parse", "HEAD"]


# ---------------------------------------------------------------------------
# Symlink handling
# ---------------------------------------------------------------------------


pytestmark_symlinks = pytest.mark.skipif(
    os.name == "nt", reason="symlink creation requires elevated privileges on Windows"
)


@pytestmark_symlinks
def test_copy_filtered_refuses_symlinks(tmp_path: Path) -> None:
    src = tmp_path / "clone"
    src.mkdir()
    # A legitimate file that should be copied.
    (src / "bot.py").write_text("# real\n")
    # An attacker-placed symlink pointing outside the clone.
    outside = tmp_path / "secrets.txt"
    outside.write_text("super-secret\n")
    (src / "leak.py").symlink_to(outside)
    # A symlinked directory, also must not be followed.
    outside_dir = tmp_path / "elsewhere"
    outside_dir.mkdir()
    (outside_dir / "other.py").write_text("# other\n")
    (src / "sub").symlink_to(outside_dir, target_is_directory=True)

    dst = tmp_path / "vendored"
    refresh_fixtures._copy_filtered(src, dst)

    assert (dst / "bot.py").is_file()
    assert not (dst / "leak.py").exists(), "symlinked file was followed"
    assert not (dst / "sub").exists(), "symlinked directory was followed"


# The files of "kit" beside an example, and the placeholders in the snapshot.
@pytest.mark.parametrize(
    ("paths", "placeholders"),
    [
        *(
            ([f"{part}/index.html", "bot/main.py", "web/app.ts"], [f"{part}/.gitkeep"])
            for part in ("client", "server", "frontend", "backend")
        ),
        (["client/public/img/a.png", "bot/main.py"], ["client/public/img/.gitkeep"]),
        (["client/a.png", "client/src/app.ts", "bot/main.py"], []),
        (["client/a.png", "client/README.md", "bot/main.py"], []),
        (["client/a.png", "client/src/", "bot/main.py"], ["client/src/.gitkeep"]),
        (["client/", "bot/main.py"], ["client/.gitkeep"]),
        (["client/dist/index.html", "bot/main.py"], ["client/.gitkeep"]),
        (["client/build/app.js", "client/a.ts", "bot/main.py"], []),
        (["client", "bot/main.py"], []),
        (["images/a.png", "one/bot.py", "two/bot.py"], ["images/.gitkeep"]),
    ],
)
def test_a_snapshot_has_the_examples_of_its_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paths: list[str], placeholders: list[str]
) -> None:
    """Discovery decides by the name of ``client``, and a snapshot has no HTML or images."""
    clone = tmp_path / "clone"
    _write_bot(clone, "solo/bot.py")
    for path in paths:
        if path.endswith("/"):
            (clone / "kit" / path).mkdir(parents=True)
        else:
            _write_bot(clone, f"kit/{path}")
    monkeypatch.setattr(refresh_fixtures, "_FIXTURES_ROOT", tmp_path / "fixtures")
    refresh_fixtures._rebuild_fixture("o/r", "snapshot", clone)
    snapshot = tmp_path / "fixtures" / "snapshot"

    def examples(root: Path) -> dict[str, list[str]]:
        found = _find_example_dirs(root)
        return {
            d.relative_to(root).as_posix(): [
                f.relative_to(root).as_posix() for f in _example_code_files(d, root, found)
            ]
            for d in found
        }

    assert examples(snapshot) == examples(clone)
    kept = sorted(p.relative_to(snapshot / "kit").as_posix() for p in snapshot.rglob(".gitkeep"))
    assert kept == placeholders


class _IgnoringCase(type(Path())):  # type: ignore[misc]
    """The root of a clone on macOS or Windows: a lookup finds a name in another case too."""

    def __truediv__(self, name: str) -> Path:
        for entry in os.listdir(self):
            if entry.lower() == name.lower():
                return Path(str(self), entry)
        return Path(str(self), name)


# The files of a clone, and those of its snapshot.
@pytest.mark.parametrize(
    ("paths", "copied"),
    [
        (["examples/bot.py", "solo/bot.py"], ["examples/bot.py"]),
        (["Examples/bot.py", "solo/bot.py"], ["Examples/bot.py", "solo/bot.py"]),
        (["EXAMPLES/a/bot.py", "solo/bot.py"], ["EXAMPLES/a/bot.py", "solo/bot.py"]),
        (["examples", "solo/bot.py"], ["solo/bot.py"]),
        (["solo/bot.py"], ["solo/bot.py"]),
        (
            ["pyproject.toml", "README.md", "solo/a.py"],
            ["README.md", "pyproject.toml", "solo/a.py"],
        ),
        (["PyProject.toml", "Readme.md", "solo/a.py"], ["solo/a.py"]),
    ],
)
def test_a_snapshot_has_the_names_of_its_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paths: list[str], copied: list[str]
) -> None:
    """``Examples/`` was copied as ``examples/``, and the folders beside it were not."""
    for path in paths:
        _write_bot(tmp_path / "clone", path)
    monkeypatch.setattr(refresh_fixtures, "_FIXTURES_ROOT", tmp_path / "fixtures")
    refresh_fixtures._rebuild_fixture("o/r", "snapshot", _IgnoringCase(tmp_path / "clone"))

    snapshot = tmp_path / "fixtures" / "snapshot"
    found = [p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file()]
    assert sorted(found) == copied


@pytestmark_symlinks
def test_a_linked_examples_folder_is_not_the_layout_of_a_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery reads the top-level folders then. The snapshot was empty."""
    _write_bot(tmp_path / "clone", "solo/bot.py")
    (tmp_path / "outside").mkdir()
    (tmp_path / "clone/examples").symlink_to(tmp_path / "outside", target_is_directory=True)
    monkeypatch.setattr(refresh_fixtures, "_FIXTURES_ROOT", tmp_path / "fixtures")
    refresh_fixtures._rebuild_fixture("o/r", "snapshot", tmp_path / "clone")

    assert [p.name for p in (tmp_path / "fixtures/snapshot").iterdir()] == ["solo"]


@pytestmark_symlinks
def test_a_folder_with_only_links_is_kept_without_them(tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/a.py").write_text("x = 1\n")
    (tmp_path / "clone/client").mkdir(parents=True)
    (tmp_path / "clone/client/linked").symlink_to(tmp_path / "outside", target_is_directory=True)
    (tmp_path / "clone/client/a.py").symlink_to(tmp_path / "outside/a.py")

    refresh_fixtures._copy_filtered(tmp_path / "clone", tmp_path / "snapshot")
    found = [p.relative_to(tmp_path / "snapshot") for p in (tmp_path / "snapshot").rglob("*")]
    assert sorted(p.as_posix() for p in found) == ["client", "client/.gitkeep"]


@pytestmark_symlinks
def test_the_taxonomy_skips_symlinked_example_dirs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    examples = repo / "examples"
    (examples / "voice" / "real-example").mkdir(parents=True)
    (examples / "voice" / "real-example" / "bot.py").write_text("# real\n")

    # A symlinked topic pointing outside the repo — must never produce an entry.
    outside = tmp_path / "attacker-tree" / "malicious"
    outside.mkdir(parents=True)
    (outside / "evil.py").write_text("# evil\n")
    (examples / "hijacked").symlink_to(outside.parent, target_is_directory=True)

    builder = TaxonomyBuilder()
    entries = builder.build_from_directory(repo, repo="pipecat-ai/pipecat", commit_sha="SYNTHETIC")

    paths = {entry.path for entry in entries}
    assert "examples/voice/real-example" in paths
    assert not any("hijacked" in p for p in paths), (
        f"symlinked topic produced a taxonomy entry: {sorted(paths)!r}"
    )


@pytestmark_symlinks
def test_discovery_yields_code_files_does_not_count_a_symlink(tmp_path: Path) -> None:
    # The ingesters refuse a symlinked file, so the invariant must not count one
    # as ingestible code or it would pass on a dir a refresh indexes nothing from.
    outside = tmp_path / "outside.py"
    outside.write_text("# outside\n")
    example = tmp_path / "repo" / "examples" / "voice" / "one"
    example.mkdir(parents=True)
    (example / "linked.py").symlink_to(outside)
    with pytest.raises(AssertionError, match="has source code to index"):
        invariants.assert_discovery_yields_code_files(tmp_path / "repo")

    (example / "bot.py").write_text("# real\n")
    invariants.assert_discovery_yields_code_files(tmp_path / "repo")


# ---------------------------------------------------------------------------
# Timeout / error propagation in drift script
# ---------------------------------------------------------------------------


def test_check_repo_reports_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git clone", timeout=300)

    monkeypatch.setattr("scripts.check_pipecat_drift.subprocess.run", _boom)
    result = check_pipecat_drift._check_repo("pipecat-ai/pipecat", "main", dry_run=False)
    assert not result.ok
    (name, passed, message) = result.checks[0]
    assert name == "git_clone"
    assert not passed
    assert message is not None and "timed out" in message


def test_no_example_dir_missed_leaves_out_what_ingest_never_reads(tmp_path: Path) -> None:
    """Else the drift check opens an issue for a folder that is left out on purpose."""
    for path in ("bot/bot.py", "ui/src/a.stories.ts", "data/src/large.js", "group/one/bot.py"):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text("x = 1\n")
    (tmp_path / "data/src/large.js").write_text("x" * 512_001)
    (tmp_path / "group/.claude").mkdir()
    (tmp_path / "group/.claude/hook.py").write_text("x = 1\n")

    invariants.assert_no_example_dir_missed(tmp_path)


def test_no_example_dir_missed_reports_a_folder_that_discovery_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for path in ("bot/bot.py", "group/one/bot.py", "group/two/bot.py"):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text("x = 1\n")
    monkeypatch.setattr(
        invariants, "_find_example_dirs", lambda root: [root / "bot", root / "group/one"]
    )

    with pytest.raises(AssertionError, match="group/two/bot.py"):
        invariants.assert_no_example_dir_missed(tmp_path)


# For each layout: its other files, the source files that an example must have, and those that
# are left out. Each path is tried alone beside the other files.
_COVERAGE: dict[str, tuple[list[str], list[str], list[str]]] = {
    "examples folder": (
        ["examples/voice/one/bot.py", "examples/solo/bot.py"],
        ["examples/bot.py", "examples/.eslintrc.js"]
        + ["examples/solo/sub/a.py", "examples/solo/.hidden/a.py", "examples/solo/tests/a.py"]
        + ["examples/docs/a.py", "examples/src/pkg/a.py", "examples/tests/one/a.py"]
        + ["examples/.tutorials/bot.py", "examples/.tutorials/two/bot.py"]
        + ["examples/voice/two/bot.py", "examples/voice/.two/bot.py", "examples/voice/docs/a.py"]
        + ["examples/voice/one/.hidden/a.py", "examples/voice/one/config/a.py"],
        ["main.py", "other/bot.py", "src/pkg/a.py", ".claude/h.py", "tests/t.py"]
        + ["examples/venv/v.py", "examples/voice/venv/v.py", "examples/voice/one/venv/v.py"]
        + ["examples/solo/venv/v.py", "examples/.tutorials/venv/v.py"]
        + [".git/a.py", "examples/.git/a.py", "examples/voice/.git/a.py"]
        + ["examples/voice/one/.git/a.py", "examples/solo/.git/a.py"],
    ),
    "examples folder without code": (
        ["examples/README.md"],
        ["examples/one/bot.py"],
        ["main.py", "solo/bot.py", "src/pkg/a.py"],
    ),
    "root-level folders": (
        ["solo/bot.py", "group/one/bot.py"],
        ["main.py", ".eslintrc.js"]
        + ["solo/sub/a.py", "solo/.hidden/a.py", "solo/tests/a.py", "solo/src/.hidden/a.py"]
        + ["group/two/bot.py", "group/two/sub/a.py", "group/bot.py", "group/.eslintrc.js"]
        + ["group/docs/a.py", "group/one/docs/a.py", "group/one/.hidden/a.py"]
        + ["other/.hidden/a.py", "other/server/bot.py", "examples.d/one/a.py"],
        ["group/.hidden/a.py", "group/.hidden/sub/a.py"]
        + [".claude/h.py", ".claude/sub/h.py", "src/pkg/a.py", "lib/a.py", "tests/t.py"]
        + ["docs/conf.py", ".github/a.py", "config/a.py"]
        + ["venv/v.py", "solo/venv/v.py", "solo/sub/venv/v.py"]
        + ["group/venv/v.py", "group/one/venv/v.py"]
        + [".git/a.py", "solo/.git/a.py", "group/.git/a.py", "group/one/.git/a.py"],
    ),
    "root-level project in parts": (
        ["solo/bot.py", "kit/client/index.html", "kit/server/bot.py"],
        ["kit/.hidden/a.py", "kit/docs/a.py", "kit/web/a.ts", "kit/server/.hidden/a.py"],
        ["kit/venv/v.py", "kit/server/venv/v.py", "kit/.git/a.py"],
    ),
    "root-level folder with only config": (
        ["kit/pyproject.toml"],
        ["main.py", "kit/sub/a.py", "kit/.hidden/a.py", "group/one/bot.py"],
        ["src/pkg/a.py", ".claude/h.py", "tests/t.py"],
    ),
    "only the root": (
        ["src/other.py", "tests/conftest.py", ".claude/other.py"],
        ["main.py", ".eslintrc.js"]
        + ["src/pkg/a.py", "src/docs/conf.py", "src/.hidden/a.py", "lib/a.py"]
        + [".claude/h.py", ".claude/sub/h.py", "group/one/bot.py", "group/.hidden/a.py"],
        ["tests/t.py", "tests/unit/t.py", "docs/conf.py", ".github/a.py", "config/a.py"]
        + ["venv/v.py", "src/venv/v.py", "group/one/venv/v.py"]
        + [".git/refs/heads/a.py", "src/.git/a.py", "src/sub/.git/refs/heads/a.py"],
    ),
}


@pytest.mark.parametrize(
    ("layout", "path", "is_wanted"),
    [
        (layout, path, is_wanted)
        for layout, (_, wanted, left_out) in _COVERAGE.items()
        for paths, is_wanted in ((wanted, True), (left_out, False))
        for path in paths
    ],
)
def test_no_example_dir_missed_in_every_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str, path: str, is_wanted: bool
) -> None:
    for name in [*_COVERAGE[layout][0], path]:
        _write_bot(tmp_path, name)
    discovered = _find_example_dirs(tmp_path)
    indexed = {f for d in discovered for f in _example_code_files(d, tmp_path, discovered)}
    assert (tmp_path / path in indexed) is is_wanted
    invariants.assert_no_example_dir_missed(tmp_path)

    monkeypatch.setattr(
        invariants,
        "_example_code_files",
        lambda *args: [f for f in _example_code_files(*args) if f != tmp_path / path],
    )
    if is_wanted:
        with pytest.raises(AssertionError, match=re.escape(f"has: ['{path}']")):
            invariants.assert_no_example_dir_missed(tmp_path)
    else:
        invariants.assert_no_example_dir_missed(tmp_path)


@pytest.mark.parametrize(
    ("paths", "discovered", "missed"),
    [
        (
            ["examples/voice/one/bot.py", "examples/.tutorials/two/bot.py"],
            ["examples/voice/one"],
            ["examples/.tutorials/two/bot.py"],
        ),
        (["src/pkg/bot.py", "group/one/bot.py"], ["group/one"], ["src/pkg/bot.py"]),
        (["src/pkg/bot.py"], [], ["src/pkg/bot.py"]),
        (
            ["solo/bot.py", "group/one/bot.py", "group/.eslintrc.js"],
            ["solo", "group/one"],
            ["group/.eslintrc.js"],
        ),
    ],
)
def test_no_example_dir_missed_does_not_take_the_layout_from_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paths: list[str],
    discovered: list[str],
    missed: list[str],
) -> None:
    for path in paths:
        _write_bot(tmp_path, path)
    invariants.assert_no_example_dir_missed(tmp_path)

    monkeypatch.setattr(invariants, "_find_example_dirs", lambda r: [r / d for d in discovered])
    with pytest.raises(AssertionError, match=re.escape(f"has: {missed!r}")):
        invariants.assert_no_example_dir_missed(tmp_path)


class _WindowsClone(PureWindowsPath):
    """The root of a clone whose folders differ only in case."""

    FILES = ("solo/bot.py", "Kit/one/bot.py", "kit/one/bot.py", "kit/.hidden/h.py")

    def iterdir(self) -> list[PureWindowsPath]:
        return [self / "Kit", self / "kit", self / "solo"]

    def rglob(self, pattern: str) -> list[PureWindowsPath]:
        return [self / name for name in self.FILES]


@pytest.mark.parametrize(
    ("examples", "missed"),
    [
        (["solo", "Kit/one", "kit/one"], []),
        (["solo", "Kit/one"], ["kit/.hidden/h.py", "kit/one/bot.py"]),
        (["solo", "kit/one"], ["Kit/one/bot.py"]),
    ],
)
def test_no_example_dir_missed_tells_kit_from_Kit_on_windows(
    monkeypatch: pytest.MonkeyPatch, examples: list[str], missed: list[str]
) -> None:
    root = _WindowsClone("C:/clone")
    monkeypatch.setattr(invariants, "is_plain_dir", lambda path: True)
    monkeypatch.setattr(invariants, "_is_code_file", lambda path: True)
    monkeypatch.setattr(invariants, "_find_example_dirs", lambda _: [root / e for e in examples])
    monkeypatch.setattr(invariants, "_example_code_files", lambda d, *_: [d / "bot.py"])

    if missed:
        with pytest.raises(AssertionError, match=re.escape(f"has: {missed!r}")):
            invariants.assert_no_example_dir_missed(root)  # type: ignore[arg-type]
    else:
        invariants.assert_no_example_dir_missed(root)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("path", "is_indexed"),
    [
        ("tests/unit/test_bot.py", False),
        ("docs/conf.py", False),
        ("src/venv/v.py", False),
        ("src/package-lock.json", False),
        ("src/pkg/bot.py", True),
        ("main.py", True),
        ("kit/bot.py", True),
        ("examples/voice/one/venv/v.py", False),
        ("examples/voice/one/bot.py", True),
    ],
)
def test_discovery_yields_code_files_counts_what_is_indexed(
    tmp_path: Path, path: str, is_indexed: bool
) -> None:
    """The one code file of the repo is at *path*. Discovery returns a folder in any case."""
    _write_bot(tmp_path, path)
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src/README.md").write_text("# Bots\n")

    if is_indexed:
        invariants.assert_discovery_yields_code_files(tmp_path)
    else:
        with pytest.raises(AssertionError, match="has source code to index"):
            invariants.assert_discovery_yields_code_files(tmp_path)


@pytest.mark.parametrize("config", ["compose.yaml", "package.json", "pyproject.toml", "a.yml"])
@pytest.mark.parametrize("folder", ["examples", "examples/voice", "examples/voice/one", "kit", "."])
def test_config_alone_is_no_source_code(tmp_path: Path, folder: str, config: str) -> None:
    """All source code of the examples is gone. No other invariant fails then."""
    _write_bot(tmp_path, f"{folder}/{config}", "{}")
    checks: list[Callable[[], None]] = [
        lambda: invariants.assert_no_example_dir_missed(tmp_path),
        lambda: invariants.assert_every_discovered_dir_has_taxonomy_entry(
            tmp_path, TaxonomyBuilder()
        ),
        lambda: invariants.assert_no_junk_entries(tmp_path, TaxonomyBuilder()),
        lambda: check_pipecat_drift._check_capability_tags(tmp_path),
    ]
    for check in checks:
        check()
    with pytest.raises(AssertionError, match="has source code to index"):
        invariants.assert_discovery_yields_code_files(tmp_path)

    _write_bot(tmp_path, f"{folder}/app.ts")
    invariants.assert_discovery_yields_code_files(tmp_path)


def _write_bot(root: Path, path: str, code: str = "import openai\n") -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(code)


@pytest.mark.parametrize("path", ["chatbot/server/bot.py", "src/pkg/bot.py", "kit/bot.py"])
def test_capability_tags_of_every_layout(tmp_path: Path, path: str) -> None:
    """The first two repos are one example, their root."""
    _write_bot(tmp_path, path)
    check_pipecat_drift._check_capability_tags(tmp_path)


@pytest.mark.parametrize("path", ["kit/bot.py", "examples/voice/bot.py"])
def test_capability_tags_fail_if_the_builder_returns_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _write_bot(tmp_path, path)
    monkeypatch.setattr(TaxonomyBuilder, "build_from_directory", lambda *args, **kwargs: [])
    with pytest.raises(AssertionError, match="no accumulated entries"):
        check_pipecat_drift._check_capability_tags(tmp_path)


def test_capability_tags_fail_for_a_repo_root_without_tags(tmp_path: Path) -> None:
    _write_bot(tmp_path, "src/pkg/bot.py", "x = 1\n")
    with pytest.raises(AssertionError, match="empty capability_tags"):
        check_pipecat_drift._check_capability_tags(tmp_path)


@pytest.mark.parametrize("name", ["launcher.py", "pyproject.toml"])
def test_capability_tags_of_the_root_beside_examples(tmp_path: Path, name: str) -> None:
    """Ingest indexes its files too, so a program there needs tags, and config does not."""
    _write_bot(tmp_path, "solo/bot.py")
    _write_bot(tmp_path, name, "x = 1\n")
    if name == "launcher.py":
        with pytest.raises(AssertionError, match=r"empty capability_tags: .'\.'."):
            check_pipecat_drift._check_capability_tags(tmp_path)
    else:
        check_pipecat_drift._check_capability_tags(tmp_path)


@pytest.mark.parametrize("lost", [".", "solo"])
def test_an_entry_that_the_builder_lost_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    _write_bot(tmp_path, "solo/bot.py")
    _write_bot(tmp_path, "main.py")
    invariants.assert_every_discovered_dir_has_taxonomy_entry(tmp_path, TaxonomyBuilder())

    build = TaxonomyBuilder.build_from_directory
    monkeypatch.setattr(
        TaxonomyBuilder,
        "build_from_directory",
        lambda *args, **kwargs: [e for e in build(*args, **kwargs) if e.path != lost],
    )
    with pytest.raises(AssertionError, match=f"missing=.'{lost}'."):
        invariants.assert_every_discovered_dir_has_taxonomy_entry(tmp_path, TaxonomyBuilder())


# An example in every layout, beside one that has tags.
@pytest.mark.parametrize(
    "folder",
    ["group/two", "kit", "examples/voice-x/two", "examples/foundational/two"],
)
@pytest.mark.parametrize(
    ("name", "needs_tags"),
    [("config.yaml", False), ("package.json", False), ("bot.py", True), ("app.ts", True)],
)
def test_only_an_example_with_source_code_needs_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, name: str, needs_tags: bool
) -> None:
    _write_bot(tmp_path, "examples/solo/bot.py" if "examples" in folder else "solo/bot.py")
    if folder == "group/two":
        _write_bot(tmp_path, "group/one/bot.py")
    _write_bot(tmp_path, f"{folder}/{name}", "{}")
    # Stubbed out: every topic is a tag, so no example under ``examples/`` would be without one.
    monkeypatch.setattr(taxonomy, "_infer_tags_from_topic", lambda topic: [])

    if needs_tags:
        with pytest.raises(AssertionError, match=f"empty capability_tags: .'{folder}'."):
            check_pipecat_drift._check_capability_tags(tmp_path)
    else:
        check_pipecat_drift._check_capability_tags(tmp_path)


def test_a_flat_foundational_file_needs_tags(tmp_path: Path) -> None:
    _write_bot(tmp_path, "examples/foundational/01-x.py", "x = 1\n")
    with pytest.raises(AssertionError, match="examples/foundational/01-x.py"):
        check_pipecat_drift._check_capability_tags(tmp_path)


def test_entries_are_looked_up_by_posix_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """``str`` of a Windows path has backslashes, and no entry does."""
    root = PureWindowsPath("C:/clone")
    monkeypatch.setattr(
        invariants, "_find_example_dirs", lambda _: [root / "twilio-chatbot" / "inbound"]
    )
    builder = MagicMock()
    builder.build_from_directory.return_value = [MagicMock(path="twilio-chatbot/inbound")]

    invariants.assert_every_discovered_dir_has_taxonomy_entry(root, builder)  # type: ignore[arg-type]
