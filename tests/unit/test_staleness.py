"""Unit tests for the index-staleness annotation (shared/staleness.py)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from mcp import types

from pipecat_context_hub.cli import main
from pipecat_context_hub.server.main import create_server
from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap
from pipecat_context_hub.shared.index_metadata import ServedVersion
from pipecat_context_hub.shared.interfaces import IndexUnavailableError, NoVersion
from pipecat_context_hub.shared.staleness import annotate_response, staleness_info

runner = CliRunner()


def _store_refreshed_days_ago(days: float) -> MagicMock:
    store = MagicMock()
    store.served_version.return_value = None
    refreshed = datetime.now(timezone.utc) - timedelta(days=days)
    store.get_all_metadata.return_value = {"last_refresh_at": refreshed.isoformat()}
    store.get_index_stats.return_value = {"total": 10, "counts_by_type": {"doc": 10}}
    store.location = "/tmp/hub"
    return store


def _call_mcp(store: Any, tool: str) -> str:
    retriever = MagicMock()
    retriever.deprecation_map = None
    retriever._deprecation_map_path = "map.json"
    server = create_server(
        retriever, store, configured_repos=frozenset(), tainted_repos=frozenset()
    )
    entry = server.get_request_handler("tools/call")
    assert entry is not None
    params = types.CallToolRequestParams(name=tool, arguments={"symbol": "X", "query": "X"})
    call: Any = entry.handler(cast(Any, None), params)
    result = asyncio.run(call)
    return str(result.content[0].text)


class TestStalenessInfo:
    def test_fresh_index_returns_none(self):
        assert staleness_info(_store_refreshed_days_ago(1)) is None

    def test_stale_index_returns_payload_with_hint(self):
        info = staleness_info(_store_refreshed_days_ago(21))
        assert info is not None
        assert info["age_days"] >= 20
        assert "refresh" in info["hint"]

    def test_missing_timestamp_returns_none(self):
        store = MagicMock(served_version=lambda: None)
        store.get_all_metadata.return_value = {}
        assert staleness_info(store) is None

    def test_unparseable_timestamp_returns_none(self):
        store = MagicMock(served_version=lambda: None)
        store.get_all_metadata.return_value = {"last_refresh_at": "not-a-date"}
        assert staleness_info(store) is None

    @pytest.mark.parametrize(
        "written",
        [
            datetime(2020, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc),
            datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=-5, minutes=-30))),
            datetime(2020, 1, 2, 3, 4, 5, 6),
            datetime(2020, 1, 2),
        ],
    )
    def test_the_timestamp_of_a_refresh_is_returned_as_it_is(self, written: datetime):
        store = MagicMock(served_version=lambda: None)
        store.get_all_metadata.return_value = {"last_refresh_at": written.isoformat()}
        info = staleness_info(store)
        assert info is not None and info["last_refresh_at"] == written.isoformat()

    def test_a_long_timestamp_is_returned_short(self):
        """The parser accepts any number of zeros, and `get_example` leaves room for a short note."""
        store = MagicMock(served_version=lambda: None)
        long = "2020-01-01T00:00:00." + "0" * 6000 + "+00:00"
        store.get_all_metadata.return_value = {"last_refresh_at": long}
        info = staleness_info(store)
        assert info is not None and info["last_refresh_at"] == "2020-01-01T00:00:00+00:00"

    def test_env_threshold_override(self, monkeypatch):
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "30")
        assert staleness_info(_store_refreshed_days_ago(21)) is None

    def test_env_zero_disables(self, monkeypatch):
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "0")
        assert staleness_info(_store_refreshed_days_ago(365)) is None

    def test_env_negative_disables(self, monkeypatch):
        # Negative thresholds disable the annotation like 0 (the `<= 0` guard).
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "-5")
        assert staleness_info(_store_refreshed_days_ago(365)) is None

    def test_env_inf_falls_back_to_default(self, monkeypatch):
        # `inf` would make every index look fresh (age < inf is always true),
        # silently defeating the warning — it must fall back to the 7-day
        # default, so a 365-day index still annotates and a fresh one stays quiet.
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "inf")
        assert staleness_info(_store_refreshed_days_ago(365)) is not None
        assert staleness_info(_store_refreshed_days_ago(1)) is None

    def test_env_nan_falls_back_to_default(self, monkeypatch):
        # `nan` makes all comparisons false (would annotate even a fresh index)
        # — it must fall back to the default, so a fresh index stays quiet and a
        # stale one still annotates.
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "nan")
        assert staleness_info(_store_refreshed_days_ago(1)) is None
        assert staleness_info(_store_refreshed_days_ago(365)) is not None

    def test_env_non_numeric_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("PIPECAT_HUB_STALE_AFTER_DAYS", "soon")
        assert staleness_info(_store_refreshed_days_ago(1)) is None
        assert staleness_info(_store_refreshed_days_ago(365)) is not None

    @pytest.mark.parametrize("frozen", [False, True])
    @pytest.mark.parametrize("published", [1, 30])
    @pytest.mark.parametrize("checked", [None, 1, 21])
    def test_a_version_counts_from_its_last_check(
        self, checked: int | None, published: int, frozen: bool
    ):
        """Its build can be old without being outdated, and `refresh` never changes it. One that
        was never compared counts from its build. Only a frozen one is never stale."""
        store = _store_refreshed_days_ago(365)
        now = datetime.now(timezone.utc)
        when = None if checked is None else now - timedelta(days=checked)
        live_since = now - timedelta(days=published)
        store.served_version.return_value = ServedVersion("1.19", frozen, when, live_since)
        info = staleness_info(store)
        age = published if checked is None else checked
        assert (info is not None) == (age > 7 and not frozen)
        if info is not None:
            assert info["last_checked_at"] == (when.isoformat() if when else None)
            assert info["age_days"] == age
            assert ("never been compared" in info["hint"]) == (checked is None)
            assert "builds create --version 1.19" in info["hint"] and "refresh" not in str(info)

    def test_store_errors_mean_unknown(self):
        store = MagicMock(served_version=lambda: None)
        store.get_all_metadata.side_effect = RuntimeError("boom")
        assert staleness_info(store) is None

    def test_index_unavailable_is_skipped_quietly(self, caplog):
        """A refresh starting just before the read is an expected race: nothing
        is logged as an error."""
        store = MagicMock(served_version=lambda: None)
        store.get_all_metadata.side_effect = IndexUnavailableError("retry in 60-120 seconds")
        with caplog.at_level("WARNING", logger="pipecat_context_hub.shared.staleness"):
            assert staleness_info(store) is None
        assert caplog.records == []


class TestAnnotateResponse:
    def test_stale_injects_field(self):
        info = staleness_info(_store_refreshed_days_ago(21))
        payload = json.loads(annotate_response('{"hits": []}', info))
        assert payload["hits"] == []
        assert payload["index_staleness"]["age_days"] >= 20

    def test_fresh_returns_input_unchanged(self):
        raw = '{"hits": []}'
        assert annotate_response(raw, None) is raw

    @pytest.mark.parametrize("raw", ["[1, 2, 3]", "not JSON"])
    def test_other_payloads_are_unchanged(self, raw):
        assert annotate_response(raw, {"age_days": 21}) == raw

    def test_no_parsed_shortcut_parameter(self):
        """``annotate_response`` takes exactly ``(result_json, staleness)``.

        A prior revision accepted an optional ``parsed=`` dict so the CLI
        could skip a second ``json.loads`` of a string it had already
        decoded for its own retrieval-quality hint. That let a shared module
        used by both front doors carry a CLI-only perf knob, expressible in
        a way that could silently diverge from ``result_json``. Removed:
        the CLI now decodes once in ``_invoke`` for its own purposes and
        calls this function the same way MCP does, on the raw string —
        the rare extra parse (only when the index actually is stale) is
        cheaper than the API surface it bought.
        """
        import inspect

        params = inspect.signature(annotate_response).parameters
        assert list(params) == ["result_json", "staleness"]


class TestBothFrontDoors:
    """The footer reaches responses on the CLI and MCP dispatch paths alike."""

    def test_cli_response_carries_footer_when_stale(self, tmp_path):
        with (
            patch(
                "pipecat_context_hub.services.index.store.IndexStore",
                return_value=_store_refreshed_days_ago(21),
            ),
            patch.dict("os.environ", {"PIPECAT_HUB_DATA_DIR": str(tmp_path)}),
        ):
            result = runner.invoke(main, ["check-deprecation", "SomeSymbol"])
        assert result.exit_code == 0, result.stderr
        payload = json.loads(result.stdout)
        assert "refresh" in payload["index_staleness"]["hint"]

    def test_cli_status_is_never_annotated(self, tmp_path):
        with (
            patch(
                "pipecat_context_hub.services.index.store.IndexStore",
                return_value=_store_refreshed_days_ago(21),
            ),
            patch.dict("os.environ", {"PIPECAT_HUB_DATA_DIR": str(tmp_path)}),
        ):
            result = runner.invoke(main, ["status"])
        assert result.exit_code == 0, result.stderr
        assert "index_staleness" not in json.loads(result.stdout)

    def test_mcp_response_carries_footer_when_stale(self):
        payload = json.loads(_call_mcp(_store_refreshed_days_ago(21), "check_deprecation"))
        assert "refresh" in payload["index_staleness"]["hint"]


class _Index(NoVersion):
    """An index that a refresh can replace: 21 days old, then new."""

    location = "/tmp/hub"
    one_state = staticmethod(contextlib.nullcontext)

    def __init__(self) -> None:
        self.age_days = 21

    def refresh(self) -> None:
        self.age_days = 0

    def get_index_stats(self) -> dict[str, Any]:
        return {"total": 10, "counts_by_type": {"doc": 10}}

    def get_all_metadata(self) -> dict[str, str]:
        refreshed = datetime.now(timezone.utc) - timedelta(days=self.age_days)
        return {"last_refresh_at": refreshed.isoformat()}

    def get_counts_by_repo(self) -> dict[str, int]:
        return {}

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("door", "tool"),
    [("mcp", "search_docs"), ("mcp", "check_deprecation"), ("cli", "search_docs")],
)
@pytest.mark.parametrize("refreshed", ["never", "before the call", "while the tool runs"])
def test_results_from_an_old_index_never_look_fresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, door: str, tool: str, refreshed: str
) -> None:
    """The footer was read after the search, so a refresh that finished while it
    was reranking hid that its results came from a stale index."""
    index = _Index()
    ages: list[int] = []

    def read_index() -> None:
        ages.append(index.age_days)
        if refreshed == "while the tool runs":
            index.refresh()

    async def search(_args: Any, _retriever: Any) -> str:
        read_index()
        return '{"hits": []}'

    def load_map(_path: Any) -> DeprecationMap:
        read_index()
        return DeprecationMap()

    if door == "mcp":
        monkeypatch.setattr(DeprecationMap, "load", load_map)
    if refreshed == "before the call":
        index.refresh()

    if door == "cli":
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(
            "pipecat_context_hub.services.index.store.IndexStore", lambda *_, **__: index
        )
        monkeypatch.setattr(
            "pipecat_context_hub.server.dispatch.get_tool_handler", lambda _name: search
        )
        result = runner.invoke(main, ["search-docs", "X"])
        assert result.exit_code == 0, result.stderr
        text = result.stdout
    else:
        monkeypatch.setattr(
            "pipecat_context_hub.server.main.get_tool_handler", lambda _name: search
        )
        text = _call_mcp(index, tool)

    assert ages == [0 if refreshed == "before the call" else 21]
    assert ("index_staleness" in json.loads(text)) == (ages == [21])
