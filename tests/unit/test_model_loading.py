"""Unit tests for the shared quiet/offline model-loading env defaults."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from pipecat_context_hub.cli import main
from pipecat_context_hub.services.embedding import EmbeddingService
from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker
from pipecat_context_hub.shared.model_loading import download_command, quiet_model_loading

_VARS = ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_PROGRESS_BARS")


class TestQuietModelLoading:
    def test_sets_defaults_when_unset(self):
        with patch.dict("os.environ", {}, clear=False):
            for var in _VARS:
                os.environ.pop(var, None)
            quiet_model_loading()
            assert os.environ["HF_HUB_OFFLINE"] == "1"
            assert os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] == "1"

    def test_explicit_env_always_wins(self):
        explicit = {
            "HF_HUB_OFFLINE": "0",
            "HF_HUB_DISABLE_PROGRESS_BARS": "0",
        }
        with patch.dict("os.environ", explicit, clear=False):
            quiet_model_loading()
            for var, value in explicit.items():
                assert os.environ[var] == value

    def test_does_not_set_transformers_verbosity(self):
        """The ONNX backend never imports transformers, so nothing reads it."""
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("TRANSFORMERS_VERBOSITY", None)
            quiet_model_loading()
            assert "TRANSFORMERS_VERBOSITY" not in os.environ


class TestFetchModels:
    """For a machine that serves versions: `refresh` refuses to run there."""

    @pytest.fixture(autouse=True)
    def _settings(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", "1.19")
        monkeypatch.delenv("PIPECAT_HUB_DATABASE_URL", raising=False)
        monkeypatch.delenv("PIPECAT_HUB_RERANKER_ENABLED", raising=False)

    @pytest.mark.parametrize("reranker", ["ready", "failed", "off"])
    @pytest.mark.parametrize("embedding", ["ready", "failed"])
    def test_it_needs_no_database_and_says_what_failed(
        self, monkeypatch: pytest.MonkeyPatch, embedding: str, reranker: str
    ) -> None:
        asked = []

        def embed(self: EmbeddingService) -> None:
            asked.append("embedding")
            if embedding == "failed":
                raise OSError("no network")

        def rerank(self: CrossEncoderReranker) -> None:
            asked.append("reranker")
            self._available = reranker == "ready"  # as a load that failed leaves it

        monkeypatch.setattr(EmbeddingService, "ensure_model", embed)
        monkeypatch.setattr(CrossEncoderReranker, "ensure_model", rerank)
        if reranker == "off":
            monkeypatch.setenv("PIPECAT_HUB_RERANKER_ENABLED", "0")
        result = CliRunner().invoke(main, ["builds", "fetch-models"])
        if embedding == "failed":
            assert result.exit_code == 1 and "no network" in result.output
            return
        assert asked == ["embedding"] + ["reranker"] * (reranker != "off")
        assert result.exit_code == (1 if reranker == "failed" else 0), result.output

    @pytest.mark.parametrize(
        "version, command",
        [
            (None, "refresh"),
            (" ", "refresh"),
            ("local", "refresh"),
            ("1.19", "builds fetch-models"),
            ("latest", "builds fetch-models"),
        ],
    )
    def test_the_advice_is_a_command_that_runs_here(
        self, monkeypatch: pytest.MonkeyPatch, caplog, version: str | None, command: str
    ) -> None:
        if version is None:
            monkeypatch.delenv("PIPECAT_HUB_INDEX_VERSION")
        else:
            monkeypatch.setenv("PIPECAT_HUB_INDEX_VERSION", version)
        assert download_command() == f"pipecat-context-hub {command}"

        def missing(*_args: object) -> None:
            raise OSError("not cached")

        backend = "pipecat_context_hub.services.onnx_backend"
        monkeypatch.setattr(f"{backend}.OnnxTextEncoder", missing)
        monkeypatch.setattr(f"{backend}.OnnxCrossEncoder", missing)
        with pytest.raises(OSError):
            EmbeddingService().embed_query("x")
        CrossEncoderReranker(enabled=True).ensure_model()
        assert caplog.text.count(f"'pipecat-context-hub {command}'") == 2
