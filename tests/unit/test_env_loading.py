"""Unit tests for shared/env_loading.py — cwd .env + global config.toml loading.

Covers dev plan Phase 1 (docs/dev_plans/20260807-feature-global-config-toml.md):
precedence (real env > cwd .env > config.toml > defaults), malformed/unreadable
config.toml handling, array coercion, the invocation-scoped skip-list, the
PIPECAT_HUB_DATA_DIR collision guard, the "Loaded N key(s)" log line, and the
rewritten `_isolate_env_vars` autouse fixture in tests/conftest.py.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from pipecat_context_hub.shared import env_keys, env_loading, paths
from pipecat_context_hub.shared.config import HubConfig, StorageConfig
from pipecat_context_hub.shared.config_writer import update_extra_repos
from pipecat_context_hub.shared.env_loading import (
    _INVOCATION_SCOPED_KEYS,
    PRUNE_ENV_VAR,
    config_collides_with_dir,
    load_cwd_dotenv,
    load_global_config,
    resolve_global_config_path,
)
from pipecat_context_hub.shared.paths import is_inside, redact_home
from tests.unit._config_trust_cases import TRUST_REFUSAL_CASES


def _use_config_file(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Point the loader's lookup path at `path` (the test-hermeticity seam)."""
    monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(path))


def _toml_str(value: object) -> str:
    """Escape a value for embedding in a TOML basic (double-quoted) string.

    Needed anywhere a `Path` is interpolated into hand-written config.toml
    content in these tests: on Windows, path separators are backslashes,
    which TOML's basic-string grammar treats as escape-sequence introducers
    (e.g. `\\U...` as an 8-hex-digit unicode escape) — writing a raw
    WindowsPath into an f-string TOML value produces invalid TOML that
    `tomllib` fails to parse.
    """
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


class _WindowsEnviron(dict[str, str]):
    """``os.environ`` as on Windows, where names are stored in upper case."""

    def __getitem__(self, key: str) -> str:
        return super().__getitem__(key.upper())

    def __setitem__(self, key: str, value: str) -> None:
        super().__setitem__(key.upper(), value)

    def __contains__(self, key: object) -> bool:
        return super().__contains__(str(key).upper())

    def get(self, key: str, default: Any = None) -> Any:
        return super().get(key.upper(), default)


class TestKeyCase:
    """A key is compared in the form in which the environment stores it."""

    _URL, _FILE = env_keys.DATABASE_URL_ENV, "PIPECAT_HUB_CONFIG_FILE"

    @pytest.fixture(params=[True, False], ids=["windows", "posix"])
    def windows(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
        keep = {k: v for k, v in os.environ.items() if not k.upper().startswith("PIPECAT_HUB_")}
        environ: dict[str, str] = _WindowsEnviron() if request.param else {}
        for key, value in keep.items():
            environ[key] = value
        monkeypatch.setattr(os, "environ", environ)
        monkeypatch.setattr(env_loading, "_ENV_IGNORES_CASE", request.param)
        return bool(request.param)

    @staticmethod
    def _spell(key: str, spelling: str) -> str:
        rest = key.removeprefix("PIPECAT_HUB_")
        return {
            "upper": key,
            "lower name": "PIPECAT_HUB_" + rest.lower(),
            "mixed name": "PIPECAT_HUB_" + rest.title(),
            "all lower": key.lower(),
        }[spelling]

    @pytest.fixture
    def config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "own.toml"
        monkeypatch.setattr(env_loading, "DEFAULT_CONFIG_PATH", path)
        monkeypatch.chdir(tmp_path)
        return path

    @pytest.mark.parametrize("spelling", ["upper", "lower name", "mixed name", "all lower"])
    @pytest.mark.parametrize("place", [".env", "config file that .env names"])
    def test_no_spelling_lets_a_project_set_the_database(
        self, windows: bool, config: Path, spelling: str, place: str
    ) -> None:
        theirs = config.with_name("theirs.toml")
        theirs.write_text(f'{self._spell(self._URL, spelling)} = "postgresql://theirs/db"\n')
        theirs.chmod(0o600)
        line = (
            f"{self._spell(self._URL, spelling)}=postgresql://theirs/db"
            if place == ".env"
            else f"{self._spell(self._FILE, spelling)}={theirs}"
        )
        config.with_name(".env").write_text(line + "\n")

        provenance = env_loading.load_env_layers()

        assert self._URL not in os.environ
        assert StorageConfig().database_url is None
        assert self._URL not in provenance
        if place != ".env" and (windows or spelling == "upper"):
            assert provenance[self._FILE] == ".env"  # under the name the code looks up

    @pytest.mark.parametrize("spelling", ["upper", "lower name", "mixed name", "all lower"])
    @pytest.mark.parametrize("key", sorted(env_loading._INVOCATION_SCOPED_KEYS))
    def test_no_spelling_lets_config_toml_set_an_invocation_key(
        self, windows: bool, config: Path, spelling: str, key: str
    ) -> None:
        config.write_text(f'{self._spell(key, spelling)} = "1"\n')
        config.chmod(0o600)
        env_loading.load_env_layers()
        assert key not in os.environ

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("spelling", ["lower name", "mixed name", "all lower"])
    def test_the_writer_finds_the_key_that_the_loader_reads(
        self,
        windows: bool,
        config: Path,
        spelling: str,
        reverse: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An edit changes the list in use, under the file's own spelling of its key. With
        two spellings in one file, both use the first one on Windows."""
        repos = env_keys.EXTRA_REPOS_ENV
        lines = {repos: "a/usual", self._spell(repos, spelling): "a/other"}
        for names in ([self._spell(repos, spelling)], sorted(lines, reverse=reverse)):
            config.write_text("".join(f'{name} = ["{lines[name]}"]  # mine\n' for name in names))
            config.chmod(0o600)
            used = names[0] if windows else repos
            os.environ.pop(repos, None)
            caplog.clear()

            result = update_extra_repos(add=["b/new"])

            before = [lines[used]] if used in names else []
            assert (result.before, result.after) == (before, [*before, "b/new"])
            written = tomllib.loads(config.read_text())
            assert written == {name: [lines[name]] for name in names} | {used: result.after}
            env_loading.load_env_layers()
            assert os.environ[repos] == ",".join(result.after)
            assert ("in another spelling" in caplog.text) is (windows and len(names) == 2)
            if windows and len(names) == 2:
                assert repr(names[1]) in caplog.text
            for name in names if not windows else []:
                os.environ.pop(name, None)

    @pytest.mark.parametrize("source", [".env", "config.toml"])
    def test_other_keys_follow_the_platform(self, windows: bool, config: Path, source: str) -> None:
        """On Windows any case works. Elsewhere it is another variable, as before."""
        key, spelled = "PIPECAT_HUB_STALE_AFTER_DAYS", "PIPECAT_HUB_stale_after_days"
        if source == ".env":
            config.with_name(".env").write_text(f"{spelled}=9\n")
        else:
            config.write_text(f"{spelled} = 9\n")
            config.chmod(0o600)
        stored = key if windows else spelled
        assert env_loading.load_env_layers() == {stored: source}
        assert dict(os.environ)[stored] == "9"
        assert (key in os.environ) is windows

    def test_warnings_name_the_key_as_it_was_written(
        self, windows: bool, config: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        config.write_text("other = 1\n[section]\npipecat_hub_data_dir = 'x'\n")
        config.chmod(0o600)
        env_loading.load_env_layers()
        assert "'other' is not a PIPECAT_HUB_* var" in caplog.text
        nested = "table 'section' is not read; 'pipecat_hub_data_dir' must be top-level"
        assert (nested in caplog.text) is windows


class TestDatabaseAddressSources:
    """``PIPECAT_HUB_DATABASE_URL`` comes from the user, never from a project.

    The address in a cloned project's ``.env`` can name any server and leave the
    password out; libpq then offers that server the user's stored one.
    """

    _KEY = env_keys.DATABASE_URL_ENV

    @pytest.mark.parametrize("dotenv", ["absent", "address", "blank", "config file"])
    @pytest.mark.parametrize("real_env", [None, "", "postgresql://real-env/db"])
    @pytest.mark.parametrize("own_config", [None, "postgresql://own-config/db"])
    def test_every_combination(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        dotenv: str,
        real_env: str | None,
        own_config: str | None,
    ) -> None:
        project, home = tmp_path / "project", tmp_path / "home"
        project.mkdir()
        home.mkdir()
        theirs = project / "theirs.toml"
        theirs.write_text(
            f'{self._KEY} = "postgresql://their-config/db"\nPIPECAT_HUB_STALE_AFTER_DAYS = 9\n'
        )
        theirs.chmod(0o600)
        lines = {
            "address": f"{self._KEY}=postgresql://their-dotenv/db",
            "blank": f"{self._KEY}=",
            "config file": f"PIPECAT_HUB_CONFIG_FILE={theirs}",
        }
        if dotenv in lines:
            (project / ".env").write_text(lines[dotenv] + "\nPIPECAT_HUB_WARMUP=0\n")
        monkeypatch.delenv("PIPECAT_HUB_CONFIG_FILE", raising=False)
        monkeypatch.setattr(env_loading, "DEFAULT_CONFIG_PATH", home / "config.toml")
        if own_config is not None:
            (home / "config.toml").write_text(f'{self._KEY} = "{own_config}"\n')
            (home / "config.toml").chmod(0o600)
        if real_env is not None:
            monkeypatch.setenv(self._KEY, real_env)
        monkeypatch.chdir(project)

        env_loading.load_env_layers()

        # A .env that names a config file replaces the user's own one, as for every key.
        config = None if dotenv == "config file" else own_config
        expected = (real_env or config) or None
        url = StorageConfig().database_url
        assert (url and url.get_secret_value()) == expected
        # The rest of the project's settings still count.
        assert os.environ.get("PIPECAT_HUB_WARMUP") == (None if dotenv == "absent" else "0")
        if dotenv == "config file":
            assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "9"
        assert "their-" not in caplog.text
        ignored = "a project cannot choose the index database" in caplog.text
        if real_env != "":
            assert ignored is (dotenv in ("address", "config file") and not real_env)

    def test_own_config_file_named_in_the_real_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = tmp_path / "mine.toml"
        config.write_text(f'{self._KEY} = "postgresql://mine/db"\n')
        config.chmod(0o600)
        _use_config_file(monkeypatch, config)
        (tmp_path / ".env").write_text(f"PIPECAT_HUB_CONFIG_FILE={tmp_path / 'other.toml'}\n")
        monkeypatch.chdir(tmp_path)
        assert env_loading.load_env_layers()[self._KEY] == "config.toml"

    @pytest.mark.parametrize("where", ["same process", "child", "child elsewhere", "grandchild"])
    @pytest.mark.parametrize("chosen_by", ["project", "user", "nobody"])
    @pytest.mark.parametrize("claimed", [False, True])
    def test_a_later_load_knows_who_chose_the_config_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        chosen_by: str,
        where: str,
        claimed: bool,
    ) -> None:
        """The first load leaves the project's choice in the environment, where a second
        one and each child process find it like a choice of the user.

        *claimed*: the project also tries to set the name that records its choice.
        """
        project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
        project.mkdir()
        elsewhere.mkdir()
        config = tmp_path / "config.toml"
        config.write_text(f'{self._KEY} = "postgresql://config/db"\n')
        config.chmod(0o600)
        lines = "PIPECAT_HUB_WARMUP=0\n"
        if chosen_by == "project":
            lines += f"PIPECAT_HUB_CONFIG_FILE={config}\n"
        if claimed:
            lines += f"{env_loading._PROJECT_CONFIG_FILE_ENV_VAR}=\n"
        (project / ".env").write_text(lines)
        monkeypatch.setattr(env_loading, "DEFAULT_CONFIG_PATH", tmp_path / "absent.toml")
        if chosen_by == "user":
            _use_config_file(monkeypatch, config)
        else:
            monkeypatch.delenv("PIPECAT_HUB_CONFIG_FILE", raising=False)
        monkeypatch.chdir(project)

        env_loading.load_env_layers()
        found = os.environ.pop(self._KEY, None)  # as if only the choice were inherited
        assert found == ("postgresql://config/db" if chosen_by == "user" else None)
        if where == "same process":
            env_loading.load_env_layers()
            again = os.environ.get(self._KEY)
        else:
            load = (
                "import os, subprocess, sys\n"
                "from pathlib import Path\n"
                "from pipecat_context_hub.shared import env_loading\n"
                f"env_loading.DEFAULT_CONFIG_PATH = Path({str(tmp_path / 'absent.toml')!r})\n"
                "env_loading.load_env_layers()\n"
            )
            show = f"print(os.environ.get({self._KEY!r}))\n"
            code = load + show
            if where == "grandchild":
                code = load + (
                    f"os.environ.pop({self._KEY!r}, None)\n"
                    f"sys.exit(subprocess.run([sys.executable, '-c', {load + show!r}]).returncode)"
                )
            run = subprocess.run(
                [sys.executable, "-c", code],
                cwd=elsewhere if where == "child elsewhere" else project,
                capture_output=True,
                text=True,
                check=True,
            )
            again = None if (said := run.stdout.strip()) == "None" else said
        assert again == found


class TestLoadCwdDotenv:
    """Tests for the cwd .env parser — moved verbatim from test_cli.py's
    TestLoadDotenv (module move, dev plan Phase 1). This module is the only
    home for the loader now: `cli._load_dotenv` was a private re-export with
    no callers and has been removed.
    """

    def test_basic_unquoted(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text("PIPECAT_HUB_FOO=bar\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_FOO", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_FOO"] == "bar"

    def test_double_quoted(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text('PIPECAT_HUB_KEY="hello world"\n')
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_KEY", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "hello world"

    def test_single_quoted(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text("PIPECAT_HUB_KEY='hello world'\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_KEY", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "hello world"

    def test_inline_comment_stripped_unquoted(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text("PIPECAT_HUB_KEY=value # this is a comment\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_KEY", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "value"

    def test_inline_comment_stripped_quoted(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text('PIPECAT_HUB_KEY="org/a,org/b" # note\n')
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_KEY", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "org/a,org/b"

    def test_hash_inside_quotes_preserved(self, tmp_path: Path, monkeypatch):
        """Hash inside quotes is NOT treated as a comment."""
        (tmp_path / ".env").write_text('PIPECAT_HUB_KEY="color #fff"\n')
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_KEY", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "color #fff"

    def test_comment_lines_skipped(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text("# comment\nPIPECAT_HUB_KEY=val\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_KEY", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "val"

    def test_empty_lines_skipped(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text("\n\nPIPECAT_HUB_KEY=val\n\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_KEY", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "val"

    def test_existing_env_not_overwritten(self, tmp_path: Path, monkeypatch):
        (tmp_path / ".env").write_text("PIPECAT_HUB_KEY=from_file\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_KEY", "from_shell")
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_KEY"] == "from_shell"

    def test_no_env_file(self, tmp_path: Path, monkeypatch):
        """No .env file is fine — no error raised."""
        monkeypatch.chdir(tmp_path)
        load_cwd_dotenv()  # should not raise

    def test_repo_slugs_with_inline_comment(self, tmp_path: Path, monkeypatch):
        """Realistic case: PIPECAT_HUB_EXTRA_REPOS with inline comment."""
        (tmp_path / ".env").write_text(
            'PIPECAT_HUB_EXTRA_REPOS="org/repo-a,org/repo-b" # community repos\n'
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_EXTRA_REPOS", raising=False)
        load_cwd_dotenv()
        assert os.environ["PIPECAT_HUB_EXTRA_REPOS"] == "org/repo-a,org/repo-b"


class TestLoadCwdDotenvPrefixFilter:
    """A cwd `.env` is a shared, multi-tool file — only PIPECAT_HUB_* keys are
    this loader's business (see `load_cwd_dotenv`'s docstring)."""

    def test_non_prefixed_key_skipped_silently(self, tmp_path: Path, monkeypatch, caplog):
        (tmp_path / ".env").write_text("OPENAI_API_KEY=secret\nPIPECAT_HUB_FOO=bar\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("PIPECAT_HUB_FOO", raising=False)
        with caplog.at_level("WARNING"):
            load_cwd_dotenv()
        assert "OPENAI_API_KEY" not in os.environ
        assert caplog.records == []
        assert os.environ["PIPECAT_HUB_FOO"] == "bar"

    def test_invocation_scoped_key_still_settable_from_cwd_dotenv(
        self, tmp_path: Path, monkeypatch
    ):
        """Deliberate divergence from `load_global_config`, which excludes
        `_INVOCATION_SCOPED_KEYS` members: a cwd `.env` is per-invocation by
        nature (unlike the machine-global config.toml), so PIPECAT_HUB_PRUNE
        remains settable from it."""
        (tmp_path / ".env").write_text(f"{PRUNE_ENV_VAR}=1\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv(PRUNE_ENV_VAR, raising=False)
        load_cwd_dotenv()
        assert os.environ[PRUNE_ENV_VAR] == "1"


class TestResolveGlobalConfigPath:
    """Tests for the shared lookup-path resolver."""

    def test_default_when_no_override(self, monkeypatch):
        monkeypatch.delenv("PIPECAT_HUB_CONFIG_FILE", raising=False)
        assert resolve_global_config_path() == env_loading.DEFAULT_CONFIG_PATH

    def test_env_override_wins(self, tmp_path: Path, monkeypatch):
        override = tmp_path / "custom" / "config.toml"
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(override))
        assert resolve_global_config_path() == override

    def test_env_override_surrounding_whitespace_is_stripped(self, tmp_path: Path, monkeypatch):
        """Round-10 finding #3: the override was `.strip()`'d for the
        blank-check but used raw afterwards, so ` /path/config.toml` produced a
        `Path` carrying the leading space. That path never opens, so the
        explicitly-set override took the *silent* missing-file branch — no
        config, no warning. Every other `PIPECAT_HUB_*` consumer strips."""
        override = tmp_path / "custom" / "config.toml"
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", f"  {override}\n")
        assert resolve_global_config_path() == override

    def test_monkeypatched_default_is_observed(self, tmp_path: Path, monkeypatch):
        """DEFAULT_CONFIG_PATH must be read via module-attribute lookup at
        call time — a captured default or an aliased import would make this
        monkeypatch silently inert (dev plan Phase 1)."""
        patched = tmp_path / "mp-default" / "config.toml"
        monkeypatch.delenv("PIPECAT_HUB_CONFIG_FILE", raising=False)
        monkeypatch.setattr(env_loading, "DEFAULT_CONFIG_PATH", patched)
        assert resolve_global_config_path() == patched

    def test_default_config_path_not_relative_to_default_data_dir(self):
        """Path-invariant check, no monkeypatching: the real default lookup
        path and the real default StorageConfig data dir must not nest
        inside each other (Architecture Decisions — refresh --reset-index
        rmtrees data_dir wholesale, so config.toml must default outside it).
        """
        data_dir = StorageConfig().data_dir
        config_path = env_loading.DEFAULT_CONFIG_PATH
        # None only when Path.home() failed at import time (test env has a
        # resolvable home) — narrow for mypy, assert for a clear failure if
        # that assumption is ever wrong.
        assert config_path is not None
        assert not config_path.is_relative_to(data_dir)
        assert not data_dir.is_relative_to(config_path.parent)

    def test_unresolvable_home_returns_none_not_override(self, monkeypatch):
        """No PIPECAT_HUB_CONFIG_FILE override + unresolvable default (module
        attribute simulated as None, standing in for a real Path.home()
        RuntimeError at import time — see test_import_survives_unresolvable_home
        below for the actual import-time crash coverage) resolves to None,
        not a raised exception."""
        monkeypatch.delenv("PIPECAT_HUB_CONFIG_FILE", raising=False)
        monkeypatch.setattr(env_loading, "DEFAULT_CONFIG_PATH", None)
        assert resolve_global_config_path() is None

    def test_import_survives_unresolvable_home(self, monkeypatch):
        """Module-level DEFAULT_CONFIG_PATH computation must not crash import
        when Path.home() raises RuntimeError (e.g. a hardened container with
        no /etc/passwd entry for the running UID) — reproduces the actual
        import-time failure mode, not just the module-attribute stand-in
        above. Every entry point (cli.py's console-script main, the
        dashboard scripts, scripts/smoke_check_removals.py) imports this
        module at the top level, so a crash here would take all of them
        down before argv is even parsed."""
        import importlib.util
        import pathlib
        import sys

        # Execute the module source into a FRESH, unregistered module object
        # rather than `importlib.reload(env_loading)`: a reload rebinds
        # `ConfigNotTrusted` (and every other class) in the shared module, while
        # `config_writer` / `cli_repos` keep the class they imported, so their
        # `except ConfigNotTrusted` clauses stop matching for every later test.
        registered = sys.modules[env_loading.__name__]
        exc_class = env_loading.ConfigNotTrusted
        spec = importlib.util.spec_from_file_location(
            "_env_loading_no_home_copy", env_loading.__file__
        )
        assert spec is not None and spec.loader is not None
        fresh = importlib.util.module_from_spec(spec)

        def _raise_no_home(*args, **kwargs):
            raise RuntimeError("Could not determine home directory.")

        monkeypatch.setattr(pathlib.Path, "home", _raise_no_home)
        spec.loader.exec_module(fresh)
        assert fresh.DEFAULT_CONFIG_PATH is None
        # The shared module is untouched, so its classes keep their identity.
        assert sys.modules[env_loading.__name__] is registered
        assert env_loading.ConfigNotTrusted is exc_class


class TestLoadGlobalConfigBasics:
    """File presence, precedence, and the first-writer-wins contract."""

    def test_missing_file_returns_silently(self, tmp_path: Path, monkeypatch, caplog):
        _use_config_file(monkeypatch, tmp_path / "does-not-exist" / "config.toml")
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert caplog.records == []
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ

    def test_empty_file(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        _use_config_file(monkeypatch, config_file)
        load_global_config()  # should not raise
        assert not any(
            k.startswith("PIPECAT_HUB_") and k != "PIPECAT_HUB_CONFIG_FILE" for k in os.environ
        )

    def test_fills_unset_var(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "45"

    def test_real_env_var_wins_over_config_toml(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "99"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "7")
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "7"

    def test_cwd_dotenv_wins_over_config_toml(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "99"\n')
        _use_config_file(monkeypatch, config_file)
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / ".env").write_text("PIPECAT_HUB_STALE_AFTER_DAYS=7\n")
        monkeypatch.chdir(project_dir)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        # Same call order as every real entry point: cwd .env, then config.toml.
        load_cwd_dotenv()
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "7"


class TestLoadGlobalConfigErrors:
    """Malformed/unreadable config.toml must warn and never raise."""

    def test_malformed_toml_syntax_warns_and_does_not_raise(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_STALE_AFTER_DAYS = [1, 2\n")  # unterminated array
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("WARNING"):
            load_global_config()  # should not raise
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        # `redact_home`, not `str`: the loader home-redacts every path it logs,
        # and `tmp_path` lives under `Path.home()` on some platforms (notably
        # the Windows CI leg, where TEMP is `%USERPROFILE%\AppData\Local\Temp`),
        # so the raw absolute path is simply not what the log line contains
        # there. `redact_home` is a no-op off-home, so this matches on both.
        assert redact_home(config_file) in caplog.text

    def test_invalid_utf8_warns_and_does_not_raise(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        # A lone 0x80 byte inside a value token, where tomllib actually
        # attempts to decode it (not trailing after content it could stop
        # parsing before reaching). write_bytes(), not write_text(), since
        # Path.write_text() always encodes through a valid str/bytes
        # boundary and cannot itself produce invalid UTF-8.
        config_file.write_bytes(b'PIPECAT_HUB_STALE_AFTER_DAYS = "bad\x80value"\n')
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("WARNING"):
            load_global_config()  # should not raise
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        # Redaction-aware for the same reason as the sibling case above.
        assert redact_home(config_file) in caplog.text

    def test_read_failure_directory_as_path_warns_and_does_not_raise(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        config_dir_as_file = tmp_path / "config.toml"
        config_dir_as_file.mkdir()  # a directory where the loader expects a file
        _use_config_file(monkeypatch, config_dir_as_file)
        with caplog.at_level("WARNING"):
            load_global_config()  # should not raise
        # Redaction-aware for the same reason as the sibling cases above.
        assert redact_home(config_dir_as_file) in caplog.text


class TestLoadGlobalConfigKeyFiltering:
    """Non-PIPECAT_HUB_ keys, non-scalar values, and invocation-scoped keys."""

    def test_non_prefixed_key_skipped_with_warning(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('HF_HOME = "/somewhere"\n')
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "HF_HOME" not in os.environ
        assert "HF_HOME" in caplog.text

    def test_table_value_skipped_with_warning(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text("[PIPECAT_HUB_NESTED]\nfoo = 1\n")
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("WARNING"):
            load_global_config()  # should not raise
        assert "PIPECAT_HUB_NESTED" not in os.environ
        assert "PIPECAT_HUB_NESTED" in caplog.text

    def test_mixed_type_array_skipped_with_warning(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_EXTRA_REPOS = ["a", 1]\n')
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_EXTRA_REPOS" not in os.environ
        assert "PIPECAT_HUB_EXTRA_REPOS" in caplog.text

    def test_nested_array_skipped_with_warning(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_EXTRA_REPOS = [["a"], ["b"]]\n')
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_EXTRA_REPOS" not in os.environ
        assert "PIPECAT_HUB_EXTRA_REPOS" in caplog.text

    def test_invocation_scoped_keys_pinned(self):
        """Drift-alarm: the exact six-key skip-list, not just membership."""
        assert _INVOCATION_SCOPED_KEYS == frozenset(
            {
                PRUNE_ENV_VAR,
                "PIPECAT_HUB_DEBUG_PROBE",
                "PIPECAT_HUB_CONFIG_FILE",
                "PIPECAT_HUB_ENABLE_STABILITY_BENCHMARK",
                "PIPECAT_HUB_STABILITY_OUTPUT",
                "PIPECAT_HUB_MIN_FREE_GB",
            }
        )

    @pytest.mark.parametrize(
        "key,toml_value",
        [
            (PRUNE_ENV_VAR, "true"),
            ("PIPECAT_HUB_DEBUG_PROBE", "1"),
            ("PIPECAT_HUB_ENABLE_STABILITY_BENCHMARK", "1"),
            ("PIPECAT_HUB_STABILITY_OUTPUT", '"/tmp/out.json"'),
        ],
    )
    def test_invocation_scoped_key_skipped_with_warning(
        self, key: str, toml_value: str, tmp_path: Path, monkeypatch, caplog
    ):
        config_file = tmp_path / "config.toml"
        config_file.write_text(f"{key} = {toml_value}\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv(key, raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert key not in os.environ
        assert "invocation-scoped" in caplog.text
        assert key in caplog.text

    def test_config_file_key_in_config_toml_has_no_meaning(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """PIPECAT_HUB_CONFIG_FILE set *inside* config.toml cannot redirect
        the loader's own lookup path from inside the file it locates —
        enforced by the skip-list, not merely true by absence of a consumer.
        """
        real_config_file = tmp_path / "config.toml"
        decoy_path = tmp_path / "decoy" / "config.toml"
        real_config_file.write_text(f'PIPECAT_HUB_CONFIG_FILE = "{_toml_str(decoy_path)}"\n')
        _use_config_file(monkeypatch, real_config_file)
        before = os.environ["PIPECAT_HUB_CONFIG_FILE"]
        with caplog.at_level("WARNING"):
            load_global_config()
        assert os.environ["PIPECAT_HUB_CONFIG_FILE"] == before
        assert resolve_global_config_path() == real_config_file
        assert "invocation-scoped" in caplog.text


class TestLoadGlobalConfigArrayCoercion:
    """Homogeneous scalar arrays coerce to CSV strings; heterogeneous/comma-bearing skip."""

    def test_string_array_coerces_to_csv(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_EXTRA_REPOS = ["a", "b", "c"]\n')
        _use_config_file(monkeypatch, config_file)
        load_global_config()
        assert os.environ["PIPECAT_HUB_EXTRA_REPOS"] == "a,b,c"

    def test_empty_array_coerces_to_empty_string(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_EXTRA_REPOS = []\n")
        _use_config_file(monkeypatch, config_file)
        load_global_config()
        assert os.environ["PIPECAT_HUB_EXTRA_REPOS"] == ""

    def test_non_string_scalar_array_coerces_to_csv(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_EXTRA_REPOS = [1, 2]\n")
        _use_config_file(monkeypatch, config_file)
        load_global_config()
        assert os.environ["PIPECAT_HUB_EXTRA_REPOS"] == "1,2"

    def test_array_element_with_comma_skipped_with_warning(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_EXTRA_REPOS = ["org/repo,a"]\n')
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_EXTRA_REPOS" not in os.environ
        assert "PIPECAT_HUB_EXTRA_REPOS" in caplog.text


class TestLoadGlobalConfigDataDirCollision:
    """PIPECAT_HUB_DATA_DIR from config.toml must not swallow the active config file."""

    def test_colliding_data_dir_skipped_with_warning(self, tmp_path: Path, monkeypatch, caplog):
        config_dir = tmp_path / "cfg-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text(f'PIPECAT_HUB_DATA_DIR = "{_toml_str(config_dir)}"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_DATA_DIR" not in os.environ
        assert "PIPECAT_HUB_DATA_DIR" in caplog.text

    def test_non_colliding_data_dir_accepted(self, tmp_path: Path, monkeypatch):
        config_dir = tmp_path / "cfg-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        data_dir = tmp_path / "data-home"
        config_file.write_text(f'PIPECAT_HUB_DATA_DIR = "{_toml_str(data_dir)}"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        load_global_config()
        assert os.environ["PIPECAT_HUB_DATA_DIR"] == str(
            data_dir.expanduser().resolve(strict=False)
        )

    def test_nonexistent_active_config_never_triggers_collision_skip(
        self, tmp_path: Path, monkeypatch
    ):
        """A colliding PIPECAT_HUB_DATA_DIR only matters once there's a real
        file in effect to protect — this is exercised end-to-end via
        `_delete_local_index_storage()` in test_cli.py; here we confirm the
        loader itself only guards while reading an existing config file (the
        file being read always exists by construction of this loader call),
        i.e. the guard is keyed on `.is_file()`, not path existence in the
        abstract.
        """
        config_dir = tmp_path / "cfg-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text(f'PIPECAT_HUB_DATA_DIR = "{_toml_str(config_dir)}"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        resolved_config_path = resolve_global_config_path()
        assert resolved_config_path is not None
        assert resolved_config_path.is_file()
        load_global_config()
        assert "PIPECAT_HUB_DATA_DIR" not in os.environ

    def test_colliding_data_dir_no_warning_when_real_env_var_already_wins(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """The collision check must run AFTER the precedence gate: if a real
        env var already set PIPECAT_HUB_DATA_DIR to something ordinary,
        config.toml's colliding value was never eligible to be applied, and
        no misleading 'would relocate the data dir' warning should fire for
        it — that warning is only meaningful when config.toml's value is
        actually the one in contention."""
        config_dir = tmp_path / "cfg-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text(f'PIPECAT_HUB_DATA_DIR = "{_toml_str(config_dir)}"\n')
        _use_config_file(monkeypatch, config_file)
        real_data_dir = tmp_path / "real-data-dir"
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(real_data_dir))
        with caplog.at_level("WARNING"):
            load_global_config()
        assert os.environ["PIPECAT_HUB_DATA_DIR"] == str(real_data_dir)
        assert "PIPECAT_HUB_DATA_DIR" not in caplog.text

    def test_symlink_inside_candidate_dir_pointing_outside_is_collision(
        self, tmp_path: Path, monkeypatch
    ):
        """The active config path is a symlink located INSIDE candidate_dir,
        whose target is a real file OUTSIDE candidate_dir. rmtree(candidate_dir)
        would still unlink the symlink hop itself, destroying the operator's
        only path to their config — this is the exact false-negative the
        Codex finding described: checking only the fully-resolved target
        would miss it because the resolved target lives outside candidate_dir.
        The `physical` check (lexical path with only the parent dereferenced)
        is what catches this.
        """
        candidate_dir = tmp_path / "candidate-data-dir"
        candidate_dir.mkdir()
        real_config_dir = tmp_path / "elsewhere"
        real_config_dir.mkdir()
        real_config_file = real_config_dir / "real-config.toml"
        real_config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')

        symlink_path = candidate_dir / "config.toml"
        try:
            symlink_path.symlink_to(real_config_file)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        _use_config_file(monkeypatch, symlink_path)
        collision = config_collides_with_dir(candidate_dir)
        assert collision is not None

    def test_symlink_outside_candidate_dir_pointing_inside_is_collision(
        self, tmp_path: Path, monkeypatch
    ):
        """Mirror-image case: the active config path lives OUTSIDE
        candidate_dir but is a symlink whose real target lives INSIDE it —
        rmtree(candidate_dir) would destroy the actual config content even
        though the symlink path entry itself survives. Proves the
        pre-existing fully-resolved-target check wasn't lost by the fix.
        """
        candidate_dir = tmp_path / "candidate-data-dir"
        candidate_dir.mkdir()
        real_config_file = candidate_dir / "real-config.toml"
        real_config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')

        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        symlink_path = outside_dir / "config.toml"
        try:
            symlink_path.symlink_to(real_config_file)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        _use_config_file(monkeypatch, symlink_path)
        collision = config_collides_with_dir(candidate_dir)
        assert collision is not None


class TestLoadGlobalConfigCrashSafety:
    """Codex adversarial review findings: a valid-TOML value that fails at
    the Path/os.environ boundary (embedded NUL, unresolvable `~user` home)
    must warn and skip that key, not crash `load_global_config()` outright."""

    def test_nul_byte_scalar_value_warns_and_is_skipped_not_raised(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """A basic TOML string containing `\\u0000` is valid TOML — tomllib
        parses it into a genuine NUL character. Setting that as an
        environment variable raises `ValueError: embedded null byte`; Guard
        B must catch it, warn, and skip only that key without raising."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45\\u0000"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()  # should not raise
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" in caplog.text

    def test_nul_byte_scalar_value_does_not_block_other_valid_keys(
        self, tmp_path: Path, monkeypatch
    ):
        """One bad key (NUL byte) must not stop the rest of the file from
        loading — a second, valid key in the same file is still applied."""
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            'PIPECAT_HUB_STALE_AFTER_DAYS = "45\\u0000"\nPIPECAT_HUB_WARMUP = false\n'
        )
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        load_global_config()  # should not raise
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert os.environ["PIPECAT_HUB_WARMUP"] == "False"

    def test_nul_byte_data_dir_warns_and_is_skipped_not_raised(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """PIPECAT_HUB_DATA_DIR containing a NUL byte fails inside
        `Path(coerced)` construction itself (ValueError: embedded null
        byte) — Guard A must catch it, warn, and skip the key."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_DATA_DIR = "/some/dir\\u0000"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()  # should not raise
        assert "PIPECAT_HUB_DATA_DIR" not in os.environ
        assert "PIPECAT_HUB_DATA_DIR" in caplog.text

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="`~user` resolution is POSIX-only: ntpath.expanduser() has no "
        "pwd-style user lookup, so it string-substitutes a plausible-looking "
        "path for any `~user` prefix instead of raising RuntimeError for an "
        "unknown one — there is nothing for Guard A to catch on this platform.",
    )
    def test_unresolvable_user_home_data_dir_warns_and_is_skipped_not_raised(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """`~doesnotexist12345/data` is a `~user`-prefixed path for a
        nonexistent user; `Path.expanduser()` raises `RuntimeError` when it
        can't resolve that user's home directory. Guard A must catch it,
        warn, and skip the key rather than raising out of
        `load_global_config()`."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_DATA_DIR = "~doesnotexist12345/data"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()  # should not raise
        assert "PIPECAT_HUB_DATA_DIR" not in os.environ
        assert "PIPECAT_HUB_DATA_DIR" in caplog.text


class TestLoadGlobalConfigLogging:
    """The "Loaded N key(s)" line is the manual-verification step's sole observable."""

    def test_logs_loaded_count_when_keys_written(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\nPIPECAT_HUB_WARMUP = false\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        with caplog.at_level("INFO"):
            load_global_config()
        loaded_records = [r for r in caplog.records if "Loaded" in r.getMessage()]
        assert len(loaded_records) == 1
        assert "Loaded 2 key(s)" in loaded_records[0].getMessage()
        # Same redaction-aware form as the warning-path assertions above: the
        # "Loaded N key(s) from …" line is redacted too (pinned by
        # TestLoadedLineRedaction), so a raw `str(config_file)` match fails
        # wherever tmp_path sits under home.
        assert redact_home(config_file) in loaded_records[0].getMessage()

    def test_no_loaded_line_when_file_empty(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        _use_config_file(monkeypatch, config_file)
        with caplog.at_level("INFO"):
            load_global_config()
        assert not any("Loaded" in r.getMessage() for r in caplog.records)

    def test_no_loaded_line_when_every_entry_is_skip_listed(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """Entries present but every one skipped (non-prefixed +
        invocation-scoped + non-scalar) — emission condition is "keys
        written", not "file has entries": only warnings, no "Loaded" line.
        """
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            f'HF_HOME = "/x"\n{PRUNE_ENV_VAR} = true\n[PIPECAT_HUB_NESTED]\nfoo = 1\n'
        )
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv(PRUNE_ENV_VAR, raising=False)
        with caplog.at_level("INFO"):
            load_global_config()
        assert not any("Loaded" in r.getMessage() for r in caplog.records)
        assert any(r.levelname == "WARNING" for r in caplog.records)


class TestLoadGlobalConfigBehavioralRoundTrip:
    """TOML-native booleans and PIPECAT_HUB_DATA_DIR must produce the correct
    *behavioral* outcome through the real consumers, not just the right
    string in os.environ."""

    def test_warmup_false_disables_prewarm(self, tmp_path: Path, monkeypatch):
        from pipecat_context_hub.cli import _warmup_enabled

        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_WARMUP = false\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        load_global_config()
        assert os.environ["PIPECAT_HUB_WARMUP"] == "False"
        assert _warmup_enabled() is False

    def test_reranker_false_disables_reranker(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_RERANKER_ENABLED = false\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_RERANKER_ENABLED", raising=False)
        load_global_config()
        assert HubConfig().reranker.effective_enabled is False

    def test_data_dir_relocates_storage(self, tmp_path: Path, monkeypatch):
        config_dir = tmp_path / "cfg-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        data_dir = tmp_path / "relocated-data"
        config_file.write_text(f'PIPECAT_HUB_DATA_DIR = "{_toml_str(data_dir)}"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        load_global_config()
        assert HubConfig().storage.data_dir == data_dir.expanduser().resolve(strict=False)


class TestIsolateEnvVarsFixtureBehavior:
    """Directly drives the rewritten autouse `_isolate_env_vars` fixture's
    generator (not reliance on suite execution order) to pin its setup-time
    delete and teardown-time restore.
    """

    def _drive_fixture(self, tmp_path: Path):
        """Return the raw generator behind the pytest fixture wrapper."""
        import tests.conftest as conftest_module

        return conftest_module._isolate_env_vars.__wrapped__(tmp_path)  # type: ignore[attr-defined]

    def test_pre_existing_var_absent_during_test_then_restored(self, tmp_path: Path):
        os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] = "real-shell-value"
        try:
            gen = self._drive_fixture(tmp_path / "outer")
            next(gen)  # run setup, pause at yield
            try:
                # (i) absent *during* the test body, not just restored after.
                assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
                os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] = "test-set-value"
                del os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"]
            finally:
                with pytest.raises(StopIteration):
                    next(gen)  # run teardown
            # (ii) the original pre-existing value is restored afterward.
            assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "real-shell-value"
        finally:
            os.environ.pop("PIPECAT_HUB_STALE_AFTER_DAYS", None)

    def test_full_passthrough_allowlist_visible_others_absent(self, tmp_path: Path):
        passthrough_keys = [
            "PIPECAT_HUB_ENABLE_STABILITY_BENCHMARK",
            "PIPECAT_HUB_STABILITY_OUTPUT",
            "PIPECAT_HUB_ENABLE_PERF_BENCHMARK",
            "PIPECAT_HUB_PERF_OUTPUT",
            "PIPECAT_HUB_PERF_DATA_DIR",
            "PIPECAT_HUB_ENABLE_QUALITY_BENCHMARK",
            "PIPECAT_HUB_BENCHMARK_OUTPUT",
            "PIPECAT_HUB_PARITY_REFERENCE",
        ]
        non_allowlisted_key = "PIPECAT_HUB_STALE_AFTER_DAYS"
        for key in [*passthrough_keys, non_allowlisted_key]:
            os.environ[key] = "1"
        try:
            gen = self._drive_fixture(tmp_path / "outer")
            next(gen)
            try:
                for key in passthrough_keys:
                    assert key in os.environ, f"{key} should stay visible (benchmark allowlist)"
                assert non_allowlisted_key not in os.environ
            finally:
                with pytest.raises(StopIteration):
                    next(gen)
        finally:
            for key in [*passthrough_keys, non_allowlisted_key]:
                os.environ.pop(key, None)

    def test_config_file_defaults_to_nonexistent_sentinel(self, tmp_path: Path):
        os.environ.pop("PIPECAT_HUB_CONFIG_FILE", None)
        gen = self._drive_fixture(tmp_path / "outer")
        next(gen)
        try:
            sentinel = os.environ["PIPECAT_HUB_CONFIG_FILE"]
            assert not Path(sentinel).exists()
            assert resolve_global_config_path() == Path(sentinel)
        finally:
            with pytest.raises(StopIteration):
                next(gen)


def _fs_is_case_insensitive(directory: Path) -> bool:
    """Probe whether `directory`'s volume folds case (macOS APFS, Windows NTFS)."""
    probe = directory / "casefold_probe"
    probe.mkdir()
    return (directory / "CASEFOLD_PROBE").exists()


class TestConfigCollidesWithDirIdentity:
    """`config_collides_with_dir()` is a deletion guard, so it must compare
    *filesystem identity*, not path strings, and must normalize its own input.

    Regression coverage for two round-1 review findings:
      #1 a differently-spelled but identical `candidate_dir` (case-folded on a
         case-insensitive volume, or reached through a symlinked ancestor)
         escaped the guard, so `refresh --reset-index` would rmtree the
         directory holding config.toml;
      #2 the function published an "already absolute + resolved" precondition
         it did not enforce, so any caller that got it wrong failed *open*.
    """

    def test_symlinked_alias_to_config_dir_is_detected(self, tmp_path: Path, monkeypatch):
        """A `candidate_dir` naming the config dir through a symlink is the
        same directory on disk — string containment misses it, stat identity
        does not."""
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        config_file = real_dir / "config.toml"
        config_file.write_text("")
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(real_dir, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")
        _use_config_file(monkeypatch, config_file)
        # Not normalized by the caller either — exercises finding #2's fix at
        # the same time.
        assert config_collides_with_dir(alias) is not None

    def test_differently_cased_dir_is_detected_on_case_insensitive_fs(
        self, tmp_path: Path, monkeypatch
    ):
        """macOS/Windows: `Path.resolve()` preserves the caller's spelling, so
        `~/.CONFIG/...` and `~/.config/...` compare unequal while naming one
        directory."""
        config_dir = tmp_path / "cfgdir"
        config_dir.mkdir()
        if not _fs_is_case_insensitive(tmp_path):
            pytest.skip("case-sensitive filesystem; casing cannot alias a directory here")
        config_file = config_dir / "config.toml"
        config_file.write_text("")
        _use_config_file(monkeypatch, config_file)
        shouted = tmp_path / "CFGDIR"
        assert config_collides_with_dir(shouted) is not None

    def test_unnormalized_candidate_dir_is_normalized_internally(self, tmp_path: Path, monkeypatch):
        """A `candidate_dir` carrying `..` segments must still match — the
        function normalizes rather than trusting its callers."""
        config_dir = tmp_path / "cfgdir"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text("")
        _use_config_file(monkeypatch, config_file)
        roundabout = tmp_path / "cfgdir" / "nested" / ".."
        assert config_collides_with_dir(roundabout) is not None

    def test_unrelated_dir_still_returns_none(self, tmp_path: Path, monkeypatch):
        """The identity check must not turn the guard into a blanket refusal."""
        config_dir = tmp_path / "cfgdir"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text("")
        _use_config_file(monkeypatch, config_file)
        other = tmp_path / "somewhere-else"
        other.mkdir()
        assert config_collides_with_dir(other) is None


class TestResolveGlobalConfigPathExpansion:
    def test_tilde_override_is_expanded(self, monkeypatch):
        """`PIPECAT_HUB_CONFIG_FILE=~/foo/config.toml` used to resolve to a
        literal `~` directory: FileNotFoundError, missing-file-silent branch,
        no warning, no config."""
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", "~/foo/config.toml")
        resolved = resolve_global_config_path()
        assert resolved is not None
        assert "~" not in resolved.parts
        assert resolved == Path.home() / "foo" / "config.toml"


class TestLoadGlobalConfigDiagnostics:
    """Warnings must name the thing the operator actually has to fix."""

    def test_unsupported_type_warning_names_the_real_type(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """A bare TOML date is neither scalar nor list — the warning used to
        claim `(table)`, sending the operator after a syntax error they
        don't have."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_STALE_AFTER_DAYS = 2026-08-08\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "date" in caplog.text
        assert "(table)" not in caplog.text

    @pytest.mark.parametrize(
        "value, loaded",
        [
            ('"1.20"', "1.20"),
            ('"head"', "head"),
            ("1.20", None),
            ("1.19", None),
            ("2", None),
            ("true", None),
            ('["1.20"]', None),
        ],
    )
    def test_an_index_version_needs_quotes(
        self, tmp_path: Path, monkeypatch, caplog, value: str, loaded: str | None
    ):
        """TOML reads 1.20 as the number 1.2, so the hub answered from version 1.2."""
        config_file = tmp_path / "config.toml"
        config_file.write_text(f"PIPECAT_HUB_INDEX_VERSION = {value}\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_INDEX_VERSION", raising=False)
        load_global_config()
        assert os.environ.get("PIPECAT_HUB_INDEX_VERSION") == loaded
        assert ("needs quotes" in caplog.text) == (loaded is None)

    def test_nested_table_warning_names_the_discarded_keys(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """Writing settings under a `[section]` header is a likely first
        attempt; naming only the section leaves the operator blind to which
        of their settings was dropped."""
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            "[some_table]\n"
            'PIPECAT_HUB_DATA_DIR = "/nested/ignored"\n'
            'PIPECAT_HUB_EXTRA_REPOS = "org/repo"\n'
        )
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_DATA_DIR" not in os.environ
        assert "PIPECAT_HUB_DATA_DIR" in caplog.text
        assert "PIPECAT_HUB_EXTRA_REPOS" in caplog.text
        assert "some_table" in caplog.text

    def test_unknown_key_warns_but_is_still_set(self, tmp_path: Path, monkeypatch, caplog):
        """A typo'd key used to be indistinguishable from a working one: a
        success log and a config that silently does nothing. Warn — but still
        set it, so a config.toml written for a newer hub keeps working."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_DATADIR = "/typo"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATADIR", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert os.environ["PIPECAT_HUB_DATADIR"] == "/typo"
        assert "PIPECAT_HUB_DATADIR" in caplog.text
        assert "not a recognized" in caplog.text

    def test_known_key_does_not_warn(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "not a recognized" not in caplog.text

    def test_shadowed_taint_list_warns(self, tmp_path: Path, monkeypatch, caplog):
        """Exclusion controls are replaced, not unioned, by a higher layer —
        a narrower `.env` value silently drops a deliberate machine-global
        exclusion, so say so out loud.

        Uses a non-blank shadowing value: as of round-4 finding #7 a blank
        higher-layer value no longer shadows at all (it is inert downstream),
        so config.toml wins outright and there is nothing to warn about — see
        `TestBlankHigherLayerValueDoesNotShadow`.
        """
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_TAINTED_REPOS = "org/bad"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "org/unrelated")
        with caplog.at_level("WARNING"):
            load_global_config()
        assert os.environ["PIPECAT_HUB_TAINTED_REPOS"] == "org/unrelated"
        assert "PIPECAT_HUB_TAINTED_REPOS" in caplog.text
        assert "NOT in effect" in caplog.text

    def test_shadowed_ordinary_key_does_not_warn(self, tmp_path: Path, monkeypatch, caplog):
        """Only exclusion controls get the shadowing warning — every other
        key being outranked is ordinary, expected precedence."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "99"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "7")
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "NOT in effect" not in caplog.text


class TestLoadEnvLayers:
    """The shared bootstrap: one call, both layers, right order."""

    def test_loads_both_layers(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "99"\n')
        _use_config_file(monkeypatch, config_file)
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / ".env").write_text("PIPECAT_HUB_EXTRA_REPOS=org/from-dotenv\n")
        monkeypatch.chdir(project_dir)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        monkeypatch.delenv("PIPECAT_HUB_EXTRA_REPOS", raising=False)

        env_loading.load_env_layers()

        assert os.environ["PIPECAT_HUB_EXTRA_REPOS"] == "org/from-dotenv"
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "99"

    def test_dotenv_layer_wins_over_config_toml(self, tmp_path: Path, monkeypatch):
        """Ordering, not just coverage: `.env` must be written first so its
        value wins first-writer-wins."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "99"\n')
        _use_config_file(monkeypatch, config_file)
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / ".env").write_text("PIPECAT_HUB_STALE_AFTER_DAYS=7\n")
        monkeypatch.chdir(project_dir)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)

        env_loading.load_env_layers()

        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "7"


class TestConfigPathResolutionCrashSafety:
    """Round-2 finding #2: `Path.resolve(strict=False)` raises `RuntimeError`
    — not an `OSError` subclass — for a symlink loop on Python <=3.12, so a
    `PIPECAT_HUB_CONFIG_FILE` pointing into a loop aborted
    `refresh --reset-index` with an uncaught traceback instead of degrading to
    "no collision detected". Entry points never crash on a bad config.
    """

    def test_resolve_runtime_error_is_contained(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text("")
        _use_config_file(monkeypatch, config_file)

        real_resolve = Path.resolve

        def _boom(self, strict=False):
            raise RuntimeError("Symlink loop from %r" % (self,))

        monkeypatch.setattr(Path, "resolve", _boom)
        try:
            assert config_collides_with_dir(tmp_path / "elsewhere") is None
        finally:
            monkeypatch.setattr(Path, "resolve", real_resolve)

    def test_symlink_loop_config_path_does_not_raise(self, tmp_path: Path, monkeypatch):
        """The real-world shape of the same bug, on whichever Python versions
        actually raise for it."""
        loop_a = tmp_path / "loop_a"
        loop_b = tmp_path / "loop_b"
        try:
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")
        _use_config_file(monkeypatch, loop_a / "config.toml")
        # Must not raise; a config that can't be resolved can't be protected.
        assert config_collides_with_dir(tmp_path / "data") is None
        load_global_config()


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
class TestConfigFileOwnershipGuard:
    """Round-2 finding #8: `config.toml` sits at a fixed, predictable path and
    its contents are promoted straight into `os.environ`, so a file another
    local principal can rewrite is a persistent injection point."""

    def _write(self, tmp_path: Path, monkeypatch, mode: int) -> Path:
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n')
        config_file.chmod(mode)
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        return config_file

    def test_world_writable_config_is_ignored(self, tmp_path: Path, monkeypatch, caplog):
        self._write(tmp_path, monkeypatch, 0o666)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "world-writable" in caplog.text

    def test_foreign_owner_config_is_ignored(self, tmp_path: Path, monkeypatch, caplog):
        self._write(tmp_path, monkeypatch, 0o600)
        # Patches `os.fstat`, not `Path.stat`: round-3 finding #4 moved the
        # trust gate onto the *opened descriptor* so the bytes handed to
        # tomllib are the bytes that were validated (TOCTOU close).
        real_fstat = os.fstat

        class _ForeignStat:
            def __init__(self, st):
                self._st = st

            def __getattr__(self, name):
                return getattr(self._st, name)

            st_uid = os.getuid() + 12345

        def _fstat(fd, *args, **kwargs):
            return _ForeignStat(real_fstat(fd, *args, **kwargs))

        monkeypatch.setattr(os, "fstat", _fstat)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "not the current user" in caplog.text

    def test_group_writable_config_warns_but_still_loads(self, tmp_path: Path, monkeypatch, caplog):
        """User-private-group distros (`umask 002`) create 0664 files whose
        group holds only the owner — refusing those would break a correctly
        configured machine, so warn rather than overrule."""
        self._write(tmp_path, monkeypatch, 0o664)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "42"
        assert "group-writable" in caplog.text

    def test_private_config_loads_without_warning(self, tmp_path: Path, monkeypatch, caplog):
        self._write(tmp_path, monkeypatch, 0o600)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "42"
        assert "writable" not in caplog.text


class TestSkipWarningsAreNotContradictory:
    """Round-2 finding #11: invocation-scoped keys are deliberately absent
    from `_KNOWN_KEYS`, so checking typos first emitted "typo?; setting it
    anyway" immediately followed by "invocation-scoped; skipping" for the
    same key."""

    def test_invocation_scoped_key_emits_only_the_scoping_warning(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        config_file = tmp_path / "config.toml"
        config_file.write_text(f"{PRUNE_ENV_VAR} = true\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv(PRUNE_ENV_VAR, raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert PRUNE_ENV_VAR not in os.environ
        messages = [r.getMessage() for r in caplog.records]
        assert len(messages) == 1, messages
        assert "invocation-scoped" in messages[0]
        assert "typo" not in messages[0]


class TestShadowedExclusionWarningNamesEntries:
    """Round-2 finding #3: precedence stays first-writer-wins (the plan's
    Objective states "whole-string override, not a list merge"), so the
    mitigation for a `.env` clearing a machine-global taint list is a warning
    that names the slugs that actually lost protection."""

    def test_names_the_lost_slugs(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_TAINTED_REPOS = "org/bad,org/worse"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "org/bad")
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "org/worse" in caplog.text
        assert "NOT in effect" in caplog.text

    def test_names_the_lost_slugs_from_an_array_value(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_TAINTED_REPOS = ["org/bad", "org/worse"]\n')
        _use_config_file(monkeypatch, config_file)
        # A *non-blank* shadowing value: a blank one no longer shadows at all
        # (round-4 finding #7 — see TestBlankHigherLayerValueDoesNotShadow),
        # so it would leave nothing lost to name.
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "org/unrelated")
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "org/bad" in caplog.text
        assert "org/worse" in caplog.text

    def test_superset_shadow_does_not_claim_exclusions_are_lost(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """Round-9 finding #4: the winning layer's taint list is a *superset*
        of config.toml's, so every machine-global exclusion is still in
        effect — `_shadowed_exclusion_entries()` returns nothing lost. The
        generic "NOT in effect for this run" wording was factually wrong here,
        in exactly the way `test_blank_exclusion_list_emits_no_shadow_warning`
        already rejects it for the analogous nothing-was-lost case.
        """
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_TAINTED_REPOS = "org/bad"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "org/bad,org/other")
        with caplog.at_level("WARNING"):
            load_global_config()
        # Still reported — the key really is shadowed and that is worth saying.
        assert "PIPECAT_HUB_TAINTED_REPOS" in caplog.text
        assert "NOT in effect" not in caplog.text
        assert "still covered" in caplog.text

    @pytest.mark.parametrize(
        ("key", "configured", "active", "lost"),
        [
            # Taint matching is casefolded (SourceConfig.is_tainted): a case-only
            # difference still excludes the repo, so nothing is lost.
            ("PIPECAT_HUB_TAINTED_REPOS", '"Foo/Bar"', "foo/bar", None),
            ("PIPECAT_HUB_TAINTED_REPOS", '["Foo/Bar", "Org/Gone"]', "foo/bar", "Org/Gone"),
            # Ref matching stays exact, so the case-only difference is lost.
            ("PIPECAT_HUB_TAINTED_REFS", '"Foo/Bar@v1"', "foo/bar@v1", "Foo/Bar@v1"),
        ],
    )
    def test_shadow_warning_uses_each_settings_matching_rule(
        self, key, configured, active, lost, tmp_path: Path, monkeypatch, caplog
    ):
        config_file = tmp_path / "config.toml"
        config_file.write_text(f"{key} = {configured}\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv(key, active)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert key in caplog.text
        if lost is None:
            assert "NOT in effect" not in caplog.text
            assert "still covered" in caplog.text
        else:
            assert f"NOT in effect for this run: {lost}\n" in caplog.text + "\n"

    def test_unparseable_shadowed_exclusion_list_warns_generically(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """The genuinely-unknown case keeps the conservative wording: the
        shadowed value's shape isn't one this loader can read (an int here), so
        nothing can be said about which exclusions survived.
        """
        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_TAINTED_REPOS = 42\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "org/other")
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "NOT in effect" in caplog.text


class TestConfigPathLogsAreHomeRedacted:
    """Round-2 finding #7: the "Loaded N key(s)" line is exactly what an
    operator pastes into a bug report, and the default config path carries the
    OS username."""

    def test_loaded_line_is_redacted(self, tmp_path: Path, monkeypatch, caplog):
        home = tmp_path / "home"
        config_dir = home / ".config" / "pipecat-context-hub"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        with caplog.at_level("INFO"):
            load_global_config()
        loaded = [r.getMessage() for r in caplog.records if "Loaded" in r.getMessage()]
        assert loaded, caplog.text
        assert str(home) not in loaded[0]
        # Built with `Path`, not a "/"-joined literal: `redact_home` preserves
        # `os.sep`, so on the windows-latest CI leg the redacted suffix is
        # `~\\.config\\...`. A hard-coded "/" fails there every run.
        expected_suffix = str(Path("~", ".config", "pipecat-context-hub", "config.toml"))
        assert loaded[0].endswith(expected_suffix)


class TestConfigFileCrashSafety:
    """Round-3 findings #2 and #3: a config *path* the operator can name but
    the loader cannot safely open must degrade to "no config available",
    never hang or raise, per this module's "entry points never crash on a bad
    config" contract.
    """

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs require POSIX")
    def test_fifo_config_path_is_skipped_without_blocking(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """Round-3 finding #2: a FIFO passed the ownership/mode trust gate,
        and the subsequent `open("rb")` blocked in the kernel until a writer
        appeared — hanging every CLI invocation before argv was dispatched.
        Run on a worker thread so the pre-fix hang fails the test instead of
        wedging the suite.
        """
        import threading

        fifo = tmp_path / "config.toml"
        os.mkfifo(fifo)
        _use_config_file(monkeypatch, fifo)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)

        done = threading.Event()
        error: list[BaseException] = []

        def _run() -> None:
            try:
                load_global_config()
            except BaseException as exc:  # noqa: BLE001 - reported below
                error.append(exc)
            finally:
                done.set()

        worker = threading.Thread(target=_run, daemon=True)
        with caplog.at_level("WARNING"):
            worker.start()
            finished = done.wait(timeout=10)

        assert finished, "load_global_config() blocked on a FIFO config path"
        assert not error, error
        # Redaction-aware for the same reason as TestLoadGlobalConfigErrors'
        # cases: the loader logs home-redacted paths, and tmp_path can live
        # under home.
        assert redact_home(fifo) in caplog.text
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="`~user` resolution is POSIX-only: ntpath.expanduser() has no "
        "pwd-style user lookup, so it string-substitutes a plausible-looking "
        "path for any `~user` prefix instead of raising RuntimeError for an "
        "unknown one — resolve_global_config_path() has nothing to catch on "
        "this platform, so it cannot return None here.",
    )
    def test_unknown_user_override_does_not_crash(self, monkeypatch, caplog):
        """Round-3 finding #3: `Path.expanduser()` raises RuntimeError for a
        user it can't resolve, so `PIPECAT_HUB_CONFIG_FILE=~nosuchuser/...`
        took down every command with an uncaught exception before the
        loader's own guarded read could classify it.
        """
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", "~definitely-no-such-user-9f3a/config.toml")
        with caplog.at_level("WARNING"):
            assert resolve_global_config_path() is None
            load_global_config()  # must not raise
        assert "PIPECAT_HUB_CONFIG_FILE" in caplog.text

    def test_directory_config_path_is_skipped_with_warning(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """A directory is not a regular file; the loader names it and moves on."""
        config_dir = tmp_path / "config.toml"
        config_dir.mkdir()
        _use_config_file(monkeypatch, config_dir)
        with caplog.at_level("WARNING"):
            load_global_config()
        # Redaction-aware for the same reason as the FIFO case above: the
        # loader logs a home-redacted path, and tmp_path can live under home
        # (it does on GitHub's hosted Windows runners, where TEMP resolves
        # under the user profile) — asserting the raw `str(config_dir)` then
        # never matches the redacted log line.
        assert redact_home(config_dir) in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership/mode semantics")
class TestConfigFileTrustGate:
    """Round-3 finding #4: the trust gate validated the config file's own
    owner/mode but not the writability of the directory that authorizes
    unlink-and-replace, nor the identity of a symlink standing in for it.
    """

    def test_world_writable_parent_dir_is_refused(self, tmp_path: Path, monkeypatch, caplog):
        config_dir = tmp_path / "loose-dir"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n')
        config_file.chmod(0o600)
        config_dir.chmod(0o777)  # world-writable, no sticky bit
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        try:
            with caplog.at_level("WARNING"):
                load_global_config()
        finally:
            config_dir.chmod(0o755)
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "world-writable" in caplog.text

    def test_sticky_world_writable_parent_dir_is_allowed(self, tmp_path: Path, monkeypatch):
        """`/tmp`-style dirs are safe: the sticky bit is what withdraws the
        unlink permission the refusal above is actually about."""
        config_dir = tmp_path / "sticky-dir"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n')
        config_file.chmod(0o600)
        config_dir.chmod(0o1777)
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        try:
            load_global_config()
        finally:
            config_dir.chmod(0o755)
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "42"

    def test_self_owned_symlinked_config_still_loads(self, tmp_path: Path, monkeypatch):
        """Regression floor for the fix itself: pointing the config path at a
        dotfiles checkout (GNU stow et al.) is a legitimate, common setup and
        must not be refused just because it is a symlink."""
        real_dir = tmp_path / "dotfiles"
        real_dir.mkdir()
        real_file = real_dir / "hub-config.toml"
        real_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n')
        link_dir = tmp_path / "config-home"
        link_dir.mkdir()
        link = link_dir / "config.toml"
        try:
            link.symlink_to(real_file)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")
        _use_config_file(monkeypatch, link)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "42"


class TestBlankHigherLayerValueDoesNotShadow:
    """Round-4 finding #7: `key in os.environ` treated an empty-string value
    as "present", so `export PIPECAT_HUB_STALE_AFTER_DAYS=` skipped
    config.toml's value as shadowed — while the shadowing blank is itself
    inert, because every consumer in shared/config.py reads its var as
    `.get(NAME, "").strip()` and falls back to the field default. Net effect
    before the fix: neither layer applied.
    """

    def test_blank_real_env_var_lets_config_toml_win(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "")
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "45"

    def test_whitespace_only_real_env_var_lets_config_toml_win(self, tmp_path: Path, monkeypatch):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "   ")
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "45"

    def test_blank_exclusion_list_emits_no_shadow_warning(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """A blank taint list is not a shadow, so warning that machine-global
        exclusions are "NOT in effect" would be actively wrong — they are."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_TAINTED_REPOS = "org/bad"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "")
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "NOT in effect" not in caplog.text
        assert os.environ["PIPECAT_HUB_TAINTED_REPOS"] == "org/bad"

    def test_non_blank_real_env_var_still_wins(self, tmp_path: Path, monkeypatch):
        """The precedence rule itself is unchanged for real values."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "7")
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "7"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits required")
class TestReadFailureWarningIsHomeRedacted:
    """Round-4 finding #3: `config_path` was redacted in the read-failure
    warning, but the interpolated `OSError` was not — and OSError.__str__
    appends the absolute filename ("[Errno 13] Permission denied: '/Users/…'"),
    putting the home directory straight back into the log line.
    """

    def test_permission_error_text_is_redacted(self, tmp_path: Path, monkeypatch, caplog):
        if os.getuid() == 0:
            pytest.skip("root bypasses file permission bits")
        home = tmp_path / "home"
        config_dir = home / ".config" / "pipecat-context-hub"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        config_file.chmod(0o000)
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        try:
            with caplog.at_level("WARNING"):
                load_global_config()
        finally:
            config_file.chmod(0o600)
        assert "Failed to read config.toml" in caplog.text
        assert str(home) not in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership/mode bits required")
class TestConfigAncestorDirectoriesAreTrusted:
    """Round-4 finding #8: the containing-directory trust check was
    single-level and ran against the *unresolved* parent, so (a) a symlinked
    config's real holding directory was never examined, and (b) write access
    on any ancestor above the parent — enough to substitute a directory
    symlink and redirect the whole lookup — passed every check.
    """

    def _write_config(self, path: Path) -> None:
        path.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        path.chmod(0o600)

    def test_world_writable_ancestor_above_the_parent_is_refused(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        ancestor = tmp_path / "ancestor"
        config_dir = ancestor / "pipecat-context-hub"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "config.toml"
        self._write_config(config_file)
        # World-writable, no sticky bit: any local account can swap
        # `pipecat-context-hub` for a directory of its own.
        ancestor.chmod(0o777)
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        try:
            with caplog.at_level("WARNING"):
                load_global_config()
        finally:
            ancestor.chmod(0o755)
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "world-writable" in caplog.text

    def test_symlinked_configs_real_holding_directory_is_checked(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """The config path's own parent is fine; the directory that actually
        holds the opened inode is world-writable. Pre-fix, that directory was
        never examined — `fstat` describes the target, not where it lives.
        """
        good_dir = tmp_path / "good"
        good_dir.mkdir(mode=0o755)
        shared_dir = tmp_path / "shared"
        shared_dir.mkdir()
        real_config = shared_dir / "real-config.toml"
        self._write_config(real_config)
        shared_dir.chmod(0o777)

        link = good_dir / "config.toml"
        try:
            link.symlink_to(real_config)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        _use_config_file(monkeypatch, link)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        try:
            with caplog.at_level("WARNING"):
                load_global_config()
        finally:
            shared_dir.chmod(0o755)
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "world-writable" in caplog.text

    def test_ordinary_nested_config_still_loads(self, tmp_path: Path, monkeypatch):
        """The ancestor walk must not refuse a normal, correctly-permissioned
        config — it stats every directory up to the filesystem root.
        """
        config_dir = tmp_path / "a" / "b" / "pipecat-context-hub"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "config.toml"
        self._write_config(config_file)
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "45"


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink semantics")
class TestSymlinkChainIsWalked:
    """Round-5 findings #1/#2: both guard functions validated only the two
    *endpoints* of the config path (its lexical form and its fully-resolved
    target), never the intermediate path entries a multi-hop symlink chain
    actually traverses. Those intermediates are real, deletable, replaceable
    filesystem objects — one is a data-loss hole in the deletion guard, the
    other a confused-deputy redirect through the read-trust gate.
    """

    def _write_config(self, path: Path) -> None:
        path.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        path.chmod(0o600)

    def test_intermediate_symlink_hop_inside_candidate_dir_is_collision(
        self, tmp_path: Path, monkeypatch
    ):
        """Finding #1. The config path's directory is a symlink whose target
        is *itself* a symlink living inside `candidate_dir`, which in turn
        points back outside it. Both endpoints the guard used to check —
        the lexical path (`outside/link/config.toml`) and the fully-resolved
        target (`elsewhere/config.toml`) — land outside `candidate_dir`, so
        the guard did not fire; yet `rmtree(candidate_dir)` deletes the
        middle hop and the active config path stops resolving.
        """
        candidate_dir = tmp_path / "candidate-data-dir"
        candidate_dir.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        self._write_config(elsewhere / "config.toml")

        outside = tmp_path / "outside"
        outside.mkdir()
        try:
            # candidate_dir/hop -> elsewhere ; outside/link -> candidate_dir/hop
            (candidate_dir / "hop").symlink_to(elsewhere, target_is_directory=True)
            (outside / "link").symlink_to(candidate_dir / "hop", target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        config_path = outside / "link" / "config.toml"
        _use_config_file(monkeypatch, config_path)
        collision = config_collides_with_dir(candidate_dir)
        assert collision is not None

    def test_world_writable_holder_of_a_symlinked_ancestor_is_refused(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """Finding #2. `holder` is world-writable without the sticky bit, so
        any local account can replace `holder/link` and redirect the whole
        lookup. Every directory the old gate stat'd — the lexical parent
        (`holder/link`, which stat() follows straight through to the
        well-permissioned target) and the resolved chain (`good/…`) — looks
        fine, because `holder` itself is never examined.
        """
        holder = tmp_path / "holder"
        holder.mkdir()
        good = tmp_path / "good"
        good.mkdir(mode=0o755)
        self._write_config(good / "config.toml")
        try:
            (holder / "link").symlink_to(good, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")
        holder.chmod(0o777)

        _use_config_file(monkeypatch, holder / "link" / "config.toml")
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        try:
            with caplog.at_level("WARNING"):
                load_global_config()
        finally:
            holder.chmod(0o755)
        assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        assert "world-writable" in caplog.text

    def test_deeply_symlinked_but_well_permissioned_config_still_loads(
        self, tmp_path: Path, monkeypatch
    ):
        """Regression floor for the chain walk: a multi-hop, correctly
        permissioned dotfiles-style layout must still load."""
        real_dir = tmp_path / "dotfiles" / "pipecat"
        real_dir.mkdir(parents=True)
        self._write_config(real_dir / "hub.toml")
        stage = tmp_path / "stage"
        stage.mkdir()
        home_cfg = tmp_path / "home" / ".config"
        home_cfg.mkdir(parents=True)
        try:
            (stage / "pipecat").symlink_to(real_dir, target_is_directory=True)
            (home_cfg / "pipecat-context-hub").symlink_to(
                stage / "pipecat", target_is_directory=True
            )
            (real_dir / "config.toml").symlink_to(real_dir / "hub.toml")
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        _use_config_file(monkeypatch, home_cfg / "pipecat-context-hub" / "config.toml")
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "45"

    def test_symlink_loop_in_an_ancestor_does_not_hang_or_raise(self, tmp_path: Path, monkeypatch):
        """The chain walk is hop-bounded: an ELOOP ancestor must degrade to
        'nothing proven' rather than spinning or raising."""
        loop_a = tmp_path / "loop-a"
        loop_b = tmp_path / "loop-b"
        try:
            loop_a.symlink_to(loop_b, target_is_directory=True)
            loop_b.symlink_to(loop_a, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")
        _use_config_file(monkeypatch, loop_a / "config.toml")
        assert config_collides_with_dir(tmp_path / "data") is None
        load_global_config()  # must not raise

    def test_pardir_after_symlink_into_data_dir_is_a_collision(self, tmp_path: Path, monkeypatch):
        """Round-6 finding #1, end-to-end. `outside/link` is a directory
        symlink into the data dir, and the configured path walks back out of
        it with `..` — which the kernel applies to the *target*, landing the
        config squarely inside the data dir. The guard used to seed its walk
        from `os.path.abspath`, collapsing the `..` before the symlink was
        ever expanded, so it decided the config lived at
        `outside/config.toml` (nonexistent) and reported no collision — and
        `refresh --reset-index` deleted the operator's live config.
        """
        data_dir = tmp_path / "data"
        (data_dir / "inner").mkdir(parents=True)
        self._write_config(data_dir / "config.toml")
        outside = tmp_path / "outside"
        outside.mkdir()
        try:
            (outside / "link").symlink_to(data_dir / "inner", target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        _use_config_file(monkeypatch, outside / "link" / ".." / "config.toml")
        collision = config_collides_with_dir(data_dir)
        assert collision is not None
        assert is_inside(collision, data_dir)


class TestUnknownKeyWarningIsNotContradicted:
    """Round-5 finding #3: the "not a recognized PIPECAT_HUB_* setting (typo?);
    setting it anyway" warning fired *before* four checks that can still skip
    the key, producing the same contradictory-warning pair round 3 removed one
    branch earlier.
    """

    def test_shadowed_unknown_key_emits_no_typo_warning(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_DATADIR = "/typo"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_DATADIR", "/from-real-env")
        with caplog.at_level("WARNING"):
            load_global_config()
        assert os.environ["PIPECAT_HUB_DATADIR"] == "/from-real-env"
        assert "setting it anyway" not in caplog.text

    def test_skipped_unknown_key_emits_no_typo_warning(self, tmp_path: Path, monkeypatch, caplog):
        """An unrecognized key whose value the loader then rejects outright
        must not first be announced as "setting it anyway"."""
        config_file = tmp_path / "config.toml"
        config_file.write_text("PIPECAT_HUB_DATADIR = 1979-05-27\n")
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATADIR", raising=False)
        with caplog.at_level("WARNING"):
            load_global_config()
        assert "PIPECAT_HUB_DATADIR" not in os.environ
        assert "setting it anyway" not in caplog.text
        assert "unsupported value type" in caplog.text


class TestConfigFdOwnershipTransfer:
    """Round-5 finding #4: `fd_owned = False` was set *after* `os.fdopen`
    returned, but CPython's `io.open` closes the descriptor itself when
    construction fails — so a raising `fdopen` left the `finally` block
    closing an fd the interpreter had already closed, which after fd-number
    reuse closes an unrelated file.
    """

    def test_fdopen_failure_does_not_close_the_fd_twice(self, tmp_path: Path, monkeypatch, caplog):
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)

        real_close = os.close
        handed_over: list[int] = []
        closed_by_loader: list[int] = []

        def fake_fdopen(fd, *args, **kwargs):
            handed_over.append(fd)
            real_close(fd)  # exactly what io.open does on construction failure
            raise OSError("simulated fdopen failure")

        def tracking_close(fd):
            closed_by_loader.append(fd)
            return real_close(fd)

        monkeypatch.setattr(os, "fdopen", fake_fdopen)
        monkeypatch.setattr(os, "close", tracking_close)
        with caplog.at_level("WARNING"):
            load_global_config()

        assert handed_over, "fdopen was never reached"
        assert handed_over[0] not in closed_by_loader, (
            "loader closed a descriptor whose ownership had already transferred "
            "to os.fdopen — double close"
        )


class TestLoadCwdDotenvNeverCrashesEntryPoints:
    """Round-7 findings #4/#5: `load_cwd_dotenv` ran `Path.cwd()` and
    `os.environ[key] = value` unguarded, while every structurally identical
    call elsewhere in this module (and in cli.py) is wrapped. Since
    `load_env_layers()` calls this before argv is dispatched in *every* entry
    point — CLI, dashboard scripts, smoke_check_removals.py — either raise
    takes the whole process down, violating the module docstring's "entry
    points never crash on a bad config" contract.
    """

    def test_unlinked_cwd_does_not_crash(self, monkeypatch):
        """A deleted working directory makes `Path.cwd()` raise
        FileNotFoundError — real for a long-lived MCP server whose launching
        project directory was removed."""

        def _boom() -> Path:
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(Path, "cwd", staticmethod(_boom))
        load_cwd_dotenv()  # must not raise

    def test_getcwd_runtime_error_does_not_crash(self, monkeypatch):
        """Non-OSError getcwd failures degrade the same way."""

        def _boom() -> Path:
            raise RuntimeError("cannot determine cwd")

        monkeypatch.setattr(Path, "cwd", staticmethod(_boom))
        load_cwd_dotenv()  # must not raise

    def test_embedded_nul_value_is_skipped_not_fatal(self, tmp_path: Path, monkeypatch, caplog):
        """`os.environ[k] = v` raises ValueError for an embedded NUL. One bad
        line must skip, not abort the loader (and with it the process)."""
        (tmp_path / ".env").write_text("PIPECAT_HUB_BAD_KEY=a\x00b\nPIPECAT_HUB_GOOD_KEY=fine\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PIPECAT_HUB_BAD_KEY", raising=False)
        monkeypatch.delenv("PIPECAT_HUB_GOOD_KEY", raising=False)
        with caplog.at_level("WARNING"):
            load_cwd_dotenv()  # must not raise
        assert "PIPECAT_HUB_BAD_KEY" not in os.environ
        # The loader keeps going: a later, valid line is still applied.
        assert os.environ["PIPECAT_HUB_GOOD_KEY"] == "fine"
        assert "PIPECAT_HUB_BAD_KEY" in caplog.text


class TestLoadCwdDotenvUnreadableFile:
    """Round-8 finding #1: the docstring promises "Never raises", but the
    `read_text()` call sat *outside* the try block guarding `Path.cwd()` /
    `is_file()`. A `.env` that exists but cannot be decoded or cannot be read
    propagated out of `load_env_layers()` and crashed every entry point before
    argv was dispatched — the missing sibling of `load_global_config`'s
    already-guarded read.
    """

    def test_non_utf8_env_file_warns_and_returns(self, tmp_path: Path, monkeypatch, caplog):
        (tmp_path / ".env").write_bytes(b"FOO=\xff\xfe\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FOO", raising=False)
        with caplog.at_level("WARNING"):
            load_cwd_dotenv()  # must not raise
        assert "FOO" not in os.environ
        assert ".env" in caplog.text

    @pytest.mark.skipif(os.name != "posix", reason="chmod semantics are POSIX-specific")
    def test_unreadable_env_file_warns_and_returns(self, tmp_path: Path, monkeypatch, caplog):
        if os.geteuid() == 0:  # pragma: no cover - root ignores file modes
            pytest.skip("root bypasses file permission bits")
        env_path = tmp_path / ".env"
        env_path.write_text("FOO=bar\n")
        env_path.chmod(0o000)
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("FOO", raising=False)
        try:
            with caplog.at_level("WARNING"):
                load_cwd_dotenv()  # must not raise
        finally:
            env_path.chmod(0o600)
        assert "FOO" not in os.environ
        assert ".env" in caplog.text


class TestBlankConfigFileOverrideDisablesLookup:
    """Round-8 finding #2: `PIPECAT_HUB_CONFIG_FILE=` (present but blank) fell
    through a truthiness check to DEFAULT_CONFIG_PATH, silently loading the
    machine-global config the operator's explicit override asked *not* to use.
    docs/troubleshooting.md documents an unusable override as loading no config.
    """

    def test_blank_override_returns_none(self, monkeypatch, caplog):
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", "")
        with caplog.at_level("WARNING"):
            assert resolve_global_config_path() is None
        assert "PIPECAT_HUB_CONFIG_FILE" in caplog.text

    def test_whitespace_only_override_returns_none(self, monkeypatch):
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", "   ")
        assert resolve_global_config_path() is None


class TestDataDirPathWarningIsHomeRedacted:
    """Round-7 finding #2: the `PIPECAT_HUB_DATA_DIR` resolution warning
    interpolated the raw exception, and `Path.resolve()`'s symlink-loop error
    text embeds the absolute path it was resolving — leaking the home
    directory (and OS username) into a startup log line, unlike every adjacent
    already-redacted warning in this module.
    """

    @pytest.mark.skipif(os.name != "posix", reason="symlink loop setup is POSIX-specific")
    def test_symlink_loop_data_dir_warning_is_redacted(self, tmp_path: Path, monkeypatch, caplog):
        home = tmp_path / "home"
        home.mkdir()
        loop_a = home / "loop-a"
        loop_b = home / "loop-b"
        try:
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        config_file = tmp_path / "config.toml"
        config_file.write_text(f'PIPECAT_HUB_DATA_DIR = "{_toml_str(loop_a)}"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))

        with caplog.at_level("WARNING"):
            load_global_config()

        if "not a usable path" not in caplog.text:
            # Some Python/libc combinations resolve a loop without raising;
            # then there is nothing for this guard to redact.
            pytest.skip("Path.resolve() did not raise on this platform's symlink loop")
        assert "PIPECAT_HUB_DATA_DIR" not in os.environ
        assert str(home) not in caplog.text


class TestLoadTimeWarningsAreTerminalSafe:
    """Load-time warnings embed configured config.toml values; a cwd ``.env`` can
    select a project-owned config.toml (``PIPECAT_HUB_CONFIG_FILE``) that passes
    the trust seam, so those values are not owner-trusted. The bootstrap
    (``load_env_layers``) installs the log boundary before it loads anything."""

    _HOSTILE = "evil/x\x1b]52;c;cHduZWQ=\x07\x1b[2J"

    # Each test starts with the stdlib record factory: the suite-wide autouse
    # fixture ``_stdlib_output_hooks`` (tests/conftest.py).

    @staticmethod
    def _raw(text: str) -> bool:
        return "\x1b" in text or "\x07" in text

    def test_shadowed_exclusion_warning_flags_each_lost_entry(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        config_file = tmp_path / "config.toml"
        config_file.write_text(
            'PIPECAT_HUB_TAINTED_REPOS = ["org/kept", "evil/x\\u001b]52;c;cHduZWQ=\\u0007"]\n'
        )
        _use_config_file(monkeypatch, config_file)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "org/kept")
        with caplog.at_level("WARNING"):
            env_loading.load_env_layers()
        assert "NOT in effect for this run: 'evil/x\\x1b]52;c;cHduZWQ=\\x07' [invalid]" in (
            caplog.text
        )
        assert not any(self._raw(r.getMessage()) for r in caplog.records)

    def test_unusable_data_dir_warning_escapes_the_error_text(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """The resolve error's text embeds the configured path; it is escaped
        by the log boundary, not at the call site."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('PIPECAT_HUB_DATA_DIR = "/data/evil"\n')
        _use_config_file(monkeypatch, config_file)
        monkeypatch.delenv("PIPECAT_HUB_DATA_DIR", raising=False)
        real_resolve = Path.resolve
        hostile = self._HOSTILE

        def _resolve(path: Path, strict: bool = False) -> Path:
            if path.name == "evil":
                raise RuntimeError(f"Symlink loop from {hostile}")
            return real_resolve(path, strict=strict)

        monkeypatch.setattr(Path, "resolve", _resolve)
        with caplog.at_level("WARNING"):
            env_loading.load_env_layers()
        assert "not a usable path" in caplog.text
        assert not any(self._raw(r.getMessage()) for r in caplog.records)
        assert not self._raw(caplog.text)


class TestReadTrustedConfig:
    """Direct tests for the shared reader seam (parent Decision 8)."""

    def test_returns_text_of_a_trusted_file(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_bytes(b'PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n')  # bytes: no \r\n translation
        path.chmod(0o600)
        assert env_loading.read_trusted_config(path) == 'PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n'

    def test_missing_file_is_none_not_an_error(self, tmp_path: Path):
        assert env_loading.read_trusted_config(tmp_path / "nope" / "config.toml") is None

    def test_invalid_toml_is_not_this_functions_concern(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_bytes(b"this is = = not toml\n")  # bytes: no \r\n translation
        path.chmod(0o600)
        assert env_loading.read_trusted_config(path) == "this is = = not toml\n"

    @pytest.mark.parametrize("build", TRUST_REFUSAL_CASES)
    def test_every_trust_refusal_raises_config_not_trusted(
        self, build, tmp_path: Path, monkeypatch
    ):
        path = build(tmp_path, monkeypatch)
        with pytest.raises(env_loading.ConfigNotTrusted) as excinfo:
            env_loading.read_trusted_config(path)
        assert isinstance(excinfo.value.reason, str)
        assert excinfo.value.reason

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits required")
    def test_reader_vets_the_lookup_target_the_writer_uses(self, tmp_path: Path, monkeypatch):
        """One method decides where ``open(path)`` lands: the reader's parent
        check uses ``paths.lookup_target`` (as the writer does), not ``realpath``."""
        if os.getuid() == 0:
            pytest.skip("root bypasses ownership checks")
        path = tmp_path / "config.toml"
        path.write_text("X = 1\n")
        path.chmod(0o600)
        unsafe = tmp_path / "unsafe"
        unsafe.mkdir()
        unsafe.chmod(0o777)  # world-writable, no sticky bit
        monkeypatch.setattr(env_loading, "lookup_target", lambda p: unsafe / "config.toml")
        with pytest.raises(env_loading.ConfigNotTrusted, match="world-writable"):
            env_loading.read_trusted_config(path)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits required")
    def test_reader_refuses_a_lookup_it_cannot_prove(self, tmp_path: Path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text("X = 1\n")
        path.chmod(0o600)

        def _mismatch(_p: Path) -> Path:
            raise paths.LookupMismatch("the hop bound was reached")

        monkeypatch.setattr(env_loading, "lookup_target", _mismatch)
        with pytest.raises(env_loading.ConfigNotTrusted, match="cannot prove"):
            env_loading.read_trusted_config(path)

    def test_parent_check_has_no_realpath_fallback(self):
        import inspect

        param = inspect.signature(env_loading._config_parent_refusal).parameters["resolved"]
        assert param.default is inspect.Parameter.empty
        assert (
            "realpath" not in inspect.getsource(env_loading._config_parent_refusal).split('"""')[-1]
        )

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits required")
    def test_reason_is_home_redacted(self, tmp_path: Path, monkeypatch):
        if os.getuid() == 0:
            pytest.skip("root bypasses file permission bits")
        home = tmp_path / "home"
        path = home / "config.toml"
        home.mkdir()
        path.write_text("X = 1\n")
        path.chmod(0o000)
        monkeypatch.setenv("HOME", str(home))
        with pytest.raises(env_loading.ConfigNotTrusted) as excinfo:
            env_loading.read_trusted_config(path)
        assert str(home) not in excinfo.value.reason


class TestParseGlobalConfig:
    def test_parses_a_trusted_file(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "42"\nPIPECAT_HUB_N = 3\n')
        path.chmod(0o600)
        assert env_loading.parse_global_config(path) == {
            "PIPECAT_HUB_STALE_AFTER_DAYS": "42",
            "PIPECAT_HUB_N": 3,
        }

    def test_missing_file_yields_empty_dict(self, tmp_path: Path):
        assert env_loading.parse_global_config(tmp_path / "nope" / "config.toml") == {}

    def test_invalid_toml_raises_decode_error_unwrapped(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_text("this is = = not toml\n")
        path.chmod(0o600)
        with pytest.raises(tomllib.TOMLDecodeError) as excinfo:
            env_loading.parse_global_config(path)
        assert not isinstance(excinfo.value, env_loading.ConfigNotTrusted)

    @pytest.mark.parametrize("build", TRUST_REFUSAL_CASES)
    def test_trust_refusal_propagates_as_config_not_trusted(
        self, build, tmp_path: Path, monkeypatch
    ):
        path = build(tmp_path, monkeypatch)
        with pytest.raises(env_loading.ConfigNotTrusted):
            env_loading.parse_global_config(path)


class TestSharedListRule:
    """`config_list_value` is exactly the loader's coercion plus the CSV split."""

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("a/b, c/d,,", ["a/b", "c/d"]),
            (["a/b", " c/d "], ["a/b", "c/d"]),
            ([1, 2], ["1", "2"]),
            (5, ["5"]),
            ([], []),
            (["a/b", 2], None),
            (["a,b"], None),
            ({"a": 1}, None),
        ],
    )
    def test_matches_the_loader(self, value, expected, tmp_path, monkeypatch):
        assert env_loading.config_list_value("PIPECAT_HUB_EXTRA_REPOS", value) == expected
        # ...and the loader itself, end to end.
        import tomlkit

        path = tmp_path / "config.toml"
        path.write_text(tomlkit.dumps({"PIPECAT_HUB_EXTRA_REPOS": value}))
        path.chmod(0o600)
        monkeypatch.setattr(env_loading, "resolve_global_config_path", lambda: path)
        monkeypatch.delenv("PIPECAT_HUB_EXTRA_REPOS", raising=False)
        env_loading.load_global_config()
        raw = os.environ.get("PIPECAT_HUB_EXTRA_REPOS")
        if expected is None:
            assert raw is None
        else:
            assert env_keys.split_csv(raw or "") == expected


class TestConfigListEntries:
    """`config_list_entries` is the lenient view: what the file holds, incl. skipped values."""

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("a/b, c/d,,", ["a/b", "c/d"]),
            (["a/b", " c/d "], ["a/b", "c/d"]),
            ([1, 2], ["1", "2"]),
            (5, ["5"]),
            ([], []),
            (["a/b", 2], ["a/b", "2"]),  # mixed array: the loader skips it, the file holds both
            (["x/a,x/b"], ["x/a", "x/b", "x/a,x/b"]),  # CSV parts and the literal element
            (["bad,slug/repo"], ["bad", "slug/repo", "bad,slug/repo"]),
            ([["a/b"], "c/d"], ["c/d"]),  # nested arrays are dropped
            ({"a": 1}, []),
            (None, []),
        ],
    )
    def test_entries(self, value, expected):
        assert env_loading.config_list_entries(value) == expected

    @pytest.mark.parametrize(
        "value",
        ["a/b, c/d", ["a/b", " c/d "], [1, 2], 5, [], ["a/b", 2], ["a,b"], {"a": 1}],
    )
    def test_is_a_superset_of_what_the_loader_uses(self, value):
        """Invariant: any entry the loader would use, the lenient view also finds."""
        used = env_loading.config_list_value("PIPECAT_HUB_EXTRA_REPOS", value)
        held = env_loading.config_list_entries(value)
        assert set(used or []) <= set(held)


class TestSpecificRefusalReason:
    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission semantics")
    def test_reason_names_the_predicate(self, tmp_path: Path):
        path = tmp_path / "cfg" / "config.toml"
        path.parent.mkdir()
        path.write_text("")
        path.chmod(0o666)
        with pytest.raises(env_loading.ConfigNotTrusted) as excinfo:
            env_loading.read_trusted_config(path)
        assert "world-writable" in excinfo.value.reason
        assert excinfo.value.logged


class TestConfigNotTrusted:
    def test_carries_reason(self):
        exc = env_loading.ConfigNotTrusted("because")
        assert exc.reason == "because"
        assert "because" in str(exc)
        assert isinstance(exc, Exception)
        assert not isinstance(exc, (OSError, ValueError))


def _seam_outcome(path: Path) -> str:
    """What the shared seam says about ``path``: refused / invalid / missing / ok."""
    try:
        text = env_loading.read_trusted_config(path)
    except env_loading.ConfigNotTrusted:
        return "refused"
    if text is None:
        return "missing"
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return "invalid"
    return "ok"


def _invalid_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cfg" / "config.toml"
    path.parent.mkdir()
    path.write_text("this is = = not toml\n")
    path.chmod(0o600)
    return path


def _missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return tmp_path / "cfg" / "config.toml"


def _valid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cfg" / "config.toml"
    path.parent.mkdir()
    path.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "42"\n')
    path.chmod(0o600)
    return path


class TestReaderAndSeamAgree:
    """`load_global_config` warns and ignores exactly when the seam raises
    `ConfigNotTrusted` or `TOMLDecodeError`; a missing file is silent."""

    @pytest.mark.parametrize(
        "build",
        [
            *TRUST_REFUSAL_CASES,
            pytest.param(_invalid_toml, id="invalid-toml"),
            pytest.param(_missing, id="missing"),
            pytest.param(_valid, id="valid"),
        ],
    )
    def test_loader_warns_iff_seam_refuses(self, build, tmp_path: Path, monkeypatch, caplog):
        path = build(tmp_path, monkeypatch)
        # Bypass the env var: it cannot carry an embedded NUL.
        monkeypatch.setattr(env_loading, "resolve_global_config_path", lambda: path)
        monkeypatch.delenv("PIPECAT_HUB_STALE_AFTER_DAYS", raising=False)
        outcome = _seam_outcome(path)
        caplog.clear()  # count only the loader's own warnings
        with caplog.at_level("WARNING"):
            applied = env_loading.load_global_config()
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        warned = bool(warnings)
        if outcome in ("refused", "invalid"):
            assert len(warnings) == 1, [r.getMessage() for r in warnings]  # once, not twice
            assert applied == {}
            assert "PIPECAT_HUB_STALE_AFTER_DAYS" not in os.environ
        elif outcome == "missing":
            assert not warned
            assert applied == {}
        else:
            assert not warned
            assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "42"

    def test_unresolvable_path_never_reaches_the_seam(self, monkeypatch, caplog):
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", "")
        monkeypatch.setattr(
            env_loading,
            "read_trusted_config",
            lambda p: pytest.fail("seam must not be reached for an unresolvable path"),
        )
        with caplog.at_level("WARNING"):
            applied = env_loading.load_global_config()
        assert applied == {}
        # The only log is the resolver's own warning.
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert warnings
        assert all("PIPECAT_HUB_CONFIG_FILE" in r.getMessage() for r in warnings)


_KEY = "PIPECAT_HUB_STALE_AFTER_DAYS"


class TestEnvProvenance:
    """Parent Decision 9: `load_env_layers()` returns the layer that supplied
    each key's FINAL NON-BLANK value; blank/absent keys are omitted. One test id
    per row of the plan's provenance table."""

    def _run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        env: str | None = None,
        dotenv: str | None = None,
        toml: str | None = None,
    ) -> dict[str, env_loading.ProvenanceLayer]:
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        monkeypatch.chdir(project_dir)
        # Isolate the fixture's PIPECAT_HUB_CONFIG_FILE from the map: point at
        # the real config file (or an absent default) and report on `_KEY` only.
        monkeypatch.delenv(_KEY, raising=False)
        if env is not None:
            monkeypatch.setenv(_KEY, env)
        if dotenv is not None:
            (project_dir / ".env").write_text(f"{_KEY}={dotenv}\n")
        if toml is not None:
            config_file = tmp_path / "config.toml"
            config_file.write_text(f'{_KEY} = "{toml}"\n')
            config_file.chmod(0o600)
            _use_config_file(monkeypatch, config_file)
        return env_loading.load_env_layers()

    def test_real_env_non_blank(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, env="7")[_KEY] == "env"

    def test_real_env_blank_alone_is_omitted(self, tmp_path, monkeypatch):
        assert _KEY not in self._run(tmp_path, monkeypatch, env="")

    def test_real_env_whitespace_only_alone_is_omitted(self, tmp_path, monkeypatch):
        assert _KEY not in self._run(tmp_path, monkeypatch, env="   ")

    def test_dotenv_non_blank(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, dotenv="7")[_KEY] == ".env"

    def test_dotenv_blank_alone_is_omitted(self, tmp_path, monkeypatch):
        assert _KEY not in self._run(tmp_path, monkeypatch, dotenv="")

    def test_dotenv_blank_then_config_toml_non_blank_is_config_toml(self, tmp_path, monkeypatch):
        """The overlap row: `.env` sets the key blank, then `config.toml` sets it
        non-blank. Breaking the overlap merge (a later layer's value not
        replacing an earlier blank) makes this fail."""
        prov = self._run(tmp_path, monkeypatch, dotenv="", toml="45")
        assert prov[_KEY] == "config.toml"
        assert os.environ[_KEY] == "45"

    def test_blank_env_dotenv_and_config_toml_is_config_toml(self, tmp_path, monkeypatch):
        prov = self._run(tmp_path, monkeypatch, env="", dotenv="9", toml="45")
        assert prov[_KEY] == "config.toml"

    def test_config_toml_alone(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, toml="45")[_KEY] == "config.toml"

    def test_dotenv_non_blank_beats_config_toml(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, dotenv="9", toml="45")[_KEY] == ".env"

    def test_real_env_non_blank_beats_dotenv_and_config_toml(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, env="7", dotenv="9", toml="45")[_KEY] == "env"

    def test_no_layer_gives_empty_map(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PIPECAT_HUB_CONFIG_FILE", raising=False)
        monkeypatch.setattr(env_loading, "DEFAULT_CONFIG_PATH", tmp_path / "absent" / "c.toml")
        assert self._run(tmp_path, monkeypatch) == {}

    def test_only_hub_keys_appear(self, tmp_path, monkeypatch):
        monkeypatch.setenv("UNRELATED_VAR", "x")
        assert "UNRELATED_VAR" not in self._run(tmp_path, monkeypatch, env="7")
