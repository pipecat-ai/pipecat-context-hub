"""MCP server entry point — tool registration and request dispatch."""

from __future__ import annotations

import logging
import re
import contextlib
import contextvars
import asyncio
import functools
from collections.abc import Callable, Set
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

from mcp import types
from mcp.server.lowlevel import Server
from pydantic import ValidationError

from pipecat_context_hub.server.tools.check_deprecation import (
    handle_check_deprecation,
    resolve_framework_version,
)
from pipecat_context_hub.server.tools.get_hub_status import handle_get_hub_status
from pipecat_context_hub.services.ingest.deprecation_map import DeprecationMap
from pipecat_context_hub.services.index.locking import index_lock
from pipecat_context_hub.server.search_limit import SearchBusyError, SearchLimit
from pipecat_context_hub.server.dispatch import (
    BASE_TOOLS,
    HUB_STATUS_TOOL_TUPLE,
    get_tool_handler,
    iter_tool_definitions,
)
from pipecat_context_hub.shared.interfaces import IndexUnavailableError, Retriever, ServingIndex
from pipecat_context_hub.shared.response_finish import finish_response
from pipecat_context_hub.shared.support_links import (
    BUG_REPORT_ISSUE_URL,
    RETRIEVAL_QUALITY_ISSUE_URL,
)
from pipecat_context_hub.shared.tracking import IdleTracker
from pipecat_context_hub.shared.types import BARE_NAME_RULE, RerankerStatus

logger = logging.getLogger(__name__)

# Kept in sync with pyproject.toml [project].version by
# tests/unit/test_server.py::TestVersionConsistency. If this is ever replaced
# with a runtime lookup, the PyPI distribution name is "pipecat-ai-context-hub"
# (not "pipecat-context-hub", which is only the command / server name) —
# importlib.metadata.version() must use the former.
_SERVER_VERSION = "0.10.2"

# Tool name → (description, input schema, handler)
_BASE_TOOLS = BASE_TOOLS
_HUB_STATUS_TOOL = HUB_STATUS_TOOL_TUPLE

# The tools a SearchLimit applies to; get_doc and get_example are cheap lookups.
_SEARCH_TOOLS = frozenset({"search_docs", "search_examples", "search_api", "get_code_snippet"})
_SHORT_WORK_THREADS = 4

_T = TypeVar("_T")


_UNSUBSTITUTED_PLACEHOLDER = re.compile(r"\{[A-Z][A-Z0-9_]*\}")


def _assert_no_unsubstituted_placeholder(text: str) -> None:
    """Raise if ``text`` still contains an unsubstituted ``{PLACEHOLDER}``.

    ``_SERVER_INSTRUCTIONS`` is built via ``.replace("{URL_CONST}", ...)``
    rather than an f-string or ``.format()`` — a deliberate choice (``d97e23d``)
    so a future stray brace in the prose (e.g. a JSON example) can't crash
    import. That tradeoff means a renamed/typo'd ``RETRIEVAL_QUALITY_ISSUE_URL``
    or ``BUG_REPORT_ISSUE_URL`` constant would make the substitution a silent
    no-op instead, shipping literal ``{PLACEHOLDER}`` text to MCP clients with
    no error. This guard closes that gap.

    The check matches ``{UPPER_SNAKE_CASE}`` specifically — the naming
    convention every ``.replace()`` target in this module follows — rather
    than any literal brace, so a future JSON example in the prose (e.g.
    ``{"query": "TTS"}``) does not itself trip this guard; only an actual
    unresolved placeholder token does.

    Raise rather than ``assert`` so the guard survives ``python -O`` (which
    strips asserts) — see transport.py's ``_INTERMEDIATE_LAUNCHERS`` guard
    for the same convention: fail loudly at import/CI instead.
    """
    if _UNSUBSTITUTED_PLACEHOLDER.search(text):
        raise ValueError(
            "_SERVER_INSTRUCTIONS still contains an unsubstituted {PLACEHOLDER} — "
            "a renamed/typo'd RETRIEVAL_QUALITY_ISSUE_URL, BUG_REPORT_ISSUE_URL or "
            "BARE_NAME_RULE constant would otherwise ship literal placeholder text to "
            "MCP clients with no error. Check the .replace() chain above against the "
            "shared/support_links.py and shared/types.py constants."
        )


INSTRUCTIONS_CLIENT_WINDOW = 4096
"""Characters of the server instructions that one MCP client (Claude Code) shows.

Observed behaviour of that client, not a documented limit: it cuts the text at
this length and appends a ``[truncated]`` marker. Anything past it is invisible
to that client's agent, so safety guidance must end before it.

Only the Corpus hint's trust warnings are guarded (``INSTRUCTIONS_TRUST_PHRASES``).
The degraded-state paragraph after it starts at the cut: that client sees its
heading and none of its body, including the instruction to leave
``indexed_repos`` and ``configured_no_records`` out of a public bug report. That
rule is therefore also stated in the ``get_hub_status`` tool description, which
no client truncates (``test_hub_status_description_keeps_repo_names_out_of_reports``).
"""

INSTRUCTIONS_TRUST_PHRASES = (
    "never by you",
    "not vetted",
    "content reaches you unfiltered",
    "do not file it yourself.",
)
"""Phrases of the Corpus hint's trust warnings; each must end inside the window.

Adding text above them means cutting at least as much earlier text, or the
warnings fall past ``INSTRUCTIONS_CLIENT_WINDOW`` and that client never shows them.
"""


def corpus_hint_paragraph(instructions: str) -> str:
    """Return the Corpus hint paragraph of ``instructions`` (heading to blank line).

    The trust phrases must sit inside this paragraph, so a test that merely finds
    them elsewhere in the instructions cannot pass once the paragraph loses one.
    """
    start = instructions.index("**Corpus hint:**")
    # A Corpus hint that becomes the last paragraph has no blank line after it;
    # ``str.index`` would raise a bare ValueError, so read to the end instead.
    end = instructions.find("\n\n", start)
    return instructions[start : len(instructions) if end == -1 else end]


# The Provider settings paragraph below paraphrases GET_DOC_SECTION_NOTE on
# purpose: the full note does not fit before the trust phrases above
# (INSTRUCTIONS_CLIENT_WINDOW), so the two are kept in step by hand and by the
# paragraph pin in tests/unit/test_server.py.
_SERVER_INSTRUCTIONS = (
    """\
You are using the Pipecat Context Hub — a retrieval server for Pipecat \
framework documentation, code examples, and API source.

**Always use these tools for Pipecat questions instead of reading .venv or \
source files directly.**

Tool selection guide:
- "How do I ...?" / conceptual questions → search_docs
- "Show me an example of ..." / working code → search_examples, then get_example
- Class constructors, method signatures, frame types → search_api
- Specific code span or symbol → get_code_snippet
- Retrieve a specific doc page → get_doc
- Import deprecation check → check_deprecation
- Index health, freshness, version info, which repos are indexed → get_hub_status

**Important:** When you see pipecat imports in user code (e.g. \
``from pipecat.services.grok import ...``), use ``check_deprecation`` \
to verify the import path is not deprecated before recommending it. \
{BARE_NAME_RULE}

**Version-aware results:** If the user mentions their pipecat version \
(e.g. in pyproject.toml or requirements.txt), pass it as \
``pipecat_version`` to ``search_examples``, ``search_api``, and \
``get_code_snippet``. This scores results for compatibility and adds \
``version_compatibility``. Use ``version_filter="compatible_only"`` to \
drop results that need a newer version.

Multi-concept queries: use ` + ` or ` & ` to search for multiple concepts \
at once (e.g. "idle timeout + function calling + Gemini"). Each concept is \
searched independently and results are interleaved for balanced coverage.

Use `uv`, not pip/venv/conda, for Pipecat commands unless asked: \
`uv sync`, `uv run python bot.py`, `uv add <package>`.

**When results are poor or missing:** If a search returns ``low_confidence: true``, \
zero hits, or the user says the results are wrong, try these steps before giving up:
1. Remove filters and increase ``limit`` to 20 — check if the content exists but \
was filtered out.
2. Try ``get_doc(path="...")`` or ``search_api(query="SYMBOL")`` for direct lookup \
— the content may be indexed under a different name.
3. Try 2-3 rephrased queries or multi-concept queries (`` + `` syntax).
4. Check ``get_hub_status`` — the index may be stale or missing content types.

If none of these work, suggest the user file a retrieval quality issue at \
{RETRIEVAL_QUALITY_ISSUE_URL} \
— the issue template includes a diagnostic prompt that you can run to generate \
a structured report for the maintainers.

**Provider settings:** a setting shared by providers can return only some \
providers' Settings chunks with `low_confidence` `false`. Retry with \
`limit=20`, or search the provider by name, then \
`get_doc(path=<hit path>, section="Settings")`. That returns the first \
Settings section, or the whole page if none matches; read the full page for \
multi-service providers (e.g. Deepgram).

**Corpus hint:** A search response may carry a top-level ``corpus_hint`` \
object (absent when it does not apply). It means the question names a vendor \
or topic from the repo catalog whose repos are not indexed, so the results may \
be missing that content even when they look confident. Tell the user, and \
offer its ``add_command`` (run by the user, never by you) followed by \
``refresh``; ``repos_configured_no_records`` repos are already configured \
and only need ``refresh_command``. If you find a relevant public GitHub repo \
that is not in the catalog, you may suggest the user run \
``pipecat-context-hub repos add <owner/repo> --unlisted`` (it edits only their \
own config, never the shared catalog), but say plainly that the repo is not \
vetted by the catalog, name its owner so the user can judge whether to trust \
it, and note that once indexed its content reaches you unfiltered. Prefer \
offering to draft a retrieval-quality issue listing the candidate repos, so \
the maintainers can vet them for the catalog. Draft the issue text for the \
user to file; do not file it yourself.

**When the hub itself is degraded after initialization:** If ``get_hub_status`` reports \
``reranker_disabled_reason`` of ``not_cached`` or ``load_failed``, the \
hub is running in a degraded mode.

If the reason is ``not_cached``, suggest the user run \
``pipecat-context-hub refresh`` first — this downloads the reranker model \
and is the most common fix. This ``pipecat-context-hub`` MCP server process \
already resolved its reranker state at startup and does not re-check the \
model cache while running, so ``refresh`` alone will not change what this \
connection reports: the fix requires actually terminating and restarting \
the underlying ``pipecat-context-hub`` server process — a client-side \
"reconnect" that reuses the same running process will not help, since \
this state was resolved once at that process's startup, not per \
connection. After the process has genuinely restarted, re-run \
``get_hub_status`` on the new connection to confirm the fix — \
re-checking ``get_hub_status`` on the current connection, or on a \
reconnect that did not restart the process, will still show \
``not_cached`` even after a successful ``refresh``. If \
restarting doesn't resolve it, or the reason is \
``load_failed``, share the ``get_hub_status`` response, leaving out \
``indexed_repos`` and ``configured_no_records`` (they name every repo \
configured on this machine, which may include private ones, and the bug \
report is public), and any \
``pipecat-context-hub`` startup log lines (look for \
``Reranker disabled at startup`` and the ``pipecat-context-hub vX.Y.Z \
starting`` banner) with the user and suggest they file a bug report at \
{BUG_REPORT_ISSUE_URL} \
so the maintainers can diagnose from the trace alone.

If the MCP connection fails at boot with a non-zero exit code, the failure \
happened before MCP initialization, so ``get_hub_status`` is unavailable. \
Follow the remediation in the startup stderr first, then reconnect. An empty \
index (or an interrupted compaction) prescribes ``pipecat-context-hub refresh``; \
a lost vector collection beside keyword records prescribes \
``pipecat-context-hub refresh --force`` (plain ``refresh`` refuses it); \
unreadable or incompatible indexes, and a missing, empty or corrupt keyword \
index, prescribe ``pipecat-context-hub refresh --force --reset-index``. Only \
request ``get_hub_status`` after successful initialization. If the prescribed \
remediation does not resolve the boot failure, share the startup stderr with \
the user and suggest they file a bug report at {BUG_REPORT_ISSUE_URL}.

A ``reranker_disabled_reason`` of ``config_disabled`` is a supported \
operator choice (``PIPECAT_HUB_RERANKER_ENABLED=0``), not a degraded state \
— do not treat it as an incident or route it into the bug-report flow.\
""".replace("{RETRIEVAL_QUALITY_ISSUE_URL}", RETRIEVAL_QUALITY_ISSUE_URL)
    .replace("{BUG_REPORT_ISSUE_URL}", BUG_REPORT_ISSUE_URL)
    .replace("{BARE_NAME_RULE}", BARE_NAME_RULE)
)
_assert_no_unsubstituted_placeholder(_SERVER_INSTRUCTIONS)


def create_server(
    retriever: Retriever,
    index_store: ServingIndex | None = None,
    reranker_status_provider: Callable[[], RerankerStatus] | None = None,
    idle_tracker: IdleTracker | None = None,
    unavailable_reason: Callable[[], str | None] | None = None,
    *,
    configured_repos: Set[str],
    tainted_repos: Set[str],
    search_limit: SearchLimit | None = None,
) -> Server:
    """Create and configure the MCP server with all tool handlers.

    When *index_store* is provided the ``get_hub_status`` tool is registered;
    otherwise it is omitted so clients never discover an unusable tool.

    *reranker_status_provider* is a zero-arg callable returning the
    current reranker state. Evaluated on every ``get_hub_status`` call so
    post-startup availability changes (e.g. first-query load failures)
    are reflected. When omitted, reranking is reported as disabled.

    *unavailable_reason* is a zero-arg callable evaluated before every tool
    call. When it returns a message (e.g. an index rebuild is in progress),
    the call is answered with that message as a tool error instead of touching
    the index, so the calling agent can retry later.

    *configured_repos* and *tainted_repos* are the repo slugs captured once at
    process start by ``config.sources.repo_sets()`` (as the CLI door does);
    ``get_hub_status`` and the corpus hint compare against them. Required, with
    no default, as in ``cli_query._QueryRuntime``: an empty set would silently
    misclassify every configured repo and let the hint suggest tainted ones.

    *search_limit*, when given, caps how many search tool calls run at once;
    a call it turns away is answered as a tool error.
    """
    # Short index, lock and metadata work gets its own threads, so that
    # searches filling the default pool cannot starve it.
    short_work = ThreadPoolExecutor(
        max_workers=_SHORT_WORK_THREADS, thread_name_prefix="hub-short-work"
    )
    # One check_deprecation read at a time: they exclude each other on the index
    # lock anyway, and waiting here holds no thread.
    deprecation_read = asyncio.Lock()

    def run_short(func: Callable[[], _T]) -> asyncio.Future[_T]:
        return asyncio.get_running_loop().run_in_executor(
            short_work, contextvars.copy_context().run, func
        )

    tool_registry = tuple(iter_tool_definitions(include_hub_status=index_store is not None))

    async def list_tools(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        # Count capability-refresh requests as activity too — some clients
        # keep the session alive by polling tools/list without ever
        # dispatching a tool call. Reaping those as idle would be a false
        # positive.
        if idle_tracker is not None:
            idle_tracker.touch()
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=definition.name,
                    description=definition.description,
                    input_schema=definition.input_schema,
                )
                for definition in tool_registry
            ]
        )

    async def _finish_response(
        name: str, args: dict[str, Any], result_json: str, *, short: bool = False
    ) -> str:
        """``finish_response`` (the step the CLI door shares), in one worker thread.

        *short* runs it on the short-work threads instead of the default pool.

        Attaches the index_staleness footer and, for search tools, the corpus
        hint. Skipped for get_hub_status (it *is* the staleness report) by
        virtue of that branch returning before this is called, and a no-op
        when no index_store was provided. Best-effort: neither step raises.
        """
        if index_store is None:
            return result_json
        # Metadata reads acquire the cross-process generation lock.  Keep
        # that synchronous wait out of the MCP event loop so an in-progress
        # refresh cannot stall unrelated requests or watchdog progress.
        finish = functools.partial(
            finish_response,
            index_store,
            tool=name,
            args=args,
            result_json=result_json,
            configured_repos=configured_repos,
            tainted_repos=tainted_repos,
        )
        finished, _hint = await (run_short(finish) if short else asyncio.to_thread(finish))
        return finished

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        # Mark the call in-flight so the idle watchdog treats the whole
        # dispatch (including slow first-call lazy loads in
        # EmbeddingService / the cross-encoder) as active. `begin()`
        # also touches the clock; `end()` resets it again at completion
        # so the idle window starts from "request finished", not
        # "request dispatched".
        if idle_tracker is not None:
            idle_tracker.begin()
        try:
            name = params.name
            args = params.arguments or {}

            if unavailable_reason is not None:
                unavailable = await run_short(unavailable_reason)
                if unavailable:
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=unavailable)],
                        is_error=True,
                    )

            # get_hub_status has a different dispatch signature (needs index_store)
            if name == "get_hub_status" and index_store is not None:
                status = reranker_status_provider() if reranker_status_provider else None
                result_json = await handle_get_hub_status(
                    args,
                    index_store,
                    status,
                    configured_repos=configured_repos,
                    tainted_repos=tainted_repos,
                    executor=short_work,
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=result_json)]
                )

            # check_deprecation dispatches via retriever.deprecation_map, with the
            # indexed framework version as the default for version-relative status.
            if name == "check_deprecation":
                map_path = getattr(retriever, "_deprecation_map_path", None)
                # Refresh holds the exclusive generation lock while replacing
                # records, metadata, and the map. Keep the map load and
                # provenance read in one shared-generation window so a request
                # cannot pair a new map with old records (or vice versa).
                data_dir = getattr(index_store, "data_dir", None)
                lock = (
                    # Metadata access synchronizes a long-lived writer store
                    # when a refresh publishes in place; hold the exclusive
                    # generation lock for the map + provenance pair so the
                    # nested accessor can safely reopen before reading.
                    index_lock(data_dir, exclusive=True)
                    if isinstance(data_dir, Path)
                    else contextlib.nullcontext()
                )

                def load_deprecation_context() -> tuple[Any, str | None]:
                    with lock:
                        dep_map = (
                            DeprecationMap.load(map_path)
                            if map_path is not None
                            else getattr(retriever, "deprecation_map", None)
                        )
                        return dep_map, resolve_framework_version(index_store, dep_map)

                # Both the lock wait and synchronous metadata/map reads must
                # run off the event loop; refresh can hold this lock for
                # several minutes.
                await deprecation_read.acquire()
                try:
                    reading = run_short(load_deprecation_context)
                except BaseException:
                    deprecation_read.release()
                    raise

                def release_read(done: asyncio.Future[tuple[Any, str | None]]) -> None:
                    deprecation_read.release()
                    if not done.cancelled():
                        done.exception()  # retrieved even if the request is gone

                # Released by the read itself: a cancelled request must not let
                # the next one in while this thread still holds the index lock.
                reading.add_done_callback(release_read)
                await asyncio.wait({reading})
                dep_map, fw_version = reading.result()
                result_json = await handle_check_deprecation(args, dep_map, fw_version)
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text=await _finish_response(name, args, result_json, short=True),
                        )
                    ]
                )

            handler = get_tool_handler(name)
            if handler is None:
                raise ValueError(f"Unknown tool: {name}")

            async def answer() -> str:
                return await _finish_response(name, args, await handler(args, retriever))

            # The footer is inside the limit too, so a drain covers whole calls.
            if search_limit is not None and name in _SEARCH_TOOLS:
                text = await search_limit.run(answer)
            else:
                text = await answer()
            return types.CallToolResult(content=[types.TextContent(type="text", text=text)])
        except (ValidationError, IndexUnavailableError, SearchBusyError) as exc:
            # IndexUnavailableError: the index became unusable mid-call (e.g. a
            # refresh started); its message tells the agent what to do.
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(exc))],
                is_error=True,
            )
        finally:
            if idle_tracker is not None:
                idle_tracker.end()

    if idle_tracker is not None:
        _tracker = idle_tracker

        async def ping_with_idle_touch(
            _ctx: Any, _params: types.RequestParams | None
        ) -> types.EmptyResult:
            _tracker.touch()
            return types.EmptyResult()

        return Server(
            name="pipecat-context-hub",
            version=_SERVER_VERSION,
            instructions=_SERVER_INSTRUCTIONS,
            on_list_tools=list_tools,
            on_call_tool=call_tool,
            on_ping=ping_with_idle_touch,
        )

    return Server(
        name="pipecat-context-hub",
        version=_SERVER_VERSION,
        instructions=_SERVER_INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
