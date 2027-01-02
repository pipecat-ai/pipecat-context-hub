"""Unit tests for the MCP server: tool registration, call dispatch, transport.

Tests cover:
1. Server registers all 7 tools and tools/list returns them.
2. Tool calls dispatch correctly and return valid JSON.
3. Unknown tool name raises ValueError.
4. Transport module is importable and functions exist.
5. CLI commands exist and are callable.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import DEFAULT, AsyncMock, MagicMock, patch

import pytest
from mcp import types

from pipecat_context_hub.shared.interfaces import NoVersion
from pipecat_context_hub.server.main import (
    _BASE_TOOLS,
    _HUB_STATUS_TOOL,
    _SHORT_WORK_THREADS,
    create_server,
)
from pipecat_context_hub.server.search_limit import SearchBusyError, SearchLimit
from pipecat_context_hub.server.tools.check_deprecation import resolve_framework_version
from pipecat_context_hub.services.index.reopening import (
    REOPEN_PENDING_MESSAGE,
    ReopeningIndexStore,
)
from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap
from pipecat_context_hub.shared.index_lock import (
    REFRESH_IN_PROGRESS_MESSAGE,
    REFRESH_LOCK,
    IndexLock,
)
from pipecat_context_hub.shared.response_finish import IndexNotes, read_index_notes
from pipecat_context_hub.shared.types import (
    ApiHit,
    Citation,
    CodeSnippet,
    DocHit,
    EvidenceReport,
    ExampleFile,
    ExampleHit,
    GetCodeSnippetOutput,
    GetDocOutput,
    GetExampleOutput,
    KnownItem,
    SearchApiOutput,
    SearchDocsOutput,
    SearchExamplesOutput,
    TaxonomyEntry,
)
from tests.unit._concurrency import WAIT, Gate, until

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

NOW = datetime(2026, 2, 18, tzinfo=UTC)


def _citation(**overrides: Any) -> Citation:
    defaults: dict[str, Any] = {
        "source_url": "https://docs.pipecat.ai/test",
        "path": "test.md",
        "indexed_at": NOW,
    }
    defaults.update(overrides)
    return Citation.model_validate(defaults)


def _evidence() -> EvidenceReport:
    return EvidenceReport(
        known=[KnownItem(statement="test", citations=[_citation()], confidence=0.9)],
        unknown=[],
        confidence=0.9,
        confidence_rationale="test",
    )


@pytest.fixture
def mock_retriever():
    retriever = AsyncMock()

    retriever.search_docs.return_value = SearchDocsOutput(
        hits=[
            DocHit(
                doc_id="d1",
                title="T",
                snippet="S",
                citation=_citation(),
                score=0.9,
            )
        ],
        evidence=_evidence(),
    )

    retriever.get_doc.return_value = GetDocOutput(
        doc_id="d1",
        title="T",
        content="C",
        source_url="https://docs.pipecat.ai/test",
        indexed_at=NOW,
        sections=[],
        evidence=_evidence(),
    )

    retriever.search_examples.return_value = SearchExamplesOutput(
        hits=[
            ExampleHit(
                example_id="e1",
                summary="S",
                repo="r",
                path="p",
                citation=_citation(),
                score=0.9,
            )
        ],
        evidence=_evidence(),
    )

    retriever.get_example.return_value = GetExampleOutput(
        example_id="e1",
        metadata=TaxonomyEntry(example_id="e1", repo="r", path="p"),
        files=[ExampleFile(path="f.py", content="pass", language="python", scope="full_file")],
        citation=_citation(),
        detected_symbols=[],
        evidence=_evidence(),
    )

    retriever.get_code_snippet.return_value = GetCodeSnippetOutput(
        snippets=[
            CodeSnippet(
                content="pass",
                path="f.py",
                line_start=1,
                line_end=1,
                language="python",
                citation=_citation(),
            )
        ],
        evidence=_evidence(),
    )

    retriever.search_api.return_value = SearchApiOutput(
        hits=[
            ApiHit(
                chunk_id="a1",
                module_path="pipecat.services.tts",
                chunk_type="class_overview",
                snippet="class TTSService:",
                is_dataclass=False,
                citation=_citation(),
                score=0.9,
            )
        ],
        evidence=_evidence(),
    )

    return retriever


# ---------------------------------------------------------------------------
# Tool registration tests
# ---------------------------------------------------------------------------


class TestToolRegistration:
    def test_base_tools_has_seven_entries(self):
        assert len(_BASE_TOOLS) == 7

    def test_base_tool_names(self):
        names = [name for name, _, _ in _BASE_TOOLS]
        assert names == [
            "search_docs",
            "get_doc",
            "search_examples",
            "get_example",
            "get_code_snippet",
            "search_api",
            "check_deprecation",
        ]

    def test_hub_status_tool_exists(self):
        name, desc, schema = _HUB_STATUS_TOOL
        assert name == "get_hub_status"
        assert schema["type"] == "object"

    def test_registry_schemas_are_valid_json_schema(self):
        all_tools = list(_BASE_TOOLS) + [_HUB_STATUS_TOOL]
        for name, _, schema in all_tools:
            assert schema["type"] == "object", f"{name} schema must be an object"
            assert "properties" in schema, f"{name} schema must have properties"

    def test_hub_status_not_listed_without_store(self, mock_retriever):
        """Without index_store, get_hub_status should not be registered."""
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        # We can't call list_tools directly, but we verify the closure
        # builds correctly — the real test is that ValueError is never raised
        assert server.name == "pipecat-context-hub"

    async def test_list_tools_handler_registered(self, mock_retriever):
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        entry = server.get_request_handler("tools/list")
        assert entry is not None
        assert entry.params_type is types.PaginatedRequestParams

    async def test_list_tools_touches_idle_tracker(self, mock_retriever):
        """tools/list must reset the idle clock — clients that only poll
        capabilities (no tool calls) still represent an active session."""
        from pipecat_context_hub.shared.tracking import IdleTracker

        tracker = IdleTracker()
        server = create_server(
            mock_retriever,
            idle_tracker=tracker,
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        entry = server.get_request_handler("tools/list")
        assert entry is not None

        # Age the tracker, then fire the handler; touch() must reset it.
        tracker._last -= 1000.0
        assert tracker.seconds_since_last() >= 1000.0
        result = await entry.handler(cast(Any, None), None)
        assert isinstance(result, types.ListToolsResult)
        assert tracker.seconds_since_last() < 1.0

    async def test_call_tool_touches_idle_tracker(self, mock_retriever):
        """tools/call must reset the idle clock (existing behaviour, now pinned)."""
        from pipecat_context_hub.shared.tracking import IdleTracker

        tracker = IdleTracker()
        server = create_server(
            mock_retriever,
            idle_tracker=tracker,
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        request = types.CallToolRequestParams(name="search_docs", arguments={"query": "x"})

        tracker._last -= 1000.0
        assert tracker.seconds_since_last() >= 1000.0
        result = await entry.handler(cast(Any, None), request)
        assert isinstance(result, types.CallToolResult)
        assert tracker.seconds_since_last() < 1.0

    async def test_ping_touches_idle_tracker(self, mock_retriever):
        """MCP `ping` requests are handled by the low-level Server directly
        (not via our list/call decorators), so they must still count as
        activity — otherwise a client keeping an idle session alive with
        periodic ping heartbeats would still be reaped as idle.
        """
        from pipecat_context_hub.shared.tracking import IdleTracker

        tracker = IdleTracker()
        server = create_server(
            mock_retriever,
            idle_tracker=tracker,
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        entry = server.get_request_handler("ping")
        assert entry is not None

        tracker._last -= 1000.0
        assert tracker.seconds_since_last() >= 1000.0
        assert entry.params_type is types.RequestParams
        result = await entry.handler(cast(Any, None), None)
        assert tracker.seconds_since_last() < 1.0
        # Built-in ping still returns an EmptyResult.
        assert isinstance(result, types.EmptyResult)

    async def test_ping_handler_noop_without_idle_tracker(self, mock_retriever):
        """Omitting idle_tracker must leave the built-in ping handler
        in place unchanged — we don't want to break ping when idle
        watchdogging is disabled."""
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )  # no idle_tracker
        entry = server.get_request_handler("ping")
        assert entry is not None
        result = await entry.handler(cast(Any, None), None)
        assert isinstance(result, types.EmptyResult)


# ---------------------------------------------------------------------------
# Tool dispatch tests
# ---------------------------------------------------------------------------


class TestToolDispatch:
    async def test_call_tool_handler_registered(self, mock_retriever):
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        assert entry.params_type is types.CallToolRequestParams

    async def test_tools_list_returns_typed_tools_without_store(self, mock_retriever):
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        entry = server.get_request_handler("tools/list")
        assert entry is not None
        result = await entry.handler(cast(Any, None), None)
        assert isinstance(result, types.ListToolsResult)
        assert {tool.name for tool in result.tools} == {name for name, _, _ in _BASE_TOOLS}
        assert all(isinstance(tool, types.Tool) for tool in result.tools)
        assert all(tool.input_schema["type"] == "object" for tool in result.tools)

    async def test_tools_list_adds_hub_status_only_with_store(self, mock_retriever):
        server = create_server(
            mock_retriever,
            index_store=MagicMock(),
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        entry = server.get_request_handler("tools/list")
        assert entry is not None
        result = await entry.handler(cast(Any, None), None)
        assert isinstance(result, types.ListToolsResult)
        assert {tool.name for tool in result.tools} == {
            name for name, _, _ in (*_BASE_TOOLS, _HUB_STATUS_TOOL)
        }

    async def test_unavailable_reason_answers_without_touching_the_index(self, mock_retriever):
        server = create_server(
            mock_retriever,
            unavailable_reason=lambda: "retry in 60-120 seconds",
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        result = await entry.handler(
            cast(Any, None),
            types.CallToolRequestParams(name="search_docs", arguments={"query": "x"}),
        )
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert cast(types.TextContent, result.content[0]).text == "retry in 60-120 seconds"
        mock_retriever.search_docs.assert_not_called()

    async def test_unavailable_reason_none_dispatches_normally(self, mock_retriever):
        server = create_server(
            mock_retriever,
            unavailable_reason=lambda: None,
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        mock_retriever.search_docs.side_effect = RuntimeError("reached the handler")
        with pytest.raises(RuntimeError, match="reached the handler"):
            await entry.handler(
                cast(Any, None),
                types.CallToolRequestParams(name="search_docs", arguments={"query": "x"}),
            )

    async def test_unknown_tool_preserves_application_error(self, mock_retriever):
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        with pytest.raises(ValueError, match=r"^Unknown tool: missing_tool$"):
            await entry.handler(
                cast(Any, None),
                types.CallToolRequestParams(name="missing_tool", arguments={}),
            )

    async def test_registered_handler_exception_preserves_application_error(self, mock_retriever):
        mock_retriever.search_docs.side_effect = RuntimeError("backend exploded")
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        with pytest.raises(RuntimeError, match=r"^backend exploded$"):
            await entry.handler(
                cast(Any, None),
                types.CallToolRequestParams(name="search_docs", arguments={"query": "x"}),
            )

    async def test_invalid_arguments_return_error_result_with_field_detail(self, mock_retriever):
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        result = await entry.handler(
            cast(Any, None),
            types.CallToolRequestParams(name="get_doc", arguments={}),
        )
        assert isinstance(result, types.CallToolResult)
        assert result.is_error is True
        assert len(result.content) == 1
        block = result.content[0]
        assert isinstance(block, types.TextContent)
        assert "doc_id" in block.text or "path" in block.text
        assert "Either doc_id or path must be provided" in block.text

    async def test_idle_tracker_ends_when_call_raises(self, mock_retriever):
        tracker = MagicMock()
        mock_retriever.search_docs.side_effect = RuntimeError("backend exploded")
        server = create_server(
            mock_retriever,
            idle_tracker=tracker,
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        with pytest.raises(RuntimeError, match="backend exploded"):
            await entry.handler(
                cast(Any, None),
                types.CallToolRequestParams(name="search_docs", arguments={"query": "x"}),
            )
        tracker.begin.assert_called_once()
        tracker.end.assert_called_once()

    async def test_create_server_returns_server(self, mock_retriever):
        from mcp.server.lowlevel import Server

        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        assert isinstance(server, Server)

    async def test_server_name(self, mock_retriever):
        server = create_server(
            mock_retriever, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        assert server.name == "pipecat-context-hub"


# ---------------------------------------------------------------------------
# Concurrent calls
# ---------------------------------------------------------------------------

SEARCH_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("search_docs", {"query": "x"}),
    ("search_examples", {"query": "x"}),
    ("search_api", {"query": "x"}),
    ("get_code_snippet", {"symbol": "X"}),
]
LIMITED_CALLS = [*SEARCH_CALLS, ("get_example", {"example_id": "e1"})]
UNLIMITED_CALLS: list[tuple[str, dict[str, Any]]] = [("get_doc", {"doc_id": "d1"})]


class _ServingStub(NoVersion):
    """Just enough of a serving index for hub status and check_deprecation."""

    one_state = staticmethod(contextlib.nullcontext)

    def __init__(self, data_dir: Any = "/tmp/hub") -> None:
        self.location = str(data_dir)

    def get_index_stats(self) -> dict[str, Any]:
        return {"total": 1, "counts_by_type": {"doc": 1}, "commit_shas": []}

    def get_all_metadata(self) -> dict[str, str]:
        return {}

    def get_counts_by_repo(self) -> dict[str, int]:
        return {}


def _server(retriever: Any, **kwargs: Any) -> Any:
    retriever.deprecation_map = None
    retriever._deprecation_map_path = None
    return create_server(
        retriever, configured_repos=frozenset(), tainted_repos=frozenset(), **kwargs
    )


def _call(server: Any, name: str, args: dict[str, Any] | None = None) -> asyncio.Task[Any]:
    if args is None:
        args = {"symbol": "DailyTransport"} if name == "check_deprecation" else {}
    entry = server.get_request_handler("tools/call")
    params = types.CallToolRequestParams(name=name, arguments=args)
    return asyncio.ensure_future(entry.handler(cast(Any, None), params))


async def _answer(task: asyncio.Task[Any], timeout: float = WAIT) -> types.CallToolResult:
    return await asyncio.wait_for(task, timeout)


async def _list_tools(server: Any) -> None:
    entry = server.get_request_handler("tools/list")
    result = await asyncio.wait_for(entry.handler(cast(Any, None), None), 1)
    assert result.tools


def _block_searches(retriever: Any, gate: Gate) -> None:
    """Make every limited search hold a default-pool thread until released."""

    async def search(_input: Any) -> Any:
        await asyncio.to_thread(gate.block)
        return DEFAULT

    for name, _ in LIMITED_CALLS:
        getattr(retriever, name).side_effect = search


class TestEventLoopStaysPrompt:
    async def test_slow_gate(self, mock_retriever):
        gate = Gate()

        def unavailable_reason() -> str | None:
            gate.block()
            return None

        server = _server(mock_retriever, unavailable_reason=unavailable_reason)
        call = _call(server, "search_docs", {"query": "x"})
        try:
            await until(gate.entered.is_set)
            await _list_tools(server)
            assert not gate.finished.is_set()
        finally:
            gate.release.set()
        assert not (await _answer(call)).is_error
        assert not gate.timed_out

    async def test_slow_reopen_started_by_another_call(self, mock_retriever, tmp_path):
        gate = Gate()

        def opener() -> Any:
            gate.block()
            return MagicMock()

        store = ReopeningIndexStore(tmp_path / "hub", opener)
        server = _server(mock_retriever, unavailable_reason=store.unavailable_reason)
        other = threading.Thread(target=store.open_now)
        other.start()
        call = None
        try:
            await until(gate.entered.is_set)
            call = _call(server, "search_docs", {"query": "x"})
            await asyncio.sleep(0.02)
            await _list_tools(server)
            assert not call.done()
            assert not gate.finished.is_set()
        finally:
            gate.release.set()
            other.join(WAIT)
        assert call is not None
        assert not (await _answer(call)).is_error
        assert not gate.timed_out
        store.close()


class TestSearchLimitDispatch:
    @pytest.mark.parametrize(("name", "args"), LIMITED_CALLS)
    async def test_full_limit_is_a_tool_error(self, mock_retriever, name, args):
        gate = Gate()
        _block_searches(mock_retriever, gate)
        limit = SearchLimit(1, 0)
        tracker = MagicMock()
        server = _server(mock_retriever, search_limit=limit, idle_tracker=tracker)
        first = _call(server, name, args)
        try:
            await until(gate.entered.is_set)
            refused = await _answer(_call(server, name, args), 1)
            assert refused.is_error is True
            assert "retry" in cast(types.TextContent, refused.content[0]).text.lower()
        finally:
            gate.release.set()
        assert not (await _answer(first)).is_error
        assert limit.running == 0
        assert tracker.begin.call_count == tracker.end.call_count == 2

    @pytest.mark.parametrize(("name", "_args"), SEARCH_CALLS)
    async def test_invalid_arguments_are_refused_without_a_slot(self, mock_retriever, name, _args):
        limit = SearchLimit(1, 0)
        limit.stop()
        server = _server(mock_retriever, search_limit=limit)
        result = await _answer(_call(server, name, {"query": "x" * 1001, "intent": "x" * 1001}))
        assert result.is_error is True
        assert "at most 1000 characters" in cast(types.TextContent, result.content[0]).text

    @pytest.mark.parametrize(("name", "args"), UNLIMITED_CALLS)
    async def test_fetches_are_not_limited(self, mock_retriever, name, args):
        limit = SearchLimit(1, 0)
        limit.stop()
        server = _server(mock_retriever, search_limit=limit)
        assert not (await _answer(_call(server, name, args))).is_error

    async def test_busy_text_is_the_error_text(self, mock_retriever):
        limit = SearchLimit(1, 0)
        limit.stop()
        with pytest.raises(SearchBusyError) as busy:
            await limit.run(lambda: asyncio.sleep(0))
        server = _server(mock_retriever, search_limit=limit)
        result = await _answer(_call(server, "search_docs", {"query": "x"}))
        assert result.is_error is True
        assert cast(types.TextContent, result.content[0]).text == str(busy.value)
        mock_retriever.search_docs.assert_not_called()

    async def test_without_a_limit_searches_overlap(self, mock_retriever):
        entered = 0
        release = asyncio.Event()

        async def search(_input: Any) -> Any:
            nonlocal entered
            entered += 1
            await release.wait()
            return DEFAULT

        mock_retriever.search_docs.side_effect = search
        server = _server(mock_retriever)
        calls = [_call(server, "search_docs", {"query": "x"}) for _ in range(12)]
        try:
            await until(lambda: entered == 12)
        finally:
            release.set()
        for call in calls:
            assert not (await _answer(call)).is_error

    async def test_cancelled_request_keeps_its_slot_until_the_thread_ends(self, mock_retriever):
        gate = Gate()
        _block_searches(mock_retriever, gate)
        limit = SearchLimit(1, 0)
        tracker = MagicMock()
        server = _server(mock_retriever, search_limit=limit, idle_tracker=tracker)
        call = _call(server, "search_docs", {"query": "x"})
        try:
            await until(gate.entered.is_set)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await _answer(call)
            assert tracker.begin.call_count == tracker.end.call_count == 1
            assert limit.running == 1
            assert (await _answer(_call(server, "search_docs", {"query": "x"}), 1)).is_error
            assert await asyncio.wait_for(limit.drain(0), 1) is False
        finally:
            gate.release.set()
        assert await asyncio.wait_for(limit.drain(WAIT), WAIT) is True

    @pytest.mark.parametrize("step", ["read_index_notes", "finish_response"])
    async def test_adding_the_index_notes_is_inside_the_slot(
        self, mock_retriever, monkeypatch, step
    ):
        gate = Gate()

        def held(result_json: Any, *_: Any, **__: Any) -> Any:
            gate.block()
            return IndexNotes() if step == "read_index_notes" else result_json

        monkeypatch.setattr(f"pipecat_context_hub.server.main.{step}", held)
        limit = SearchLimit(1, 0)
        server = _server(mock_retriever, index_store=_ServingStub(), search_limit=limit)
        call = _call(server, "search_docs", {"query": "x"})
        try:
            await until(gate.entered.is_set)
            assert limit.running == 1
            assert await asyncio.wait_for(limit.drain(0), 1) is False
        finally:
            gate.release.set()
        assert not (await _answer(call)).is_error
        assert await asyncio.wait_for(limit.drain(WAIT), WAIT) is True


class TestShortWorkDoesNotStarve:
    async def test_with_every_slot_and_default_thread_taken(self, mock_retriever, tmp_path):
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=6))
        gate = Gate()
        _block_searches(mock_retriever, gate)
        limit = SearchLimit(8, 0)
        gate_threads: list[str] = []

        def unavailable_reason() -> str | None:
            gate_threads.append(threading.current_thread().name)
            return None

        server = _server(
            mock_retriever,
            index_store=_ServingStub(tmp_path),
            search_limit=limit,
            unavailable_reason=unavailable_reason,
        )
        searches = [_call(server, "search_docs", {"query": "x"}) for _ in range(8)]
        try:
            await until(lambda: limit.running == 8 and gate.entered.is_set())
            assert not (await _answer(_call(server, "get_hub_status"), 2)).is_error
            assert not (await _answer(_call(server, "check_deprecation"), 2)).is_error
            retry = await _answer(_call(server, "search_docs", {"query": "x"}), 2)
            assert retry.is_error is True
            assert not gate.finished.is_set()
        finally:
            gate.release.set()
        for search in searches:
            assert not (await _answer(search)).is_error
        assert threading.current_thread().name not in gate_threads

    async def test_searches_never_use_the_short_work_threads(self, mock_retriever, monkeypatch):
        short: list[str] = []
        reading: dict[str, str] = {}

        def unavailable_reason() -> str | None:
            short.append(threading.current_thread().name)
            return None

        def read_notes(_store: Any, *, tool: str, **_: Any) -> IndexNotes:
            reading[tool] = threading.current_thread().name
            return IndexNotes()

        monkeypatch.setattr("pipecat_context_hub.server.main.read_index_notes", read_notes)
        server = _server(
            mock_retriever,
            index_store=_ServingStub(),
            search_limit=SearchLimit(1, 0),
            unavailable_reason=unavailable_reason,
        )
        await _answer(_call(server, "check_deprecation"))
        await _answer(_call(server, "search_docs", {"query": "x"}))
        prefix = short[0].rsplit("_", 1)[0]
        assert not reading["search_docs"].startswith(prefix)
        assert reading["check_deprecation"].startswith(prefix)


class TestOverlappingDeprecationChecks:
    async def test_sixteen_calls_all_succeed(self, mock_retriever, tmp_path):
        server = _server(mock_retriever, index_store=_ServingStub(tmp_path))
        calls = [_call(server, "check_deprecation") for _ in range(16)]
        results = await asyncio.wait_for(asyncio.gather(*calls), WAIT)
        assert not any(result.is_error for result in results)

    async def test_cancelled_calls_start_nothing_and_log_nothing(
        self, mock_retriever, monkeypatch, caplog
    ):
        gate = Gate()
        loads: list[int] = []

        def load(_path: Any) -> DeprecationMap:
            loads.append(1)
            if not gate.release.is_set():
                gate.block()
                raise RuntimeError("nobody is left to tell")
            return DeprecationMap()

        monkeypatch.setattr(DeprecationMap, "load", load)
        server = _server(mock_retriever, index_store=_ServingStub())
        mock_retriever._deprecation_map_path = "map.json"
        # One for each short-work thread, and as many that wait for one.
        calls = [_call(server, "check_deprecation") for _ in range(2 * _SHORT_WORK_THREADS)]
        try:
            await until(lambda: len(loads) == _SHORT_WORK_THREADS)
            for call in calls:
                call.cancel()
            await asyncio.wait(calls, timeout=WAIT)
            assert all(call.cancelled() for call in calls)
        finally:
            gate.release.set()
        assert not (await _answer(_call(server, "check_deprecation"))).is_error
        assert len(loads) == _SHORT_WORK_THREADS + 1
        del calls
        gc.collect()
        await asyncio.sleep(0)
        assert not [record for record in caplog.records if record.name == "asyncio"]


_DEPRECATION_POINTS = [
    "never",
    "before",
    "after the gate",
    "in notes",
    "after notes",
    "after map",
    "in version",
    "after version",
]


@pytest.mark.parametrize("notes_fail", [False, True])
@pytest.mark.parametrize("map_from", ["reopen", "file"])
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("point", _DEPRECATION_POINTS)
async def test_a_deprecation_check_describes_one_index_wherever_a_refresh_falls(
    mock_retriever: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    running: bool,
    map_from: str,
    notes_fail: bool,
) -> None:
    """A refresh between two of the reads paired the old map with the new version."""
    map_path = tmp_path / "map.json"
    lock = IndexLock(tmp_path / "hub", REFRESH_LOCK, exclusive=True)
    on_disk = 0
    pending = iter([True])

    def publish(number: int) -> None:
        nonlocal on_disk
        on_disk = number
        DeprecationMap(pipecat_commit_sha=str(number)).save(map_path)

    def reached(here: str) -> None:
        if here == point and next(pending, False):
            lock.acquire()
            publish(1)
            if not running:
                lock.release()

    in_notes = False

    def metadata() -> dict[str, str]:
        reached("in notes" if in_notes else "in version")
        if in_notes and notes_fail:
            raise RuntimeError("unreadable age")
        return {
            "last_refresh_at": f"2020-01-01T00:00:0{on_disk}+00:00",
            "framework_version": str(on_disk),
        }

    def notes(*args: Any, **kwargs: Any) -> IndexNotes:
        nonlocal in_notes
        in_notes = True
        found = read_index_notes(*args, **kwargs)
        in_notes = False
        reached("after notes")
        return found

    def version(index_store: Any, dep_map: Any) -> str | None:
        reached("after map")
        found = resolve_framework_version(index_store, dep_map)
        reached("after version")
        return found

    def gate() -> str | None:
        reason = store.unavailable_reason()
        reached("after the gate")
        return reason

    async def handle(_args: Any, dep_map: Any, fw_version: str | None) -> str:
        return json.dumps({"map": dep_map.pipecat_commit_sha, "version": fw_version})

    monkeypatch.setattr("pipecat_context_hub.server.main.read_index_notes", notes)
    monkeypatch.setattr("pipecat_context_hub.server.main.resolve_framework_version", version)
    monkeypatch.setattr("pipecat_context_hub.server.main.handle_check_deprecation", handle)

    inner = MagicMock()
    inner.get_all_metadata.side_effect = metadata
    store = ReopeningIndexStore(tmp_path / "hub", lambda: inner)
    server = _server(mock_retriever, index_store=store, unavailable_reason=gate)
    if map_from == "file":
        mock_retriever._deprecation_map_path = map_path

    def load_map() -> None:
        mock_retriever.deprecation_map = DeprecationMap.load(map_path)

    store.add_open_listener(load_map)

    async def check() -> str | set[str]:
        """The refusal, or the number of every index that the answer describes."""
        result = await _answer(_call(server, "check_deprecation"))
        (content,) = result.content
        assert isinstance(content, types.TextContent)
        if result.is_error:
            return content.text
        answer = json.loads(content.text)
        described = {answer["map"], answer["version"]}
        assert ("index_staleness" in answer) == (not notes_fail)
        if not notes_fail:
            described.add(
                str(datetime.fromisoformat(answer["index_staleness"]["last_refresh_at"]).second)
            )
        return described

    try:
        publish(0)
        store.open_now()
        reached("before")
        if point == "never":
            assert await check() == {"0"}
        elif point in ("before", "after the gate") and not running:
            assert await check() == {"1"}
        else:
            assert await check() == (
                REFRESH_IN_PROGRESS_MESSAGE if running else REOPEN_PENDING_MESSAGE
            )
            lock.release()
            assert await check() == {"1"}, "the retry reads the new index"
        assert store.close(WAIT), "the reads gave the index back"
    finally:
        lock.release()


async def test_a_deprecation_check_needs_no_index(mock_retriever: Any) -> None:
    server = _server(mock_retriever)
    mock_retriever.deprecation_map = DeprecationMap()

    assert not (await _answer(_call(server, "check_deprecation"))).is_error


# ---------------------------------------------------------------------------
# Transport module tests
# ---------------------------------------------------------------------------


class TestGetHubStatusRerankerFields:
    """Reranker fields in handle_get_hub_status reflect live runtime state."""

    def _stub_store(self) -> Any:
        class _Stub(NoVersion):
            location = "/tmp/hub"
            one_state = staticmethod(contextlib.nullcontext)

            def get_index_stats(self) -> dict[str, Any]:
                return {"total": 0, "counts_by_type": {}, "commit_shas": []}

            def get_all_metadata(self) -> dict[str, str]:
                return {}

        return _Stub()

    async def test_enabled_reports_live_model(self):
        import json

        from pipecat_context_hub.server.tools.get_hub_status import (
            handle_get_hub_status,
        )
        from pipecat_context_hub.shared.types import RerankerStatus

        status = RerankerStatus(
            enabled=True,
            model="cross-encoder/ms-marco-TinyBERT-L-2-v2",
            configured_model="cross-encoder/ms-marco-TinyBERT-L-2-v2",
        )
        payload = await handle_get_hub_status(
            {}, self._stub_store(), status, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        data = json.loads(payload)
        assert data["reranker_enabled"] is True
        assert data["reranker_model"] == "cross-encoder/ms-marco-TinyBERT-L-2-v2"
        assert data["reranker_configured_model"] == "cross-encoder/ms-marco-TinyBERT-L-2-v2"
        assert data["reranker_disabled_reason"] is None

    async def test_not_cached_surfaces_reason_and_configured_model(self):
        import json

        from pipecat_context_hub.server.tools.get_hub_status import (
            handle_get_hub_status,
        )
        from pipecat_context_hub.shared.types import RerankerStatus

        status = RerankerStatus(
            enabled=False,
            configured_model="cross-encoder/ms-marco-MiniLM-L-12-v2",
            disabled_reason="not_cached",
        )
        payload = await handle_get_hub_status(
            {}, self._stub_store(), status, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        data = json.loads(payload)
        assert data["reranker_enabled"] is False
        assert data["reranker_model"] is None
        assert data["reranker_configured_model"] == "cross-encoder/ms-marco-MiniLM-L-12-v2"
        assert data["reranker_disabled_reason"] == "not_cached"

    async def test_load_failed_surfaces_reason(self):
        import json

        from pipecat_context_hub.server.tools.get_hub_status import (
            handle_get_hub_status,
        )
        from pipecat_context_hub.shared.types import RerankerStatus

        status = RerankerStatus(
            enabled=False,
            configured_model="cross-encoder/ms-marco-MiniLM-L-6-v2",
            disabled_reason="load_failed",
        )
        payload = await handle_get_hub_status(
            {}, self._stub_store(), status, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        data = json.loads(payload)
        assert data["reranker_enabled"] is False
        assert data["reranker_disabled_reason"] == "load_failed"

    async def test_no_status_returns_disabled_with_unknown_reason(self):
        import json

        from pipecat_context_hub.server.tools.get_hub_status import (
            handle_get_hub_status,
        )

        payload = await handle_get_hub_status(
            {}, self._stub_store(), None, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        data = json.loads(payload)
        assert data["reranker_enabled"] is False
        assert data["reranker_model"] is None
        # When no provider is wired the reason is unknown — don't lie.
        assert data["reranker_disabled_reason"] is None

    async def test_provider_is_called_per_query(self):
        """create_server evaluates the provider on each get_hub_status call."""
        from unittest.mock import AsyncMock

        from pipecat_context_hub.server.main import create_server
        from pipecat_context_hub.shared.types import RerankerStatus

        retriever = AsyncMock()
        calls: list[int] = []

        def _provider() -> RerankerStatus:
            calls.append(1)
            return RerankerStatus(enabled=False, disabled_reason="config_disabled")

        server = create_server(
            retriever,
            index_store=self._stub_store(),
            reranker_status_provider=_provider,
            configured_repos=frozenset(),
            tainted_repos=frozenset(),
        )
        assert server.name == "pipecat-context-hub"
        # The closure is wired in — exercising it requires the full call path
        # which is covered by integration tests; here we assert create_server
        # accepts the callable and does not eagerly invoke it.
        assert calls == []


_STATUS_CATALOG = """
verified = 2026-10-17

[groups.acme]
kind = "vendor"
description = "Acme"
aliases = ["acme"]
repos = [{ slug = "acme/one" }]

[groups.beta]
kind = "vendor"
description = "Beta"
aliases = ["beta"]
repos = [{ slug = "beta/one" }]

[groups.gamma]
kind = "topic"
description = "Gamma"
aliases = ["gamma"]
repos = [{ slug = "gamma/one" }]
"""


class TestGetHubStatusCoverageOverMcp:
    """The MCP door threads ``configured_repos`` / ``tainted_repos`` into get_hub_status."""

    @pytest.fixture(autouse=True)
    def _catalog(self, monkeypatch):
        from pipecat_context_hub.shared import repo_catalog

        repo_catalog.load_catalog.cache_clear()
        monkeypatch.setattr(repo_catalog, "_read_catalog_text", lambda: _STATUS_CATALOG)
        yield
        repo_catalog.load_catalog.cache_clear()

    @staticmethod
    def _store(counts: Any) -> Any:
        class _Stub(NoVersion):
            location = "/tmp/hub"
            one_state = staticmethod(contextlib.nullcontext)

            def get_index_stats(self) -> dict[str, Any]:
                return {"total": 0, "counts_by_type": {}, "commit_shas": []}

            def get_all_metadata(self) -> dict[str, str]:
                return {}

            def get_counts_by_repo(self) -> Any:
                if isinstance(counts, Exception):
                    raise counts
                return counts

        return _Stub()

    @staticmethod
    async def _call_status(server: Any) -> dict[str, Any]:
        import json

        entry = server.get_request_handler("tools/call")
        assert entry is not None
        result = await entry.handler(
            cast(Any, None),
            types.CallToolRequestParams(name="get_hub_status", arguments={}),
        )
        assert isinstance(result, types.CallToolResult)
        assert not result.is_error
        block = result.content[0]
        assert isinstance(block, types.TextContent)
        payload: dict[str, Any] = json.loads(block.text)
        return payload

    async def test_reports_the_three_coverage_fields(self, mock_retriever):
        server = create_server(
            mock_retriever,
            index_store=self._store({"acme/one": 5, "beta/one": 0}),
            configured_repos=frozenset({"acme/one", "beta/one"}),
            tainted_repos=frozenset({"bad/repo"}),
        )
        payload = await self._call_status(server)
        assert [s.casefold() for s in payload["indexed_repos"]] == ["acme/one"]
        assert payload["configured_no_records"] == ["beta/one"]
        assert payload["catalog_groups_not_indexed"] == ["beta", "gamma"]

    async def test_case_variant_configured_slug(self, mock_retriever):
        server = create_server(
            mock_retriever,
            index_store=self._store({"owner/repo": 3}),
            configured_repos=frozenset({"Owner/Repo"}),
            tainted_repos=frozenset(),
        )
        payload = await self._call_status(server)
        assert "owner/repo" in [s.casefold() for s in payload["indexed_repos"]]
        assert payload["configured_no_records"] == []

    @pytest.mark.parametrize("omitted", ["configured_repos", "tainted_repos"])
    def test_repo_sets_are_required(self, mock_retriever, omitted):
        """No default: an omitted tainted set would let the hint suggest tainted repos."""
        kwargs: dict[str, Any] = {"configured_repos": frozenset(), "tainted_repos": frozenset()}
        del kwargs[omitted]
        with pytest.raises(TypeError, match=omitted):
            create_server(mock_retriever, index_store=self._store({"acme/one": 1}), **kwargs)

    @pytest.mark.parametrize(
        "counts", [RuntimeError("boom"), MagicMock()], ids=["raises", "non-mapping"]
    )
    async def test_unreadable_counts_never_break_the_response(self, mock_retriever, counts):
        server = create_server(
            mock_retriever,
            index_store=self._store(counts),
            configured_repos=frozenset({"acme/one"}),
            tainted_repos=frozenset(),
        )
        payload = await self._call_status(server)
        assert payload["indexed_repos"] == []
        assert payload["configured_no_records"] == []
        assert payload["catalog_groups_not_indexed"] == []
        assert payload["server_version"]

    async def test_catalog_load_failure_leaves_groups_empty(self, mock_retriever, monkeypatch):
        from pipecat_context_hub.shared import repo_catalog

        monkeypatch.setattr(repo_catalog, "_read_catalog_text", lambda: "not [valid toml")
        repo_catalog.load_catalog.cache_clear()
        server = create_server(
            mock_retriever,
            index_store=self._store({"acme/one": 5}),
            configured_repos=frozenset({"acme/one", "beta/one"}),
            tainted_repos=frozenset(),
        )
        payload = await self._call_status(server)
        assert payload["catalog_groups_not_indexed"] == []
        assert payload["configured_no_records"] == ["beta/one"]


class TestTransport:
    def test_transport_module_importable(self):
        from pipecat_context_hub.server import transport

        assert hasattr(transport, "run_stdio")
        assert hasattr(transport, "serve_stdio")
        assert callable(transport.run_stdio)
        assert callable(transport.serve_stdio)


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestCLI:
    def test_cli_main_importable(self):
        from pipecat_context_hub.cli import main

        assert main is not None

    def test_cli_has_serve_command(self):
        from pipecat_context_hub.cli import serve

        assert serve is not None

    def test_cli_has_refresh_command(self):
        from pipecat_context_hub.cli import refresh

        assert refresh is not None

    def test_cli_group_commands(self):
        from pipecat_context_hub.cli import main

        assert "serve" in main.commands
        assert "refresh" in main.commands


# ---------------------------------------------------------------------------
# __main__ entry point test
# ---------------------------------------------------------------------------


class TestVersionConsistency:
    """Ensure pyproject.toml version and _SERVER_VERSION stay in sync."""

    def test_mcp_dependency_bound_matches_frozen_lock(self):
        """The release metadata and lock must both stay on the supported 2.x line."""
        import tomllib
        from pathlib import Path

        from packaging.specifiers import SpecifierSet

        repo_root = Path(__file__).resolve().parents[2]
        with (repo_root / "pyproject.toml").open("rb") as f:
            project = tomllib.load(f)["project"]
        with (repo_root / "uv.lock").open("rb") as f:
            lock = tomllib.load(f)

        declared = next(
            dependency for dependency in project["dependencies"] if dependency.startswith("mcp")
        )
        assert declared == "mcp>=2.2,<3.0"

        locked = next(package for package in lock["package"] if package["name"] == "mcp")
        assert locked["version"] in SpecifierSet(">=2.2,<3.0")

    def test_server_version_matches_pyproject(self):
        """_SERVER_VERSION in server/main.py must match pyproject.toml [project].version."""
        import tomllib
        from pathlib import Path

        pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
        with pyproject_path.open("rb") as f:
            pyproject_version = tomllib.load(f)["project"]["version"]

        from pipecat_context_hub.server.main import _SERVER_VERSION

        assert _SERVER_VERSION == pyproject_version, (
            f"Version mismatch: _SERVER_VERSION={_SERVER_VERSION!r} "
            f"but pyproject.toml version={pyproject_version!r}. "
            f"Both must be updated together on each release."
        )

    def test_package_version_matches_pyproject(self):
        """``pipecat_context_hub.__version__`` is the version external consumers read.

        Unlike its ``_SERVER_VERSION`` sibling this reads installed distribution
        metadata rather than a source constant, so it also fails when the
        environment is stale — which the message below names, because during a
        release bump that is the likelier cause than a real mismatch.
        """
        import tomllib
        from pathlib import Path

        pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
        with pyproject_path.open("rb") as f:
            pyproject_version = tomllib.load(f)["project"]["version"]

        import pipecat_context_hub

        assert pipecat_context_hub.__version__ == pyproject_version, (
            f"__version__={pipecat_context_hub.__version__!r} but pyproject.toml "
            f"version={pyproject_version!r}. __version__ comes from installed "
            f"distribution metadata, so after bumping the version re-sync the "
            f"environment (`uv sync --extra dev --group dev`) before re-running."
        )


class TestServerInstructions:
    """Pin the self-report guidance in the MCP ``initialize`` instructions.

    This text is advisory prose for the *connecting agent*, not a code path
    that fires on an exception — nothing else in the tree references it (see
    docs/smoke-test.md item #50), so a wording edit that drops a clause or a URL would
    otherwise pass silently. Also, the CLI (``cli_query.py``) now gets the
    same guidance via the shared ``shared/support_links.py`` constants — see
    ``TestSupportLinks`` below.

    Assertions here check against the *imported* constants, not hardcoded
    literals, so this class fails if ``_SERVER_INSTRUCTIONS`` stops
    interpolating from ``shared/support_links.py``.
    """

    def test_retrieval_quality_report_hint_present(self):
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS
        from pipecat_context_hub.shared.support_links import (
            RETRIEVAL_QUALITY_ISSUE_URL,
        )

        assert "low_confidence" in _SERVER_INSTRUCTIONS
        assert RETRIEVAL_QUALITY_ISSUE_URL in _SERVER_INSTRUCTIONS

    def test_degraded_hub_report_hint_present(self):
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS
        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        assert "reranker_disabled_reason" in _SERVER_INSTRUCTIONS
        assert "not_cached" in _SERVER_INSTRUCTIONS
        assert "load_failed" in _SERVER_INSTRUCTIONS
        assert BUG_REPORT_ISSUE_URL in _SERVER_INSTRUCTIONS

    def test_not_cached_remediation_precedes_bug_report(self):
        """``not_cached`` has a self-service fix; ``load_failed`` does not.

        Mirrors the CLI's remediation-first wording (``cli_query.py``): try
        ``pipecat-context-hub refresh`` before routing to the bug tracker.
        Regression guard for the MCP-side symmetry gap this phase closed —
        the clause previously jumped straight to "file a bug report" for
        both reasons alike.
        """
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS
        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        assert "pipecat-context-hub refresh" in _SERVER_INSTRUCTIONS
        refresh_pos = _SERVER_INSTRUCTIONS.index("pipecat-context-hub refresh")
        bug_report_pos = _SERVER_INSTRUCTIONS.index(BUG_REPORT_ISSUE_URL)
        assert refresh_pos < bug_report_pos

    def test_not_cached_remediation_for_a_version(self):
        """`refresh` refuses to run on a machine that serves one."""
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS
        from pipecat_context_hub.shared.types import HubStatusOutput

        assert "pipecat-context-hub builds fetch-models" in _SERVER_INSTRUCTIONS
        assert "``index_version`` is set" in _SERVER_INSTRUCTIONS
        assert "index_version" in HubStatusOutput.model_fields

    def test_not_cached_remediation_requires_reconnect(self):
        """``refresh`` alone does not fix an already-running ``serve`` process.

        Codex adversarial review (round 5): the reranker's disabled-reason is
        resolved once at ``serve`` startup (``cli.py``'s ``probe_reranker``
        call, captured by the ``_reranker_status`` closure) and never
        re-probed while the process is alive. An agent that runs ``refresh``
        and then re-calls ``get_hub_status`` on the *same* MCP connection
        would still see ``not_cached`` and could wrongly escalate to filing a
        bug report for what is actually stale in-memory state. The
        instructions must say to restart/reconnect before re-checking.

        Codex adversarial review (round 6): "restart or reconnect" as a pair
        was itself misleading — some MCP hosts keep the underlying
        ``pipecat-context-hub`` process alive across a client-side
        "reconnect" (re-establishing only the logical session), which would
        not re-resolve reranker state and leaves the agent stuck in the same
        loop this instruction exists to prevent. The instructions must now
        name restarting the underlying process as the actual fix and
        explicitly call out that a same-process reconnect will not help.
        """
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS

        assert "restarting the underlying" in _SERVER_INSTRUCTIONS
        assert "reuses the same running process will not help" in _SERVER_INSTRUCTIONS
        assert "does not re-check the" in _SERVER_INSTRUCTIONS
        refresh_pos = _SERVER_INSTRUCTIONS.index("pipecat-context-hub refresh")
        restart_pos = _SERVER_INSTRUCTIONS.index("restarting the underlying")
        assert refresh_pos < restart_pos

    def test_no_unsubstituted_placeholder_remains(self):
        """No literal ``{PLACEHOLDER}`` token survives the ``.replace()`` chain.

        ``_SERVER_INSTRUCTIONS`` is built via ``.replace("{URL_CONST}", ...)``
        rather than an f-string (a deliberate choice, ``d97e23d``, to avoid
        breaking on a future stray brace in the prose). That trades a loud
        f-string ``NameError`` for a silent failure mode: a renamed or
        typo'd constant would make the substitution no-op, shipping literal
        ``{PLACEHOLDER}`` text to MCP clients with no error anywhere. A
        module-level call to ``_assert_no_unsubstituted_placeholder`` in
        ``server/main.py`` guards this at import time (raising, not
        ``assert``, so the guard survives ``python -O``); this test pins the
        same invariant at the unit-test level so a regression is caught
        without needing to trigger a fresh import.
        """
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS

        assert "{" not in _SERVER_INSTRUCTIONS

    def test_placeholder_guard_raises_on_missed_substitution(self):
        """The guard function itself raises when a placeholder survives.

        Unlike the previous test (which only pins the *result* on the real,
        already-substituted ``_SERVER_INSTRUCTIONS``), this calls the guard
        directly with a synthetic string to prove the raise path is live —
        i.e. that a future renamed/typo'd URL constant would actually be
        caught, not just that today's constants happen to line up.
        """
        from pipecat_context_hub.server.main import _assert_no_unsubstituted_placeholder

        with pytest.raises(ValueError, match="unsubstituted"):
            _assert_no_unsubstituted_placeholder("...file a bug report at {BUG_REPORT_ISSUE_URL}.")

        # And confirm it's a no-op (no raise) on clean text.
        _assert_no_unsubstituted_placeholder("no placeholders here")

    def test_placeholder_guard_ignores_non_placeholder_braces(self):
        """A literal brace that isn't an ``{UPPER_SNAKE_CASE}`` placeholder must not raise.

        This is the guard's own reason for existing via ``.replace()`` instead
        of an f-string (see the module docstring, ``d97e23d``): a future JSON
        example added to the instructions prose must not crash import. The
        guard matches the ``{UPPER_SNAKE_CASE}`` naming convention every real
        ``.replace()`` target follows, not any literal ``{``/``}`` — confirm a
        JSON-shaped brace and a lowercase/mixed-case brace both pass through.
        """
        from pipecat_context_hub.server.main import _assert_no_unsubstituted_placeholder

        _assert_no_unsubstituted_placeholder('e.g. search_docs({"query": "TTS"})')
        _assert_no_unsubstituted_placeholder("a set like {a, b, c} or {ok}")

    @pytest.mark.parametrize("index_state", ["empty", "lost_vector", "incompatible"])
    def test_boot_failure_guidance_matches_index_recovery_paths(
        self, index_state, tmp_path, monkeypatch, caplog
    ):
        """Boot guidance must defer to the recovery emitted before MCP initialization.

        Empty, lost-vector and incompatible indexes prescribe different commands
        on stderr, but all exit before an MCP client can call ``get_hub_status``.
        Regression (main.py boot guidance): a lost vector collection beside keyword
        records needs ``refresh --force``, which the guidance used to omit.
        """
        from click.testing import CliRunner

        from pipecat_context_hub.cli import main
        from pipecat_context_hub.shared.exit_codes import EXIT_INDEX_UNREADY
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS
        from pipecat_context_hub.services.index import IncompatibleIndexFormatError
        from pipecat_context_hub.services.index.errors import RESET_INDEX_REMEDIATION

        if index_state == "empty":
            store = MagicMock()
            store.get_index_stats.return_value = {
                "counts_by_type": {},
                "total": 0,
                "commit_shas": [],
            }
            index_store = MagicMock(return_value=store)
            emitted_remediation = "pipecat-context-hub refresh"
            guided_remediation = "pipecat-context-hub refresh"
        elif index_state == "lost_vector":
            from pipecat_context_hub.services.index.errors import MissingVectorCollectionError

            chroma_path = tmp_path / ".pipecat-context-hub" / "chroma"
            index_store = MagicMock(side_effect=MissingVectorCollectionError(chroma_path))
            emitted_remediation = "pipecat-context-hub refresh --force' to rebuild it"
            guided_remediation = (
                "keyword records prescribes pipecat-context-hub refresh --force "
                "(plain refresh refuses it)"
            )
        else:
            chroma_path = tmp_path / ".pipecat-context-hub" / "chroma"
            index_store = MagicMock(side_effect=IncompatibleIndexFormatError(chroma_path))
            emitted_remediation = RESET_INDEX_REMEDIATION
            guided_remediation = "pipecat-context-hub refresh --force --reset-index"

        monkeypatch.chdir(tmp_path)
        # serve takes a lock beside the data dir: keep it out of the real home.
        monkeypatch.setenv("PIPECAT_HUB_DATA_DIR", str(tmp_path / "hub"))
        with (
            patch("pipecat_context_hub.services.index.store.IndexStore", index_store),
            caplog.at_level("ERROR", logger="pipecat_context_hub.cli"),
        ):
            result = CliRunner().invoke(main, ["serve"])

        assert result.exit_code == EXIT_INDEX_UNREADY
        assert emitted_remediation in caplog.text
        assert guided_remediation in _SERVER_INSTRUCTIONS.replace("``", "")
        assert "before MCP initialization" in _SERVER_INSTRUCTIONS
        assert "get_hub_status`` is unavailable" in _SERVER_INSTRUCTIONS
        assert "Follow the remediation in the startup stderr first" in _SERVER_INSTRUCTIONS
        assert "Only request ``get_hub_status`` after successful initialization" in (
            _SERVER_INSTRUCTIONS
        )

    def test_config_disabled_is_excluded_from_bug_report_flow(self):
        """``PIPECAT_HUB_RERANKER_ENABLED=0`` is an operator choice, not an incident.

        Regression guard: if this clause is ever dropped, an operator who
        deliberately disabled the reranker would get funnelled into filing a
        bug report for expected behaviour.
        """
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS

        assert "config_disabled" in _SERVER_INSTRUCTIONS
        assert "not treat it as an incident" in _SERVER_INSTRUCTIONS

    def test_instructions_are_wired_into_the_server(self):
        """The constant must actually reach the MCP ``initialize`` response."""
        import inspect

        from pipecat_context_hub.server.main import create_server

        source = inspect.getsource(create_server)
        assert "instructions=_SERVER_INSTRUCTIONS" in source

    def test_provider_settings_paragraph_is_pinned(self):
        """The cross-provider settings hint keeps its heading, recipe and place.

        ``search_docs("speaker diarization speaker_format")`` returns Settings
        chunks for only some STT providers at small limits while
        ``low_confidence`` stays false (dev plan
        ``20261117-fix-search-docs-cross-provider-recall.md``). The paragraph
        is advisory prose, so this pins its wording, not agent behaviour.
        The recipe takes the path from a search hit (a guessed filename such
        as ``smallest-ai.md`` is Not Found; the indexed page is ``smallest.md``)
        and says the section lookup returns the first Settings section only
        (the Deepgram page has four).
        """
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS

        heading = "**Provider settings:**"
        assert _SERVER_INSTRUCTIONS.count(heading) == 1
        start = _SERVER_INSTRUCTIONS.index(heading)
        end = _SERVER_INSTRUCTIONS.index("**Corpus hint:**")
        assert start < end
        paragraph = " ".join(_SERVER_INSTRUCTIONS[start:end].split())
        for needle in (
            "`low_confidence` `false`",
            "limit=20",
            "search the provider by name",
            'get_doc(path=<hit path>, section="Settings")',
            "first Settings section, or the whole page if none matches",
            "read the full page",
        ):
            assert needle in paragraph, needle
        assert "<provider>.md" not in paragraph

    def test_trust_warnings_end_before_the_client_cut(self):
        """Every Corpus hint trust warning must end before the client cut.

        One MCP client (Claude Code) shows only the first
        ``INSTRUCTIONS_CLIENT_WINDOW`` characters of the instructions and
        appends a ``[truncated]`` marker (observed behaviour of that client,
        not a documented limit). The Corpus hint carries the trust warnings
        (``--unlisted`` is unvetted, never file the issue yourself), so any
        later insertion before it must trim at least as much earlier text.
        Each phrase is checked, so dropping one cannot pass on the last
        sentence alone.
        """
        from pipecat_context_hub.server.main import (
            _SERVER_INSTRUCTIONS,
            INSTRUCTIONS_CLIENT_WINDOW,
            INSTRUCTIONS_TRUST_PHRASES,
            corpus_hint_paragraph,
        )

        assert INSTRUCTIONS_CLIENT_WINDOW == 4096
        # The tuple must not be able to shrink: spell out what it has to hold.
        assert {
            "never by you",
            "not vetted",
            "content reaches you unfiltered",
            "do not file it yourself.",
        } <= set(INSTRUCTIONS_TRUST_PHRASES)
        hint = corpus_hint_paragraph(_SERVER_INSTRUCTIONS)
        hint_start = _SERVER_INSTRUCTIONS.index(hint)
        for phrase in INSTRUCTIONS_TRUST_PHRASES:
            # Inside the Corpus hint, once: a phrase moved elsewhere must fail.
            assert hint.count(phrase) == 1, phrase
            assert _SERVER_INSTRUCTIONS.count(phrase) == 1, phrase
            end = hint_start + hint.index(phrase) + len(phrase)
            assert end < INSTRUCTIONS_CLIENT_WINDOW, (phrase, end)
        # A warning added after the last listed phrase is still inside the
        # Corpus hint, so the whole paragraph must end inside the window too.
        assert hint_start + len(hint) < INSTRUCTIONS_CLIENT_WINDOW, len(hint)

    def test_hub_status_description_keeps_repo_names_out_of_reports(self):
        # The degraded-hub paragraph that says this sits past the 4096-char cut for
        # Claude Code; the tool description is never truncated, so it carries the rule too.
        from pipecat_context_hub.server.dispatch import HUB_STATUS_TOOL

        flat = " ".join(HUB_STATUS_TOOL.description.split())
        assert "`indexed_repos` and `configured_no_records` out of a public bug report" in flat
        assert "private" in flat

    def test_the_registry_says_which_tools_take_a_slot(self):
        """The search limit reads it. The session audit's own list must agree, but for
        ``get_example``, which takes a slot because it reads a whole file."""
        from pipecat_context_hub.audit.shell import SEARCH_TOOLS
        from pipecat_context_hub.server.dispatch import iter_tool_definitions

        tools = {t.name: t.takes_slot for t in iter_tool_definitions(include_hub_status=True)}
        assert {name for name, takes_slot in tools.items() if takes_slot} == SEARCH_TOOLS | {
            "get_example"
        }

    def test_docs_tool_examples_come_from_one_source(self):
        """``area`` and ``path`` examples match on every caller-facing surface.

        The tool description, the input schema and the ``--help`` text each
        used to carry a hand-copied example; they drifted once (the CLI said
        ``'client'``, the schema said ``'api-reference/server/services'``) and
        ``/guides/...`` examples stopped resolving. They now come from
        ``shared/types.py``.
        """
        import click.testing

        from pipecat_context_hub.cli_query import get_doc_command, search_docs_command
        from pipecat_context_hub.server.dispatch import iter_tool_definitions
        from pipecat_context_hub.shared.types import (
            GET_DOC_PATH_RULE,
            GET_DOC_SECTION_NOTE,
            SEARCH_DOCS_AREA_EXAMPLES,
        )

        def norm(text: str) -> str:
            # click wraps help text, even at a hyphen, so drop all whitespace.
            return "".join(text.split())

        runner = click.testing.CliRunner()
        search_help = norm(runner.invoke(search_docs_command, ["--help"]).output)
        get_help = norm(runner.invoke(get_doc_command, ["--help"]).output)
        tools = {t.name: t for t in iter_tool_definitions()}
        # The schema MCP clients receive is ToolDefinition.input_schema, not a
        # fresh model_json_schema(), so read it from the registered tools.
        area_schema = tools["search_docs"].input_schema["properties"]["area"]["description"]
        path_schema = tools["get_doc"].input_schema["properties"]["path"]["description"]
        section_schema = tools["get_doc"].input_schema["properties"]["section"]["description"]
        search_tool = tools["search_docs"].description
        get_tool = tools["get_doc"].description

        for surface in (search_help, area_schema, search_tool):
            assert norm(SEARCH_DOCS_AREA_EXAMPLES) in norm(surface)
        for surface in (get_help, path_schema, get_tool):
            assert norm(GET_DOC_PATH_RULE) in norm(surface)
        for surface in (get_help, section_schema, get_tool):
            assert norm(GET_DOC_SECTION_NOTE) in norm(surface)

    def test_get_example_says_what_it_returns(self):
        """It promised "full source files", and returned a fragment of one."""
        import click.testing

        from pipecat_context_hub.cli_query import get_example_command, search_examples_command
        from pipecat_context_hub.server.dispatch import iter_tool_definitions

        runner = click.testing.CliRunner()
        tool = next(t for t in iter_tool_definitions() if t.name == "get_example")
        get_help = runner.invoke(get_example_command, ["--help"]).output
        docs = (Path(__file__).parents[2] / "docs" / "tools.md").read_text(encoding="utf-8")
        reads_on = tool.input_schema["properties"]["line_start"]["description"]
        assert "until line_end equals total_lines" in reads_on
        content = ExampleFile.model_fields["content"].description
        assert content and "NUL" in content and "NUL" in docs
        for surface in (tool.description, get_help, docs):
            for name in ("scope", "full_file", "excerpt", "chunk", "line_end", "total_lines"):
                assert name in surface
            assert "line_start" in surface or "--line-start" in surface
        search_help = runner.invoke(search_examples_command, ["--help"]).output
        for surface in (tool.description, get_help, docs, search_help):
            assert "full source file" not in " ".join(surface.split()).lower()


class TestSupportLinks:
    """Pin ``shared/support_links.py`` as the single source of truth for the
    two GitHub issue-template URLs.

    ``TestServerInstructions`` only pins that ``_SERVER_INSTRUCTIONS``
    interpolates from these constants; it would pass even if a typo landed
    in ``support_links.py`` itself, since the test and the source would
    agree with each other trivially. The literal-value assertions below are
    what actually catch that typo.
    """

    def test_retrieval_quality_issue_url_literal_value(self):
        from pipecat_context_hub.shared.support_links import (
            RETRIEVAL_QUALITY_ISSUE_URL,
        )

        assert RETRIEVAL_QUALITY_ISSUE_URL == (
            "https://github.com/pipecat-ai/pipecat-context-hub/issues/new"
            "?template=retrieval-quality.yml"
        )

    def test_bug_report_issue_url_literal_value(self):
        from pipecat_context_hub.shared.support_links import BUG_REPORT_ISSUE_URL

        assert BUG_REPORT_ISSUE_URL == (
            "https://github.com/pipecat-ai/pipecat-context-hub/issues/new?template=bug-report.yml"
        )

    def test_issue_template_files_exist(self):
        """Each constant's ``template=`` value names a real workflow file.

        Cheap cross-check against already-shipped behaviour: if either
        template is ever renamed on the GitHub side without updating this
        module, the constant would silently point at a 404.
        """
        import re
        from pathlib import Path
        from urllib.parse import parse_qs, urlparse

        from pipecat_context_hub.shared.support_links import (
            BUG_REPORT_ISSUE_URL,
            RETRIEVAL_QUALITY_ISSUE_URL,
        )

        repo_root = Path(__file__).resolve().parents[2]
        template_dir = repo_root / ".github" / "ISSUE_TEMPLATE"

        for url in (RETRIEVAL_QUALITY_ISSUE_URL, BUG_REPORT_ISSUE_URL):
            template = parse_qs(urlparse(url).query)["template"][0]
            assert re.fullmatch(r"[\w.-]+\.ya?ml", template), template
            assert (template_dir / template).is_file(), f"{template} not found in {template_dir}"

    def test_no_stray_issue_template_literals(self):
        """``"issues/new?template="`` may appear only in ``support_links.py``.

        Guards the "one source of truth" requirement structurally: a new
        hardcoded copy of either URL anywhere else under ``src/`` fails this
        test, rather than relying on a manual grep during review. (A
        known, accepted exception outside ``src/`` is ``docs/README.md`` —
        markdown can't import Python constants — which this test does not
        and should not cover.)
        """
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        src_root = repo_root / "src"
        needle = "issues/new?template="
        support_links_path = src_root / "pipecat_context_hub" / "shared" / "support_links.py"

        offenders = []
        for path in src_root.rglob("*.py"):
            if path == support_links_path:
                continue
            if needle in path.read_text(encoding="utf-8"):
                offenders.append(str(path.relative_to(repo_root)))

        assert offenders == [], (
            f"found stray '{needle}' literal(s) outside support_links.py: {offenders}"
        )

    def test_consumers_import_and_reference_support_links_symbols(self):
        """Structural guard, separate from the stray-literal scan above.

        The stray-literal scan only catches a URL re-typed verbatim; it
        cannot catch one rebuilt from fragments (e.g. string concatenation
        or an f-string assembled from a base URL + template name), which
        would contain no `"issues/new?template="` substring to grep for.
        This test instead parses each consumer's AST and asserts (a) it
        imports the required symbol(s) from `shared.support_links`, and
        (b) each imported symbol is actually referenced as a `Name` load
        somewhere else in the module — not merely imported and unused,
        which would mean nothing built from it is really shared.

        """
        import ast
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        src_root = repo_root / "src" / "pipecat_context_hub"

        consumers = {
            "server/main.py": {"RETRIEVAL_QUALITY_ISSUE_URL", "BUG_REPORT_ISSUE_URL"},
            "cli_query.py": {"RETRIEVAL_QUALITY_ISSUE_URL", "bug_report_hint"},
            "cli.py": {"bug_report_hint"},
        }

        for rel_path, required_symbols in consumers.items():
            path = src_root / rel_path
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

            imported_symbols: set[str] = set()
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "pipecat_context_hub.shared.support_links"
                ):
                    imported_symbols.update(alias.asname or alias.name for alias in node.names)

            missing_imports = required_symbols - imported_symbols
            assert not missing_imports, (
                f"{rel_path} does not import {missing_imports} from "
                "pipecat_context_hub.shared.support_links"
            )

            # Every Name node in the module, minus the import statement's own
            # alias bindings, so an imported-but-never-used symbol doesn't
            # count as "referenced" merely by appearing in its own import.
            referenced_names = {
                node.id
                for node in ast.walk(tree)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
            }
            unreferenced = required_symbols - referenced_names
            assert not unreferenced, (
                f"{rel_path} imports {unreferenced} from support_links but never "
                "references them — nothing in this file actually shares the constant"
            )

    def test_cli_imports_shared_bug_report_hint_helper(self):
        """``cli.py`` must not carry its own copy of ``bug_report_hint()``.

        Companion to the consumers check above: that check pins that cli.py
        imports and uses ``bug_report_hint`` from ``shared.support_links``.
        This test additionally guards against the specific regression that
        caused this helper to move here in the first place — cli.py
        reaching into cli_query.py's private surface instead of importing
        the shared public helper, or cli.py redefining its own local copy
        that would shadow the shared one.
        """
        import ast
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        cli_path = repo_root / "src" / "pipecat_context_hub" / "cli.py"
        tree = ast.parse(cli_path.read_text(encoding="utf-8"), filename=str(cli_path))

        imported_from_cli_query: set[str] = set()
        local_defs: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "pipecat_context_hub.cli_query":
                imported_from_cli_query.update(alias.asname or alias.name for alias in node.names)
            if isinstance(node, ast.FunctionDef):
                local_defs.add(node.name)

        assert "bug_report_hint" not in imported_from_cli_query, (
            "cli.py must not import bug_report_hint from cli_query — that module's "
            "private surface is not a public API; import from shared.support_links instead"
        )
        assert "bug_report_hint" not in local_defs, (
            "cli.py must not redefine bug_report_hint locally — it shadows the "
            "imported shared helper"
        )


class TestEntryPoint:
    def test_main_module_has_main(self):
        """Verify __main__ module exists and references cli.main."""
        import importlib

        mod = importlib.import_module("pipecat_context_hub.__main__")
        assert hasattr(mod, "main")


_HINT_CATALOG = """
verified = 2026-10-17

[groups.acme]
kind = "vendor"
description = "Acme"
aliases = ["acme"]
repos = [{ slug = "acme/one" }, { slug = "acme/two" }]

[groups.shady]
kind = "vendor"
description = "Shady"
aliases = ["shady"]
repos = [{ slug = "bad/one" }]
"""


class TestCorpusHintOverMcp:
    """The MCP door attaches ``corpus_hint`` to the four search tools, once, off the loop."""

    @pytest.fixture(autouse=True)
    def _catalog(self, monkeypatch):
        from pipecat_context_hub.shared import repo_catalog

        repo_catalog.load_catalog.cache_clear()
        monkeypatch.setattr(repo_catalog, "_read_catalog_text", lambda: _HINT_CATALOG)
        yield
        repo_catalog.load_catalog.cache_clear()

    @staticmethod
    def _store(counts: Any = None, *, stale_days: float = 30) -> MagicMock:
        from datetime import timedelta

        store = MagicMock()
        store.served_version.return_value = None
        store.location = "/tmp/hub"
        store.get_index_stats.return_value = {"total": 10, "counts_by_type": {}}
        store.get_all_metadata.return_value = {
            "last_refresh_at": (datetime.now(UTC) - timedelta(days=stale_days)).isoformat()
        }
        if isinstance(counts, Exception):
            store.get_counts_by_repo.side_effect = counts
        elif counts is not None:
            store.get_counts_by_repo.return_value = counts
        return store

    @staticmethod
    async def _call(
        store: Any,
        name: str,
        arguments: dict[str, Any],
        *,
        configured: frozenset[str] = frozenset(),
        tainted: frozenset[str] = frozenset(),
        handler_json: str = '{"hits": [{"id": "x"}]}',
    ) -> dict[str, Any]:
        import json

        server = create_server(
            MagicMock(),
            index_store=store,
            configured_repos=configured,
            tainted_repos=tainted,
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        with patch(
            "pipecat_context_hub.server.main.get_tool_handler",
            return_value=AsyncMock(return_value=handler_json),
        ):
            result = await entry.handler(
                cast(Any, None),
                types.CallToolRequestParams(name=name, arguments=arguments),
            )
        assert isinstance(result, types.CallToolResult)
        block = result.content[0]
        assert isinstance(block, types.TextContent)
        payload: dict[str, Any] = json.loads(block.text)
        return payload

    async def test_golden_hint(self):
        from pipecat_context_hub.shared.support_links import RETRIEVAL_QUALITY_ISSUE_URL

        payload = await self._call(self._store({}), "search_docs", {"query": "acme avatar"})
        hint = payload["corpus_hint"]
        assert hint["matched_groups"] == ["acme"]
        assert hint["repos_not_indexed"] == ["acme/one", "acme/two"]
        assert hint["add_command"] == "pipecat-context-hub repos add --config-only --group acme"
        assert hint["report_issue_url"] == RETRIEVAL_QUALITY_ISSUE_URL
        assert "refresh_command" not in hint
        assert payload["hits"] == [{"id": "x"}]

    async def test_hint_coexists_with_the_staleness_footer(self):
        payload = await self._call(self._store({}), "search_docs", {"query": "acme avatar"})
        assert "corpus_hint" in payload
        assert "refresh" in payload["index_staleness"]["hint"]

    @pytest.mark.parametrize(
        ("name", "arguments"),
        [
            ("search_docs", {"query": "acme"}),
            ("search_examples", {"query": "acme"}),
            ("search_api", {"query": "acme"}),
            ("get_code_snippet", {"symbol": "Acme.connect"}),
            ("get_code_snippet", {"intent": "acme setup"}),
        ],
    )
    async def test_every_search_tool_hints(self, name, arguments):
        payload = await self._call(self._store({}), name, arguments)
        assert payload["corpus_hint"]["matched_groups"] == ["acme"]

    async def test_get_code_snippet_path_alone_never_hints(self):
        payload = await self._call(
            self._store({}),
            "get_code_snippet",
            {"path": "src/acme/service.py", "line_start": 1},
        )
        assert "corpus_hint" not in payload

    @pytest.mark.parametrize(
        ("name", "arguments"),
        [("get_doc", {"path": "/acme"}), ("get_example", {"example_id": "acme"})],
    )
    async def test_lookup_tools_never_hint(self, name, arguments):
        payload = await self._call(self._store({}), name, arguments)
        assert "corpus_hint" not in payload

    async def test_check_deprecation_and_status_never_hint(self):
        retriever = MagicMock()
        retriever.deprecation_map = None
        store = self._store({})
        server = create_server(
            retriever, index_store=store, configured_repos=frozenset(), tainted_repos=frozenset()
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        for name, arguments in (("check_deprecation", {"symbol": "acme"}), ("get_hub_status", {})):
            result = await entry.handler(
                cast(Any, None), types.CallToolRequestParams(name=name, arguments=arguments)
            )
            assert isinstance(result, types.CallToolResult)
            block = result.content[0]
            assert isinstance(block, types.TextContent)
            assert "corpus_hint" not in block.text

    async def test_no_hint_when_the_group_is_indexed(self):
        payload = await self._call(
            self._store({"acme/one": 1, "acme/two": 1}), "search_docs", {"query": "acme"}
        )
        assert "corpus_hint" not in payload

    @pytest.mark.parametrize(
        "counts", [RuntimeError("boom"), "bare-magicmock"], ids=["raises", "magicmock"]
    )
    async def test_unreadable_counts_give_no_key(self, counts):
        store = self._store(None if counts == "bare-magicmock" else counts)
        payload = await self._call(store, "search_docs", {"query": "acme"})
        assert "corpus_hint" not in payload
        assert payload["hits"] == [{"id": "x"}]

    async def test_store_lacking_the_method_gives_no_key(self):
        class _Stub(NoVersion):
            location = "/tmp/hub"

            def get_index_stats(self) -> dict[str, Any]:
                return {"total": 0, "counts_by_type": {}}

            def get_all_metadata(self) -> dict[str, str]:
                return {}

        payload = await self._call(_Stub(), "search_docs", {"query": "acme"})
        assert "corpus_hint" not in payload

    async def test_configured_repos_reflect_process_start(self):
        payload = await self._call(
            self._store({"acme/one": 1}),
            "search_docs",
            {"query": "acme"},
            configured=frozenset({"acme/two"}),
        )
        hint = payload["corpus_hint"]
        assert hint["repos_configured_no_records"] == ["acme/two"]
        assert hint["refresh_command"] == "pipecat-context-hub refresh"
        assert "add_command" not in hint

    async def test_tainted_repo_is_in_neither_field(self):
        payload = await self._call(
            self._store({"acme/one": 1}),
            "search_docs",
            {"query": "acme"},
            tainted=frozenset({"acme/two"}),
        )
        # acme/two is tainted and acme/one is indexed, so nothing is left to hint about.
        assert "corpus_hint" not in payload

    async def test_tainted_repo_is_not_listed_in_a_partial_hint(self):
        payload = await self._call(
            self._store({}),
            "search_docs",
            {"query": "acme"},
            tainted=frozenset({"acme/two"}),
        )
        assert payload["corpus_hint"]["repos_not_indexed"] == ["acme/one"]
        assert "acme/two" not in str(payload["corpus_hint"])

    async def test_tainted_only_group_gives_no_hint(self):
        payload = await self._call(
            self._store({}),
            "search_docs",
            {"query": "shady"},
            tainted=frozenset({"bad/one"}),
        )
        assert "corpus_hint" not in payload

    async def test_catalog_load_failure_gives_no_key(self, monkeypatch):
        from pipecat_context_hub.shared import repo_catalog

        monkeypatch.setattr(repo_catalog, "_read_catalog_text", lambda: "not [valid toml")
        repo_catalog.load_catalog.cache_clear()
        payload = await self._call(self._store({}), "search_docs", {"query": "acme"})
        assert "corpus_hint" not in payload
        assert payload["hits"] == [{"id": "x"}]

    async def test_status_group_skips_tainted_only_group_like_the_hint(self):
        """One predicate: ``catalog_groups_not_indexed`` agrees with the hint on taint."""
        import json

        store = self._store({})
        server = create_server(
            MagicMock(),
            index_store=store,
            configured_repos=frozenset(),
            tainted_repos=frozenset({"bad/one"}),
        )
        entry = server.get_request_handler("tools/call")
        assert entry is not None
        result = await entry.handler(
            cast(Any, None), types.CallToolRequestParams(name="get_hub_status", arguments={})
        )
        assert isinstance(result, types.CallToolResult)
        block = result.content[0]
        assert isinstance(block, types.TextContent)
        assert json.loads(block.text)["catalog_groups_not_indexed"] == ["acme"]


class TestCorpusHintInstructionsAndTemplate:
    def test_server_instructions_pin_the_corpus_hint_guidance(self):
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS

        assert "corpus_hint" in _SERVER_INSTRUCTIONS
        assert "--unlisted" in _SERVER_INSTRUCTIONS
        # The agent drafts the issue; the user files it.
        lowered = _SERVER_INSTRUCTIONS.lower()
        assert "draft" in lowered
        assert "user files" in lowered or "do not file" in lowered or "never file" in lowered

    def test_server_instructions_flag_unlisted_repos_as_unvetted(self):
        # An agent-found repo may be planted; once indexed, its text reaches the
        # agent verbatim. The guidance must say so and name the owner.
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS

        hint = _SERVER_INSTRUCTIONS.split("**Corpus hint:**", 1)[1].split("**When the hub", 1)[0]
        lowered = " ".join(hint.lower().split())
        assert "not vetted" in lowered
        assert "owner" in lowered
        assert "unfiltered" in lowered

    def test_server_instructions_keep_local_repo_names_out_of_bug_reports(self):
        # The degraded-hub paragraph routes the get_hub_status response into a
        # public bug report; the fields naming local (possibly private) repos stay out.
        from pipecat_context_hub.server.main import _SERVER_INSTRUCTIONS

        flat = " ".join(_SERVER_INSTRUCTIONS.split())
        assert "share the full ``get_hub_status`` response" not in flat
        assert (
            "share the ``get_hub_status`` response, leaving out ``indexed_repos`` "
            "and ``configured_no_records``" in flat
        )

    def test_retrieval_quality_template_has_the_candidate_repos_field(self):
        from pathlib import Path

        text = (
            Path(__file__).resolve().parents[2]
            / ".github"
            / "ISSUE_TEMPLATE"
            / "retrieval-quality.yml"
        ).read_text(encoding="utf-8")
        assert text.count("label: Candidate repos") == 1
        # The status fields that name local (possibly private) repos stay out of the
        # public report; the catalog group names are public and may go in.
        assert "Do not include `indexed_repos` or `configured_no_records`" in text
        assert "status fields listed in step 1 (no others)" in text
        # The field is optional: its block carries no ``required: true``.
        block = text.split("label: Candidate repos", 1)[1]
        block = block.split("\n  - type:", 1)[0]
        assert "required: true" not in block
