"""Unit tests for CLI helpers."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from pipecat_context_hub import cli as cli_module
from pipecat_context_hub.cli import (
    _OPT_IN_ENABLED_VALUES,
    _debug_probe_enabled,
    _delete_local_index_storage,
    _log_serve_cwd,
    _prewarm_models,
    _print_refresh_summary,
    _prune_enabled,
    _safe_hr,
    _warmup_enabled,
    _write_serve_debug_probe,
    main,
)
from pipecat_context_hub.shared.index_metadata import METADATA_CONTRACT_VERSION
from pipecat_context_hub.services.ingest.github_ingest import CloneResult, TagNotFoundError
from pipecat_context_hub.services.ingest.pipecat_versions import FrameworkVersion
from pipecat_context_hub.shared import env_loading
from pipecat_context_hub.shared.index_metadata import DOCS_HASH_KEY, repo_sha_key
from pipecat_context_hub.shared.config import HubConfig
from pipecat_context_hub.shared.env_loading import load_global_config
from pipecat_context_hub.shared.paths import redact_home as _redact_home


@pytest.fixture(autouse=True)
def _hermetic_refresh_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep `refresh`'s lock and free-disk preflight off the developer's machine.

    Many tests here invoke `refresh` against a mocked `IndexStore` without
    choosing a data dir. `refresh` now takes a real `refresh.lock` and checks
    real free space in that dir, so left alone those tests would create
    `~/.pipecat-context-hub/refresh.lock`, fail whenever the developer has a
    real `refresh` running ("already running"), and fail on a nearly-full disk.
    Tests that pick their own data dir or threshold simply override these.
    The default data dir is redirected via `Path.home` rather than
    `PIPECAT_HUB_DATA_DIR`, because a real env var would outrank the `.env` /
    `config.toml` data-dir sources several tests here deliberately exercise.
    """
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "isolated-home")
    monkeypatch.setenv("PIPECAT_HUB_MIN_FREE_GB", "0")


class TestWriteServeDebugProbe:
    """`_write_serve_debug_probe()` must never crash `serve` on failure —
    including when `Path.home()` itself raises (RuntimeError, not OSError),
    a gap the original `except OSError` clause missed."""

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="the probe write is O_NOFOLLOW-gated (see cli.py's "
        "_write_serve_debug_probe) and os.O_NOFOLLOW does not exist on "
        "Windows, so the function deliberately skips writing there — see "
        "test_probe_skipped_without_o_nofollow_on_windows for that path.",
    )
    def test_writes_probe_file(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _write_serve_debug_probe()
        probe_path = tmp_path / ".cache" / "pipecat-context-hub" / "serve-debug.log"
        assert probe_path.is_file()
        logger.info.assert_called_once()

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="pins the deliberate Windows-only skip path (no O_NOFOLLOW); "
        "see test_writes_probe_file for the POSIX behavior this platform "
        "doesn't share.",
    )
    def test_probe_skipped_without_o_nofollow_on_windows(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _write_serve_debug_probe()  # must not raise
        probe_path = tmp_path / ".cache" / "pipecat-context-hub" / "serve-debug.log"
        assert not probe_path.exists()
        logger.warning.assert_called_once()

    def test_path_home_runtime_error_is_swallowed(self, monkeypatch):
        """Path.home() raises RuntimeError (not OSError) when the home
        directory can't be determined — the probe must log and swallow this,
        not propagate it and crash serve."""

        def _raise_no_home():
            raise RuntimeError("Could not determine home directory.")

        monkeypatch.setattr(Path, "home", _raise_no_home)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _write_serve_debug_probe()  # must not raise
        logger.warning.assert_called_once()

    def test_mkdir_oserror_is_swallowed(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(
            Path,
            "mkdir",
            MagicMock(side_effect=OSError("permission denied")),
        )
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _write_serve_debug_probe()  # must not raise
        logger.warning.assert_called_once()

    def test_failure_log_does_not_leak_the_unredacted_home_path(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        """Round-9 finding #3: the failure path used `logger.exception`, whose
        traceback carried the absolute `~/.cache/pipecat-context-hub/…` path —
        bypassing the redaction the success path and `_log_serve_cwd` both
        apply, in exactly the stderr lines operators are asked to paste into
        bug reports. The failure must be reported without the raw home path
        (and therefore without the OS username) anywhere in the record.
        """
        home = tmp_path / "home-dir"
        (home / ".cache" / "pipecat-context-hub").mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        # OSError's __str__ appends the filename it failed on — the same shape
        # of leak the traceback had, so this also pins the message redaction.
        monkeypatch.setattr(
            os,
            "open",
            MagicMock(
                side_effect=OSError(
                    13,
                    "Permission denied",
                    str(home / ".cache" / "pipecat-context-hub" / "serve-debug.log"),
                )
            ),
        )
        with caplog.at_level("WARNING"):
            _write_serve_debug_probe()  # must not raise
        assert caplog.records, "the failure must still be reported"
        rendered = "\n".join(
            r.getMessage() + ("\n" + str(r.exc_info) if r.exc_info else "") for r in caplog.records
        )
        assert str(home) not in rendered
        assert "~" in rendered


class TestRedactHome:
    """Tests for the home-directory redaction helper used in startup telemetry."""

    def test_replaces_home_prefix_with_tilde(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        nested = tmp_path / "Library" / "Application Support" / "hub" / "data"
        assert _redact_home(nested) == "~" + str(nested)[len(str(tmp_path)) :]

    def test_exact_home_path_becomes_tilde(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        assert _redact_home(tmp_path) == "~"

    def test_non_home_path_unchanged(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        unrelated = Path("/var/lib/hub/data")
        assert _redact_home(unrelated) == str(unrelated)

    def test_sibling_of_home_not_redacted(self, monkeypatch, tmp_path: Path):
        # /home/alice should not match /home/alicebob as a prefix.
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "alice")
        (tmp_path / "alice").mkdir()
        sibling = tmp_path / "alicebob" / "data"
        assert _redact_home(sibling) == str(sibling)

    def test_accepts_string_input(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        assert _redact_home(str(tmp_path / "foo")) == "~" + os.sep + "foo"


_DEFAULT_REPOS = HubConfig().sources.repos
_DEFAULT_REPO_COUNT = len(_DEFAULT_REPOS)


def _sha_metadata(sha: str = "abc123", repos: list[str] | None = None) -> dict[str, str]:
    """Build commit_sha metadata dict for all default repos."""
    repos = repos or _DEFAULT_REPOS
    return {f"repo:{r}:commit_sha": sha for r in repos}


def _batched_delete_keys(mock_store) -> set[str]:
    """Every key ever passed as `delete_keys=` to `set_metadata_batch`.

    `_delete_repo_index_data` clears its bookkeeping keys via one atomic
    `set_metadata_batch({}, delete_keys=[...])` call rather than sequential
    `delete_metadata` calls, so tests assert against this instead."""
    return {
        key
        for call in mock_store.set_metadata_batch.call_args_list
        for key in call.kwargs.get("delete_keys", ())
    }


class TestRefreshCommand:
    """Tests for the refresh command's incremental skip logic."""

    @pytest.fixture(autouse=True)
    def _mock_deprecation_map(self):
        """Avoid touching the registry/filesystem during refresh tests."""
        with patch(
            "pipecat_context_hub.services.ingest.deprecation_map.build_deprecation_map_from_registry",
            return_value=MagicMock(entries={}, save=MagicMock()),
        ):
            yield

    def _make_mocks(self):
        """Create shared mock objects for refresh tests."""
        mock_index_store = MagicMock()
        mock_index_store.vector_empty = False  # a healthy index, not an empty vector half
        mock_index_store.get_metadata = MagicMock(return_value=None)
        mock_index_store.set_metadata = MagicMock()
        mock_index_store.delete_metadata = MagicMock()
        mock_index_store.get_all_metadata = MagicMock(return_value={})
        mock_index_store.delete_by_content_type = AsyncMock(return_value=0)
        mock_index_store.delete_by_repo = AsyncMock(return_value=0)
        # A real dict, not the auto-created MagicMock: `refresh` compares
        # per-repo record counts numerically (`pre_counts.get(slug, 0) > 0`
        # gates both the prune-skip warning and the unchanged-SHA shortcut),
        # and a MagicMock has no ordering against int.
        #
        # Populated for every configured repo because an indexed repo is the
        # baseline these tests assume: as of round-10 finding #2 the
        # unchanged-SHA skip also requires records to exist, so an empty dict
        # would mean "SHA matches but the index is empty", forcing a re-ingest
        # in every test that only meant to say "nothing changed".
        mock_index_store.get_counts_by_repo = MagicMock(
            return_value={r: 13 for r in _DEFAULT_REPOS}
        )
        mock_index_store.get_index_stats = MagicMock(
            return_value={
                "counts_by_type": {"doc": 100, "code": 200},
                "total": 300,
                "commit_shas": [],
            }
        )
        mock_index_store.reset = MagicMock()
        mock_index_store.close = MagicMock()

        mock_crawler = MagicMock()
        mock_crawler.fetch_llms_txt = AsyncMock(
            return_value="# Page\nSource: https://example.com\nContent here"
        )
        mock_crawler.ingest = AsyncMock(return_value=MagicMock(records_upserted=10, errors=[]))
        mock_crawler.close = AsyncMock()

        mock_github = MagicMock()
        mock_github.clone_or_fetch = MagicMock(
            return_value=CloneResult(Path("/tmp/repo"), "abc123", None)
        )
        mock_github.ingest = AsyncMock(return_value=MagicMock(records_upserted=20, errors=[]))

        mock_source_ingester = MagicMock()
        mock_source_ingester.ingest = AsyncMock(
            return_value=MagicMock(records_upserted=5, errors=[])
        )

        return mock_index_store, mock_crawler, mock_github, mock_source_ingester

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_force_flag_bypasses_skip(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """--force bypasses all skip logic even when hashes match."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # Simulate matching hash/SHA (would skip without --force)
        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0
        # Forced refresh deletes + re-adds everything: the graph is compacted after.
        mock_store.compact_vector.assert_called_once()
        # With --force, docs should be re-ingested despite matching hash
        mock_crawler.ingest.assert_called_once()
        # With --force, repos should be re-ingested despite matching SHA
        assert mock_github.ingest.call_count == _DEFAULT_REPO_COUNT

    def _live_metadata(self, mock_store, meta: dict[str, str]) -> None:
        """Back the mock store's metadata calls with the mutable *meta* dict."""

        def batch(pairs: dict[str, str], *, delete_keys: Any = ()) -> None:
            meta.update(pairs)
            for key in delete_keys:
                meta.pop(key, None)

        mock_store.get_metadata = MagicMock(side_effect=meta.get)
        mock_store.get_all_metadata = MagicMock(side_effect=lambda: dict(meta))
        mock_store.set_metadata = MagicMock(side_effect=meta.__setitem__)
        mock_store.delete_metadata = MagicMock(side_effect=lambda key: meta.pop(key, None))
        mock_store.set_metadata_batch = MagicMock(side_effect=batch)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_vector_half_created_beside_skip_markers_reingests_them(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Regression (store.py:81): with no keyword records the open created
        the vector half without reporting a loss, so a plain refresh skipped
        docs on a surviving ``docs:content_hash`` and left them unindexed."""
        import hashlib

        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_store.vector_empty = True  # no keyword records, but the vector half opened empty
        mock_store.get_counts_by_repo = MagicMock(return_value={})
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        content = "# Page\nSource: https://example.com\nContent here"
        meta = {
            "docs:content_hash": hashlib.sha256(content.encode()).hexdigest(),
            **_sha_metadata("abc123"),
        }
        self._live_metadata(mock_store, meta)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        mock_crawler.ingest.assert_called_once()  # not skipped as unchanged
        assert mock_github.ingest.call_count == _DEFAULT_REPO_COUNT

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_lost_vector_rebuild_keeps_repo_markers_and_retries_failed_sources(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Regression (cli.py:133): after a lost-vector rebuild every
        ``repo:*:commit_sha`` key was deleted, so an unconfigured repo was
        orphaned from the stale-repo cleanup (and a tainted one from its
        purge). Repo markers now survive; a source this run fails to fetch is
        still re-ingested next run (docs hash dropped, repo flagged)."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_store.vector_empty = True
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        mock_crawler.fetch_llms_txt = AsyncMock(side_effect=RuntimeError("docs offline"))
        failing = _DEFAULT_REPOS[-1]

        def clone(slug: str, *_args: Any, **_kwargs: Any) -> CloneResult:
            if slug == failing:
                raise RuntimeError("network down")
            return CloneResult(Path("/tmp/repo"), "abc123", None)

        mock_github.clone_or_fetch = MagicMock(side_effect=clone)
        meta = {
            "docs:content_hash": "old",
            "repo:gone/repo:commit_sha": "old",
            **_sha_metadata("abc123"),
        }
        self._live_metadata(mock_store, meta)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force", "--prune"])

        assert result.exit_code == 0, result.output
        # The unconfigured repo was still found, so --prune removed it.
        mock_store.delete_by_repo.assert_any_await("gone/repo")
        # Failed this run: next plain refresh must not skip them.
        assert "docs:content_hash" not in meta
        assert meta[f"repo:{failing}:commit_sha"] == "abc123"
        assert meta[f"repo:{failing}:vector_empty"] == "1"
        assert f"repo:{failing}:cleanup_failed" not in meta  # no cleanup failed
        # Re-ingested this run: flag cleared again; pruned repo leaves none.
        assert f"repo:{_DEFAULT_REPOS[0]}:vector_empty" not in meta
        assert not [k for k in meta if k.startswith("repo:gone/repo:")]

    @pytest.mark.parametrize("fatal", [None, "corrupt", "swap"])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_compaction_failure_is_fatal_only_for_a_corrupt_graph(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        fatal,
        tmp_path,
        monkeypatch,
    ):
        """Regression (cli.py:1822): compaction is best effort, but an HNSW guard
        failure during it means a runaway/corrupt graph, which stops the refresh
        (exit 2, no completion metadata) as it does everywhere else. So does a
        swap whose rollback also failed (vector.py:549): no readable collection
        is left, so refresh must not report success."""
        from pipecat_context_hub.services.index.errors import (
            CompactionSwapError,
            CorruptHnswGraphError,
        )

        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        mock_store.compact_vector.side_effect = {
            None: RuntimeError("compaction hiccup"),
            "corrupt": CorruptHnswGraphError(tmp_path, reason="corrupt persisted HNSW"),
            "swap": CompactionSwapError(tmp_path),
        }[fatal]

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force"])

        if fatal:
            assert result.exit_code == 2
            mock_store.set_metadata_batch.assert_not_called()
        else:
            assert result.exit_code == 0
            mock_store.set_metadata_batch.assert_called_once()
        mock_store.close.assert_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_skip_when_sha_matches(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Refresh skips unchanged sources when hashes/SHAs match."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0
        # Docs should be skipped (matching hash)
        mock_crawler.ingest.assert_not_called()
        # Repos should be skipped (matching SHA)
        mock_github.ingest.assert_not_called()
        mock_source.ingest.assert_not_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_matching_sha_with_no_indexed_records_re_ingests(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Round-10 finding #2: the unchanged-SHA shortcut trusted the stored
        ``repo:<slug>:commit_sha`` key as proof that the repo's records are in
        the index. They can diverge — a repo left unconfigured for a run keeps
        its SHA key while its records are gone (or were never written), and an
        interrupted delete can strip records without touching metadata. Taking
        the shortcut then leaves the repo silently absent from the index until
        someone runs ``--force``. Skipping now requires records to actually
        exist.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        meta = _sha_metadata("abc123")
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))
        # Every configured repo's SHA matches, but one of them has no indexed
        # records at all.
        counts = {r: 11 for r in _DEFAULT_REPOS}
        counts[_DEFAULT_REPOS[0]] = 0
        mock_store.get_counts_by_repo = MagicMock(return_value=counts)

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
            result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        # Only the record-less repo is re-ingested; the rest still skip.
        assert mock_github.ingest.call_count == 1
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert deleted_repos == [_DEFAULT_REPOS[0]]
        assert "no indexed records" in caplog.text

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_recovered_repo_forces_reingest_even_when_sha_matches(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A repo whose corrupt clone was recovered must be re-ingested even
        when its remote SHA matches the stored one — otherwise the index
        keeps reflecting the empty/broken prior state."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # Mark every configured repo as recovered this run.
        config = HubConfig()
        recovered = set(config.sources.effective_repos)
        mock_github.recovered_repos = recovered

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        # Docs hash still matches — docs path untouched.
        mock_crawler.ingest.assert_not_called()
        # But every recovered repo must be re-ingested despite matching SHA.
        assert mock_github.ingest.call_count == _DEFAULT_REPO_COUNT
        assert mock_source.ingest.call_count == _DEFAULT_REPO_COUNT

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_full_ingest_when_sha_differs(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Refresh re-ingests when stored SHA differs from current."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # Stored SHA is old, current is different
        meta = {"docs:content_hash": "old-hash", **_sha_metadata("old-sha")}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0
        # Different hash → docs re-ingested
        mock_crawler.ingest.assert_called_once()
        # Different SHA → repos re-ingested (once per changed repo)
        assert mock_github.ingest.call_count == _DEFAULT_REPO_COUNT

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_docs_hash_not_stored_on_ingest_error(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Docs content hash is not cached when ingest returns errors."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # Docs ingest returns errors (e.g. upsert failure)
        mock_crawler.ingest = AsyncMock(
            return_value=MagicMock(records_upserted=0, errors=["Upsert failed"]),
        )
        # Repos unchanged so they don't interfere
        mock_store.get_metadata = MagicMock(
            side_effect=lambda key: _sha_metadata("abc123").get(key)
        )

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0
        # docs:content_hash should NOT have been stored
        set_calls = {call.args[0] for call in mock_store.set_metadata.call_args_list}
        assert "docs:content_hash" not in set_calls

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_index_corruption_aborts_refresh(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A mid-run HNSW-guard failure stops the refresh with exit 2.

        Regression: the ingesters used to swallow it into a per-source error,
        so the refresh kept writing every remaining source into the corrupt
        index and exited 0.
        """
        from pipecat_context_hub.services.index.errors import IncompatibleIndexFormatError

        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        mock_crawler.ingest = AsyncMock(
            side_effect=IncompatibleIndexFormatError(
                tmp_path, reason="corrupt persisted HNSW segment x"
            )
        )

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 2, result.output
        mock_github.ingest.assert_not_called()
        mock_source.ingest.assert_not_called()
        mock_store.set_metadata_batch.assert_not_called()
        mock_store.close.assert_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_repo_sha_not_stored_on_ingest_error(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Repo commit SHA is not cached when code/source ingest has errors."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # GitHub ingest returns errors for any repo
        mock_github.ingest = AsyncMock(
            return_value=MagicMock(records_upserted=0, errors=["clone failed"]),
        )
        # Docs unchanged
        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        mock_store.get_metadata = MagicMock(
            side_effect=lambda key: {
                "docs:content_hash": content_hash,
            }.get(key)
        )

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0
        # repo:*:commit_sha should NOT have been stored as a clean marker for
        # changed repos with errors
        set_calls = {call.args[0] for call in mock_store.set_metadata.call_args_list}
        for repo in _DEFAULT_REPOS:
            assert f"repo:{repo}:commit_sha" not in set_calls
        # Failed repos keep a marker (cleanup finds them by it) but are
        # flagged delete-pending, so the next refresh retries them (P1)
        batched = {
            key: value
            for call in mock_store.set_metadata_batch.call_args_list
            for key, value in call.args[0].items()
        }
        for repo in _DEFAULT_REPOS:
            assert batched[f"repo:{repo}:commit_sha"] == "abc123"
            assert batched[f"repo:{repo}:cleanup_failed"] == "1"

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_force_failed_repo_invalidates_cached_sha(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """--force with ingest failure flags the repo so next refresh retries."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # GitHub ingest fails
        mock_github.ingest = AsyncMock(
            return_value=MagicMock(records_upserted=0, errors=["transient error"]),
        )
        # SHA matches (would skip without --force), but --force overrides
        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        self._live_metadata(mock_store, meta)

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0
        # Failed repos keep their marker but are flagged, so the unchanged-skip
        # shortcut cannot take them on the next plain refresh
        for repo in _DEFAULT_REPOS:
            assert meta[f"repo:{repo}:commit_sha"] == "abc123"
            assert meta[f"repo:{repo}:cleanup_failed"] == "1"
        mock_github.ingest.reset_mock()
        result = runner.invoke(main, ["refresh"])
        assert result.exit_code == 0
        assert mock_github.ingest.call_count == _DEFAULT_REPO_COUNT

    @pytest.mark.parametrize("failure", ["checkout", "delete", "ingest"])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_failed_repo_stays_discoverable_by_prune(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        failure,
        tmp_path,
        monkeypatch,
    ):
        """Regression (cli.py:1794): a changed repo whose refresh failed lost
        its commit marker while it could still hold records, so once it was
        dropped from configuration no `--prune` could find it to purge them."""
        extra = "extra-org/flaky-repo"
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_store.get_counts_by_repo = MagicMock(
            return_value={**{r: 13 for r in _DEFAULT_REPOS}, extra: 7}
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        if failure == "checkout":
            mock_github.checkout_commit = MagicMock(
                side_effect=lambda path, sha: (_ for _ in ()).throw(RuntimeError("checkout"))
            )
        elif failure == "delete":
            mock_store.delete_by_repo = AsyncMock(side_effect=RuntimeError("delete"))
        else:
            mock_github.ingest = AsyncMock(
                return_value=MagicMock(records_upserted=0, errors=["ingest"])
            )
        meta = {**_sha_metadata("abc123"), f"repo:{extra}:commit_sha": "old111"}
        self._live_metadata(mock_store, meta)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_EXTRA_REPOS", extra)

        result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        # The records it may still hold describe the last indexed commit.
        assert meta[f"repo:{extra}:commit_sha"] == "old111"
        assert meta[f"repo:{extra}:cleanup_failed"] == "1"

        # Dropped from configuration before a successful retry: --prune must
        # still find it.
        monkeypatch.delenv("PIPECAT_HUB_EXTRA_REPOS")
        mock_store.delete_by_repo = AsyncMock(return_value=0)
        result = CliRunner().invoke(main, ["refresh", "--prune"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_any_await(extra)
        assert not [k for k in meta if k.startswith(f"repo:{extra}:")]

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_removed_repo_cleaned_up_with_prune(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Repos no longer in effective_repos have their data and SHA
        cleaned up — opt-in via --prune as of dev plan Phase 4 (see
        TestPruneSafety for the new no-prune default and TestRefreshCommand
        equivalents there); this test previously asserted unconditional
        deletion, which was the exact behavior Phase 4 changed."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # Simulate a previously-indexed repo that is no longer configured
        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        all_meta = {**_sha_metadata("abc123"), "repo:old-org/removed-repo:commit_sha": "def456"}
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        meta = {"docs:content_hash": content_hash, **all_meta}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--prune"])

        assert result.exit_code == 0
        # The removed repo should be cleaned up
        mock_store.delete_by_repo.assert_any_call("old-org/removed-repo")
        assert "repo:old-org/removed-repo:commit_sha" in _batched_delete_keys(mock_store)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    @patch("pipecat_context_hub.cli._delete_local_index_storage")
    def test_reset_index_forces_full_rebuild(
        self,
        mock_delete_storage,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """--reset-index should wipe state and force a full re-ingest."""
        events: list[str] = []
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_delete_storage.side_effect = lambda *_args, **_kwargs: events.append("delete")

        def _record_store(*_args, **_kwargs):
            events.append("store")
            return mock_store

        mock_is_cls.side_effect = _record_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code == 0
        mock_delete_storage.assert_called_once()
        assert events[:2] == ["delete", "store"]
        mock_store.reset.assert_not_called()
        mock_crawler.ingest.assert_called_once()
        assert mock_github.ingest.call_count == _DEFAULT_REPO_COUNT
        mock_store.close.assert_called_once()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_tainted_ref_skips_refresh_and_keeps_last_known_good(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A tainted upstream HEAD should be skipped without deleting a safe cached SHA."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_github.clone_or_fetch.side_effect = lambda repo_slug, _checkout=False, tag=None: (
            CloneResult(
                Path(f"/tmp/{repo_slug.replace('/', '_')}"),
                "badcafe" if repo_slug == "pipecat-ai/pipecat" else "abc123",
                tag,
            )
        )
        mock_ref_tainted.side_effect = lambda _repo_path, sha, _refs: sha == "badcafe"

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        # Override pipecat with a good known SHA (not the tainted one)
        meta["repo:pipecat-ai/pipecat:commit_sha"] = "good123"
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REFS", "pipecat-ai/pipecat@badcafe")
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0
        mock_github.ingest.assert_not_called()
        mock_source.ingest.assert_not_called()
        mock_store.delete_by_repo.assert_not_called()
        # delete_metadata should not have been called for any repo SHA keys;
        # the only allowed call is clearing framework_version when not pinned.
        for call in mock_store.delete_metadata.call_args_list:
            assert call.args[0] == "framework_version", (
                f"Unexpected delete_metadata call: {call.args[0]}"
            )
        set_calls = {call.args[0] for call in mock_store.set_metadata.call_args_list}
        assert "repo:pipecat-ai/pipecat:commit_sha" not in set_calls

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_tainted_ref_removes_indexed_tainted_sha(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """If the cached SHA is also tainted, local records are removed."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_github.clone_or_fetch.side_effect = lambda repo_slug, _checkout=False, tag=None: (
            CloneResult(
                Path(f"/tmp/{repo_slug.replace('/', '_')}"),
                "badcafe" if repo_slug == "pipecat-ai/pipecat" else "abc123",
                tag,
            )
        )
        mock_ref_tainted.side_effect = lambda _repo_path, sha, _refs: sha == "badcafe"

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        # Override pipecat with the tainted SHA to trigger removal
        meta["repo:pipecat-ai/pipecat:commit_sha"] = "badcafe"
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REFS", "pipecat-ai/pipecat@badcafe")
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0
        mock_store.delete_by_repo.assert_any_call("pipecat-ai/pipecat")
        assert "repo:pipecat-ai/pipecat:commit_sha" in _batched_delete_keys(mock_store)
        mock_github.ingest.assert_not_called()
        mock_source.ingest.assert_not_called()
        set_calls = {call.args[0] for call in mock_store.set_metadata.call_args_list}
        assert "repo:pipecat-ai/pipecat:commit_sha" not in set_calls

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_tainted_ref_delete_failure_preserves_retry_metadata(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Round 6 Gate 1/Codex Finding #1 (High): this inline tainted-ref
        cleanup site (indexed ref is *also* tainted -> purge local records) is
        a third `delete_by_repo` call site distinct from
        `_delete_repo_index_data`. Before the fix, a failed
        `index_store.delete_by_repo` here was caught and logged but execution
        fell through unconditionally to the metadata deletes anyway -- wiping
        `stored_sha_key` and (for the framework repo) both provenance keys
        even though the purge never happened. That leaves a future refresh
        with no bookkeeping trail that this repo's stale/tainted records may
        still be sitting in the index. The fix mirrors
        `_delete_repo_index_data`: metadata deletes only run once
        `delete_by_repo` actually succeeds.

        Round 7 Gate 1/Codex + Architecture Finding #1 (High + Minor,
        converged): this site now calls `_delete_repo_index_data` directly
        instead of duplicating its try/except/else logic, and (like the
        helper's other two call sites) appends a message to `all_errors` on
        failure. Before that fix a failed purge here left
        `last_refresh_error_count=0` even though FTS-side stale tainted
        records could still be retrievable -- this test also asserts that
        failure is now surfaced through the persisted refresh-summary
        metadata batch.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_github.clone_or_fetch.side_effect = lambda repo_slug, _checkout=False, tag=None: (
            CloneResult(
                Path(f"/tmp/{repo_slug.replace('/', '_')}"),
                "badcafe" if repo_slug == "pipecat-ai/pipecat" else "abc123",
                tag,
            )
        )
        mock_ref_tainted.side_effect = lambda _repo_path, sha, _refs: sha == "badcafe"

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {
            "docs:content_hash": content_hash,
            **_sha_metadata("abc123"),
            "indexed_framework_version": "1.6.0",
            "indexed_framework_commits_ahead": "0",
        }
        # Both the upstream HEAD and the cached SHA are tainted, so the
        # "indexed ref is also tainted" branch is taken.
        meta["repo:pipecat-ai/pipecat:commit_sha"] = "badcafe"
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))
        mock_store.delete_by_repo = AsyncMock(side_effect=RuntimeError("boom"))

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REFS", "pipecat-ai/pipecat@badcafe")
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        assert result.exception is None
        mock_store.delete_by_repo.assert_any_call("pipecat-ai/pipecat")
        # The failed delete must NOT be followed by metadata deletion --
        # stored_sha_key and both framework provenance keys survive so a
        # future refresh can still discover and retry this repo.
        deleted_keys = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        assert "repo:pipecat-ai/pipecat:commit_sha" not in deleted_keys
        assert "indexed_framework_version" not in deleted_keys
        assert "indexed_framework_commits_ahead" not in deleted_keys
        # The failure is now visible via the refresh summary's error count,
        # not just a log line -- mirroring the other two
        # `_delete_repo_index_data` call sites.
        batch_calls = mock_store.set_metadata_batch.call_args_list
        assert batch_calls, "expected set_metadata_batch to be called"
        metadata_to_set = batch_calls[-1].args[0]
        assert metadata_to_set["last_refresh_error_count"] != "0"
        assert "last_refresh_errored_at" in metadata_to_set
        # Round 9 Finding #3: a failed cleanup also flags the repo so a
        # future unchanged-SHA refresh can't trust `indexed_records > 0`
        # alone (stale FTS rows from the partial delete would otherwise
        # satisfy that check even though the vector store is now empty).
        set_calls = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        assert set_calls.get("repo:pipecat-ai/pipecat:cleanup_failed") == "1"

    @pytest.mark.parametrize("flag", ["cleanup_failed", "vector_empty"])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_cleanup_failed_flag_forces_reingest_and_is_cleared_on_success(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        flag,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Round 9 Finding #3 regression: a repo whose stale cleanup
        previously failed (leaving `repo:<slug>:cleanup_failed` set) must NOT
        take the unchanged-SHA skip shortcut on a subsequent refresh, even
        though `stored_sha == commit_sha` and `indexed_records > 0` (stale
        FTS rows). It must be re-ingested, and once that re-ingest succeeds
        cleanly, the flag must be cleared so future runs can trust the
        shortcut again.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        target_repo = "daily-co/daily-python"

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {
            "docs:content_hash": content_hash,
            **_sha_metadata("abc123"),
            f"repo:{target_repo}:{flag}": "1",
        }
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        ingested_repo_calls: list[str] = []

        def _ingest_side_effect(*, repos, **_kwargs):
            ingested_repo_calls.extend(repos)
            return MagicMock(records_upserted=20, errors=[])

        mock_github.ingest = AsyncMock(side_effect=_ingest_side_effect)
        mock_github.clone_or_fetch.side_effect = lambda repo_slug, _checkout=False, tag=None: (
            CloneResult(Path(f"/tmp/{repo_slug.replace('/', '_')}"), "abc123", tag)
        )

        monkeypatch.chdir(tmp_path)
        with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        # SHA is unchanged and records "exist" (per get_counts_by_repo), but
        # the cleanup_failed flag must force a real re-ingest, not a skip.
        assert target_repo in ingested_repo_calls
        # The flag is written ahead of every delete, so it does not mean a
        # cleanup failed (an aborted refresh leaves it too); the log must not
        # say one did.
        assert "prior cleanup failed" not in caplog.text
        if flag == "cleanup_failed":
            assert "not followed by a clean re-ingest" in caplog.text

        # A clean re-ingest (no errors) must clear the flag.
        deleted_keys = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        assert f"repo:{target_repo}:{flag}" in deleted_keys

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_tainted_framework_does_not_rebuild_deprecation_map(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A tainted framework checkout must not feed the deprecation-map build.

        `prefetched` holds the tainted checkout (populated before the taint
        check), but rebuilding the map from it would publish deprecation data
        derived from content the index never ingested. The last known-good
        map on disk must be left alone instead.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_github.clone_or_fetch.side_effect = lambda repo_slug, _checkout=False, tag=None: (
            CloneResult(
                Path(f"/tmp/{repo_slug.replace('/', '_')}"),
                "badcafe" if repo_slug == "pipecat-ai/pipecat" else "abc123",
                tag,
            )
        )
        mock_ref_tainted.side_effect = lambda _repo_path, sha, _refs: sha == "badcafe"

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        meta["repo:pipecat-ai/pipecat:commit_sha"] = "good123"
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REFS", "pipecat-ai/pipecat@badcafe")
        with patch(
            "pipecat_context_hub.services.ingest.deprecation_map.build_deprecation_map_from_registry"
        ) as mock_build_dep_map:
            mock_build_dep_map.return_value = MagicMock(entries={}, save=MagicMock())
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        mock_build_dep_map.assert_not_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_untainted_framework_still_rebuilds_deprecation_map(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Control case: an untainted, successfully-cloned framework repo
        still rebuilds the map — guards against the fix over-suppressing."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        meta = _sha_metadata("old-sha")
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        with patch(
            "pipecat_context_hub.services.ingest.deprecation_map.build_deprecation_map_from_registry"
        ) as mock_build_dep_map:
            mock_build_dep_map.return_value = MagicMock(entries={}, save=MagicMock())
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        mock_build_dep_map.assert_called_once()

    @pytest.mark.parametrize(
        "argv, expected_tag, expected_pin",
        [
            ([], "latest", "latest"),
            (["--framework-version", "latest"], "latest", "latest"),
            (["--framework-version", ""], "latest", "latest"),
            (["--framework-version", "head"], None, "head"),
            (["--framework-version", "MAIN"], None, "head"),
            (["--framework-version", "v1.2.0"], "v1.2.0", "v1.2.0"),
        ],
    )
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_framework_pin_resolution(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        argv,
        expected_tag,
        expected_pin,
        tmp_path,
        monkeypatch,
    ):
        """The framework repo is pinned to `latest` unless told otherwise.

        `head` (spelled either way) is the only route back to the default
        branch, and reaches `clone_or_fetch` as no tag at all. Every other
        repo is unpinned regardless — a pin is framework-only.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        monkeypatch.delenv("PIPECAT_HUB_FRAMEWORK_VERSION", raising=False)
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", *argv])

        assert result.exit_code == 0, result.output
        tags_by_repo = {
            call.args[0]: call.kwargs["tag"] for call in mock_github.clone_or_fetch.call_args_list
        }
        assert tags_by_repo["pipecat-ai/pipecat"] == expected_tag
        assert all(
            tag is None for slug, tag in tags_by_repo.items() if slug != "pipecat-ai/pipecat"
        )

        batch_calls = mock_store.set_metadata_batch.call_args_list
        assert batch_calls, "expected set_metadata_batch to be called"
        assert batch_calls[-1].args[0]["framework_version"] == expected_pin

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_framework_pin_env_var_overrides_the_default(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The env var still reaches refresh now that the field has a default."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        monkeypatch.setenv("PIPECAT_HUB_FRAMEWORK_VERSION", "head")
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        tags_by_repo = {
            call.args[0]: call.kwargs["tag"] for call in mock_github.clone_or_fetch.call_args_list
        }
        assert tags_by_repo["pipecat-ai/pipecat"] is None

    # ---- Invalid framework pin: invalid input, not a transient failure ----

    _PIN_PATCHES = (
        patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester"),
        patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted"),
        patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester"),
        patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler"),
        patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter"),
        patch("pipecat_context_hub.services.embedding.EmbeddingService"),
        patch("pipecat_context_hub.services.index.store.IndexStore"),
    )

    def _run_with_framework_failure(self, exc, argv, tmp_path, monkeypatch):
        """Invoke `refresh` with the framework repo's clone raising *exc*."""
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in self._PIN_PATCHES]
            mock_si_cls, mock_ref_tainted, mock_gh_cls, mock_dc_cls = (
                mocks[0],
                mocks[1],
                mocks[2],
                mocks[3],
            )
            mock_is_cls = mocks[6]
            mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
            mock_is_cls.return_value = mock_store
            mock_dc_cls.return_value = mock_crawler
            mock_gh_cls.return_value = mock_github
            mock_si_cls.return_value = mock_source
            mock_ref_tainted.return_value = False

            def _clone(slug, checkout=True, tag=None):
                if slug == _FRAMEWORK_REPO:
                    raise exc
                return CloneResult(Path("/tmp/repo"), "abc123", None)

            mock_github.clone_or_fetch = MagicMock(side_effect=_clone)

            monkeypatch.delenv("PIPECAT_HUB_FRAMEWORK_VERSION", raising=False)
            monkeypatch.chdir(tmp_path)
            result = CliRunner().invoke(main, ["refresh", *argv])
            return result, mock_store, mock_crawler

    def test_nonexistent_pin_fails_before_any_indexing_work(self, tmp_path, monkeypatch):
        """A typo'd `--framework-version` is invalid input, so it must abort.

        Regression: this used to be caught as a per-repo clone failure —
        logged as a warning, with the run finishing at exit 0 and the
        framework repo silently left at its previously indexed revision.
        """
        exc = TagNotFoundError(
            "Tag 'nope-xyz' not found in repository. Available tags (latest 5): ['v1.8.1']"
        )
        result, mock_store, mock_crawler = self._run_with_framework_failure(
            exc, ["--framework-version", "nope-xyz"], tmp_path, monkeypatch
        )

        assert result.exit_code == 1, result.output
        assert "nope-xyz" in result.output
        assert "not found" in result.output
        assert "v1.8.1" in result.output, "the available-tags hint must survive"
        # Fail *fast*: the abort precedes the docs crawl, so a typo costs one
        # fetch rather than a full crawl the run then throws away.
        mock_crawler.ingest.assert_not_called()
        mock_store.set_metadata_batch.assert_not_called()

    def test_malformed_pin_is_also_invalid_input(self, tmp_path, monkeypatch):
        """A pin that cannot be a tag at all fails the same way."""
        result, _store, _crawler = self._run_with_framework_failure(
            TagNotFoundError("Invalid tag format: 'bad tag!!'"),
            ["--framework-version", "bad tag!!"],
            tmp_path,
            monkeypatch,
        )
        assert result.exit_code == 1, result.output
        assert "Invalid tag format" in result.output

    def test_transient_framework_failure_stays_tolerant(self, tmp_path, monkeypatch):
        """A network-shaped failure keeps the old behaviour: warn and carry on.

        The point of separating `TagNotFoundError` is that only *invalid input*
        became fatal — a flaky fetch must still leave the other repos indexed.
        """
        result, mock_store, mock_crawler = self._run_with_framework_failure(
            OSError("Connection reset by peer"),
            ["--framework-version", "v1.2.0"],
            tmp_path,
            monkeypatch,
        )

        assert result.exit_code == 0, result.output
        mock_crawler.ingest.assert_called()
        written = mock_store.set_metadata_batch.call_args_list[-1].args[0]
        assert written["last_refresh_error_count"] == "1"
        # ...and the pin is NOT recorded, because it never took effect: the
        # framework records still describe whatever the last good run indexed.
        assert "framework_version" not in written

    def test_transient_framework_failure_warns_pin_not_applied(self, tmp_path, monkeypatch, caplog):
        """Finding #1: a clone/fetch failure for a concrete pin must warn that
        `framework_version` metadata still reports the previous pin, not the
        one just requested -- giving the operator an explicit signal instead
        of silently leaving a stale pin in place."""
        import logging

        with caplog.at_level(logging.WARNING):
            result, _store, _crawler = self._run_with_framework_failure(
                OSError("Connection reset by peer"),
                ["--framework-version", "v1.2.0"],
                tmp_path,
                monkeypatch,
            )

        assert result.exit_code == 0, result.output
        assert any(
            "clone/fetch failed" in record.message and "v1.2.0" in record.message
            for record in caplog.records
        )

    def test_clone_access_failure_logs_the_private_repo_hint(self, tmp_path, monkeypatch, caplog):
        """The path `refresh` actually takes: its own clone loop, not the
        ingester's (which only clones when nothing was prefetched). GitHub shows
        an unreadable private repo as "not found", so the failure must say what
        the hub clones as and what to check."""
        import logging

        from git.exc import GitCommandError

        from pipecat_context_hub.shared.repo_access import clone_failure_message

        exc = GitCommandError(
            ["git", "clone", "--", "url", "/r"], 128, b"remote: Repository not found."
        )
        with caplog.at_level(logging.WARNING):
            result, _store, _crawler = self._run_with_framework_failure(
                exc,
                ["--framework-version", "v1.2.0"],
                tmp_path,
                monkeypatch,
            )

        assert result.exit_code == 0, result.output
        failure = next(
            m for m in (r.getMessage() for r in caplog.records) if "Failed to clone/fetch" in m
        )
        # The shared message, hint line included; its wording is pinned in
        # test_repo_access.py, not here. `str(exc)` itself holds indented lines,
        # so the hint is proved by one more indented line than the first line has.
        first = f"Failed to clone/fetch pipecat-ai/pipecat: {exc}"
        assert failure.strip() == clone_failure_message("pipecat-ai/pipecat", exc)
        assert failure.strip().startswith(first + "\n  ")
        assert failure.strip().count("\n  ") == first.count("\n  ") + 1

    def test_clone_local_permission_failure_gets_no_private_repo_hint(
        self, tmp_path, monkeypatch, caplog
    ):
        """A local disk failure is not a GitHub account problem."""
        import logging

        from pipecat_context_hub.shared.repo_access import clone_failure_message

        exc = OSError("fatal: could not create work tree dir 'x': Permission denied")
        with caplog.at_level(logging.WARNING):
            result, _store, _crawler = self._run_with_framework_failure(
                exc,
                ["--framework-version", "v1.2.0"],
                tmp_path,
                monkeypatch,
            )

        assert result.exit_code == 0, result.output
        failure = next(
            m for m in (r.getMessage() for r in caplog.records) if "Failed to clone/fetch" in m
        )
        assert failure.strip() == clone_failure_message("pipecat-ai/pipecat", exc)
        assert failure.strip() == f"Failed to clone/fetch pipecat-ai/pipecat: {exc}"

    def test_default_pin_costs_no_extra_fetch(self, tmp_path, monkeypatch):
        """`latest` skips the pre-flight — it cannot be typo'd.

        Guards the cost of the fail-fast check: the default path (every plain
        `refresh`) must still fetch the framework repo exactly once.
        """
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in self._PIN_PATCHES]
            mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
            mocks[6].return_value = mock_store
            mocks[3].return_value = mock_crawler
            mocks[2].return_value = mock_github
            mocks[0].return_value = mock_source
            mocks[1].return_value = False

            monkeypatch.delenv("PIPECAT_HUB_FRAMEWORK_VERSION", raising=False)
            monkeypatch.chdir(tmp_path)
            result = CliRunner().invoke(main, ["refresh"])

            assert result.exit_code == 0, result.output
            framework_calls = [
                c for c in mock_github.clone_or_fetch.call_args_list if c.args[0] == _FRAMEWORK_REPO
            ]
            assert len(framework_calls) == 1, framework_calls

    def _run_reset_index_with_pin(self, pin_exc, pin, tmp_path, monkeypatch):
        """Invoke `refresh --reset-index --framework-version <pin>`.

        ``pin_exc`` is raised by the framework repo's ``clone_or_fetch`` (or
        ``None`` for a pin that resolves fine). Returns the result and the
        patched ``_delete_local_index_storage`` mock.
        """
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in self._PIN_PATCHES]
            mock_delete = stack.enter_context(
                patch("pipecat_context_hub.cli._delete_local_index_storage")
            )
            mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
            mocks[6].return_value = mock_store
            mocks[3].return_value = mock_crawler
            mocks[2].return_value = mock_github
            mocks[0].return_value = mock_source
            mocks[1].return_value = False

            def _clone(slug, checkout=True, tag=None):
                if slug == _FRAMEWORK_REPO and pin_exc is not None:
                    raise pin_exc
                return CloneResult(Path("/tmp/repo"), "abc123", tag)

            mock_github.clone_or_fetch = MagicMock(side_effect=_clone)

            monkeypatch.delenv("PIPECAT_HUB_FRAMEWORK_VERSION", raising=False)
            monkeypatch.chdir(tmp_path)
            result = CliRunner().invoke(
                main, ["refresh", "--reset-index", "--framework-version", pin]
            )
            return result, mock_delete

    def test_invalid_pin_with_reset_index_leaves_the_index_intact(self, tmp_path, monkeypatch):
        """A typo'd pin must abort *before* --reset-index destroys the index.

        Regression: the pin pre-flight used to run inside `_run_refresh`, long
        after `_delete_local_index_storage` had already wiped the data dir — so
        `refresh --reset-index --framework-version <typo>` exited 1 having left
        the operator with a completely empty index rather than the one they
        started with.
        """
        result, mock_delete = self._run_reset_index_with_pin(
            TagNotFoundError(
                "Tag 'nope-xyz' not found in repository. Available tags (latest 5): ['v1.8.1']"
            ),
            "nope-xyz",
            tmp_path,
            monkeypatch,
        )

        assert result.exit_code == 1, result.output
        assert "nope-xyz" in result.output
        mock_delete.assert_not_called()

    def test_valid_pin_with_reset_index_still_deletes(self, tmp_path, monkeypatch):
        """Positive control: moving the pre-flight earlier must not disable the reset."""
        result, mock_delete = self._run_reset_index_with_pin(None, "v1.2.0", tmp_path, monkeypatch)

        assert result.exit_code == 0, result.output
        mock_delete.assert_called_once()

    # ---- The recorded pin must describe what the index actually holds ----

    def _run_pinned_refresh(
        self, tmp_path, monkeypatch, *, fail_checkout=False, fail_framework_ingest=False
    ):
        """Run a concrete-pinned refresh, optionally breaking the framework repo.

        Returns ``(written, deleted)`` from the final ``set_metadata_batch``.
        """
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in self._PIN_PATCHES]
            mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
            mocks[6].return_value = mock_store
            mocks[3].return_value = mock_crawler
            mocks[2].return_value = mock_github
            mocks[0].return_value = mock_source
            mocks[1].return_value = False

            mock_github.clone_or_fetch = MagicMock(
                side_effect=lambda slug, checkout=True, tag=None: CloneResult(
                    Path("/tmp/repo"), "abc123", tag
                )
            )
            if fail_checkout:
                mock_github.checkout_commit = MagicMock(
                    side_effect=OSError("cannot reset working tree")
                )
            if fail_framework_ingest:

                async def _ingest(repos=None, prefetched=None, framework_version=None):
                    if repos == [_FRAMEWORK_REPO]:
                        return MagicMock(records_upserted=0, errors=["framework ingest exploded"])
                    return MagicMock(records_upserted=20, errors=[])

                mock_github.ingest = AsyncMock(side_effect=_ingest)

            monkeypatch.delenv("PIPECAT_HUB_FRAMEWORK_VERSION", raising=False)
            monkeypatch.chdir(tmp_path)
            result = CliRunner().invoke(main, ["refresh", "--framework-version", "v1.2.0"])

            assert result.exit_code == 0, result.output
            last = mock_store.set_metadata_batch.call_args_list[-1]
            return last.args[0], list(last.kwargs.get("delete_keys") or [])

    def test_failed_framework_checkout_does_not_record_the_pin(self, tmp_path, monkeypatch):
        """A checkout that never happened must not stamp `framework_version`.

        Regression: `framework_pin_applies` was set in the clone loop, before
        checkout/delete/ingest — so a checkout failure (which leaves the index
        holding the PREVIOUS revision's framework records) still overwrote
        `framework_version` with the new pin. The old records, and therefore
        the old pin, are still what the index holds, so the key is left
        untouched: neither written nor deleted.
        """
        written, deleted = self._run_pinned_refresh(tmp_path, monkeypatch, fail_checkout=True)

        assert "framework_version" not in written
        assert "framework_version" not in deleted

    def test_failed_framework_ingest_clears_the_pin(self, tmp_path, monkeypatch):
        """An errored framework ingest purges its records, so the pin must go.

        Regression: the pin was recorded even though the partial-purge branch
        had just left the framework repo with zero records in the index —
        `framework_version` claimed a revision nothing was indexed at.
        """
        written, deleted = self._run_pinned_refresh(
            tmp_path, monkeypatch, fail_framework_ingest=True
        )

        assert "framework_version" not in written
        assert "framework_version" in deleted

    def test_healthy_pinned_refresh_still_records_the_pin(self, tmp_path, monkeypatch):
        """Positive control: the tightened gate must not withhold a valid pin."""
        written, deleted = self._run_pinned_refresh(tmp_path, monkeypatch)

        assert written["framework_version"] == "v1.2.0"
        assert "framework_version" not in deleted

    def test_failed_framework_ingest_clears_the_provenance_stamp_too(self, tmp_path, monkeypatch):
        """A framework purge must clear the whole framework key set, not the pin alone.

        Regression: only `framework_version` was dropped, leaving
        `indexed_framework_version` / `indexed_framework_commits_ahead` /
        `deprecation_map_commit_sha` standing. `resolve_framework_version`
        reads `indexed_framework_version` FIRST and returns it whenever
        `commits_ahead == 0`, so it never reached the (now absent) pin —
        `check_deprecation` kept confidently reporting a release version for
        an index holding zero framework records. It also inverted
        `_delete_repo_index_data`'s ordering invariant, which exists to stop
        exactly the *pin* being the key left standing alone.
        """
        written, deleted = self._run_pinned_refresh(
            tmp_path, monkeypatch, fail_framework_ingest=True
        )

        for key in (
            "framework_version",
            "indexed_framework_version",
            "indexed_framework_commits_ahead",
            "deprecation_map_commit_sha",
        ):
            assert key in deleted, f"{key} must be cleared alongside the purged records"
            assert key not in written, f"{key} must not be re-stamped after a purge"

    # ---- The pin pre-flight's corrupt-clone recovery must reach the run ----

    def _run_preflight_recovery(self, tmp_path, monkeypatch, *, reset_index=False):
        """Run a concrete-pinned refresh where the PRE-FLIGHT recovers the clone.

        The pre-flight and the main loop legitimately use two different
        ``GitHubRepoIngester`` instances (the shared one needs a writer, hence
        an ``IndexStore``, which cannot exist before ``--reset-index`` runs).
        The class mock therefore hands out two *distinct* instances — matching
        the real code shape — with the corrupt-clone recovery recorded only on
        the pre-flight's, exactly as ``clone_or_fetch``'s per-instance
        ``_recovered_repos`` would do it.

        Returns ``(result, main_github)``.
        """
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in self._PIN_PATCHES]
            if reset_index:
                stack.enter_context(patch("pipecat_context_hub.cli._delete_local_index_storage"))
            mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
            mocks[6].return_value = mock_store
            mocks[3].return_value = mock_crawler
            mocks[0].return_value = mock_source
            mocks[1].return_value = False

            preflight_github = MagicMock()
            # Only the pre-flight instance sees the corrupt clone and repairs
            # it; the main loop's later fetch finds a healthy clone.
            preflight_github.recovered_repos = {_FRAMEWORK_REPO}
            preflight_github.clone_or_fetch = MagicMock(
                return_value=CloneResult(Path("/tmp/repo"), "abc123", "v1.2.0")
            )
            mock_github.recovered_repos = set()
            mock_github.clone_or_fetch = MagicMock(
                side_effect=lambda slug, checkout=True, tag=None: CloneResult(
                    Path("/tmp/repo"), "abc123", tag
                )
            )
            mocks[2].side_effect = [preflight_github, mock_github]

            # Every repo unchanged + docs hash unchanged: without the recovery
            # reaching the shared instance, the framework repo is skipped.
            import hashlib

            content = "# Page\nSource: https://example.com\nContent here"
            meta = {
                "docs:content_hash": hashlib.sha256(content.encode()).hexdigest(),
                **_sha_metadata("abc123"),
            }
            mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

            monkeypatch.delenv("PIPECAT_HUB_FRAMEWORK_VERSION", raising=False)
            monkeypatch.chdir(tmp_path)
            argv = ["refresh", "--framework-version", "v1.2.0"]
            if reset_index:
                argv.insert(1, "--reset-index")
            result = CliRunner().invoke(main, argv)
            return result, mock_github

    def test_preflight_clone_recovery_reaches_the_shared_ingester(self, tmp_path, monkeypatch):
        """A clone repaired by the pre-flight must not vanish from the run.

        Regression: the pre-flight built a throwaway ``GitHubRepoIngester``,
        and ``_recovered_repos`` is per-instance. A corrupt framework clone
        repaired there left ``github.recovered_repos`` empty, so (a) the
        unchanged-SHA skip guard no longer forced the re-ingest it exists to
        force, and (b) the summary's "Recovered N corrupt clone(s)" line —
        the documented Windows corrupt-clone remedy — never printed.
        """
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        result, main_github = self._run_preflight_recovery(tmp_path, monkeypatch)

        assert result.exit_code == 0, result.output
        assert _FRAMEWORK_REPO in main_github.recovered_repos
        assert "Recovered 1 corrupt clone(s)" in result.output
        # ...and the recovery forces the re-ingest the skip guard exists for.
        ingested = [c.kwargs["repos"] for c in main_github.ingest.call_args_list]
        assert [_FRAMEWORK_REPO] in ingested, ingested

    def test_reset_index_does_not_inherit_the_preflight_recovery(self, tmp_path, monkeypatch):
        """`--reset-index` deletes the repaired clone, so nothing was recovered.

        Guards the hand-off from over-reporting: the reset wipes
        `data_dir/repos` between the pre-flight and the main loop, which then
        clones from scratch — carrying the flag across would print a
        "Recovered …" line describing a clone that no longer exists.
        """
        result, main_github = self._run_preflight_recovery(tmp_path, monkeypatch, reset_index=True)

        assert result.exit_code == 0, result.output
        assert main_github.recovered_repos == set()
        assert "corrupt clone(s)" not in result.output

    def test_preflight_clone_result_is_reused_not_repeated(self, tmp_path, monkeypatch):
        """Finding #2: a concrete-pin, non-reset refresh must reuse the
        pre-flight's `clone_or_fetch` result for the framework repo instead
        of calling it again — the pre-flight already cloned/fetched and
        resolved that exact tag."""
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in self._PIN_PATCHES]
            mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
            mocks[6].return_value = mock_store
            mocks[3].return_value = mock_crawler
            mocks[0].return_value = mock_source
            mocks[1].return_value = False

            preflight_github = MagicMock()
            preflight_github.recovered_repos = set()
            preflight_github.clone_or_fetch = MagicMock(
                return_value=CloneResult(Path("/tmp/repo"), "abc123", "v1.2.0")
            )
            mock_github.recovered_repos = set()
            mock_github.clone_or_fetch = MagicMock(
                side_effect=lambda slug, checkout=True, tag=None: CloneResult(
                    Path("/tmp/repo"), "abc123", tag
                )
            )
            mocks[2].side_effect = [preflight_github, mock_github]

            import hashlib

            content = "# Page\nSource: https://example.com\nContent here"
            meta = {
                "docs:content_hash": hashlib.sha256(content.encode()).hexdigest(),
                **_sha_metadata("abc123"),
            }
            mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

            monkeypatch.delenv("PIPECAT_HUB_FRAMEWORK_VERSION", raising=False)
            monkeypatch.chdir(tmp_path)
            result = CliRunner().invoke(main, ["refresh", "--framework-version", "v1.2.0"])

            assert result.exit_code == 0, result.output
            preflight_github.clone_or_fetch.assert_called_once()
            framework_calls = [
                c for c in mock_github.clone_or_fetch.call_args_list if c.args[0] == _FRAMEWORK_REPO
            ]
            assert framework_calls == [], (
                "the shared ingester's clone_or_fetch must not be called "
                f"again for the framework repo; got {framework_calls}"
            )


class TestResetIndexGlobalConfigInteraction(TestRefreshCommand):
    """`refresh --reset-index` through the real (unmocked) code path for
    `_delete_local_index_storage` — config.toml survival + the
    PIPECAT_HUB_DATA_DIR collision guard (dev plan Phase 1, reset-index
    survival). Subclasses TestRefreshCommand to reuse its `_make_mocks()`
    helper and its autouse `_mock_deprecation_map` fixture; every test here
    deliberately does NOT `@patch` `cli._delete_local_index_storage` —
    mocking it would make "config file still exists" vacuously true, since
    nothing would actually be deleted. `test_reset_index_forces_full_rebuild`
    above does mock it and exercises different behavior (event ordering);
    that pattern is not copied here.
    """

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_reset_index_survives_with_real_delete_override_config_path(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """PIPECAT_HUB_CONFIG_FILE override case: config.toml survives a
        real `shutil.rmtree` of a separate PIPECAT_HUB_DATA_DIR (proving the
        real deletion path ran, not a mock)."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        config_dir = tmp_path / "config-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')

        data_dir = tmp_path / "data-home"
        data_dir.mkdir()
        sentinel_file = data_dir / "sentinel.db"
        sentinel_file.write_text("not empty")
        # They belong to indexes in Postgres, which this reset does not rebuild.
        postgres_maps = [
            data_dir / f"deprecation_map_pg_{sha}.json" for sha in ("abcdef1", "2345678")
        ]
        for postgres_map in postgres_maps:
            postgres_map.write_text(f'{{"kept": "{postgres_map.name}"}}')
        # Never gone for a moment either: a server may be reading them.
        before = [postgres_map.stat() for postgres_map in postgres_maps]
        (data_dir / "chroma").mkdir()
        (data_dir / "chroma" / "old.bin").write_text("old")
        links = [data_dir / name for name in ("link", "deprecation_map_pg_abc1234.json")]
        if sys.platform != "win32":
            # Their target cannot even be looked at. Python 3.14 calls that "not a directory".
            for link in links:
                link.symlink_to(tmp_path / "forbidden" / "x")
            for name in ("is_dir", "is_file"):
                look = getattr(Path, name)

                def refused(path: Path, look: Any = look, **options: Any) -> bool:
                    if path in links:
                        raise PermissionError(13, "Permission denied", str(path))
                    return bool(look(path, **options))

                monkeypatch.setattr(Path, name, refused)

        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(config_file))
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.chdir(tmp_path)

        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code == 0, result.output
        for postgres_map in postgres_maps:
            assert postgres_map.read_text() == f'{{"kept": "{postgres_map.name}"}}'
        assert [(m.stat().st_ino, m.stat().st_mtime_ns) for m in postgres_maps] == [
            (stat.st_ino, stat.st_mtime_ns) for stat in before
        ]
        assert not (data_dir / "chroma").exists()
        assert not any(link.is_symlink() for link in links)
        # Config file survives and still loads without error afterward.
        assert config_file.exists()
        load_global_config()
        assert os.environ["PIPECAT_HUB_STALE_AFTER_DAYS"] == "45"
        # The real data directory was actually removed (shutil.rmtree ran,
        # not a mock): our sentinel file is gone.
        assert not sentinel_file.exists()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    def test_reset_index_refuses_to_rebuild_over_undeleted_index_files(
        self, mock_gh_cls, mock_is_cls, tmp_path, monkeypatch
    ):
        """Regression (cli.py:246): the delete ignores errors, so on Windows a
        `serve` holding the index open left files behind and the rebuild ran
        over them. Simulated with an rmtree that deletes nothing."""
        data_dir = tmp_path / "data-home"
        (data_dir / "chroma").mkdir(parents=True)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", lambda *_a, **_k: None)
        monkeypatch.chdir(tmp_path)

        result = CliRunner().invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code == 1, result.output
        assert "could not delete" in result.output
        assert "chroma" in result.output
        mock_is_cls.assert_not_called()  # no rebuild over the leftovers

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    def test_reset_index_refuses_to_rebuild_over_an_undeleted_deprecation_map(
        self, mock_gh_cls, mock_is_cls, tmp_path, monkeypatch
    ):
        """Regression (cli.py:1192): the survivor check covered only the
        keyword database and the vector directory. A surviving
        deprecation_map.json, which a run that does not republish it keeps,
        was served beside the rebuilt index (stale check_deprecation data)."""
        data_dir = tmp_path / "data-home"
        data_dir.mkdir()
        (data_dir / "deprecation_map.json").write_text("{}")
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", lambda *_a, **_k: None)
        monkeypatch.chdir(tmp_path)

        result = CliRunner().invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code == 1, result.output
        assert "could not delete" in result.output
        assert "deprecation_map.json" in result.output
        mock_is_cls.assert_not_called()

    @pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    def test_reset_index_refuses_to_rebuild_over_a_surviving_sqlite_sidecar(
        self, mock_gh_cls, mock_is_cls, tmp_path, monkeypatch, suffix
    ):
        """Regression (config.py:183): a partial delete that removed the keyword
        database but left its WAL, shared-memory or journal file passed the
        survivor check, and SQLite then recovered stale pages into (or refused)
        the rebuilt database."""
        data_dir = tmp_path / "data-home"
        data_dir.mkdir()
        (data_dir / f"metadata.db{suffix}").write_bytes(b"stale")
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", lambda *_a, **_k: None)
        monkeypatch.chdir(tmp_path)

        result = CliRunner().invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code == 1, result.output
        assert "could not delete" in result.output
        assert f"metadata.db{suffix}" in result.output
        mock_is_cls.assert_not_called()

    def test_index_artifact_paths_cover_what_serve_loads(self, tmp_path):
        """The survivor check and the readers share one list of paths."""
        from pipecat_context_hub.shared.config import StorageConfig

        storage = StorageConfig(data_dir=tmp_path)
        assert storage.index_artifact_paths == (
            storage.sqlite_path,
            storage.sqlite_path.with_name(storage.sqlite_path.name + "-wal"),
            storage.sqlite_path.with_name(storage.sqlite_path.name + "-shm"),
            storage.sqlite_path.with_name(storage.sqlite_path.name + "-journal"),
            storage.chroma_path,
            storage.deprecation_map_path,
        )
        assert storage.deprecation_map_path == tmp_path / "deprecation_map.json"

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_reset_index_survives_with_real_delete_default_config_path(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """No-override case: DEFAULT_CONFIG_PATH branch, reached by
        monkeypatching `env_loading.DEFAULT_CONFIG_PATH` (not `Path.home`)
        after explicitly clearing the autouse fixture's nonexistent-sentinel
        default for PIPECAT_HUB_CONFIG_FILE. A precondition assertion runs
        before any CLI invocation so a missed `delenv` or an inert
        monkeypatch (module-attribute-lookup-at-call-time contract violated)
        fails loudly here, rather than letting `--reset-index` silently
        target the developer's real default index.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        config_dir = tmp_path / "config-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')

        data_dir = tmp_path / "data-home"
        data_dir.mkdir()
        sentinel_file = data_dir / "sentinel.db"
        sentinel_file.write_text("not empty")

        # Clear the autouse fixture's sentinel default so the real
        # DEFAULT_CONFIG_PATH branch runs, not the sentinel path.
        monkeypatch.delenv("PIPECAT_HUB_CONFIG_FILE", raising=False)
        monkeypatch.setattr(env_loading, "DEFAULT_CONFIG_PATH", config_file)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.chdir(tmp_path)

        # Precondition: fails loudly, before any shutil.rmtree can run, if
        # either the delenv was missed (sentinel still active) or the
        # DEFAULT_CONFIG_PATH monkeypatch is silently inert.
        assert env_loading.resolve_global_config_path() == config_file

        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code == 0, result.output
        assert config_file.exists()
        assert not sentinel_file.exists()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_reset_index_refuses_colliding_data_dir_before_deletion(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A higher-precedence PIPECAT_HUB_DATA_DIR (real env var here)
        pointing at/above the active config path must make `--reset-index`
        abort clearly before any deletion runs, config file still present.
        This is `_delete_local_index_storage()`'s defense-in-depth guard —
        distinct from `load_global_config()`'s own collision skip, which
        only covers a colliding value that originates inside config.toml
        itself.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        config_dir = tmp_path / "config-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')

        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(config_file))
        # Collides: config_dir (which contains config_file) is requested as
        # the data dir to reset.
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(config_dir))
        monkeypatch.chdir(tmp_path)

        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code != 0
        assert config_file.exists()
        mock_is_cls.assert_not_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_reset_index_refuses_symlinked_config_inside_data_dir_before_deletion(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The active config path (PIPECAT_HUB_CONFIG_FILE) is a symlink
        located INSIDE the requested PIPECAT_HUB_DATA_DIR, whose target is a
        real file OUTSIDE that data dir. Before the Codex-review fix,
        `config_collides_with_dir` checked only the fully-resolved target
        (outside the data dir), so this would have been a false negative and
        `--reset-index` would have rmtree'd the directory containing the
        operator's only path to their config.toml. Must abort before any
        deletion runs, with the symlink (and its target) still present.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        data_dir = tmp_path / "data-home"
        data_dir.mkdir()
        real_config_dir = tmp_path / "elsewhere"
        real_config_dir.mkdir()
        real_config_file = real_config_dir / "real-config.toml"
        real_config_file.write_text('PIPECAT_HUB_STALE_AFTER_DAYS = "45"\n')

        symlink_config_path = data_dir / "config.toml"
        try:
            symlink_config_path.symlink_to(real_config_file)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(symlink_config_path))
        # Collides: data_dir (which contains the config symlink) is requested
        # as the data dir to reset.
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.chdir(tmp_path)

        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code != 0
        assert "Refusing to delete" in result.output
        assert symlink_config_path.is_symlink()
        assert real_config_file.exists()
        mock_is_cls.assert_not_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_reset_index_refuses_data_dir_containing_active_dotenv(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The project `.env` is a config source too, and `--reset-index` must
        not delete it either. Exact Codex round-9 scenario: a project `.env`
        sets `PIPECAT_HUB_DATA_DIR=.`, so the data dir *is* the cwd holding
        that `.env` — and, before this guard, `shutil.rmtree` took out the
        whole project tree along with the config file that pointed at it.
        `config_collides_with_dir` never fired here because the machine-global
        `config.toml` lives elsewhere entirely.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        dotenv_path = project_dir / ".env"
        dotenv_path.write_text("PIPECAT_HUB_DATA_DIR=.\n")
        sentinel_file = project_dir / "bot.py"
        sentinel_file.write_text("# the operator's actual work")

        monkeypatch.chdir(project_dir)

        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code != 0
        assert "Refusing to delete" in result.output
        assert dotenv_path.exists()
        assert sentinel_file.exists()
        mock_is_cls.assert_not_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_reset_index_refuses_symlinked_dotenv_inside_data_dir(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The `.env` guard gets the same resolution-chain treatment the
        `config.toml` guard does: a cwd `.env` that is a symlink *into* the
        data dir has both walked endpoints outside it (the link lives in the
        project, its target lives elsewhere) yet is destroyed by the delete.
        A resolved-target-only check would be a false negative here.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        project_dir = tmp_path / "project"
        project_dir.mkdir()
        data_dir = tmp_path / "data-home"
        data_dir.mkdir()
        real_dotenv = data_dir / "shared.env"
        real_dotenv.write_text("PIPECAT_HUB_STALE_AFTER_DAYS=45\n")

        dotenv_link = project_dir / ".env"
        try:
            dotenv_link.symlink_to(real_dotenv)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.chdir(project_dir)

        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--reset-index"])

        assert result.exit_code != 0
        assert "Refusing to delete" in result.output
        assert real_dotenv.exists()
        mock_is_cls.assert_not_called()


class TestRefreshFtsFaultInjection:
    """`IndexStore`'s FTS-side exceptions are no longer swallowed (Round 5
    Finding #2): `upsert`/`delete_by_repo`/`delete_by_content_type`/
    `delete_by_source` now re-raise after logging. `refresh` must not crash
    when that happens — the three previously-unguarded `delete_by_repo` call
    sites need to catch and handle it.

    The store-level `upsert` fault-injection regression test (proving
    `IndexWriter.upsert` failures now surface as `IngestResult.errors`
    instead of a silently-swallowed vector/FTS divergence) lives in
    `test_github_ingest.py::TestGitHubRepoIngester::
    test_ingest_upsert_failure_is_reported_as_error`, using the real
    `IndexStore` with its FTS index fault-injected — that is the seam where
    the `store.py` fix (Part A) and the pre-existing `github_ingest.py`
    error handling (Part B, unchanged) actually meet. Once
    `IngestResult.errors` is non-empty, `refresh`'s per-repo
    `repo_has_errors`/purge/`ingested_repos` handling is pre-existing Round 4
    logic (see `TestRefreshRecordReplacementGate::
    test_partial_error_ingest_purges_records_not_just_metadata`) and is not
    re-tested here.
    """

    @pytest.fixture(autouse=True)
    def _mock_deprecation_map(self):
        """Avoid touching the registry/filesystem during refresh tests."""
        with patch(
            "pipecat_context_hub.services.ingest.deprecation_map.build_deprecation_map_from_registry",
            return_value=MagicMock(entries={}, save=MagicMock()),
        ):
            yield

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_fts_delete_by_repo_failure_during_pre_ingest_delete_is_handled(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """`IndexStore.delete_by_repo` now re-raises an FTS-side failure. The
        pre-ingest delete inside the `changed_repos` loop must catch it: the
        refresh completes without an uncaught exception, the failing repo is
        skipped for the rest of that iteration (never reaches `github.ingest`
        for it), is recorded as errored, and the error is reflected in the
        persisted `last_refresh_error_count`.
        """
        target_repo = "daily-co/daily-python"
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        async def _delete_by_repo_side_effect(repo):
            if repo == target_repo:
                raise RuntimeError("FTS delete_by_repo failed; indexes may have diverged")
            return 0

        mock_store.delete_by_repo = AsyncMock(side_effect=_delete_by_repo_side_effect)

        ingested_repo_calls: list[str] = []

        def _ingest_side_effect(*, repos, **_kwargs):
            ingested_repo_calls.extend(repos)
            return MagicMock(records_upserted=20, errors=[])

        mock_github.ingest = AsyncMock(side_effect=_ingest_side_effect)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh"])

        # No uncaught exception propagated out of the CLI invocation.
        assert result.exit_code == 0, result.output
        assert target_repo not in ingested_repo_calls
        assert target_repo in result.output
        assert "error" in result.output.lower()

        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        assert int(written["last_refresh_error_count"]) >= 1

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_pre_ingest_delete_failure_sets_cleanup_failed_marker(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A failed pre-ingest `delete_by_repo` leaves the repo's
        `repo:<slug>:cleanup_failed` marker set (it is written ahead of the
        delete), so the unchanged-skip shortcut can't trust a partial index.
        """
        target_repo = "daily-co/daily-python"
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        async def _delete_by_repo_side_effect(repo):
            if repo == target_repo:
                raise RuntimeError("FTS delete_by_repo failed; indexes may have diverged")
            return 0

        mock_store.delete_by_repo = AsyncMock(side_effect=_delete_by_repo_side_effect)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0, result.output
        mock_store.set_metadata.assert_any_call(f"repo:{target_repo}:cleanup_failed", "1")

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_pre_ingest_flag_write_failure_leaves_repo_records_intact(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Write-ahead: if the repo's `cleanup_failed` flag can't be written,
        its records are not deleted or re-ingested, and it is reported as
        errored without crashing the refresh."""
        target_repo = "daily-co/daily-python"
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        def _set_metadata(key, value):
            if key == f"repo:{target_repo}:cleanup_failed":
                raise RuntimeError("sqlite database is locked")

        mock_store.set_metadata = MagicMock(side_effect=_set_metadata)
        ingested: list[str] = []

        def _ingest_side_effect(*, repos, **_kwargs):
            ingested.extend(repos)
            return MagicMock(records_upserted=20, errors=[])

        mock_github.ingest = AsyncMock(side_effect=_ingest_side_effect)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0, result.output
        assert result.exception is None
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.await_args_list]
        assert target_repo not in deleted_repos
        assert target_repo not in ingested
        assert ingested  # the other repos still refresh
        batch = mock_store.set_metadata_batch.call_args_list[-1].args[0]
        assert int(batch["last_refresh_error_count"]) >= 1

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_pre_ingest_delete_runs_only_after_flag_is_written(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The old order (delete, then flag on failure) could leave a partial
        delete behind an unflagged, unchanged commit marker. Every pre-ingest
        delete must now find its repo's flag already written."""
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        meta: dict[str, str] = {}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))
        mock_store.set_metadata = MagicMock(
            side_effect=lambda key, value: meta.__setitem__(key, value)
        )
        mock_store.delete_metadata = MagicMock(side_effect=lambda key: meta.pop(key, None))
        flagged_at_delete: dict[str, bool] = {}

        async def _delete_by_repo(repo):
            flagged_at_delete[repo] = f"repo:{repo}:cleanup_failed" in meta
            raise RuntimeError("FTS delete_by_repo failed")

        mock_store.delete_by_repo = AsyncMock(side_effect=_delete_by_repo)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0, result.output
        assert flagged_at_delete
        assert all(flagged_at_delete.values()), flagged_at_delete
        # The flag survives the failed delete, blocking the skip shortcut.
        assert all(meta.get(f"repo:{r}:cleanup_failed") == "1" for r in flagged_at_delete)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_pre_ingest_delete_failure_marker_cleared_by_subsequent_success(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A subsequent, fully-successful forced re-ingest of the same repo
        must clear the `cleanup_failed` marker (existing success-path
        behavior, unrelated to this fix) — confirms the marker set on
        failure isn't permanently stuck.
        """
        target_repo = "daily-co/daily-python"
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        def _ingest_side_effect(*, repos, **_kwargs):
            return MagicMock(records_upserted=20, errors=[])

        mock_github.ingest = AsyncMock(side_effect=_ingest_side_effect)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0, result.output
        deleted_keys = [call.args[0] for call in mock_store.delete_metadata.call_args_list]
        assert f"repo:{target_repo}:cleanup_failed" in deleted_keys

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_fts_delete_by_content_type_failure_during_docs_delete_is_handled(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """`IndexStore.delete_by_content_type` now re-raises an FTS-side
        failure too. The docs-ingest branch (the stale-docs delete before
        re-crawling) must catch it: the refresh completes without an
        uncaught exception, docs re-ingest is skipped this run, and the
        error is recorded and reflected in the persisted
        `last_refresh_error_count` — mirroring the pre-ingest-delete
        handling above, for the one other previously-unguarded call site
        the round-5 verifier's blast-radius sweep found.
        """
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        mock_store.delete_by_content_type = AsyncMock(
            side_effect=RuntimeError("FTS delete_by_content_type failed; indexes may have diverged")
        )

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh"])

        # No uncaught exception propagated out of the CLI invocation.
        assert result.exit_code == 0, result.output
        mock_crawler.ingest.assert_not_called()
        assert "error" in result.output.lower()

        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        assert int(written["last_refresh_error_count"]) >= 1

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_docs_hash_clear_failure_leaves_docs_records_intact(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Write-ahead: `docs:content_hash` is dropped before the docs records
        are deleted. If dropping it fails, the records must not be touched
        (they still match the marker), and docs are reported as errored
        without crashing the refresh."""
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        def _delete_metadata_side_effect(key):
            if key == "docs:content_hash":
                raise RuntimeError("sqlite database is locked")

        mock_store.delete_metadata = MagicMock(side_effect=_delete_metadata_side_effect)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0, result.output
        assert result.exception is None
        mock_store.delete_by_content_type.assert_not_awaited()
        mock_crawler.ingest.assert_not_called()
        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        assert int(written["last_refresh_error_count"]) >= 1

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_docs_records_never_deleted_while_hash_still_stamped(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The old order (delete docs records, then clear the hash) left a
        window where any later failure or abort kept a hash vouching for
        deleted records. The hash must already be gone when the delete runs."""
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        meta: dict[str, str] = {"docs:content_hash": "stamped"}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))
        mock_store.set_metadata = MagicMock(
            side_effect=lambda key, value: meta.__setitem__(key, value)
        )
        mock_store.delete_metadata = MagicMock(side_effect=lambda key: meta.pop(key, None))
        hash_present_at_delete: list[bool] = []

        async def _delete_by_content_type(content_type, *, without_repo=False):
            hash_present_at_delete.append("docs:content_hash" in meta)
            raise RuntimeError("FTS delete_by_content_type failed")

        mock_store.delete_by_content_type = AsyncMock(side_effect=_delete_by_content_type)

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code == 0, result.output
        assert hash_present_at_delete == [False]
        assert "docs:content_hash" not in meta

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_docs_content_hash_cleared_after_delete_failure_and_next_refresh_retries(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Round-8 gauntlet Finding #1 regression.

        When `delete_by_content_type("doc")` raises, the handler must clear
        `docs:content_hash` (not merely record the error) — otherwise the
        stale stamp still matches the (never re-fetched) content hash, and a
        *subsequent non-force* refresh takes the "docs unchanged, skipping"
        shortcut forever, permanently suppressing automatic recovery.

        Reproduces the real scenario: `docs:content_hash` is already stamped
        (matching the crawler's current content — a prior refresh succeeded),
        so a plain non-force refresh would take the unchanged-skip branch
        without even reaching the delete. `--force` is what gets a refresh
        past that skip and into the failing delete, exactly as it would for
        an operator retrying after an earlier failure. Uses a stateful fake
        metadata store (a plain dict wired through get/set/delete_metadata)
        so the second `invoke()` in this test actually observes what the
        first one left behind.

        1. After the failed forced delete, `docs:content_hash` is absent —
           not left stamped at its old (now-stale) value.
        2. A second, non-force refresh (where the delete now succeeds) does
           NOT take the unchanged-skip branch — `delete_by_content_type` and
           `crawler.ingest` are invoked again.
        """
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        import hashlib

        # Matches mock_crawler.fetch_llms_txt's fixed return value from
        # `_make_mocks` — a prior successful refresh already stamped this.
        content_hash = hashlib.sha256(
            b"# Page\nSource: https://example.com\nContent here"
        ).hexdigest()

        # Stateful fake metadata store so get_metadata reflects prior
        # set_metadata/delete_metadata calls across the two invocations below.
        meta: dict[str, str] = {"docs:content_hash": content_hash}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))
        mock_store.set_metadata = MagicMock(
            side_effect=lambda key, value: meta.__setitem__(key, value)
        )
        mock_store.delete_metadata = MagicMock(side_effect=lambda key: meta.pop(key, None))

        mock_store.delete_by_content_type = AsyncMock(
            side_effect=RuntimeError("FTS delete_by_content_type failed; indexes may have diverged")
        )

        monkeypatch.chdir(tmp_path)

        # --- First refresh (--force, so the delete is reached despite the
        # matching hash): the delete fails. ---
        result = CliRunner().invoke(main, ["refresh", "--force"])
        assert result.exit_code == 0, result.output
        mock_crawler.ingest.assert_not_called()
        assert "docs:content_hash" not in meta, (
            "docs:content_hash must be cleared, not left stamped, after a "
            "failed delete_by_content_type — otherwise a future refresh's "
            "unchanged-hash check silently skips re-ingesting docs forever"
        )

        # --- Second, non-force refresh: the delete now succeeds. ---
        mock_store.delete_by_content_type = AsyncMock(return_value=0)
        mock_crawler.ingest.reset_mock()

        result2 = CliRunner().invoke(main, ["refresh"])
        assert result2.exit_code == 0, result2.output
        mock_store.delete_by_content_type.assert_awaited_once_with("doc", without_repo=True)
        mock_crawler.ingest.assert_awaited_once()
        assert meta.get("docs:content_hash") == content_hash


class TestRefreshProvenanceMetadata:
    """Refresh stamps the contract version and the indexed pipecat revision."""

    @pytest.fixture(autouse=True)
    def _mock_deprecation_map(self):
        with patch(
            "pipecat_context_hub.services.ingest.deprecation_map.build_deprecation_map_from_registry",
            return_value=MagicMock(entries={}, save=MagicMock()),
        ):
            yield

    def _run_refresh(self, mocks, describe_result, tmp_path, monkeypatch):
        """Invoke refresh with the shared mock harness; return set_metadata as a dict."""
        mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted = mocks
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        monkeypatch.chdir(tmp_path)
        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion(*describe_result),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        # The end-of-refresh metadata pass writes via a single batched call
        # (set_metadata_batch) rather than individual set_metadata calls.
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        return mock_store, written

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_stamps_contract_version_and_indexed_revision(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        _store, written = self._run_refresh(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            ("1.6.0", 55),
            tmp_path,
            monkeypatch,
        )

        assert written["metadata_contract_version"] == str(METADATA_CONTRACT_VERSION)
        assert written["indexed_framework_version"] == "1.6.0"
        assert written["indexed_framework_commits_ahead"] == "55"

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_end_of_refresh_metadata_written_via_single_batch_call(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The end-of-refresh metadata pass calls `set_metadata_batch` exactly
        once and never falls back to bare `set_metadata` for those related
        keys — guards against a regression to per-key writes that could leave
        a reader observing a partially-updated related-key set."""
        mock_store, written = self._run_refresh(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            ("1.6.0", 55),
            tmp_path,
            monkeypatch,
        )

        mock_store.set_metadata_batch.assert_called_once()
        batch_pairs, batch_kwargs = mock_store.set_metadata_batch.call_args
        end_of_refresh_keys = {
            "metadata_contract_version",
            "last_refresh_duration_seconds",
            "last_refresh_records_upserted",
            "last_refresh_error_count",
            "content_type_counts",
            "indexed_framework_version",
            "indexed_framework_commits_ahead",
            "last_refresh_at",
        }
        assert end_of_refresh_keys <= set(batch_pairs[0])
        # None of the batched keys should also have been written individually.
        individually_written = {call.args[0] for call in mock_store.set_metadata.call_args_list}
        assert not (end_of_refresh_keys & individually_written)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_tainted_framework_is_not_stamped(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A tainted framework ref is never ingested, so it must not be described.

        `prefetched` is populated as soon as the clone succeeds — before the
        taint check — so the checkout is available even though nothing from it
        reaches the index.
        """
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_github.clone_or_fetch.side_effect = lambda repo_slug, _checkout=False, tag=None: (
            CloneResult(
                Path(f"/tmp/{repo_slug.replace('/', '_')}"),
                "badcafe" if repo_slug == "pipecat-ai/pipecat" else "abc123",
                tag,
            )
        )
        mock_ref_tainted.side_effect = lambda _repo_path, sha, _refs: sha == "badcafe"

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REFS", "pipecat-ai/pipecat@badcafe")
        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 0),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        written = {call.args[0] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_removed_framework_records_clear_the_stamp(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """When the indexed ref is also tainted its records go, so must the stamp."""
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_github.clone_or_fetch.side_effect = lambda repo_slug, _checkout=False, tag=None: (
            CloneResult(
                Path(f"/tmp/{repo_slug.replace('/', '_')}"),
                "badcafe" if repo_slug == "pipecat-ai/pipecat" else "abc123",
                tag,
            )
        )
        mock_ref_tainted.side_effect = lambda _repo_path, sha, _refs: sha == "badcafe"
        meta = {"repo:pipecat-ai/pipecat:commit_sha": "badcafe"}
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REFS", "pipecat-ai/pipecat@badcafe")
        result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        deleted = _batched_delete_keys(mock_store)
        assert "indexed_framework_version" in deleted
        assert "indexed_framework_commits_ahead" in deleted
        # The pin describes those same records, so it goes with them —
        # otherwise `resolve_framework_version`, which falls back to the pin
        # exactly when no indexed revision is recorded, would answer with a
        # version for an index holding no framework records at all.
        assert "framework_version" in deleted
        # ...and the end-of-run pass must not write it straight back: the
        # framework repo was cloned this run, but its records were purged
        # rather than indexed at the pin.
        rewritten: set[str] = set()
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            rewritten.update(batch_call.args[0])
        assert "framework_version" not in rewritten

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_undescribable_checkout_leaves_stamp_alone(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A checkout with no reachable tags must not clear a previous stamp."""
        store, written = self._run_refresh(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            (None, None),
            tmp_path,
            monkeypatch,
        )

        assert "indexed_framework_version" not in written
        deleted = {call.args[0] for call in store.delete_metadata.call_args_list}
        assert "indexed_framework_version" not in deleted

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_latest_pin_normalized_and_stamped_from_resolved_tag(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """`--framework-version` with mixed case/whitespace ('  LATEST  ') is
        persisted as the canonical 'latest' sentinel, and once the framework
        repo is cloned, `indexed_framework_version` is stamped from the tag
        `clone_or_fetch` resolved and verified — not from a `git describe`-derived
        value, and not from a second resolution run afterwards — with
        `indexed_framework_commits_ahead` fixed at "0".
        """
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        mock_github.clone_or_fetch = MagicMock(
            side_effect=lambda repo_slug, _checkout=False, tag=None: CloneResult(
                Path("/tmp/repo"), "abc123", "v1.10.0" if tag else None
            )
        )

        monkeypatch.chdir(tmp_path)
        # `describe_framework_checkout` must NOT be consulted for the stamp
        # when a `latest`-resolved tag is available; give it a distinct value
        # so a regression back to `git describe` would be caught.
        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("9.9.9", 42),
        ):
            result = CliRunner().invoke(main, ["refresh", "--framework-version", "  LATEST  "])

        assert result.exit_code == 0, result.output
        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])

        assert written["framework_version"] == "latest"
        assert written["indexed_framework_version"] == "1.10.0"
        assert written["indexed_framework_commits_ahead"] == "0"
        framework_calls = [
            call
            for call in mock_github.ingest.call_args_list
            if call.kwargs.get("repos") == ["pipecat-ai/pipecat"]
        ]
        # Already normalised to a release version by `exact_release_version`, so
        # the chunk pin and the metadata stamp are literally the same value.
        assert framework_calls[0].kwargs["framework_version"] == ("1.10.0", 0)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_non_release_pin_falls_back_to_describe_for_stamp_and_chunk_pin(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Git — and this tool's tag-input validation — accept a branch-shaped tag
        like ``some-feature-tag``. It names no release, so it must not be stamped
        verbatim as `indexed_framework_version` with `commits_ahead="0"`: that
        publishes a non-version against a contract that promises one, and breaks
        every downstream `Version()` comparison (including `check_deprecation`).

        Both consumers of the pin — the metadata stamp and the per-chunk
        `pipecat_version_pin` — fall back to the unpinned paths instead.
        """
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        mock_github.clone_or_fetch = MagicMock(
            side_effect=lambda repo_slug, _checkout=False, tag=None: CloneResult(
                Path("/tmp/repo"), "abc123", tag
            )
        )

        monkeypatch.chdir(tmp_path)
        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 42),
        ) as mock_describe:
            result = CliRunner().invoke(
                main, ["refresh", "--framework-version", "some-feature-tag"]
            )

        assert result.exit_code == 0, result.output
        mock_describe.assert_called_once()

        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])

        # The operator's pin is still recorded verbatim…
        assert written["framework_version"] == "some-feature-tag"
        # …but provenance comes from describe's floor, not from the tag.
        assert written["indexed_framework_version"] == "1.6.0"
        assert written["indexed_framework_commits_ahead"] == "42"

        framework_calls = [
            call
            for call in mock_github.ingest.call_args_list
            if call.kwargs.get("repos") == ["pipecat-ai/pipecat"]
        ]
        # …and the ingesters are told the same, so that they need not decide it again.
        assert framework_calls[0].kwargs["framework_version"] == ("1.6.0", 42)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_undeterminable_provenance_clears_stale_stamp(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """`framework_provenance_ready` is True (the framework repo's records
        were replaced this run) but *neither* producer can derive a version:
        `exact_release_version` rejects the checked-out tag, and
        `describe_framework_checkout` also returns ``(None, None)`` (a
        branch-shaped checkout with no reachable release tag at all).

        The prior run's exact-provenance stamp is now stale — it describes a
        revision the index no longer holds — and must be explicitly deleted,
        not silently left in place alongside fresh, unrelated records.
        """
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False
        mock_github.clone_or_fetch = MagicMock(
            side_effect=lambda repo_slug, _checkout=False, tag=None: CloneResult(
                Path("/tmp/repo"), "abc123", tag
            )
        )

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        meta["repo:pipecat-ai/pipecat:commit_sha"] = "old-sha"
        # Seed a prior known-good stamp that must be cleared once the framework
        # repo's records are replaced by an undeterminable checkout.
        meta["indexed_framework_version"] = "1.5.0"
        meta["indexed_framework_commits_ahead"] = "3"
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        monkeypatch.chdir(tmp_path)
        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion(None, None),
        ) as mock_describe:
            result = CliRunner().invoke(
                main, ["refresh", "--framework-version", "some-feature-tag"]
            )

        assert result.exit_code == 0, result.output
        mock_describe.assert_called_once()

        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

        deleted = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            deleted.update(batch_call.kwargs.get("delete_keys") or ())
        assert "indexed_framework_version" in deleted
        assert "indexed_framework_commits_ahead" in deleted

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_failed_framework_checkout_is_not_stamped(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The framework repo's SHA changed (so it's in `changed_repos`, not
        tainted) but its checkout fails — so it never reaches `delete_by_repo`
        and its indexed records still describe the old revision. Its version
        must not be stamped, leaving the prior known-good stamp untouched
        rather than describing a revision the index does not hold.

        The discriminator is record *replacement*, not error-free ingest: an
        ingest that errored *after* the delete has still replaced the records,
        and is covered by `TestRefreshRecordReplacementGate`.
        """
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # Framework repo's remote SHA differs from stored -> changed_repos.
        # Other repos are unchanged so they don't interfere.
        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        meta["repo:pipecat-ai/pipecat:commit_sha"] = "old-sha"
        # Leave a prior known-good stamp to verify it survives untouched.
        meta["indexed_framework_version"] = "1.5.0"
        meta["indexed_framework_commits_ahead"] = "3"
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        # Only the framework repo is in `changed_repos`; its checkout fails.
        mock_github.checkout_commit = MagicMock(side_effect=RuntimeError("checkout failed"))

        monkeypatch.chdir(tmp_path)
        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 55),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        # The framework's records were never deleted, so nothing about it is
        # restamped.
        mock_store.delete_by_repo.assert_not_awaited()

        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        assert "repo:pipecat-ai/pipecat:pipecat_version" not in written
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

        deleted = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            deleted.update(batch_call.kwargs.get("delete_keys") or ())
        assert "indexed_framework_version" not in deleted
        assert "indexed_framework_commits_ahead" not in deleted

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_failed_latest_checkout_keeps_map_and_provenance_aligned(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A `latest` checkout that failed before `delete_by_repo` must leave the
        prior map and the prior stamp together, both describing the old revision
        the index still holds."""
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        framework_slug = "pipecat-ai/pipecat"

        def _clone_side_effect(repo_slug, _checkout=False, tag=None):
            sha = "new-framework-sha" if repo_slug == framework_slug else "abc123"
            return CloneResult(Path(f"/tmp/{repo_slug.replace('/', '_')}"), sha, tag)

        mock_github.clone_or_fetch.side_effect = _clone_side_effect

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        meta = {"docs:content_hash": content_hash, **_sha_metadata("abc123")}
        meta[f"repo:{framework_slug}:commit_sha"] = "old-framework-sha"
        meta["indexed_framework_version"] = "1.5.0"
        meta["indexed_framework_commits_ahead"] = "0"
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        def _checkout_side_effect(repo_path, _commit_sha):
            if repo_path.name == framework_slug.replace("/", "_"):
                raise RuntimeError("latest checkout failed")

        mock_github.checkout_commit = MagicMock(side_effect=_checkout_side_effect)

        from pipecat_context_hub.services.ingest.deprecation_map import (
            DeprecationEntry,
            DeprecationMap,
        )

        data_dir = tmp_path / "hub-data"
        prior_map_path = data_dir / "deprecation_map.json"
        prior_map = DeprecationMap(
            entries={"OldSymbol": DeprecationEntry(old_path="OldSymbol")},
            pipecat_commit_sha="old-framework-sha",
        )
        prior_map.save(prior_map_path)
        prior_bytes = prior_map_path.read_bytes()

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        with patch(
            "pipecat_context_hub.services.ingest.deprecation_map.build_deprecation_map_from_registry"
        ) as mock_build:
            result = CliRunner().invoke(main, ["refresh", "--framework-version", "latest"])

        assert result.exit_code == 0, result.output
        mock_build.assert_not_called()
        assert prior_map_path.read_bytes() == prior_bytes
        assert DeprecationMap.load(prior_map_path).pipecat_commit_sha == "old-framework-sha"

        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

        deleted = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            deleted.update(batch_call.kwargs.get("delete_keys") or ())
        assert "indexed_framework_version" not in deleted
        assert "indexed_framework_commits_ahead" not in deleted


class TestRefreshRecordReplacementGate:
    """The deprecation-map rebuild and the provenance stamp follow *record
    replacement*, not error-free ingest.

    Once ``delete_by_repo`` has run for the framework repo, the index no longer
    holds the previous revision's records — so both the map and the stamp must
    describe the new checkout, whole or partial. A framework repo whose
    ``checkout_commit`` failed never reached the delete, so its records still
    describe the old revision and everything about it is left alone.

    These tests deliberately do **not** mock ``build_deprecation_map_from_registry``:
    the assertions are on the deprecation map's on-disk *content*, which is the
    only way to tell a rebuilt map from an untouched one.
    """

    FRAMEWORK_SLUG = "pipecat-ai/pipecat"

    def _write_registry(self, checkout: Path, subject: str) -> None:
        """Write a minimal real pipecat deprecation registry into *checkout*."""
        import json as _json

        from pipecat_context_hub.services.ingest.deprecation_map import REGISTRY_RELATIVE_PATH

        registry_path = checkout / REGISTRY_RELATIVE_PATH
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        registry_path.write_text(
            _json.dumps(
                {
                    "deprecations": [
                        {
                            "subject": subject,
                            "module": "pipecat.services.example",
                            "kind": "class",
                            "deprecated_in": "1.6.0",
                            "message": f"{subject} is deprecated",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

    def _prior_map(self, data_dir: Path) -> Path:
        """Persist a deprecation map describing the *previous* framework revision."""
        from pipecat_context_hub.services.ingest.deprecation_map import (
            DeprecationEntry,
            DeprecationMap,
        )

        path = data_dir / "deprecation_map.json"
        DeprecationMap(
            entries={"OldOnlySymbol": DeprecationEntry(old_path="OldOnlySymbol")},
            pipecat_commit_sha="old-framework-sha",
        ).save(path)
        return path

    def _harness(
        self,
        mocks,
        tmp_path,
        monkeypatch,
        *,
        framework_ingest_errors: list[str],
        framework_records_upserted: int = 5000,
    ):
        """Arrange a refresh where only the framework repo changed.

        Returns ``(mock_store, mock_github, framework_checkout, dep_map_path)``.
        """
        import hashlib

        mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted = mocks
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        framework_checkout = tmp_path / "fw-checkout"
        framework_checkout.mkdir()
        self._write_registry(framework_checkout, "NewOnlySymbol")

        def _clone_side_effect(repo_slug, _checkout=False, tag=None):
            if repo_slug == self.FRAMEWORK_SLUG:
                return CloneResult(framework_checkout, "new-framework-sha", tag)
            return CloneResult(tmp_path / repo_slug.replace("/", "_"), "abc123", tag)

        mock_github.clone_or_fetch.side_effect = _clone_side_effect

        content = "# Page\nSource: https://example.com\nContent here"
        meta = {
            "docs:content_hash": hashlib.sha256(content.encode()).hexdigest(),
            **_sha_metadata("abc123"),
            f"repo:{self.FRAMEWORK_SLUG}:commit_sha": "old-framework-sha",
            "indexed_framework_version": "1.5.0",
            "indexed_framework_commits_ahead": "0",
        }
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        def _ingest_side_effect(*, repos, **_kwargs):
            if repos == [self.FRAMEWORK_SLUG]:
                return MagicMock(
                    records_upserted=framework_records_upserted,
                    errors=list(framework_ingest_errors),
                )
            return MagicMock(records_upserted=20, errors=[])

        mock_github.ingest = AsyncMock(side_effect=_ingest_side_effect)

        data_dir = tmp_path / "hub-data"
        data_dir.mkdir()
        dep_map_path = self._prior_map(data_dir)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        return mock_store, mock_github, framework_checkout, dep_map_path

    @staticmethod
    def _written(mock_store) -> dict[str, str]:
        written = {call.args[0]: call.args[1] for call in mock_store.set_metadata.call_args_list}
        for batch_call in mock_store.set_metadata_batch.call_args_list:
            written.update(batch_call.args[0])
        return written

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_deprecation_map_preserved_when_framework_ingest_has_nonfatal_errors(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Regression (Round 3 Finding #1): ``delete_by_repo`` runs before ingest
        completes, so a partially-failed framework ingest (errors present, even
        with a substantial number of records written) must NOT be treated as a
        clean replacement. The provenance stamp and the deprecation map must stay
        exactly where they were — describing content the index can no longer
        promise is complete — rather than advancing to describe a revision whose
        ingest did not fully succeed.

        Before the fix, gating on record *replacement* (``delete_by_repo`` having
        run) rather than on error-free ingest (``not repo_has_errors``) advanced
        both the map and the stamp here even though ``framework_ingest_errors``
        is non-empty.
        """
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        mock_store, _mock_github, _checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=["Failed to read foo.py: invalid utf-8"],
        )
        prior_bytes = dep_map_path.read_bytes()

        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 0),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output

        assert dep_map_path.read_bytes() == prior_bytes
        preserved = DeprecationMap.load(dep_map_path)
        assert preserved.pipecat_commit_sha == "old-framework-sha"
        assert "OldOnlySymbol" in preserved.entries
        assert "NewOnlySymbol" not in preserved.entries

        written = self._written(mock_store)
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_stamp_not_advanced_when_deprecation_map_save_fails(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Round 9 Finding #1 regression: ``dep_map.save()`` can fail (disk or
        permission error) even when the framework registry parses fine and
        ingest is error-free — a failure mode outside
        ``DeprecationRegistryError``'s coverage. Before the fix,
        ``indexed_framework_version``/``indexed_framework_commits_ahead`` were
        gated on ``framework_provenance_ready`` alone, independent of whether
        the deprecation map was actually published — so the stamp could
        advance to describe the new checkout while ``deprecation_map.json`` on
        disk still describes the old one. The stamp must now be gated on
        ``deprecation_map_published``, so the two always move together: both
        the on-disk map and the metadata stamp must stay exactly where they
        were.
        """
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        mock_store, _mock_github, _checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=[],
        )
        prior_bytes = dep_map_path.read_bytes()

        with (
            patch(
                "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
                return_value=FrameworkVersion("1.6.0", 0),
            ),
            patch.object(DeprecationMap, "save", side_effect=OSError("disk full")),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output

        # The map on disk is byte-for-byte unchanged — save() never completed.
        assert dep_map_path.read_bytes() == prior_bytes
        preserved = DeprecationMap.load(dep_map_path)
        assert preserved.pipecat_commit_sha == "old-framework-sha"
        assert "OldOnlySymbol" in preserved.entries

        written = self._written(mock_store)
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_zero_records_ingest_error_after_delete_is_not_stamped(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Regression (Round 3 Finding #1, the reported scenario exactly):
        ``github.ingest()`` returns errors AND ``records_upserted=0`` for the
        framework repo, after ``delete_by_repo`` has already removed the old
        records. Nothing new was written, so the provenance stamp must not
        advance and the deprecation map must not be rebuilt from the (now
        record-less) checkout.
        """
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        mock_store, _mock_github, _checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=["Failed to clone/read: network error"],
            framework_records_upserted=0,
        )
        prior_bytes = dep_map_path.read_bytes()

        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 0),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output

        assert dep_map_path.read_bytes() == prior_bytes
        preserved = DeprecationMap.load(dep_map_path)
        assert preserved.pipecat_commit_sha == "old-framework-sha"

        written = self._written(mock_store)
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_partial_error_ingest_purges_records_not_just_metadata(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Regression (Round 4 Finding #1): a framework ingest that writes some
        records (``records_upserted>0``) but also errors (``repo_has_errors``)
        must not leave those partial *records* behind, even though the
        provenance *metadata* correctly withholds itself already (per Round 3).

        ``delete_by_repo`` runs once up front (stale-cleanup) and must run a
        SECOND time for the same repo once the error is detected, so the repo
        ends the run with zero records rather than a silent partial mix of
        old-deleted + new-partial records. Before the fix, ``delete_by_repo``
        was only called once per repo and the partial records from the failed
        ingest were left in the index.
        """
        mock_store, _mock_github, _checkout, _dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=["Failed to read foo.py: invalid utf-8"],
            framework_records_upserted=3500,
        )

        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 0),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output

        deleted_calls = [
            call.args[0]
            for call in mock_store.delete_by_repo.call_args_list
            if call.args[0] == self.FRAMEWORK_SLUG
        ]
        # Once for stale-cleanup before ingest, once more to purge the
        # partial records left by the errored ingest.
        assert deleted_calls == [self.FRAMEWORK_SLUG, self.FRAMEWORK_SLUG], (
            f"expected delete_by_repo({self.FRAMEWORK_SLUG!r}) to run twice "
            f"(pre-ingest cleanup + post-error purge), got: {deleted_calls}"
        )

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_zero_records_error_free_ingest_still_advances(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The legitimate empty-repo case must not regress from the Finding #1
        fix: a framework ingest that completes with zero errors but genuinely
        zero records (e.g. an empty repo state) is still a clean replacement —
        the stamp and the deprecation map must advance normally.
        """
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        mock_store, _mock_github, _checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=[],
            framework_records_upserted=0,
        )

        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 0),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output

        rebuilt = DeprecationMap.load(dep_map_path)
        assert rebuilt.pipecat_commit_sha == "new-framework-sha"
        assert "NewOnlySymbol" in rebuilt.entries
        assert "OldOnlySymbol" not in rebuilt.entries

        written = self._written(mock_store)
        assert written["indexed_framework_version"] == "1.6.0"
        assert written["indexed_framework_commits_ahead"] == "0"

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_deprecation_map_preserved_when_framework_checkout_fails(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """The other half of the invariant: a framework repo whose checkout failed
        never reached ``delete_by_repo``, so its indexed records still describe the
        old revision — the map and the stamp must stay exactly where they were.

        Guards against over-loosening the gate to "the framework was cloned".
        """
        mock_store, mock_github, _checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=[],
        )
        prior_bytes = dep_map_path.read_bytes()

        def _checkout_side_effect(repo_path, _commit_sha):
            if repo_path.name == "fw-checkout":
                raise RuntimeError("checkout failed")

        mock_github.checkout_commit = MagicMock(side_effect=_checkout_side_effect)

        with patch(
            "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
            return_value=FrameworkVersion("1.6.0", 0),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        assert dep_map_path.read_bytes() == prior_bytes
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert self.FRAMEWORK_SLUG not in deleted_repos

        written = self._written(mock_store)
        assert f"repo:{self.FRAMEWORK_SLUG}:pipecat_version" not in written
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_deprecation_map_rebuild_follows_error_free_ingest(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """State the corrected coupling directly (Round 3 Finding #1): the map is
        rewritten **iff** the framework's ingest both ran (checkout succeeded)
        *and* completed error-free — not merely because ``delete_by_repo`` ran.
        Asserted across all four combinations of checkout failure x ingest
        errors, since record replacement alone (the pre-fix gate) is no longer
        sufficient.
        """
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        cases = [
            (False, []),
            (False, ["partial failure"]),
            (True, []),
            (True, ["partial failure"]),
        ]
        for fail_checkout, ingest_errors in cases:
            run_dir = tmp_path / f"run-{'fail' if fail_checkout else 'ok'}-{len(ingest_errors)}"
            run_dir.mkdir()
            mock_store, mock_github, _checkout, dep_map_path = self._harness(
                (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
                run_dir,
                monkeypatch,
                framework_ingest_errors=ingest_errors,
            )
            if fail_checkout:

                def _boom(repo_path, _commit_sha):
                    if repo_path.name == "fw-checkout":
                        raise RuntimeError("checkout failed")

                mock_github.checkout_commit = MagicMock(side_effect=_boom)

            with patch(
                "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
                return_value=FrameworkVersion("1.6.0", 0),
            ):
                result = CliRunner().invoke(main, ["refresh"])

            assert result.exit_code == 0, result.output
            rebuilt = DeprecationMap.load(dep_map_path).pipecat_commit_sha == "new-framework-sha"
            expected_rebuilt = not fail_checkout and not ingest_errors
            assert rebuilt is expected_rebuilt, (
                f"fail_checkout={fail_checkout} ingest_errors={ingest_errors}: "
                f"expected rebuilt={expected_rebuilt} but got {rebuilt}"
            )

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_corrupt_registry_preserves_existing_map_and_records_error(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Round-8 gauntlet Finding #2 regression.

        A registry that is *present but unreadable/corrupt* must not be
        published as an empty deprecation map — that would silently
        overwrite (and hide) a previously-good map. It must be distinguished
        from the legitimate "registry doesn't exist yet" case (covered by
        ``test_tainted_framework_does_not_rebuild_deprecation_map`` and
        friends, which still publish an empty map safely for that case).

        Deliberately does not mock ``build_deprecation_map_from_registry``,
        same rationale as the rest of this class: the assertion is on the
        deprecation map's on-disk *content*.
        """
        import logging

        mock_store, _mock_github, framework_checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=[],
        )
        prior_bytes = dep_map_path.read_bytes()

        from pipecat_context_hub.services.ingest.deprecation_map import REGISTRY_RELATIVE_PATH

        registry_path = framework_checkout / REGISTRY_RELATIVE_PATH
        registry_path.write_text("not json", encoding="utf-8")

        with (
            patch(
                "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
                return_value=FrameworkVersion("1.6.0", 0),
            ),
            caplog.at_level(logging.WARNING),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        assert dep_map_path.read_bytes() == prior_bytes, (
            "a corrupt/unreadable registry must never overwrite the "
            "previously published deprecation map with an empty one"
        )

        written = self._written(mock_store)
        assert int(written["last_refresh_error_count"]) >= 1
        assert "deprecation registry" in caplog.text.lower()
        assert "unreadable" in caplog.text.lower()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_malformed_removals_registry_preserves_old_map(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Round 11 Finding #4 integration case: `add_removals_from_registry`
        now raises `DeprecationRegistryError` on a structurally invalid
        removals.json. `build_deprecation_map_from_registry`,
        `add_removals_from_registry`, and `dep_map.save` all run inside the
        same try/except in `refresh` (round 10 Finding #5's widened except),
        so this raise is caught there, publication is skipped, and the old
        map on disk survives untouched.
        """
        import logging

        from pipecat_context_hub.services.ingest.deprecation_map import (
            REMOVALS_RELATIVE_PATH,
            DeprecationMap,
        )

        mock_store, _mock_github, framework_checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=[],
        )
        prior_bytes = dep_map_path.read_bytes()

        removals_path = framework_checkout / REMOVALS_RELATIVE_PATH
        removals_path.parent.mkdir(parents=True, exist_ok=True)
        removals_path.write_text('{"removals": "not-a-list"}', encoding="utf-8")

        with (
            patch(
                "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
                return_value=FrameworkVersion("1.6.0", 0),
            ),
            caplog.at_level(logging.WARNING),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output

        # Old map survives byte-for-byte — publication was skipped entirely.
        assert dep_map_path.read_bytes() == prior_bytes
        preserved = DeprecationMap.load(dep_map_path)
        assert preserved.pipecat_commit_sha == "old-framework-sha"
        assert "OldOnlySymbol" in preserved.entries

        written = self._written(mock_store)
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written
        assert "deprecation_map_commit_sha" not in written


class TestFinding1StaleStampClearedAfterFailedMapPublish(TestRefreshRecordReplacementGate):
    """Round 11 Finding #1: when the framework repo's records WERE replaced
    this run (delete + successful re-ingest) but the deprecation-map
    build/save then fails, the *old* `indexed_framework_version` /
    `indexed_framework_commits_ahead` / `deprecation_map_commit_sha` stamp
    describes a revision the index no longer holds (it was just replaced),
    even though it still matches the untouched on-disk map byte-for-byte.
    The stamp must be cleared so `resolve_framework_version` falls back to
    `None` (intrinsic status) rather than confidently reporting a stale
    exact version.

    Contrast with the SHA-unchanged case: there, records were never touched
    this run, so the old stamp is still completely accurate and must be left
    alone even though the same map-save failure was injected.
    """

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_records_replaced_and_map_save_fails_clears_stale_stamp(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        from pipecat_context_hub.server.tools.check_deprecation import resolve_framework_version
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        mock_store, _mock_github, _checkout, dep_map_path = self._harness(
            (mock_si_cls, mock_gh_cls, mock_dc_cls, mock_is_cls, mock_ref_tainted),
            tmp_path,
            monkeypatch,
            framework_ingest_errors=[],
        )
        prior_bytes = dep_map_path.read_bytes()

        with (
            patch(
                "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
                return_value=FrameworkVersion("1.6.0", 0),
            ),
            patch.object(DeprecationMap, "save", side_effect=OSError("disk full")),
        ):
            result = CliRunner().invoke(main, ["refresh", "--framework-version", "v1.6.0"])

        assert result.exit_code == 0, result.output

        # Old map untouched — save() never completed.
        assert dep_map_path.read_bytes() == prior_bytes

        batch_call = mock_store.set_metadata_batch.call_args
        delete_keys = set(batch_call.kwargs["delete_keys"])
        assert "framework_version" not in batch_call.args[0]
        assert "framework_version" in delete_keys
        assert "indexed_framework_version" in delete_keys
        assert "indexed_framework_commits_ahead" in delete_keys
        assert "deprecation_map_commit_sha" in delete_keys

        # Simulate the deletion applied to the store's metadata, then confirm
        # the reader-facing contract: no confident exact-version answer.
        remaining_metadata = {
            "framework_version": "v1.6.0",
            "indexed_framework_version": "1.5.0",
            "indexed_framework_commits_ahead": "0",
            "deprecation_map_commit_sha": "old-framework-sha",
        }
        for key in delete_keys:
            remaining_metadata.pop(key, None)
        fake_store = MagicMock()
        fake_store.get_all_metadata = MagicMock(return_value=remaining_metadata)
        assert resolve_framework_version(fake_store) is None

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_records_unchanged_and_map_save_fails_preserves_old_stamp(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Legitimate skip path: the framework repo's SHA did not change this
        run, so its records were never replaced. The same injected map-save
        failure must NOT punish this case — the old stamp is still exactly
        accurate and must survive untouched.
        """
        from pipecat_context_hub.server.tools.check_deprecation import resolve_framework_version
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        # Build a harness identical to `_harness` but with the framework repo
        # reporting the SAME sha as already stored, so it never lands in
        # `changed_repos`.
        mock_si_cls_, mock_gh_cls_, mock_dc_cls_, mock_is_cls_, mock_ref_tainted_ = (
            mock_si_cls,
            mock_gh_cls,
            mock_dc_cls,
            mock_is_cls,
            mock_ref_tainted,
        )
        mock_store, mock_crawler, mock_github, mock_source = TestRefreshCommand._make_mocks(
            TestRefreshCommand()
        )
        mock_is_cls_.return_value = mock_store
        mock_dc_cls_.return_value = mock_crawler
        mock_gh_cls_.return_value = mock_github
        mock_si_cls_.return_value = mock_source
        mock_ref_tainted_.return_value = False

        framework_checkout = tmp_path / "fw-checkout"
        framework_checkout.mkdir()
        self._write_registry(framework_checkout, "SameOnlySymbol")

        def _clone_side_effect(repo_slug, _checkout=False, tag=None):
            if repo_slug == self.FRAMEWORK_SLUG:
                return CloneResult(framework_checkout, "same-framework-sha", tag)
            return CloneResult(tmp_path / repo_slug.replace("/", "_"), "abc123", tag)

        mock_github.clone_or_fetch.side_effect = _clone_side_effect

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        meta = {
            "docs:content_hash": hashlib.sha256(content.encode()).hexdigest(),
            **_sha_metadata("abc123"),
            f"repo:{self.FRAMEWORK_SLUG}:commit_sha": "same-framework-sha",
            f"repo:{self.FRAMEWORK_SLUG}:pipecat_version": "1.5.0+0",
            "indexed_framework_version": "1.5.0",
            "indexed_framework_commits_ahead": "0",
            "deprecation_map_commit_sha": "same-framework-sha",
        }
        mock_store.get_metadata = MagicMock(side_effect=lambda key: meta.get(key))

        data_dir = tmp_path / "hub-data"
        data_dir.mkdir()
        dep_map_path = self._prior_map(data_dir)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))

        prior_bytes = dep_map_path.read_bytes()

        with (
            patch(
                "pipecat_context_hub.services.ingest.pipecat_versions.describe_framework_checkout",
                return_value=FrameworkVersion("1.5.0", 0),
            ),
            patch.object(DeprecationMap, "save", side_effect=OSError("disk full")),
        ):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        assert dep_map_path.read_bytes() == prior_bytes

        written = self._written(mock_store)
        assert "indexed_framework_version" not in written
        assert "indexed_framework_commits_ahead" not in written
        assert "deprecation_map_commit_sha" not in written

        batch_call = mock_store.set_metadata_batch.call_args
        delete_keys = set(batch_call.kwargs["delete_keys"]) if batch_call else set()
        assert "indexed_framework_version" not in delete_keys
        assert "indexed_framework_commits_ahead" not in delete_keys
        assert "deprecation_map_commit_sha" not in delete_keys

        # The old stamp (unaffected by this run) must still resolve exactly.
        fake_store = MagicMock()
        fake_store.get_all_metadata = MagicMock(
            return_value={
                "indexed_framework_version": "1.5.0",
                "indexed_framework_commits_ahead": "0",
            }
        )
        assert resolve_framework_version(fake_store) == "1.5.0"


class TestRepoMetadataKeys:
    def test_each_key_names_its_repo(self) -> None:
        slug = "Org/repo.name_1"
        marker = repo_sha_key(slug)
        for key in (marker, *cli_module._repo_reingest_flag_keys(slug)):
            assert cli_module._repo_slug_of_key(key) == slug
            assert cli_module._repo_slug_of_sha_key(key) == (slug if key == marker else None)
        for key in (DOCS_HASH_KEY, "framework_version", "repo:", "repo:x", ""):
            assert cli_module._repo_slug_of_key(key) is None
            assert cli_module._repo_slug_of_sha_key(key) is None


class TestPruneEnabledValues:
    """`_OPT_IN_ENABLED_VALUES` frozenset exactness and `_prune_enabled()`
    env-var parsing (dev plan docs/dev_plans/20260807-feature-global-config-toml.md,
    Phase 4). Polarity is inverted from `_warmup_enabled()`: `PIPECAT_HUB_PRUNE`
    defaults `False` (deletion is opt-in), so an *unrecognized* value must
    resolve to the safe default, not the enabling one.
    """

    def test_prune_enabled_values_is_value_exact(self) -> None:
        assert _OPT_IN_ENABLED_VALUES == frozenset(
            {"1", "true", "True", "TRUE", "yes", "Yes", "YES"}
        )

    @pytest.mark.parametrize("value", ["1", "true", "True", "TRUE", "yes", "Yes", "YES"])
    def test_recognized_values_enable(self, value: str, monkeypatch) -> None:
        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, value)
        assert _prune_enabled() is True

    def test_unset_defaults_false(self, monkeypatch) -> None:
        monkeypatch.delenv(env_loading.PRUNE_ENV_VAR, raising=False)
        assert _prune_enabled() is False

    def test_falsy_zero_defaults_false(self, monkeypatch) -> None:
        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, "0")
        assert _prune_enabled() is False

    def test_empty_string_defaults_false(self, monkeypatch) -> None:
        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, "")
        assert _prune_enabled() is False

    @pytest.mark.parametrize("value", ["maybe", "2", "tRuE", "YES!", "on", "TrUe"])
    def test_garbage_and_non_member_case_variants_default_false(
        self, value: str, monkeypatch
    ) -> None:
        """`"tRuE"` is NOT a frozenset member — the frozenset is
        case/value-exact, not case-insensitive — so an arbitrary case
        variant must resolve to the safe default like any other garbage
        value, not `True`."""
        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, value)
        assert _prune_enabled() is False

    def test_whitespace_stripped_before_matching(self, monkeypatch) -> None:
        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, " 1 ")
        assert _prune_enabled() is True

    def test_whitespace_padded_non_member_still_false(self, monkeypatch) -> None:
        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, " tRuE ")
        assert _prune_enabled() is False


class TestPruneSafety(TestRefreshCommand):
    """`refresh` no longer deletes previously-indexed data for a repo that's
    still configured somewhere, just not visible from the current
    invocation's env layering (dev plan
    docs/dev_plans/20260807-feature-global-config-toml.md, Phase 4).
    Deletion becomes an explicit, opt-in action via `--prune`/
    `PIPECAT_HUB_PRUNE`, never an automatic side effect of running
    `refresh` from the "wrong" directory. Tainted-repo cleanup remains
    unconditional and unaffected. Subclasses `TestRefreshCommand` to reuse
    `_make_mocks()` and the autouse `_mock_deprecation_map` fixture.
    """

    _REMOVED_REPO = "old-org/removed-repo"

    def _make_mocks(self):
        """As the parent's, but with real indexed-record counts.

        The prune-skip warning is gated on the repo actually having indexed
        records (round-4 finding #6: warning "leaving 0 indexed record(s) in
        place — pass --prune to remove" advertises a destructive flag whose
        only effect would be dropping a stale metadata key). These tests are
        about repos that *do* have data, so say so.
        """
        mocks = super()._make_mocks()
        mocks[0].get_counts_by_repo = MagicMock(
            return_value={
                **{r: 13 for r in _DEFAULT_REPOS},
                self._REMOVED_REPO: 7,
                "pipecat-ai/pipecat": 42,
            }
        )
        return mocks

    def _meta_with_removed_repo(self, sha: str = "abc123") -> dict[str, str]:
        """Metadata simulating a previously-indexed repo no longer
        configured this run (not tainted — an accidental-absence case)."""
        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        return {
            "docs:content_hash": content_hash,
            **_sha_metadata(sha),
            f"repo:{self._REMOVED_REPO}:commit_sha": "def456",
        }

    def _framework_excluded_config(self) -> HubConfig:
        """A `HubConfig` whose `sources.repos` omits the framework repo, so
        it can be "unconfigured this run" without being tainted — tainting
        is a different, unconditional-delete code path this phase does not
        touch, so it can't be used to exercise the framework-metadata
        survival case."""
        base = HubConfig()
        repos = [r for r in base.sources.repos if r != "pipecat-ai/pipecat"]
        sources = base.sources.model_copy(update={"repos": repos})
        return base.model_copy(update={"sources": sources})

    # ----- Happy paths -----

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_no_prune_repo_unconfigured_records_and_metadata_survive(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Without --prune, an unconfigured-this-run (non-tainted) repo's
        indexed records AND its metadata survive — deleting metadata while
        records survive would orphan the repo from every future cleanup
        pass, since the loop keys off `all_meta`. A warning is logged and a
        summary line is emitted."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
            result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert self._REMOVED_REPO not in deleted_repos
        deleted_meta = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        assert f"repo:{self._REMOVED_REPO}:commit_sha" not in deleted_meta
        assert self._REMOVED_REPO in caplog.text
        assert "--prune" in caplog.text
        assert re.search(r"Skipped pruning.*1", result.output)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_no_prune_framework_repo_unconfigured_provenance_metadata_survives(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Same as above, specifically for the framework repo: without
        --prune, `indexed_framework_version`/`indexed_framework_commits_ahead`
        must NOT be deleted alongside the (surviving) framework records."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        custom_config = self._framework_excluded_config()
        all_meta = {
            "docs:content_hash": content_hash,
            **_sha_metadata("abc123", repos=custom_config.sources.repos),
            "repo:pipecat-ai/pipecat:commit_sha": "def456",
        }
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.chdir(tmp_path)
        with patch("pipecat_context_hub.cli.HubConfig", return_value=custom_config):
            runner = CliRunner()
            result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert "pipecat-ai/pipecat" not in deleted_repos
        deleted_meta = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        assert "repo:pipecat-ai/pipecat:commit_sha" not in deleted_meta
        assert "indexed_framework_version" not in deleted_meta
        assert "indexed_framework_commits_ahead" not in deleted_meta

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_prune_flag_deletes_unconfigured_repo(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """--prune restores today's behavior: the unconfigured repo's
        records and metadata are deleted."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--prune"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_any_call(self._REMOVED_REPO)
        assert f"repo:{self._REMOVED_REPO}:commit_sha" in _batched_delete_keys(mock_store)

    @pytest.mark.parametrize("prune", [False, True])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_case_variant_of_a_configured_repo_is_stale_by_exact_spelling(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        prune,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Cleanup membership is by exact spelling, not ``slug_key``: records
        under a case variant of a configured repo were ingested under that
        spelling and are never refreshed, so they are stale like any
        unconfigured repo (warn, or delete with --prune). Harmonising the
        membership to ``slug_key`` would count them as configured forever."""
        configured = "daily-co/daily-python"
        variant = "DAILY-CO/daily-python"
        assert configured in HubConfig().sources.effective_repos
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        counts = mock_store.get_counts_by_repo.return_value
        mock_store.get_counts_by_repo = MagicMock(return_value={**counts, variant: 5})
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = {**self._meta_with_removed_repo(), f"repo:{variant}:commit_sha": "fed789"}
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.chdir(tmp_path)
        with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["refresh", *(["--prune"] if prune else [])])

        assert result.exit_code == 0, result.output
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert configured not in deleted_repos
        if prune:
            assert variant in deleted_repos
        else:
            assert variant not in deleted_repos
            assert variant in caplog.text

    @pytest.mark.parametrize("value", ["1", "true", "True", "TRUE", "yes", "Yes", "YES"])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_prune_env_var_exact_frozenset_members_delete(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        value,
        tmp_path,
        monkeypatch,
    ):
        """`PIPECAT_HUB_PRUNE` set to exactly one of the seven
        `_OPT_IN_ENABLED_VALUES` members, alone (no --prune flag), behaves
        the same as --prune. Not tested here: arbitrary case variants like
        `"tRuE"` — the frozenset is value-exact, not case-insensitive, and
        that case belongs with the unhappy-path garbage-value tests below."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, value)
        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_any_call(self._REMOVED_REPO)
        assert f"repo:{self._REMOVED_REPO}:commit_sha" in _batched_delete_keys(mock_store)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_tainted_repo_still_deleted_without_prune(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A tainted repo (explicit exclusion via PIPECAT_HUB_TAINTED_REPOS)
        is still deleted unconditionally without --prune — this phase must
        not gate tainted-repo cleanup behind the new flag."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        tainted_slug = _DEFAULT_REPOS[0]
        all_meta = {**_sha_metadata("abc123"), f"repo:{tainted_slug}:commit_sha": "abc123"}
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", tainted_slug)
        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_any_call(tainted_slug)
        assert f"repo:{tainted_slug}:commit_sha" in _batched_delete_keys(mock_store)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    @pytest.mark.parametrize(
        ("indexed", "tainted"),
        [
            # a configured default tainted in another case: effective_repos drops it
            (_DEFAULT_REPOS[0], _DEFAULT_REPOS[0].upper()),
            # an unconfigured index key in another case than the taint entry
            ("Acme/Gone-Repo", "acme/gone-repo"),
        ],
    )
    def test_taint_matches_case_insensitively(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        indexed,
        tainted,
        tmp_path,
        monkeypatch,
    ):
        """One taint rule (``SourceConfig.is_tainted``, casefolded): a taint
        entry in another case still excludes the repo from ``effective_repos``
        and still deletes its index data without --prune."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = {**_sha_metadata("abc123"), f"repo:{indexed}:commit_sha": "abc123"}
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", tainted)
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_any_call(indexed)
        assert f"repo:{indexed}:commit_sha" in _batched_delete_keys(mock_store)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_two_run_sequence_no_prune_then_prune_cleans_up(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A no-prune refresh spares the unconfigured repo's records+metadata;
        a later refresh --prune successfully deletes them — proving
        metadata survival doesn't orphan the repo from a later prune (the
        cleanup loop keys off `all_meta`, so the surviving commit_sha key
        must still be found on the second run)."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # In-memory metadata store shared across both runs, mutated by the
        # mocked delete_metadata/get_all_metadata calls exactly like a real
        # IndexStore would be.
        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(side_effect=lambda: dict(all_meta))
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        def _delete_metadata(key: str) -> None:
            all_meta.pop(key, None)

        def _set_metadata_batch(pairs: dict[str, str], *, delete_keys=()) -> None:
            all_meta.update(pairs)
            for key in delete_keys:
                all_meta.pop(key, None)

        mock_store.delete_metadata = MagicMock(side_effect=_delete_metadata)
        mock_store.set_metadata_batch = MagicMock(side_effect=_set_metadata_batch)

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()

        result_1 = runner.invoke(main, ["refresh"])
        assert result_1.exit_code == 0, result_1.output
        assert f"repo:{self._REMOVED_REPO}:commit_sha" in all_meta

        mock_store.delete_by_repo.reset_mock()
        mock_store.delete_metadata.reset_mock(side_effect=False)
        mock_store.delete_metadata.side_effect = _delete_metadata
        mock_store.set_metadata_batch.reset_mock(side_effect=False)
        mock_store.set_metadata_batch.side_effect = _set_metadata_batch

        result_2 = runner.invoke(main, ["refresh", "--prune"])
        assert result_2.exit_code == 0, result_2.output
        mock_store.delete_by_repo.assert_any_call(self._REMOVED_REPO)
        assert f"repo:{self._REMOVED_REPO}:commit_sha" in _batched_delete_keys(mock_store)
        assert f"repo:{self._REMOVED_REPO}:commit_sha" not in all_meta

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_prune_flag_with_nothing_to_prune_is_clean_noop(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """--prune with no unconfigured repos this run is a clean no-op: no
        pruning warning, no "Skipped pruning" summary line."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # Only currently-configured repos are recorded — nothing to prune.
        mock_store.get_all_metadata = MagicMock(return_value=_sha_metadata("abc123"))
        mock_store.get_metadata = MagicMock(
            side_effect=lambda key: _sha_metadata("abc123").get(key)
        )

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--prune"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_not_called()
        assert "Skipped pruning" not in result.output

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_prune_flag_wins_over_prune_env_var_set_falsy(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """--prune passed together with PIPECAT_HUB_PRUNE=0 set: the flag
        wins (prune = prune_flag or _prune_enabled()) — deletion proceeds."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, "0")
        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--prune"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_any_call(self._REMOVED_REPO)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_markbackman_repro_config_toml_ab_project_env_a_only_spares_b(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """The original repro (pipecat-ai/pipecat#5122, comment 5209812757):
        `config.toml` configures repo A+B; a project-local `.env` configures
        only repo A (per-key whole-string override, not a list merge —
        `.env` wins entirely for PIPECAT_HUB_EXTRA_REPOS). `refresh` run
        from that project directory without --prune must NOT delete repo
        B's indexed records."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        repo_a = "custom-org/repo-a"
        repo_b = "custom-org/repo-b"

        config_dir = tmp_path / "config-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text(f'PIPECAT_HUB_EXTRA_REPOS = "{repo_a},{repo_b}"\n')

        project_dir = tmp_path / "customer-a"
        project_dir.mkdir()
        (project_dir / ".env").write_text(f"PIPECAT_HUB_EXTRA_REPOS={repo_a}\n")

        import hashlib

        content = "# Page\nSource: https://example.com\nContent here"
        content_hash = hashlib.sha256(content.encode()).hexdigest()
        all_meta = {
            "docs:content_hash": content_hash,
            **_sha_metadata("abc123"),
            f"repo:{repo_a}:commit_sha": "shaA",
            f"repo:{repo_b}:commit_sha": "shaB",
        }
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))
        # Repo B has real indexed data — that is the whole point of the
        # repro, and the prune-skip warning is gated on record count > 0.
        mock_store.get_counts_by_repo = MagicMock(return_value={repo_a: 11, repo_b: 13})

        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(config_file))
        monkeypatch.chdir(project_dir)
        runner = CliRunner()
        with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
            result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert repo_b not in deleted_repos
        deleted_meta = {call.args[0] for call in mock_store.delete_metadata.call_args_list}
        assert f"repo:{repo_b}:commit_sha" not in deleted_meta
        assert repo_b in caplog.text

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_unconfigured_repo_with_zero_records_is_not_warned_about(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Round-4 finding #6: the counter/warning fired for any un-configured
        `repo:*:commit_sha` key regardless of whether that repo had indexed
        records. With none, the operator was told "leaving 0 indexed
        record(s) in place — pass --prune to remove", advertising a
        destructive flag whose only effect would be dropping a stale
        metadata key. Nothing is at risk, so nothing should be said.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))
        # Metadata key present, but no indexed records behind it.
        mock_store.get_counts_by_repo = MagicMock(return_value={})

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
            result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        # Still not deleted without --prune…
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert self._REMOVED_REPO not in deleted_repos
        # …but no misleading notice about a flag that would remove nothing.
        assert self._REMOVED_REPO not in caplog.text
        assert "Skipped pruning" not in result.output

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_unconfigured_repo_with_zero_records_still_leaves_a_trace(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
        caplog,
    ):
        """Round-6 finding #3. The zero-record case above was suppressed
        *entirely*, but `get_counts_by_repo()` reads SQLite/FTS only. On a
        divergent index — an interrupted delete leaving vector-only records —
        the count is 0 while records still surface through the hybrid
        retriever, and the operator saw nothing at all to explain them. The
        WARNING and the "Skipped pruning" line stay suppressed (nothing is
        provably at risk); an INFO line restores the diagnostic.
        """
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))
        mock_store.get_counts_by_repo = MagicMock(return_value={})

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        with caplog.at_level("INFO", logger="pipecat_context_hub.cli"):
            result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        info_text = "\n".join(r.getMessage() for r in caplog.records if r.levelname == "INFO")
        assert self._REMOVED_REPO in info_text
        assert "Skipped pruning" not in result.output

    # ----- Unhappy / edge paths -----

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_prune_env_var_falsy_zero_records_survive(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """PIPECAT_HUB_PRUNE=0 (falsy) → records survive, same as unset."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, "0")
        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert self._REMOVED_REPO not in deleted_repos

    @pytest.mark.parametrize("value", ["maybe", "2", "", "tRuE"])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_prune_env_var_unrecognized_value_still_parses_and_defaults_false(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        value,
        tmp_path,
        monkeypatch,
    ):
        """An unrecognized/garbage PIPECAT_HUB_PRUNE value (including a
        non-frozenset case variant like "tRuE") must not make the CLI
        invocation itself fail — the full CliRunner invocation still parses
        successfully and _prune_enabled() resolves to False (safe default),
        records survive. This is the case the no-Click-envvar design and
        inverted-polarity fix exist to get right: Click's boolean parser
        must never get a chance to reject garbage before the helper can
        default safely."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, value)
        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert self._REMOVED_REPO not in deleted_repos

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_prune_env_var_whitespace_padded_member_resolves_true(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """PIPECAT_HUB_PRUNE=" 1 " (whitespace-padded, a frozenset member
        after stripping) resolves True end-to-end: deletion proceeds."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        monkeypatch.setenv(env_loading.PRUNE_ENV_VAR, " 1 ")
        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        mock_store.delete_by_repo.assert_any_call(self._REMOVED_REPO)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_config_toml_prune_is_skip_listed_and_has_no_effect(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """A config.toml setting PIPECAT_HUB_PRUNE is skip-listed by the
        Phase 1 loader (never reaches os.environ) and so has no effect on
        refresh's prune behavior: records still survive without --prune,
        even though the global file "asked" for pruning."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))

        config_dir = tmp_path / "config-home"
        config_dir.mkdir()
        config_file = config_dir / "config.toml"
        config_file.write_text('PIPECAT_HUB_PRUNE = "true"\n')

        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(config_file))
        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        assert env_loading.PRUNE_ENV_VAR not in os.environ
        deleted_repos = [call.args[0] for call in mock_store.delete_by_repo.call_args_list]
        assert self._REMOVED_REPO not in deleted_repos

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    @patch("pipecat_context_hub.cli._delete_local_index_storage")
    def test_prune_combined_with_reset_index_no_interaction_bug(
        self,
        mock_delete_storage,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """--prune combined with --reset-index in the same invocation: both
        apply independently, no interaction bug. --reset-index clears the
        whole local index before the cleanup pass would even find anything
        to prune, so the prune branch is a no-op that still logs cleanly
        rather than erroring on a missing index."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        # A freshly-reset index has no stale repo metadata left to prune —
        # only the currently-configured default repos, modelling the real
        # empty-metadata state a genuine `shutil.rmtree` + reconstruct
        # would leave (this test's IndexStore is fully mocked, so it can't
        # observe that directly; the absence of an unconfigured repo in
        # `all_meta` stands in for it).
        mock_store.get_all_metadata = MagicMock(return_value=_sha_metadata("abc123"))
        mock_store.get_metadata = MagicMock(
            side_effect=lambda key: _sha_metadata("abc123").get(key)
        )

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--prune", "--reset-index"])

        assert result.exit_code == 0, result.output
        mock_delete_storage.assert_called_once()
        # --reset-index forces a full re-ingest, which legitimately deletes
        # and re-creates records for every currently-configured repo — that
        # is unrelated to pruning. The assertion that matters here is that
        # the *cleanup* pass found nothing to prune: no repo outside the
        # configured default set was deleted, and no prune-skip warning or
        # summary line was emitted.
        deleted_repos = {call.args[0] for call in mock_store.delete_by_repo.call_args_list}
        assert deleted_repos <= set(_DEFAULT_REPOS)
        assert "Skipped pruning" not in result.output

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_delete_by_repo_error_propagates_during_prune(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """index_store.delete_by_repo raising during a --prune delete used to
        propagate and crash the whole refresh. Round 5's verifier flagged
        that as a real blast-radius gap once `IndexStore.delete_by_repo`
        started re-raising FTS-layer failures instead of swallowing them
        (Finding #2): `_delete_repo_index_data` — the cleanup-pass helper
        shared by both the tainted-repo and `--prune` deletion branches — now
        catches the failure and logs it, consistent with the other two
        best-effort cleanup-style `delete_by_repo` call sites (post-ingest-
        error purge, tainted-ref removal). This is a cleanup pass, not core
        ingestion: leaving a stale, already-unwanted repo's data in place for
        another run is strictly better than aborting an otherwise-successful
        refresh over it. The repo's metadata key is deliberately left in
        place on failure too (not deleted), so a future cleanup pass can
        still find and retry it — see `_delete_repo_index_data`'s docstring
        and the existing "orphan from future cleanup passes" comment above
        this loop."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))
        mock_store.delete_by_repo = AsyncMock(side_effect=RuntimeError("boom"))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--prune"])

        # No uncaught exception propagates out of the CLI invocation.
        assert result.exit_code == 0, result.output
        assert result.exception is None
        # The metadata key survives the failed delete, so a later cleanup
        # pass can still discover and retry this repo.
        mock_store.delete_metadata.assert_not_called()

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.embedding.EmbeddingIndexWriter")
    @patch("pipecat_context_hub.services.ingest.docs_crawler.DocsCrawler")
    @patch("pipecat_context_hub.services.ingest.github_ingest.GitHubRepoIngester")
    @patch("pipecat_context_hub.services.ingest.github_ingest.repo_ref_is_tainted")
    @patch("pipecat_context_hub.services.ingest.source_ingest.SourceIngester")
    def test_delete_by_repo_error_during_prune_surfaces_in_all_errors(
        self,
        mock_si_cls,
        mock_ref_tainted,
        mock_gh_cls,
        mock_dc_cls,
        mock_eiw_cls,
        mock_es_cls,
        mock_is_cls,
        tmp_path,
        monkeypatch,
    ):
        """Round 6 Gate 1/Codex Finding #2 (Medium): a failed cleanup-pass
        `delete_by_repo` used to be logged and swallowed with no other
        signal, so `refresh` could exit 0 while `--prune`/tainted-repo
        cleanup silently left stale/divergent records behind. Bounded fix:
        `_delete_repo_index_data` now returns `False` on failure, and its two
        call sites (both outside the `changed_repos` per-repo error-tracking
        loop) append a message to `all_errors` so the failure is visible in
        the refresh summary/error count -- without touching
        `repo_has_errors` or the exit-code contract for the changed_repos
        loop."""
        mock_store, mock_crawler, mock_github, mock_source = self._make_mocks()
        mock_is_cls.return_value = mock_store
        mock_dc_cls.return_value = mock_crawler
        mock_gh_cls.return_value = mock_github
        mock_si_cls.return_value = mock_source
        mock_ref_tainted.return_value = False

        all_meta = self._meta_with_removed_repo()
        mock_store.get_all_metadata = MagicMock(return_value=all_meta)
        mock_store.get_metadata = MagicMock(side_effect=lambda key: all_meta.get(key))
        mock_store.delete_by_repo = AsyncMock(side_effect=RuntimeError("boom"))

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["refresh", "--prune"])

        # Still a clean, non-fatal exit -- this is a best-effort cleanup pass,
        # not core ingestion.
        assert result.exit_code == 0, result.output
        assert result.exception is None
        # The failure is now visible via the refresh summary's error count:
        # `last_refresh_error_count` in the persisted metadata batch reflects
        # a non-zero `all_errors`, and the batch also stamps
        # `last_refresh_errored_at`.
        batch_calls = mock_store.set_metadata_batch.call_args_list
        assert batch_calls, "expected set_metadata_batch to be called"
        metadata_to_set = batch_calls[-1].args[0]
        assert metadata_to_set["last_refresh_error_count"] != "0"
        assert "last_refresh_errored_at" in metadata_to_set
        # This cleanup path is outside the changed_repos loop entirely, so it
        # cannot have touched that loop's repo_has_errors/exit-code
        # contract -- reconfirm exit_code is still 0 (checked above) and that
        # the metadata key was left untouched, exactly as before this fix.
        mock_store.delete_metadata.assert_not_called()


class TestRefreshIncompatibleIndex:
    """`refresh` against a pre-1.0 Chroma dir exits 2 with a bug-report hint."""

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_incompatible_index_exits_with_bug_report_hint(
        self, mock_is_cls, tmp_path, monkeypatch, caplog
    ):
        from pipecat_context_hub.services.index import IncompatibleIndexFormatError
        from pipecat_context_hub.services.index.errors import RESET_INDEX_REMEDIATION
        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        chroma_path = tmp_path / ".pipecat-context-hub" / "chroma"
        mock_is_cls.side_effect = IncompatibleIndexFormatError(chroma_path)

        monkeypatch.chdir(tmp_path)
        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 2
        # Existing remediation (embedded verbatim in exc.__str__) before the
        # Phase-2 bug-report hint appended to it.
        assert RESET_INDEX_REMEDIATION in caplog.text
        assert BUG_REPORT_ISSUE_URL in caplog.text
        assert caplog.text.index(RESET_INDEX_REMEDIATION) < caplog.text.index(BUG_REPORT_ISSUE_URL)
        # exc.__str__ embeds the absolute chroma_path; redaction must hold
        # with the appended hint in place.
        assert str(chroma_path) not in caplog.text
        assert str(tmp_path) not in caplog.text

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_failed_compaction_restore_exits_2(self, mock_is_cls, tmp_path, monkeypatch, caplog):
        """Regression (vector.py:426): a restore the open could not complete
        is a CompactionRestoreError; refresh caught only IncompatibleIndexFormatError
        there, so it exited 1 with a traceback instead of 2."""
        from pipecat_context_hub.services.index.errors import CompactionRestoreError

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        mock_is_cls.side_effect = CompactionRestoreError(
            tmp_path / ".pipecat-context-hub" / "chroma"
        )

        monkeypatch.chdir(tmp_path)
        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 2, result.output
        assert "restoring its collection failed" in caplog.text
        assert "refresh --force --reset-index" in caplog.text
        assert str(tmp_path) not in caplog.text


class TestRefreshLostVectorCollection:
    """Regression (cli.py:105, cli.py:115, cli.py:123): refresh opened with
    create=True, which recreated a lost ``latest`` empty, and only then did the
    CLI compare counts and exit 2. The refused run had already written that
    empty collection, so later reader opens (counting only the keyword half)
    served with vector search silently empty. The store now refuses before
    writing anything, and only ``--force`` may recreate it."""

    @staticmethod
    def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        from pipecat_context_hub.shared.config import StorageConfig

        data_dir = tmp_path / "hub"
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.setenv("PIPECAT_HUB_MIN_FREE_GB", "0")
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.chdir(tmp_path)
        return StorageConfig(data_dir=data_dir)

    @patch(
        "pipecat_context_hub.services.embedding.EmbeddingService",
        side_effect=AssertionError("refresh went past the open"),
    )
    def test_refresh_without_force_exits_2_and_writes_nothing(
        self, _mock_es, tmp_path, monkeypatch, caplog
    ):
        from pipecat_context_hub.services.index.reopening import open_ready_index_store
        from pipecat_context_hub.shared.interfaces import IndexUnavailableError
        from tests.unit.test_index_store import _collection_names, _lose_vector_half

        storage = self._env(tmp_path, monkeypatch)
        _lose_vector_half(storage, empty_latest=False)

        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 2, result.output
        assert "refresh --force" in caplog.text
        assert "latest" not in _collection_names(storage)  # nothing recreated
        # ... so readers still refuse, with the same remedy.
        with pytest.raises(IndexUnavailableError, match="refresh --force"):
            open_ready_index_store(storage)

    def test_force_open_recreates_it(self, tmp_path, monkeypatch):
        import logging

        from pipecat_context_hub.cli import _open_index_store_or_exit
        from tests.unit.test_index_store import _collection_names, _lose_vector_half

        storage = self._env(tmp_path, monkeypatch)
        _lose_vector_half(storage, empty_latest=False)
        config = HubConfig()
        assert config.storage.data_dir == storage.data_dir

        with pytest.raises(SystemExit) as exc:
            _open_index_store_or_exit(config, logging.getLogger("test"), rebuild=False)
        assert exc.value.code == 2
        store = _open_index_store_or_exit(config, logging.getLogger("test"), rebuild=True)
        store.close()
        assert _collection_names(storage) == ["latest"]

    @patch(
        "pipecat_context_hub.services.embedding.EmbeddingService",
        side_effect=AssertionError("refresh went past the open"),
    )
    def test_force_refresh_refuses_a_lost_keyword_half(
        self, _mock_es, tmp_path, monkeypatch, caplog
    ):
        """Regression (store.py:71): ``refresh --force`` with ``index.db`` lost
        created an empty keyword half and carried every vector forward,
        including those of retained repos it could no longer find."""
        from tests.unit.test_index_store import TestLostKeywordHalf

        storage = self._env(tmp_path, monkeypatch)
        TestLostKeywordHalf._lose_keyword_half(storage, empty=False)

        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code == 2, result.output
        assert "refresh --force --reset-index" in caplog.text

    def test_force_open_writes_no_metadata(self, tmp_path, monkeypatch):
        """Regression (cli.py:133): the open helper itself deleted every skip
        marker after a lost-vector rebuild. It now only opens; it reports the
        empty vector half and refresh decides (``_distrust_skip_markers``)."""
        import logging

        from pipecat_context_hub.cli import _open_index_store_or_exit
        from pipecat_context_hub.services.index.store import IndexStore
        from tests.unit.test_index_store import _lose_vector_half

        storage = self._env(tmp_path, monkeypatch)
        _lose_vector_half(storage, empty_latest=False)
        written = {"docs:content_hash": "abc", "repo:o/r:commit_sha": "deadbeef"}
        store = IndexStore(storage, create=True, rebuild=True)  # write the metadata
        for key, value in written.items():
            store.set_metadata(key, value)
        store.close()

        reopened = _open_index_store_or_exit(HubConfig(), logging.getLogger("test"), rebuild=True)
        try:
            assert reopened.vector_empty
            assert reopened.get_all_metadata() == written
        finally:
            reopened.close()

    def test_distrust_skip_markers_flags_repos_and_drops_docs_hash(self, tmp_path):
        """M2/M3: commit markers (how cleanup and the tainted purge find repos)
        are kept for every repo, configured or not; each is flagged instead."""
        from pipecat_context_hub.cli import _distrust_skip_markers
        from pipecat_context_hub.services.index.store import IndexStore
        from pipecat_context_hub.shared.config import StorageConfig

        store = IndexStore(StorageConfig(data_dir=tmp_path / "hub"), create=True)
        try:
            before = {
                "docs:content_hash": "abc",
                "repo:o/r:commit_sha": "deadbeef",
                "repo:gone/x:commit_sha": "cafe",
                "framework_version": "latest",
            }
            for key, value in before.items():
                store.set_metadata(key, value)
            _distrust_skip_markers(store)
            after = store.get_all_metadata()
        finally:
            store.close()
        assert after == {
            **{k: v for k, v in before.items() if k != "docs:content_hash"},
            "repo:o/r:vector_empty": "1",
            "repo:gone/x:vector_empty": "1",
        }

    def test_unusable_keyword_schema_exits_2(self, tmp_path, monkeypatch, caplog):
        """Regression (cli.py:121): SQLite reports a schema the index cannot
        use (a ``chunks`` table without ``content``) as OperationalError, which
        the CLI re-raised as transient: traceback, exit 1, no reset remedy."""
        import logging
        import sqlite3

        from pipecat_context_hub.cli import _open_index_store_or_exit

        storage = self._env(tmp_path, monkeypatch)
        storage.data_dir.mkdir(parents=True)
        with sqlite3.connect(storage.sqlite_path) as conn:
            conn.execute("CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, body TEXT)")
            conn.execute("INSERT INTO chunks VALUES ('a', 'pipecat')")
        conn.close()

        with caplog.at_level("ERROR", logger="test"), pytest.raises(SystemExit) as exc:
            _open_index_store_or_exit(HubConfig(), logging.getLogger("test"), rebuild=False)
        assert exc.value.code == 2
        assert "refresh --force --reset-index" in caplog.text
        assert str(tmp_path) not in caplog.text

    def test_corrupt_keyword_database_exits_2(self, tmp_path, monkeypatch, caplog):
        """Regression (cli.py:109): a malformed index.db raised a bare
        sqlite3.DatabaseError (traceback, exit 1) instead of exit 2 with the
        reset remedy the readers give."""
        import logging

        from pipecat_context_hub.cli import _open_index_store_or_exit

        storage = self._env(tmp_path, monkeypatch)
        storage.data_dir.mkdir(parents=True)
        storage.sqlite_path.write_bytes(b"not a database" * 512)

        with caplog.at_level("ERROR", logger="test"), pytest.raises(SystemExit) as exc:
            _open_index_store_or_exit(HubConfig(), logging.getLogger("test"), rebuild=False)
        assert exc.value.code == 2
        assert "refresh --force --reset-index" in caplog.text

    @pytest.mark.parametrize(("args", "rebuild"), [([], False), (["--force"], True)])
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_refresh_passes_force_as_rebuild(
        self, mock_is_cls, args, rebuild, tmp_path, monkeypatch
    ):
        from pipecat_context_hub.services.index.errors import MissingVectorCollectionError

        self._env(tmp_path, monkeypatch)
        mock_is_cls.side_effect = MissingVectorCollectionError(tmp_path / "hub" / "chroma")

        result = CliRunner().invoke(main, ["refresh", *args])

        assert result.exit_code == 2, result.output
        assert mock_is_cls.call_args.kwargs["rebuild"] is rebuild


class TestServeEmptyIndex:
    """Serve must fail fast on empty or unopenable indexes rather than hang.

    Each index-unready branch also gets a Phase-2 bug-report hint appended
    after its existing remediation — verified via ``caplog`` since these
    paths log through ``logging``, not ``click.echo``.
    """

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_empty_index_exits_nonzero(self, mock_is_cls, tmp_path, monkeypatch, caplog):
        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        mock_store = MagicMock()
        mock_store.get_index_stats = MagicMock(
            return_value={
                "counts_by_type": {},
                "total": 0,
                "commit_shas": [],
            }
        )
        mock_store.close = MagicMock()
        mock_is_cls.return_value = mock_store

        monkeypatch.chdir(tmp_path)
        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 2
        mock_store.close.assert_called_once()
        assert "refresh" in caplog.text
        assert BUG_REPORT_ISSUE_URL in caplog.text
        assert caplog.text.index("refresh") < caplog.text.index(BUG_REPORT_ISSUE_URL)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_open_failure_exits_nonzero(self, mock_is_cls, tmp_path, monkeypatch, caplog):
        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        mock_is_cls.side_effect = RuntimeError("corrupt sqlite")

        monkeypatch.chdir(tmp_path)
        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 2
        assert "--reset-index" in caplog.text
        assert BUG_REPORT_ISSUE_URL in caplog.text
        assert caplog.text.index("--reset-index") < caplog.text.index(BUG_REPORT_ISSUE_URL)

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_incompatible_index_format_exits_with_bug_report_hint(
        self, mock_is_cls, tmp_path, monkeypatch, caplog
    ):
        """The third serve-startup index-unready branch (:263-274), distinct
        from the generic open-failure branch above."""
        from pipecat_context_hub.services.index import IncompatibleIndexFormatError
        from pipecat_context_hub.services.index.errors import RESET_INDEX_REMEDIATION
        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        chroma_path = tmp_path / ".pipecat-context-hub" / "chroma"
        mock_is_cls.side_effect = IncompatibleIndexFormatError(chroma_path)

        monkeypatch.chdir(tmp_path)
        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 2
        assert RESET_INDEX_REMEDIATION in caplog.text
        assert BUG_REPORT_ISSUE_URL in caplog.text
        assert caplog.text.index(RESET_INDEX_REMEDIATION) < caplog.text.index(BUG_REPORT_ISSUE_URL)
        assert str(chroma_path) not in caplog.text
        assert str(tmp_path) not in caplog.text

    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_stats_failure_closes_store(self, mock_is_cls, tmp_path, monkeypatch):
        """If IndexStore opens but get_index_stats raises, close() is called."""
        mock_store = MagicMock()
        mock_store.get_index_stats = MagicMock(side_effect=RuntimeError("fts broken"))
        mock_store.close = MagicMock()
        mock_is_cls.return_value = mock_store

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 2
        mock_store.close.assert_called_once()

    @patch("pipecat_context_hub.services.embedding.EmbeddingService")
    @patch("pipecat_context_hub.services.index.store.IndexStore")
    def test_post_open_exception_closes_store(
        self, mock_is_cls, mock_es_cls, tmp_path, monkeypatch
    ):
        """An exception after successful open must still close the store."""
        mock_store = MagicMock()
        mock_store.get_index_stats = MagicMock(
            return_value={
                "counts_by_type": {"doc": 1},
                "total": 1,
                "commit_shas": [],
            }
        )
        mock_store.close = MagicMock()
        mock_is_cls.return_value = mock_store
        mock_es_cls.side_effect = RuntimeError("embedding model missing")

        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code != 0
        mock_store.close.assert_called_once()


class TestServeRefreshGate:
    """`serve`'s index handle across a refresh (its gate is the reopening handle)."""

    @staticmethod
    def _ready_store() -> MagicMock:
        store = MagicMock()
        store.get_index_stats = MagicMock(
            return_value={"counts_by_type": {"doc": 1}, "total": 1, "commit_shas": []}
        )
        return store

    @contextlib.contextmanager
    def _run_serve(
        self, tmp_path: Path, monkeypatch, stores: list[MagicMock]
    ) -> Iterator[tuple[Path, dict[str, Any]]]:
        data_dir = tmp_path / "hub"
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.chdir(tmp_path)
        captured: dict[str, Any] = {}
        serving = threading.Event()
        release = threading.Event()

        def _fake_create_server(*args, **kwargs):
            captured["args"], captured["kwargs"] = args, kwargs
            return MagicMock()

        def _fake_serve(*_args, **_kwargs) -> None:
            serving.set()
            release.wait(timeout=30)

        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch("pipecat_context_hub.services.index.store.IndexStore", side_effect=stores)
            )
            stack.enter_context(patch("pipecat_context_hub.services.embedding.EmbeddingService"))
            stack.enter_context(
                patch("pipecat_context_hub.server.transport.serve_stdio", side_effect=_fake_serve)
            )
            stack.enter_context(
                patch(
                    "pipecat_context_hub.server.main.create_server",
                    side_effect=_fake_create_server,
                )
            )
            stack.enter_context(
                patch(
                    "pipecat_context_hub.shared.reranker.probe_reranker",
                    return_value=("m", None, "config_disabled"),
                )
            )
            outcome: dict[str, Any] = {}

            def _serve() -> None:
                try:
                    outcome["result"] = CliRunner().invoke(main, ["serve"])
                finally:
                    serving.set()  # also unblocks the wait below if serve died early

            thread = threading.Thread(target=_serve, name="test-serve")
            thread.start()
            try:
                assert serving.wait(timeout=30), "serve never reached serve_stdio"
                assert "result" not in outcome, outcome["result"].output
                # The gate is exercised while serve is still up: close() is terminal.
                yield data_dir, captured
            finally:
                release.set()
                thread.join(timeout=30)
            assert outcome["result"].exit_code == 0, outcome["result"].output

    @staticmethod
    def _simulate_refresh(data_dir: Path) -> None:
        import os

        from pipecat_context_hub.shared.index_lock import REFRESH_LOCK, IndexLock, lock_path

        os.utime(lock_path(data_dir, REFRESH_LOCK), ns=(1, 1))
        with IndexLock(data_dir, REFRESH_LOCK, exclusive=True):
            pass

    def test_reopen_after_a_refresh_reloads_the_deprecation_map(self, tmp_path, monkeypatch):
        """Regression (cli.py:920): serve used to keep the startup deprecation
        map after reopening a refreshed index, so check_deprecation paired a
        rebuilt index with an old map until restart."""
        from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap

        map_path = tmp_path / "hub" / "deprecation_map.json"
        DeprecationMap(pipecat_commit_sha="old").save(map_path)
        stores = [self._ready_store(), self._ready_store()]
        with self._run_serve(tmp_path, monkeypatch, stores) as (data_dir, captured):
            retriever = captured["args"][0]
            assert retriever.deprecation_map.pipecat_commit_sha == "old"
            DeprecationMap(pipecat_commit_sha="new").save(map_path)
            self._simulate_refresh(data_dir)
            assert captured["kwargs"]["unavailable_reason"]() is None
            assert retriever.deprecation_map.pipecat_commit_sha == "new"

    def test_reopened_empty_index_answers_with_the_unready_message(self, tmp_path, monkeypatch):
        """Regression (reopening.py:46): a reopen runs the startup readiness
        checks, so an index a failed refresh left empty gets the documented
        message instead of empty results."""
        empty = MagicMock()
        empty.get_index_stats = MagicMock(
            return_value={"counts_by_type": {}, "total": 0, "commit_shas": []}
        )
        with self._run_serve(tmp_path, monkeypatch, [self._ready_store(), empty]) as (
            data_dir,
            captured,
        ):
            self._simulate_refresh(data_dir)
            message = captured["kwargs"]["unavailable_reason"]()
            assert message is not None and "is empty (0 records)" in message
            empty.close.assert_called_once()

    def test_create_server_gets_a_typed_handle(self, tmp_path, monkeypatch):
        from pipecat_context_hub.services.index.reopening import ReopeningIndexStore

        with self._run_serve(tmp_path, monkeypatch, [self._ready_store()]) as (_, captured):
            handle = captured["args"][1]
            assert isinstance(handle, ReopeningIndexStore)
            assert captured["kwargs"]["unavailable_reason"] == handle.unavailable_reason

    def test_serve_handle_delegates_get_counts_by_repo(self, tmp_path, monkeypatch):
        store = self._ready_store()
        store.get_counts_by_repo = MagicMock(return_value={"owner/repo": 3})
        with self._run_serve(tmp_path, monkeypatch, [store]) as (_, captured):
            handle = captured["args"][1]
            assert handle.get_counts_by_repo() == {"owner/repo": 3}
            store.get_counts_by_repo.assert_called_once_with()

    def test_serve_lets_a_running_read_finish_before_closing(self, tmp_path, monkeypatch):
        """A tool call's index read runs in a thread that outlives the event loop."""
        events: list[str] = []
        reading, store = threading.Event(), self._ready_store()
        store.close = MagicMock(side_effect=lambda: events.append("closed"))

        with self._run_serve(tmp_path, monkeypatch, [store]) as (_, captured):
            handle = captured["args"][1]

            def read() -> dict[str, int]:
                reading.set()
                deadline = time.monotonic() + 30
                while not handle._closed and time.monotonic() < deadline:
                    time.sleep(0.005)
                time.sleep(0.1)  # still reading once serve has asked to close
                events.append("read")
                return {}

            store.get_counts_by_repo = MagicMock(side_effect=read)
            reader = threading.Thread(target=handle.get_counts_by_repo)
            reader.start()
            assert reading.wait(timeout=30)
        reader.join(timeout=30)
        assert events == ["read", "closed"]

    def test_serve_passes_config_repo_sets_to_create_server(self, tmp_path, monkeypatch):
        """`serve` captures `effective_repos` / `tainted_repos` once, as frozensets."""
        monkeypatch.setenv("PIPECAT_HUB_EXTRA_REPOS", "acme/one,taint/me")
        monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", "taint/me")
        expected = HubConfig().sources
        with self._run_serve(tmp_path, monkeypatch, [self._ready_store()]) as (_, captured):
            kwargs = captured["kwargs"]
            assert isinstance(kwargs["configured_repos"], frozenset)
            assert isinstance(kwargs["tainted_repos"], frozenset)
            assert kwargs["configured_repos"] == frozenset(expected.effective_repos)
            assert "acme/one" in kwargs["configured_repos"]
            assert "taint/me" not in kwargs["configured_repos"]
            assert kwargs["tainted_repos"] == frozenset({"taint/me"})


class TestServeRerankerTelemetry:
    """`serve`'s startup reranker-disabled log line gets the same
    ``BUG_REPORT_ISSUE_URL`` treatment as the other two emitters (the
    cli_query warning and the MCP degraded-hub clause) for `not_cached`,
    and never for `config_disabled` (a deliberate operator choice).
    """

    def _mock_store(self) -> MagicMock:
        store = MagicMock()
        store.get_index_stats = MagicMock(
            return_value={"counts_by_type": {"doc": 1}, "total": 1, "commit_shas": []}
        )
        store.close = MagicMock()
        return store

    def _patch_common(self, stack, mock_store: MagicMock) -> dict[str, object]:
        """Patch the index/embedding/transport layer and capture the kwargs
        `create_server` was called with, without letting `serve_stdio`
        actually block on stdio."""
        stack.enter_context(
            patch(
                "pipecat_context_hub.services.index.store.IndexStore",
                return_value=mock_store,
            )
        )
        stack.enter_context(
            patch(
                "pipecat_context_hub.services.embedding.EmbeddingService",
                return_value=MagicMock(),
            )
        )
        stack.enter_context(
            patch("pipecat_context_hub.server.transport.serve_stdio", return_value=None)
        )
        captured_kwargs: dict[str, object] = {}

        def _fake_create_server(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return MagicMock()

        stack.enter_context(
            patch(
                "pipecat_context_hub.server.main.create_server",
                side_effect=_fake_create_server,
            )
        )
        return captured_kwargs

    @pytest.mark.parametrize("version", ["local", "1.19"])
    def test_not_cached_names_a_command_that_runs_here(
        self, tmp_path, monkeypatch, caplog, version
    ):
        import contextlib

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", version)
        reopening = "pipecat_context_hub.services.index.reopening"
        monkeypatch.setattr(f"{reopening}._require_database_for_version", lambda _storage: None)
        with contextlib.ExitStack() as stack:
            self._patch_common(stack, self._mock_store())
            stack.enter_context(
                patch(
                    "pipecat_context_hub.shared.reranker.probe_reranker",
                    return_value=("cross-encoder/ms-marco-MiniLM-L-6-v2", None, "not_cached"),
                )
            )
            CliRunner().invoke(main, ["serve"])
        assert ("hub refresh'" in caplog.text) == (version == "local")
        assert ("hub builds fetch-models'" in caplog.text) == (version != "local")

    def test_not_cached_includes_bug_report_url(self, tmp_path, monkeypatch, caplog):
        import contextlib

        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        monkeypatch.chdir(tmp_path)
        with contextlib.ExitStack() as stack:
            self._patch_common(stack, self._mock_store())
            stack.enter_context(
                patch(
                    "pipecat_context_hub.shared.reranker.probe_reranker",
                    return_value=("cross-encoder/ms-marco-MiniLM-L-6-v2", None, "not_cached"),
                )
            )
            with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
                result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 0, result.output
        assert "refresh" in caplog.text
        assert BUG_REPORT_ISSUE_URL in caplog.text
        assert caplog.text.index("refresh") < caplog.text.index(BUG_REPORT_ISSUE_URL)

    def test_config_disabled_omits_bug_report_url(self, tmp_path, monkeypatch, caplog):
        import contextlib

        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        monkeypatch.chdir(tmp_path)
        with contextlib.ExitStack() as stack:
            self._patch_common(stack, self._mock_store())
            stack.enter_context(
                patch(
                    "pipecat_context_hub.shared.reranker.probe_reranker",
                    return_value=(
                        "cross-encoder/ms-marco-MiniLM-L-6-v2",
                        None,
                        "config_disabled",
                    ),
                )
            )
            with caplog.at_level("WARNING", logger="pipecat_context_hub.cli"):
                result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 0, result.output
        assert BUG_REPORT_ISSUE_URL not in caplog.text

    def test_reranker_status_provider_reports_load_failed_on_runtime_flip(
        self, tmp_path, monkeypatch
    ):
        """Phase-4 reachability guard, not just an assertion about
        instruction prose: force a constructed reranker's ``.enabled`` false
        (simulating a runtime ONNX load failure inside the long-lived
        `serve` process) and confirm the live `_reranker_status()` closure
        passed to `create_server` reports `disabled_reason="load_failed"` —
        the exact mechanism the MCP degraded-hub clause names.
        """
        import contextlib

        fake_cross_encoder = MagicMock()
        fake_cross_encoder.enabled = False

        monkeypatch.chdir(tmp_path)
        with contextlib.ExitStack() as stack:
            captured_kwargs = self._patch_common(stack, self._mock_store())
            stack.enter_context(
                patch(
                    "pipecat_context_hub.shared.reranker.probe_reranker",
                    return_value=("cross-encoder/ms-marco-MiniLM-L-6-v2", None, None),
                )
            )
            stack.enter_context(
                patch(
                    "pipecat_context_hub.services.retrieval.cross_encoder.CrossEncoderReranker",
                    return_value=fake_cross_encoder,
                )
            )
            result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 0, result.output
        provider = cast(Callable[[], Any], captured_kwargs["reranker_status_provider"])
        status = provider()
        assert status.enabled is False
        assert status.disabled_reason == "load_failed"


class TestSafeHr:
    def test_utf8_returns_box_drawing(self, monkeypatch):
        fake_stdout = MagicMock()
        fake_stdout.encoding = "utf-8"
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", fake_stdout)
        assert _safe_hr(5) == "\u2500" * 5

    def test_cp1252_falls_back_to_ascii(self, monkeypatch):
        fake_stdout = MagicMock()
        fake_stdout.encoding = "cp1252"
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", fake_stdout)
        assert _safe_hr(4) == "----"

    def test_cp1254_falls_back_to_ascii(self, monkeypatch):
        fake_stdout = MagicMock()
        fake_stdout.encoding = "cp1254"
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", fake_stdout)
        assert _safe_hr(3) == "---"

    def test_cp437_keeps_box_drawing(self, monkeypatch):
        """cp437 is an OEM codepage that does include U+2500 — keep the glyph."""
        fake_stdout = MagicMock()
        fake_stdout.encoding = "cp437"
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", fake_stdout)
        assert _safe_hr(3) == "\u2500\u2500\u2500"

    def test_missing_encoding_falls_back_to_ascii(self, monkeypatch):
        fake_stdout = MagicMock(spec=[])  # no .encoding attribute
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", fake_stdout)
        assert _safe_hr(2) == "--"


class TestPrintRefreshSummaryEncoding:
    def test_does_not_raise_on_cp1254(self, monkeypatch):
        import io

        cp1254_stdout = io.TextIOWrapper(
            io.BytesIO(), encoding="cp1254", errors="strict", write_through=True
        )
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", cp1254_stdout)

        source_status: dict[str, dict[str, str | int]] = {
            "pipecat-ai/pipecat": {
                "status": "updated",
                "sha": "abcdef12",
                "existing": 100,
                "updated": 200,
            },
        }
        # Should not raise UnicodeEncodeError; _safe_hr falls back to ASCII.
        _print_refresh_summary(source_status, 200, 0, 1.2)
        cp1254_stdout.flush()
        raw = cp1254_stdout.buffer.getvalue().decode("cp1254")
        assert "\u2500" not in raw
        assert "-" * 8 in raw

    def test_does_not_raise_on_cp437_with_placeholder_rows(self, monkeypatch):
        """cp437 cannot encode U+2014 em dash — every placeholder must fall back."""
        import io

        cp437_stdout = io.TextIOWrapper(
            io.BytesIO(), encoding="cp437", errors="strict", write_through=True
        )
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", cp437_stdout)

        # Exercise every placeholder code path: docs row (sha="—"),
        # skipped repo (updated="—"), error repo, and zero-existing repo.
        source_status: dict[str, dict[str, str | int]] = {
            "docs.pipecat.ai": {
                "status": "updated",
                "sha": "\u2014",
                "existing": 0,
                "updated": 500,
            },
            "pipecat-ai/pipecat": {
                "status": "skipped",
                "sha": "abcdef12",
                "existing": 1000,
                "updated": "\u2014",
            },
            "pipecat-ai/other": {
                "status": "error",
                "sha": "\u2014",
                "existing": 0,
                "updated": "\u2014",
            },
        }
        # No exception — and the em dash (which cp437 cannot encode) must
        # have been swapped for an ASCII placeholder on every row.
        _print_refresh_summary(source_status, 500, 1, 2.3)
        cp437_stdout.flush()
        raw = cp437_stdout.buffer.getvalue().decode("cp437")
        assert "\u2014" not in raw

    def test_non_encodable_sha_value_normalized(self, monkeypatch):
        """Any non-encodable cell value — not just the current em-dash
        sentinel — must be swapped for the ASCII placeholder. Guards
        against sentinel-drift silently re-introducing the crash."""
        import io

        cp437_stdout = io.TextIOWrapper(
            io.BytesIO(), encoding="cp437", errors="strict", write_through=True
        )
        monkeypatch.setattr("pipecat_context_hub.cli.sys.stdout", cp437_stdout)

        # U+2026 (ellipsis) is not encodable in cp437 either; use it as a
        # stand-in for any future sentinel drift.
        source_status: dict[str, dict[str, str | int]] = {
            "some-source": {
                "status": "updated",
                "sha": "\u2026",
                "existing": 10,
                "updated": 20,
            },
        }
        _print_refresh_summary(source_status, 20, 0, 1.0)
        cp437_stdout.flush()
        raw = cp437_stdout.buffer.getvalue().decode("cp437")
        assert "\u2026" not in raw

    _HOSTILE = "evil/x\x1b]52;c;cHduZWQ=\x07\x1b[2J"

    def test_a_configured_repo_name_is_never_printed_raw(self, capsys):
        """Rows are keyed by configured ``PIPECAT_HUB_EXTRA_REPOS`` entries,
        which nothing validates before the summary prints them."""
        row: dict[str, str | int] = {"status": "error", "sha": "-", "existing": 0, "updated": "-"}
        source_status = {self._HOSTILE: row, "pipecat-ai/pipecat": dict(row)}
        _print_refresh_summary(source_status, 0, 1, 1.0, recovered_repos=[self._HOSTILE])
        out = capsys.readouterr().out
        assert "\x1b" not in out and "\x07" not in out
        flagged = f"{self._HOSTILE!r} [invalid]"
        rows = [ln for ln in out.splitlines() if ln.startswith((flagged, "pipecat-ai/pipecat"))]
        assert len(rows) == 2 and rows[0].index("error") == rows[1].index("error")
        assert f"Recovered 1 corrupt clone(s): {flagged}" in out

    def test_an_invalid_configured_slug_error_flags_the_slug(self):
        """``Failed to clone/fetch <slug>: <exc>`` reaches the log with the
        ingester's own ``Invalid repo slug`` text, which names the slug."""
        from pipecat_context_hub.services.ingest import github_ingest

        with pytest.raises(ValueError) as caught:
            github_ingest.GitHubRepoIngester.clone_or_fetch(
                object(),  # type: ignore[arg-type]  # the slug check runs before any self use
                self._HOSTILE,
            )
        assert str(caught.value) == f"Invalid repo slug: {self._HOSTILE!r} [invalid]"

    def test_recovered_repos_surfaced_in_summary(self, capsys):
        source_status: dict[str, dict[str, str | int]] = {
            "pipecat-ai/pipecat": {
                "status": "updated",
                "sha": "abcdef12",
                "existing": 0,
                "updated": 5,
            },
        }
        _print_refresh_summary(
            source_status,
            5,
            0,
            1.0,
            recovered_repos=["pipecat-ai/pipecat"],
        )
        out = capsys.readouterr().out
        assert "Recovered 1 corrupt clone(s)" in out
        assert "pipecat-ai/pipecat" in out


class TestWarmupEnabled:
    """PIPECAT_HUB_WARMUP env var parsing."""

    @pytest.mark.parametrize("value", ["0", "false", "False", "FALSE", "no", "No", "NO"])
    def test_disabled_values(self, value: str) -> None:
        assert _warmup_enabled({"PIPECAT_HUB_WARMUP": value}) is False

    @pytest.mark.parametrize("value", ["1", "true", "True", "yes", "on", "garbage", ""])
    def test_enabled_by_default(self, value: str) -> None:
        # Any value other than the disabled set enables pre-warm — empty
        # string and garbage both fall through to the "warm" default.
        assert _warmup_enabled({"PIPECAT_HUB_WARMUP": value}) is True

    def test_unset_enables(self) -> None:
        assert _warmup_enabled({}) is True

    def test_whitespace_tolerated(self) -> None:
        assert _warmup_enabled({"PIPECAT_HUB_WARMUP": "  0  "}) is False
        assert _warmup_enabled({"PIPECAT_HUB_WARMUP": "  false  "}) is False


class TestPrewarmModels:
    """Unit tests for `_prewarm_models` — covers success, failure, skip,
    and cross-encoder-absent paths. Uses MagicMock for the embedding
    service and cross-encoder so no real model load happens."""

    def test_warmup_disabled_skips(self, monkeypatch, caplog) -> None:
        monkeypatch.setenv("PIPECAT_HUB_WARMUP", "0")
        embed = MagicMock()
        ce = MagicMock()
        with caplog.at_level("INFO", logger="pipecat_context_hub.cli"):
            _prewarm_models(embed, ce)
        embed.embed_query.assert_not_called()
        ce.ensure_model.assert_not_called()
        assert any("pre-warm skipped" in r.message for r in caplog.records)

    def test_warmup_runs_both_when_enabled(self, monkeypatch, caplog) -> None:
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        embed = MagicMock()
        ce = MagicMock()
        with caplog.at_level("INFO", logger="pipecat_context_hub.cli"):
            _prewarm_models(embed, ce)
        embed.embed_query.assert_called_once_with("warmup")
        ce.ensure_model.assert_called_once_with()
        messages = [r.message for r in caplog.records]
        assert any("Embedding model pre-warmed" in m for m in messages)
        assert any("Cross-encoder pre-warmed" in m for m in messages)

    def test_a_stop_request_during_one_load_skips_the_next(self, monkeypatch) -> None:
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        embed, ce = MagicMock(), MagicMock()
        _prewarm_models(embed, ce, stopping=lambda: embed.embed_query.called)
        embed.embed_query.assert_called_once_with("warmup")
        ce.ensure_model.assert_not_called()

    def test_no_cross_encoder_skips_ce_silently(self, monkeypatch, caplog) -> None:
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        embed = MagicMock()
        with caplog.at_level("INFO", logger="pipecat_context_hub.cli"):
            _prewarm_models(embed, None)
        embed.embed_query.assert_called_once()
        messages = [r.message for r in caplog.records]
        assert any("Embedding model pre-warmed" in m for m in messages)
        assert not any("Cross-encoder" in m for m in messages)

    def test_embedding_failure_is_non_fatal(self, monkeypatch, caplog) -> None:
        """Embedding pre-warm failure logs and proceeds to cross-encoder —
        the lazy-load path in production will handle first-query loads."""
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        embed = MagicMock()
        embed.embed_query.side_effect = RuntimeError("cold-start boom")
        ce = MagicMock()
        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            _prewarm_models(embed, ce)  # must not raise
        ce.ensure_model.assert_called_once_with()
        assert any("Embedding model pre-warm failed" in r.message for r in caplog.records)

    def test_cross_encoder_failure_is_non_fatal(self, monkeypatch, caplog) -> None:
        monkeypatch.delenv("PIPECAT_HUB_WARMUP", raising=False)
        embed = MagicMock()
        ce = MagicMock()
        ce.ensure_model.side_effect = RuntimeError("weights missing")
        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            _prewarm_models(embed, ce)  # must not raise
        assert any("Cross-encoder pre-warm failed" in r.message for r in caplog.records)


class TestDataDirSafetyFloor:
    """`_delete_local_index_storage()` is the last thing standing between a
    misconfigured `PIPECAT_HUB_DATA_DIR` and `shutil.rmtree`.

    The config-collision guard structurally cannot cover this: an operator
    who never created a `config.toml` (every user before this branch) gets no
    collision hit at all, so `PIPECAT_HUB_DATA_DIR=/` or `=$HOME` used to
    reach `rmtree` unguarded.
    """

    def _no_config_file(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.setenv("PIPECAT_HUB_CONFIG_FILE", str(tmp_path / "nonexistent.toml"))

    def test_refuses_filesystem_root(self, monkeypatch, tmp_path: Path) -> None:
        self._no_config_file(monkeypatch, tmp_path)
        rmtree = MagicMock()
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", rmtree)
        with pytest.raises(click.ClickException):
            _delete_local_index_storage(Path(Path.cwd().anchor))
        rmtree.assert_not_called()

    def test_refuses_home_directory(self, monkeypatch, tmp_path: Path) -> None:
        self._no_config_file(monkeypatch, tmp_path)
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        rmtree = MagicMock()
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", rmtree)
        with pytest.raises(click.ClickException):
            _delete_local_index_storage(home)
        rmtree.assert_not_called()

    def test_refuses_ancestor_of_home(self, monkeypatch, tmp_path: Path) -> None:
        home = tmp_path / "users" / "someone"
        home.mkdir(parents=True)
        self._no_config_file(monkeypatch, tmp_path)
        monkeypatch.setattr(Path, "home", lambda: home)
        rmtree = MagicMock()
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", rmtree)
        with pytest.raises(click.ClickException):
            _delete_local_index_storage(tmp_path / "users")
        rmtree.assert_not_called()

    def test_allows_a_real_index_directory(self, monkeypatch, tmp_path: Path) -> None:
        """The floor must not become a blanket refusal — a normal data dir,
        including a shallow containerised one like `/data`, still deletes."""
        self._no_config_file(monkeypatch, tmp_path)
        data_dir = tmp_path / "hub-data"
        data_dir.mkdir()
        (data_dir / "marker").write_text("x")
        _delete_local_index_storage(data_dir)
        assert not data_dir.exists()

    def test_refuses_differently_cased_home_on_case_insensitive_fs(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        """Round-2 finding #1: the floor compared with `==`, but
        `Path.resolve()` preserves the caller's casing on APFS/NTFS, so
        `PIPECAT_HUB_DATA_DIR=/Users/Varun` slipped past a real home of
        `/Users/varun` and reached `shutil.rmtree`. Mirrors
        test_env_loading.py's
        `test_differently_cased_dir_is_detected_on_case_insensitive_fs`.
        """
        self._no_config_file(monkeypatch, tmp_path)
        home = tmp_path / "home"
        home.mkdir()
        if not (tmp_path / "HOME").exists():
            pytest.skip("case-sensitive filesystem; casing cannot alias a directory here")
        monkeypatch.setattr(Path, "home", lambda: home)
        rmtree = MagicMock()
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", rmtree)
        with pytest.raises(click.ClickException):
            _delete_local_index_storage(tmp_path / "HOME")
        rmtree.assert_not_called()

    def test_symlinked_data_dir_stays_resolvable_after_reset(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        """Round-3 finding #1: with `PIPECAT_HUB_DATA_DIR` pointing at a
        symlink to a directory, `rmtree(resolved_data_dir)` deletes the
        link's *target* through the link, leaving the link dangling.
        `IndexStore`'s subsequent `data_dir.mkdir(parents=True,
        exist_ok=True)` then raises `FileExistsError` — `exist_ok` only
        suppresses when the existing path `is_dir()`, which a dangling
        symlink is not — so the reset aborts the rebuild it exists to
        enable.
        """
        self._no_config_file(monkeypatch, tmp_path)
        real = tmp_path / "real-data"
        real.mkdir()
        (real / "marker").write_text("x")
        link = tmp_path / "hub-data"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        _delete_local_index_storage(link)

        # The index contents really were deleted (this is still a reset)...
        assert not (real / "marker").exists()
        # ...but the operator's symlink is not left dangling.
        assert link.is_symlink()
        assert link.is_dir()
        # The exact call IndexStore makes next must not raise.
        link.mkdir(parents=True, exist_ok=True)

    def test_windows_junction_data_dir_stays_resolvable_after_reset(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        """Round-7 finding #1: on Windows a *directory junction* is followed by
        `resolve()` exactly like a symlink, but `Path.is_symlink()` reports it
        as False (its reparse tag is IO_REPARSE_TAG_MOUNT_POINT, not the
        symlink one). The repair above was gated on `is_symlink()` alone, so a
        junctioned `PIPECAT_HUB_DATA_DIR` had its target deleted through the
        junction and never recreated — leaving the configured path dangling and
        `IndexStore`'s follow-up mkdir raising FileExistsError.

        Junctions cannot be created on POSIX, so this emulates the *observable*
        Windows behavior: a real link whose `is_symlink()` answers False and
        whose `os.path.isjunction()` answers True. That is a simulation of the
        platform, not a test on it — untested against a real `mklink /J`.
        """
        self._no_config_file(monkeypatch, tmp_path)
        real = tmp_path / "real-data"
        real.mkdir()
        (real / "marker").write_text("x")
        link = tmp_path / "hub-data"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        # Windows emulation: junctions are not reported by is_symlink()...
        monkeypatch.setattr(Path, "is_symlink", lambda self: False)
        # ...they are reported by os.path.isjunction (Python 3.12+).
        monkeypatch.setattr(os.path, "isjunction", lambda p: str(p) == str(link), raising=False)

        _delete_local_index_storage(link)

        # Still a real reset: the index contents are gone...
        assert not os.path.exists(str(real / "marker"))
        # ...but the junction's target is put back, so the configured path
        # still resolves to a directory for the rebuild that follows.
        assert os.path.isdir(str(real))
        assert os.path.isdir(str(link))

    def test_plain_directory_data_dir_is_not_recreated(self, monkeypatch, tmp_path: Path) -> None:
        """Control for the two link cases above: for an ordinary directory the
        contract is "gone after reset", so the repair must not fire."""
        self._no_config_file(monkeypatch, tmp_path)
        data_dir = tmp_path / "hub-data"
        data_dir.mkdir()
        (data_dir / "marker").write_text("x")

        _delete_local_index_storage(data_dir)

        assert not data_dir.exists()

    @pytest.mark.skipif(
        os.name != "posix", reason="a control character cannot be in a Windows filename"
    )
    def test_recreate_warning_names_the_data_dir_by_shown_path(
        self, monkeypatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The reset warning names the data dir like the refusals do: repr
        tagged ``[invalid]`` when it is not printable."""
        self._no_config_file(monkeypatch, tmp_path)
        real = tmp_path / "real\x1b[2J"
        real.mkdir()
        link = tmp_path / "hub-data"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        def _fail(self: Path, *args: object, **kwargs: object) -> None:
            raise OSError("no")

        monkeypatch.setattr(Path, "mkdir", _fail)
        with caplog.at_level(logging.WARNING, logger="pipecat_context_hub.cli"):
            _delete_local_index_storage(link)
        messages = [
            r.getMessage() for r in caplog.records if "Could not recreate" in r.getMessage()
        ]
        assert len(messages) == 1
        assert f"{str(real.resolve())!r} [invalid]" in messages[0]

    def test_refuses_home_reached_through_a_symlinked_ancestor(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        """Same identity gap, reachable on case-sensitive filesystems too:
        a symlink hop naming home without matching its resolved spelling."""
        self._no_config_file(monkeypatch, tmp_path)
        real = tmp_path / "real"
        real.mkdir()
        home = real / "home"
        home.mkdir()
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")
        # `Path.home()` here reports the symlinked spelling, so its own
        # `.resolve()` yields `<tmp>/real/home` while the requested data dir
        # is spelled `<tmp>/alias/home` — one directory, two strings.
        monkeypatch.setattr(Path, "home", lambda: home)
        rmtree = MagicMock()
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", rmtree)
        with pytest.raises(click.ClickException):
            _delete_local_index_storage(alias / "home")
        rmtree.assert_not_called()

    def test_deletes_the_path_it_validated(self, monkeypatch, tmp_path: Path) -> None:
        """Round-2 finding #12: both guards ran against the expanded/resolved
        path while `rmtree` got the raw one, so a `~`-bearing `data_dir` would
        have been validated and then not deleted (guard/action drift)."""
        self._no_config_file(monkeypatch, tmp_path)
        home = tmp_path / "home"
        data_dir = home / "hub-data"
        data_dir.mkdir(parents=True)
        (data_dir / "marker").write_text("x")
        # `Path.expanduser()` reads HOME/USERPROFILE, not `Path.home()`, so
        # both the tilde expansion and the safety floor see the fake home.
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        rmtree = MagicMock()
        monkeypatch.setattr("pipecat_context_hub.cli.shutil.rmtree", rmtree)
        _delete_local_index_storage(Path("~/hub-data"))
        assert rmtree.call_args.args[0] == data_dir.resolve(strict=False)


class TestServeCwdDiagnosticRedaction:
    """The `serve cwd=` line is what operators paste into the bug-report flow
    `shared/support_links.py` promotes, so it must not carry an absolute home
    path (OS username, often a client/project name)."""

    def test_serve_cwd_log_is_home_redacted(self, monkeypatch, tmp_path: Path, caplog) -> None:
        home = tmp_path / "home"
        project = home / "customer-a"
        project.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.chdir(project)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        with patch("pipecat_context_hub.cli.Path.cwd", lambda: project):
            _log_serve_cwd()
        logged_cwd = logger.info.call_args[0][1]
        assert str(home) not in str(logged_cwd)
        assert str(logged_cwd).startswith("~")

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="the probe write is O_NOFOLLOW-gated and os.O_NOFOLLOW does "
        "not exist on Windows, so no probe file is ever written there — see "
        "TestWriteServeDebugProbe.test_probe_skipped_without_o_nofollow_on_windows.",
    )
    def test_debug_probe_content_is_home_redacted(self, monkeypatch, tmp_path: Path) -> None:
        home = tmp_path / "home"
        project = home / "customer-a"
        project.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.chdir(project)
        _write_serve_debug_probe()
        probe = home / ".cache" / "pipecat-context-hub" / "serve-debug.log"
        content = probe.read_text()
        assert str(home) not in content
        assert "cwd=~" in content


class TestPruneSkipNoticePosition:
    """The notice is the whole point of the warn-instead-of-delete change; it
    must not land *after* the line that reads as 'done' in one branch and
    before it in the other."""

    def test_notice_precedes_completion_line_in_empty_branch(self, capsys) -> None:
        _print_refresh_summary({}, 0, 0, 1.0, unpruned_repo_count=2)
        out = capsys.readouterr().out
        assert out.index("Skipped pruning") < out.index("Refresh complete")

    def test_notice_precedes_completion_line_in_table_branch(self, capsys) -> None:
        source_status: dict[str, dict[str, str | int]] = {
            "pipecat-ai/pipecat": {
                "status": "updated",
                "sha": "abcdef12",
                "existing": 0,
                "updated": 5,
            },
        }
        _print_refresh_summary(source_status, 5, 0, 1.0, unpruned_repo_count=2)
        out = capsys.readouterr().out
        assert out.index("Skipped pruning") < out.index("Refresh complete")


class TestServeCwdDiagnosticIsCrashSafe:
    """Round-4 finding #4: `_log_serve_cwd` runs unguarded on every `serve`
    boot, while its *optional* sibling `_write_serve_debug_probe` wraps the
    identical `Path.cwd()` call in `except Exception` because "a debug probe
    must never crash serve". `Path.cwd()` raises FileNotFoundError when the
    process's working directory has been unlinked — so the mandatory
    diagnostic had the inverted robustness.
    """

    def test_unlinked_cwd_does_not_crash_serve_diagnostic(self, monkeypatch) -> None:
        def _raise_no_cwd():
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr("pipecat_context_hub.cli.Path.cwd", _raise_no_cwd)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _log_serve_cwd()  # must not raise
        assert logger.info.call_args[0][1] == "<unavailable>"

    def test_home_runtime_error_does_not_crash_serve_diagnostic(self, monkeypatch) -> None:
        """`redact_home` swallows this itself today, but the guard must not
        depend on that — the whole resolution is inside the try."""

        def _raise_no_home():
            raise RuntimeError("Could not determine home directory.")

        monkeypatch.setattr(Path, "home", _raise_no_home)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _log_serve_cwd()  # must not raise
        logger.info.assert_called_once()


class TestDebugProbeEnabled:
    """Round-4 finding #11: the probe gate was an inline `== "1"`, stricter
    than every sibling PIPECAT_HUB_* boolean flag for no stated reason —
    `PIPECAT_HUB_DEBUG_PROBE=true` silently did nothing while
    `PIPECAT_HUB_PRUNE=true` worked. Both are default-off opt-ins, so they
    share `_OPT_IN_ENABLED_VALUES`.
    """

    @pytest.mark.parametrize("value", ["1", "true", "True", "TRUE", "yes", "Yes", "YES"])
    def test_recognized_values_enable(self, value: str, monkeypatch) -> None:
        monkeypatch.setenv(env_loading.DEBUG_PROBE_ENV_VAR, value)
        assert _debug_probe_enabled() is True

    @pytest.mark.parametrize("value", ["0", "false", "no", "tRuE", "maybe", ""])
    def test_unrecognized_values_stay_disabled(self, value: str, monkeypatch) -> None:
        monkeypatch.setenv(env_loading.DEBUG_PROBE_ENV_VAR, value)
        assert _debug_probe_enabled() is False

    def test_unset_defaults_false(self, monkeypatch) -> None:
        monkeypatch.delenv(env_loading.DEBUG_PROBE_ENV_VAR, raising=False)
        assert _debug_probe_enabled() is False


class TestDebugProbeSymlinkHardening:
    """Round-4 finding #9: the probe opened its log with `Path.open("a")`,
    which follows symlinks, after a default-mode `mkdir`. Anyone able to
    write in the probe directory could pre-create the log as a symlink and
    have `serve` append to an arbitrary file the server user can write.
    """

    def test_symlinked_probe_path_is_not_followed(self, tmp_path: Path, monkeypatch) -> None:
        home = tmp_path / "home"
        cache_dir = home / ".cache" / "pipecat-context-hub"
        cache_dir.mkdir(parents=True)
        victim = tmp_path / "victim.txt"
        victim.write_text("original\n")
        probe_path = cache_dir / "serve-debug.log"
        try:
            probe_path.symlink_to(victim)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        monkeypatch.setattr(Path, "home", lambda: home)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _write_serve_debug_probe()  # must not raise

        assert victim.read_text() == "original\n"
        # ELOOP arrives as an OSError through the probe's swallow-and-log
        # failure path, which reports a redacted warning rather than a
        # traceback (round-9 finding #3).
        logger.warning.assert_called_once()

    def test_probe_is_skipped_when_platform_lacks_o_nofollow(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Round-6 finding #2. `getattr(os, "O_NOFOLLOW", 0)` degraded to a
        no-op flag on platforms without it (notably Windows), so the very
        symlink the flag exists to refuse would be followed and appended to.
        Absent the protection, the probe — an optional diagnostic — must not
        run at all.
        """
        home = tmp_path / "home"
        cache_dir = home / ".cache" / "pipecat-context-hub"
        cache_dir.mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)

        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _write_serve_debug_probe()

        assert not (cache_dir / "serve-debug.log").exists()
        assert logger.warning.call_count == 1

    def test_symlinked_parent_component_is_refused(self, tmp_path: Path, monkeypatch) -> None:
        """Round-8 finding #4: O_NOFOLLOW covers only the leaf file, while
        `mkdir(parents=True)` happily walks a symlinked *intermediate*
        component — e.g. `~/.cache` planted as a symlink by another local
        account. The probe would then create its directory and append its
        diagnostics inside an attacker-chosen tree despite the stated
        protection.
        """
        home = tmp_path / "home"
        home.mkdir()
        attacker = tmp_path / "attacker"
        attacker.mkdir()
        try:
            (home / ".cache").symlink_to(attacker, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable on this platform/permissions")

        monkeypatch.setattr(Path, "home", lambda: home)
        logger = MagicMock()
        monkeypatch.setattr(cli_module, "_module_logger", logger)
        _write_serve_debug_probe()  # must not raise

        assert not (attacker / "pipecat-context-hub").exists()
        assert logger.warning.call_count == 1

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits required")
    def test_created_probe_file_and_dir_are_owner_only(self, tmp_path: Path, monkeypatch) -> None:
        import stat as stat_module

        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        _write_serve_debug_probe()
        probe_path = home / ".cache" / "pipecat-context-hub" / "serve-debug.log"
        assert stat_module.S_IMODE(probe_path.stat().st_mode) == 0o600
        assert stat_module.S_IMODE(probe_path.parent.stat().st_mode) == 0o700


class TestDeleteRepoIndexDataBookkeepingGuard:
    """Round 10 Finding #3 (updated for the atomic-batch rewrite):
    `_delete_repo_index_data`'s bookkeeping `set_metadata_batch` call (run
    only after a successful `delete_by_repo`) must itself be guarded -- an
    exception there should return `False`, with the `cleanup_failed` marker
    (written ahead of the delete) left set, not propagate uncaught. The
    batch call replaced the previous
    sequential `delete_metadata` calls, so a failure can no longer leave a
    partial set of keys cleared -- it's all-or-nothing.
    """

    async def test_batch_metadata_failure_returns_false_and_sets_cleanup_marker(self):
        from pipecat_context_hub.cli import _delete_repo_index_data

        store = MagicMock()
        store.delete_by_repo = AsyncMock(return_value=None)
        store.set_metadata_batch = MagicMock(side_effect=RuntimeError("boom"))
        store.set_metadata = MagicMock()

        result = await _delete_repo_index_data(
            store, "some-org/some-repo", "repo:some-org/some-repo:commit_sha"
        )

        assert result is False
        store.set_metadata.assert_any_call("repo:some-org/some-repo:cleanup_failed", "1")

    async def test_framework_repo_batch_failure_returns_false(self):
        """A failure while clearing framework provenance must be caught.

        The framework-repo branch clears all provenance keys plus the repo
        commit marker in one `set_metadata_batch` call. A failure there must
        still return ``False`` and leave the marker available for a retry
        scan (the batch never partially applied)."""
        from pipecat_context_hub.cli import _delete_repo_index_data
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        store = MagicMock()
        store.delete_by_repo = AsyncMock(return_value=None)
        store.set_metadata_batch = MagicMock(side_effect=RuntimeError("boom"))
        store.set_metadata = MagicMock()

        result = await _delete_repo_index_data(store, _FRAMEWORK_REPO, "repo:framework:commit_sha")

        assert result is False
        store.set_metadata.assert_any_call(f"repo:{_FRAMEWORK_REPO}:cleanup_failed", "1")

    async def test_framework_repo_clears_provenance_and_commit_marker_atomically(self):
        from pipecat_context_hub.cli import _delete_repo_index_data
        from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO

        store = MagicMock()
        store.delete_by_repo = AsyncMock(return_value=None)
        store.set_metadata_batch = MagicMock()

        result = await _delete_repo_index_data(
            store,
            _FRAMEWORK_REPO,
            f"repo:{_FRAMEWORK_REPO}:commit_sha",
        )

        assert result is True
        store.set_metadata_batch.assert_called_once()
        call = store.set_metadata_batch.call_args
        assert call.args[0] == {}
        assert set(call.kwargs["delete_keys"]) == {
            "framework_version",
            "indexed_framework_version",
            "indexed_framework_commits_ahead",
            "deprecation_map_commit_sha",
            f"repo:{_FRAMEWORK_REPO}:commit_sha",
            f"repo:{_FRAMEWORK_REPO}:pipecat_version",
            f"repo:{_FRAMEWORK_REPO}:cleanup_failed",
            f"repo:{_FRAMEWORK_REPO}:vector_empty",
        }

    async def test_successful_cleanup_clears_reingest_flags(self, tmp_path):
        """Regression (cli.py:538): a successful cleanup deleted only the
        commit marker, orphaning the repo's re-ingest flags for good (cleanup
        finds repos only through their commit marker)."""
        from pipecat_context_hub.cli import _delete_repo_index_data
        from pipecat_context_hub.services.index.store import IndexStore
        from pipecat_context_hub.shared.config import StorageConfig

        store = IndexStore(StorageConfig(data_dir=tmp_path / "hub"), create=True)
        try:
            for key in ("commit_sha", "cleanup_failed", "vector_empty"):
                store.set_metadata(f"repo:o/r:{key}", "1")
            store.set_metadata("repo:keep/me:vector_empty", "1")
            assert await _delete_repo_index_data(store, "o/r", "repo:o/r:commit_sha")
            assert store.get_all_metadata() == {"repo:keep/me:vector_empty": "1"}
        finally:
            store.close()


class TestDeleteRepoIndexDataWriteAhead:
    """`_delete_repo_index_data` writes the repo's `cleanup_failed` flag
    before deleting its records, and deletes nothing if that write fails."""

    async def test_flag_write_failure_skips_delete_and_returns_false(self):
        from pipecat_context_hub.cli import _delete_repo_index_data

        store = MagicMock()
        store.delete_by_repo = AsyncMock()
        store.set_metadata = MagicMock(side_effect=RuntimeError("set_metadata boom"))
        store.set_metadata_batch = MagicMock()

        result = await _delete_repo_index_data(
            store, "some-org/some-repo", "repo:some-org/some-repo:commit_sha"
        )

        assert result is False
        store.delete_by_repo.assert_not_awaited()
        store.set_metadata_batch.assert_not_called()

    async def test_flag_is_written_before_records_are_deleted(self):
        from pipecat_context_hub.cli import _delete_repo_index_data

        meta: dict[str, str] = {"repo:o/r:commit_sha": "abc"}
        store = MagicMock()
        store.set_metadata = MagicMock(side_effect=lambda k, v: meta.__setitem__(k, v))
        flagged_at_delete: list[bool] = []

        async def _delete_by_repo(slug):
            flagged_at_delete.append("repo:o/r:cleanup_failed" in meta)
            raise RuntimeError("FTS delete_by_repo failed")

        store.delete_by_repo = AsyncMock(side_effect=_delete_by_repo)

        assert await _delete_repo_index_data(store, "o/r", "repo:o/r:commit_sha") is False
        assert flagged_at_delete == [True]
        assert meta == {"repo:o/r:commit_sha": "abc", "repo:o/r:cleanup_failed": "1"}


class TestEnvProvenanceCarrier:
    """`main()` hands the provenance map from `load_env_layers` to subcommands
    via `ctx.obj["env_provenance"]`, and runs each loader once per invocation."""

    @staticmethod
    def _probe() -> tuple[click.Command, dict[str, Any]]:
        seen: dict[str, Any] = {}

        @click.command("provenance-probe")
        @click.pass_context
        def probe(ctx: click.Context) -> None:
            seen["obj"] = ctx.obj

        return probe, seen

    def test_main_sets_env_provenance_from_load_env_layers(self, monkeypatch):
        probe, seen = self._probe()
        monkeypatch.setitem(main.commands, "provenance-probe", probe)
        controlled = {"PIPECAT_HUB_STALE_AFTER_DAYS": "config.toml"}
        monkeypatch.setattr(env_loading, "load_env_layers", lambda: controlled)

        result = CliRunner().invoke(main, ["provenance-probe"])

        assert result.exit_code == 0, result.output
        assert seen["obj"]["env_provenance"] is controlled

    def test_main_overwrites_a_preexisting_env_provenance(self, monkeypatch):
        probe, seen = self._probe()
        monkeypatch.setitem(main.commands, "provenance-probe", probe)
        controlled = {"PIPECAT_HUB_X": ".env"}
        monkeypatch.setattr(env_loading, "load_env_layers", lambda: controlled)

        result = CliRunner().invoke(
            main, ["provenance-probe"], obj={"env_provenance": {"stale": "env"}}
        )

        assert result.exit_code == 0, result.output
        assert seen["obj"]["env_provenance"] == controlled

    def test_both_loaders_run_once_per_invocation(self, monkeypatch):
        probe, seen = self._probe()
        monkeypatch.setitem(main.commands, "provenance-probe", probe)
        calls: list[str] = []

        def _cwd() -> dict[str, str]:
            calls.append("cwd")
            return {}

        def _global(**_: object) -> dict[str, str]:
            calls.append("global")
            return {}

        monkeypatch.setattr(env_loading, "load_cwd_dotenv", _cwd)
        monkeypatch.setattr(env_loading, "load_global_config", _global)

        result = CliRunner().invoke(main, ["provenance-probe"])

        assert result.exit_code == 0, result.output
        assert calls == ["cwd", "global"]
        assert isinstance(seen["obj"]["env_provenance"], dict)


@pytest.fixture
def stubbed_serve(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, MagicMock]]:
    """`serve` with no models, index, sockets or transport: what it wires up."""
    import inspect
    import signal

    from pipecat_context_hub.server import http_transport

    stubs = {
        "create_server": MagicMock(),
        "serve_stdio": MagicMock(),
        "embedding": MagicMock(),
        "reranker": MagicMock(),
        "index": MagicMock(),
        "retriever": MagicMock(),
    }
    stubs["index"].return_value.get_index_stats.return_value = {"total": 1}
    for target, name in (
        ("server.main.create_server", "create_server"),
        ("server.transport.serve_stdio", "serve_stdio"),
        ("services.embedding.EmbeddingService", "embedding"),
        ("services.retrieval.cross_encoder.CrossEncoderReranker", "reranker"),
        ("services.index.reopening.ReopeningIndexStore", "index"),
        ("services.retrieval.hybrid.HybridRetriever", "retriever"),
    ):
        monkeypatch.setattr(f"pipecat_context_hub.{target}", stubs[name])
    monkeypatch.setattr(
        "pipecat_context_hub.shared.reranker.probe_reranker",
        lambda config: ("stub-reranker", None, None),
    )
    real_serve_http = http_transport.serve_http
    stubs["serve_http"] = (
        AsyncMock() if inspect.iscoroutinefunction(real_serve_http) else MagicMock()
    )
    bound = MagicMock()
    bound.getsockname.return_value = ("127.0.0.1", 8000)
    stubs["bind_sockets"] = MagicMock(return_value=[bound])
    for name in ("serve_http", "bind_sockets"):
        monkeypatch.setattr(http_transport, name, stubs[name])
        # Also wherever `cli` may have imported it by name.
        monkeypatch.setattr(cli_module, name, stubs[name], raising=False)

    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield stubs
    for sig, handler in saved.items():
        signal.signal(sig, handler)


class TestServeTransportOptions:
    @pytest.mark.parametrize("command", ["serve", "start"])
    @pytest.mark.parametrize(
        "args",
        [
            ["--host", "127.0.0.1"],
            ["--port", "8000"],
            ["--allowed-host", "hub.example.com"],
            ["--transport", "stdio", "--port", "9000"],
        ],
    )
    def test_http_options_need_the_http_transport(
        self,
        stubbed_serve: dict[str, MagicMock],
        caplog: pytest.LogCaptureFixture,
        command: str,
        args: list[str],
    ) -> None:
        result = CliRunner().invoke(main, [command, *args])

        assert result.exit_code == 1, result.output
        assert "--transport http" in result.stderr + caplog.text
        stubbed_serve["embedding"].assert_not_called()
        stubbed_serve["serve_stdio"].assert_not_called()

    @pytest.mark.parametrize(
        ("args", "mentioned"),
        [
            (["--allowed-host", "http://hub.example.com"], "allowed-host"),
            (["--allowed-host", "*"], "allowed-host"),
            (["--host", "0.0.0.0"], "--allowed-host"),
            (["--host", "::"], "--allowed-host"),
        ],
    )
    def test_refused_binds_exit_before_models_load(
        self,
        stubbed_serve: dict[str, MagicMock],
        caplog: pytest.LogCaptureFixture,
        args: list[str],
        mentioned: str,
    ) -> None:
        result = CliRunner().invoke(main, ["serve", "--transport", "http", *args])

        assert result.exit_code == 1, result.output
        assert mentioned in result.stderr + caplog.text
        stubbed_serve["embedding"].assert_not_called()
        stubbed_serve["bind_sockets"].assert_not_called()
        stubbed_serve["serve_http"].assert_not_called()

    def test_port_that_cannot_be_bound_exits_before_models_load(
        self, stubbed_serve: dict[str, MagicMock], caplog: pytest.LogCaptureFixture
    ) -> None:
        stubbed_serve["bind_sockets"].side_effect = OSError(98, "Address already in use")

        result = CliRunner().invoke(main, ["serve", "--transport", "http", "--port", "8123"])

        assert result.exit_code == 1, result.output
        assert "8123" in result.stderr + caplog.text
        stubbed_serve["embedding"].assert_not_called()
        stubbed_serve["serve_http"].assert_not_called()

    @pytest.mark.parametrize("port", ["0", "65536", "http"])
    def test_port_out_of_range_is_a_usage_error(
        self, stubbed_serve: dict[str, MagicMock], port: str
    ) -> None:
        result = CliRunner().invoke(main, ["serve", "--transport", "http", "--port", port])

        assert result.exit_code == 2
        stubbed_serve["embedding"].assert_not_called()

    def test_http_limits_searches_and_skips_the_watchdogs(
        self, stubbed_serve: dict[str, MagicMock]
    ) -> None:
        result = CliRunner().invoke(main, ["serve", "--transport", "http"])

        assert result.exit_code == 0, result.output
        server_kwargs = stubbed_serve["create_server"].call_args.kwargs
        limit = server_kwargs["search_limit"]
        assert (limit._max_running, limit._max_wait_secs) == (8, 5.0)
        assert server_kwargs.get("idle_tracker") is None
        assert stubbed_serve["reranker"].call_args.kwargs["max_concurrent"] == 8
        stubbed_serve["serve_stdio"].assert_not_called()
        stubbed_serve["bind_sockets"].assert_called_once_with("127.0.0.1", 8000)
        served = stubbed_serve["serve_http"].call_args
        binding = served.kwargs["binding"]
        assert list(binding.sockets) == stubbed_serve["bind_sockets"].return_value
        assert "localhost:*" in binding.security.allowed_hosts and not binding.exposed
        assert served.kwargs["search_limit"] is limit
        assert served.kwargs["signals"].wait_secs == 8.0
        for sock in stubbed_serve["bind_sockets"].return_value:
            sock.close.assert_called()

    def test_http_limits_come_from_the_environment(
        self, stubbed_serve: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PIPECAT_HUB_MAX_CONCURRENT_SEARCHES", "3")
        monkeypatch.setenv("PIPECAT_HUB_SEARCH_WAIT_SECS", "1.5")
        monkeypatch.setenv("PIPECAT_HUB_SHUTDOWN_WAIT_SECS", "0")

        result = CliRunner().invoke(main, ["serve", "--transport", "http"])

        assert result.exit_code == 0, result.output
        limit = stubbed_serve["create_server"].call_args.kwargs["search_limit"]
        assert (limit._max_running, limit._max_wait_secs) == (3, 1.5)
        assert stubbed_serve["reranker"].call_args.kwargs["max_concurrent"] == 3
        assert stubbed_serve["serve_http"].call_args.kwargs["signals"].wait_secs == 0.0

    @pytest.mark.parametrize("allowed", [False, True])
    def test_localhost_that_is_a_network_address_is_not_loopback(
        self, stubbed_serve: dict[str, MagicMock], caplog: pytest.LogCaptureFixture, allowed: bool
    ) -> None:
        (sock,) = stubbed_serve["bind_sockets"].return_value
        sock.getsockname.return_value = ("192.168.1.20", 8000)
        args = ["--allowed-host", "hub.example.com"] if allowed else []

        result = CliRunner().invoke(
            main, ["serve", "--transport", "http", "--host", "localhost", *args]
        )

        assert result.exit_code == (0 if allowed else 1), result.output
        assert ("no authentication" in caplog.text) == allowed
        assert ("192.168.1.20" in result.stderr) == (not allowed)
        assert stubbed_serve["serve_http"].called == allowed
        sock.close.assert_called()

    def test_the_warning_comes_after_the_signals_are_taken(
        self, stubbed_serve: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A full stderr pipe blocks it, and a signal then ended the process at once."""
        (sock,) = stubbed_serve["bind_sockets"].return_value
        sock.getsockname.return_value = ("192.168.1.20", 8000)
        before = signal.getsignal(signal.SIGTERM)
        during: list[Any] = []

        def warning(message: str, *_: Any, **__: Any) -> None:
            if "no authentication" in message:
                during.append(signal.getsignal(signal.SIGTERM))

        monkeypatch.setattr(logging.getLogger("pipecat_context_hub.cli"), "warning", warning)

        result = CliRunner().invoke(
            main,
            ["serve", "--transport", "http", "--host", "0.0.0.0", "--allowed-host", "hub.test"],
        )

        assert result.exit_code == 0, result.output
        assert len(during) == 1 and during[0] is not before

    def test_sockets_are_closed_when_startup_fails(
        self, stubbed_serve: dict[str, MagicMock]
    ) -> None:
        stubbed_serve["create_server"].side_effect = RuntimeError("startup failed")

        result = CliRunner().invoke(main, ["serve", "--transport", "http"])

        assert result.exit_code != 0
        for sock in stubbed_serve["bind_sockets"].return_value:
            sock.close.assert_called()

    @pytest.mark.parametrize("args", [[], ["serve"], ["serve", "--transport", "stdio"], ["start"]])
    def test_stdio_is_unlimited_and_keeps_its_watchdogs(
        self, stubbed_serve: dict[str, MagicMock], args: list[str]
    ) -> None:
        result = CliRunner().invoke(main, args)

        assert result.exit_code == 0, result.output
        server_kwargs = stubbed_serve["create_server"].call_args.kwargs
        assert server_kwargs.get("search_limit") is None
        assert server_kwargs["idle_tracker"] is not None
        assert stubbed_serve["reranker"].call_args.kwargs.get("max_concurrent") is None
        stubbed_serve["serve_stdio"].assert_called_once()
        stubbed_serve["serve_http"].assert_not_called()
        stubbed_serve["bind_sockets"].assert_not_called()

    @pytest.mark.parametrize("in_use", [False, True])
    def test_stdio_never_closes_the_index_under_a_running_read(
        self, stubbed_serve: dict[str, MagicMock], caplog: pytest.LogCaptureFixture, in_use: bool
    ) -> None:
        close = stubbed_serve["index"].return_value.close
        close.return_value = not in_use

        result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 0, result.output
        close.assert_called_once_with(wait_secs=cli_module._SERVE_CLOSE_WAIT_SECS)
        assert ("index left open" in caplog.text) == in_use

    @pytest.mark.parametrize("in_use", [False, True])
    def test_a_watchdog_never_closes_the_index_under_a_running_read(
        self,
        stubbed_serve: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        in_use: bool,
    ) -> None:
        """It closed the index at once, and the read then used a closed connection."""
        from pipecat_context_hub.server import transport

        close = stubbed_serve["index"].return_value.close
        close.return_value = not in_use
        seen: list[Any] = []

        def watchdog_fires(*_args: Any, on_watchdog_shutdown: Any, **_kwargs: Any) -> None:
            on_watchdog_shutdown()
            seen.append((close.call_args.kwargs, "index left open" in caplog.text))

        stubbed_serve["serve_stdio"].side_effect = watchdog_fires

        result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == 0, result.output
        wait_secs = cli_module._WATCHDOG_CLOSE_WAIT_SECS
        assert seen == [({"wait_secs": wait_secs}, in_use)]
        # Or the watchdog exits first, and says nothing about the index.
        assert 0 < wait_secs < transport._SHUTDOWN_CB_TIMEOUT_SECS
        assert wait_secs < transport._HARD_EXIT_TIMEOUT_SECS

    def test_start_takes_the_same_options_as_serve(self) -> None:
        def options(name: str) -> list[tuple[Any, ...]]:
            return [
                (p.name, tuple(p.opts), str(p.type), p.multiple, p.default)
                for p in main.commands[name].params
            ]

        assert options("start") == options("serve")
        assert {opts[0] for _, opts, *_ in options("serve")} == {
            "--transport",
            "--host",
            "--port",
            "--allowed-host",
        }


class TestRefreshReadmes:
    """Whole refreshes of a real SQLite index; only the sources are mocked."""

    FRAMEWORK = "pipecat-ai/pipecat"
    OTHER = "daily-co/daily-python"

    @pytest.fixture(autouse=True)
    def _mock_sources(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        from pipecat_context_hub.shared.config import StorageConfig

        data_dir = tmp_path / "hub"
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(data_dir))
        monkeypatch.chdir(tmp_path)
        self.storage = StorageConfig(data_dir=data_dir)
        self.ingested: list[str] = []
        self.failing: set[str] = set()
        self.sha = dict.fromkeys(_DEFAULT_REPOS, "abc123")
        _, crawler, github, source = TestRefreshCommand()._make_mocks()
        github.recovered_repos = set()
        github.clone_or_fetch.side_effect = lambda slug, *_a, **_k: CloneResult(
            Path("/tmp/repo"), self.sha[slug], None
        )
        github.ingest = AsyncMock(side_effect=self._ingest)
        source.ingest.return_value = MagicMock(records_upserted=0, errors=[], unread={})
        self.github = github
        mocked = "pipecat_context_hub.services"
        with (
            patch(f"{mocked}.ingest.deprecation_map.build_deprecation_map_from_registry") as dep,
            patch(f"{mocked}.embedding.EmbeddingService"),
            patch(f"{mocked}.embedding.EmbeddingIndexWriter") as writer,
            patch(f"{mocked}.ingest.docs_crawler.DocsCrawler", return_value=crawler),
            patch(f"{mocked}.ingest.github_ingest.GitHubRepoIngester", return_value=github),
            patch(f"{mocked}.ingest.github_ingest.repo_ref_is_tainted", return_value=False),
            patch(f"{mocked}.ingest.source_ingest.SourceIngester", return_value=source),
        ):
            dep.return_value = MagicMock(entries={}, save=MagicMock())
            self.writer = writer
            yield

    async def _ingest(self, *, repos: list[str], **_: Any) -> Any:
        (slug,) = repos
        self.ingested.append(slug)
        await self.writer.call_args.args[0].upsert([self._record(slug, f"new {slug}")])
        errors = ["a file could not be read"] if slug in self.failing else []
        return MagicMock(records_upserted=1, errors=errors, unread={})

    @staticmethod
    def _record(slug: str, readme: str, path: str = "bot.py") -> Any:
        from tests.unit._records import _make_record

        return _make_record(
            f"{slug}#0" if path == "bot.py" else path,
            content_type="code",
            repo=slug,
            source_url=f"https://github.com/{slug}/blob/sha/{path}",
            path=path,
            metadata={"readme_content": readme, "language": "python"},
        )

    def _old_index(self, *extra: Any) -> None:
        """Both halves, the keyword half as v0.10.2 left it: every repo is indexed at abc123."""
        from pipecat_context_hub.services.index.vector import VectorIndex
        from tests.unit._readme_cases import README_CASE_RECORDS, write_old_index

        records = [
            *README_CASE_RECORDS,
            *(self._record(slug, f"old {slug}") for slug in _DEFAULT_REPOS),
            *extra,
        ]
        vector = VectorIndex(self.storage.chroma_path, create=True)
        vector.upsert(records)
        vector.close()
        write_old_index(self.storage.sqlite_path, records)
        docs = b"# Page\nSource: https://example.com\nContent here"
        meta = {
            "docs:content_hash": hashlib.sha256(docs).hexdigest(),
            **_sha_metadata("abc123"),
            **{f"repo:{r.repo}:commit_sha": "abc123" for r in extra},
        }
        with contextlib.closing(sqlite3.connect(self.storage.sqlite_path)) as conn, conn:
            conn.executemany("INSERT INTO index_metadata VALUES (?, ?, '')", meta.items())

    def _readme(self, chunk_id: str) -> str | None:
        from pipecat_context_hub.services.index.fts import FTSIndex
        from pipecat_context_hub.shared.types import IndexQuery

        index = FTSIndex(self.storage.sqlite_path)
        try:
            found = index.search(IndexQuery(query_text="", filters={"chunk_id": chunk_id}))
        finally:
            index.close()
        return found[0].chunk.metadata.get("readme_content") if found else None

    def _assert_converted(self) -> None:
        from tests.unit._readme_cases import assert_readme_invariant, readme_copies

        assert_readme_invariant(self.storage.sqlite_path)
        assert readme_copies(self.storage.sqlite_path) == []

    def test_refresh_that_skips_every_repo_converts_an_old_index(self) -> None:
        from pipecat_context_hub.services.index.store import IndexStore
        from tests.unit._readme_cases import assert_frozen_answers

        self._old_index()
        result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        assert self.ingested == []
        self._assert_converted()
        store = IndexStore(self.storage)
        try:
            assert_frozen_answers(store)
        finally:
            store.close()
        for slug in _DEFAULT_REPOS:
            assert self._readme(f"{slug}#0") == f"old {slug}"

    @pytest.mark.parametrize("why", ["pruned", "failed ingest", "excluded"])
    def test_no_readme_outlives_its_repo(self, why: str, monkeypatch: pytest.MonkeyPatch) -> None:
        from tests.unit._readme_cases import readme_key

        gone = "gone/repo" if why == "pruned" else self.OTHER
        extra = [self._record(gone, f"old {gone}")] if why == "pruned" else []
        # A chunk of a repo that stays keeps the README that both use.
        extra += [
            self._record(gone, "shared", "gone_shared.py"),
            self._record(self.FRAMEWORK, "shared", "kept_shared.py"),
        ]
        self._old_index(*extra)
        args = ["refresh"]
        if why == "pruned":
            args.append("--prune")
        elif why == "failed ingest":
            self.sha[gone] = "def456"
            self.failing = {gone}
        else:
            monkeypatch.setenv("PIPECAT_HUB_TAINTED_REPOS", gone)

        result = CliRunner().invoke(main, args)

        assert result.exit_code == 0, result.output
        self._assert_converted()
        assert self._readme("gone_shared.py") is None
        assert self._readme("kept_shared.py") == "shared"
        with contextlib.closing(sqlite3.connect(self.storage.sqlite_path)) as conn:
            keys = {k for (k,) in conn.execute("SELECT readme_id FROM readmes")}
        assert readme_key("shared") in keys
        assert keys.isdisjoint({readme_key(f"old {gone}"), readme_key(f"new {gone}")})

    def test_full_disk_at_the_conversion_does_not_stop_the_refresh(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from tests.unit._readme_cases import assert_readme_invariant, readme_copies
        from tests.unit.test_readmes import fail_conversion_with_a_full_disk

        # Too big for the free space of any page, so the conversion has to grow the file.
        self._old_index(self._record(self.FRAMEWORK, "b" * 60_000, "000_big.py"))
        self.sha[self.OTHER] = "def456"
        calls = fail_conversion_with_a_full_disk(monkeypatch)

        with caplog.at_level("WARNING"):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 0, result.output
        assert calls and self.ingested == [self.OTHER]
        assert self._readme(f"{self.OTHER}#0") == f"new {self.OTHER}"
        assert self._readme("000_big.py") == "b" * 60_000
        assert "000_big.py" in readme_copies(self.storage.sqlite_path)
        assert_readme_invariant(self.storage.sqlite_path)

    def test_damaged_keyword_database_exits_2(self, caplog: pytest.LogCaptureFixture) -> None:
        from tests.unit.test_readmes import write_damaged_index

        write_damaged_index(self.storage)

        with caplog.at_level("ERROR", logger="pipecat_context_hub.cli"):
            result = CliRunner().invoke(main, ["refresh"])

        assert result.exit_code == 2, result.output
        assert "refresh --force --reset-index" in caplog.text
        self.github.clone_or_fetch.assert_not_called()

    def test_failed_schema_step_stops_the_refresh_before_it_writes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.unit._readme_cases import dump_index
        from tests.unit.test_readmes import deny_readme_index

        self._old_index()
        before = dump_index(self.storage.sqlite_path)
        deny_readme_index(monkeypatch)

        result = CliRunner().invoke(main, ["refresh", "--force"])

        assert result.exit_code != 0, result.output
        assert dump_index(self.storage.sqlite_path) == before
        self.github.clone_or_fetch.assert_not_called()
        assert self.ingested == []
