"""Shared typed tool registry used by the MCP and CLI front doors."""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from pydantic import BaseModel

from pipecat_context_hub.shared.interfaces import Retriever
from pipecat_context_hub.shared.types import (
    BARE_NAME_RULE,
    GET_DOC_PATH_RULE,
    GET_DOC_SECTION_NOTE,
    SEARCH_DOCS_AREA_EXAMPLES,
    CheckDeprecationInput,
    GetCodeSnippetInput,
    GetDocInput,
    GetExampleInput,
    GetHubStatusInput,
    SearchApiInput,
    SearchDocsInput,
    SearchExamplesInput,
)

ToolHandler = Callable[[dict[str, Any], Retriever], Coroutine[Any, Any, str]]


@dataclass(frozen=True)
class ToolDefinition:
    """The parts of a tool that are shared by every front door."""

    name: str
    description: str
    input_model: type[BaseModel]
    handler: ToolHandler
    # A slot of SearchLimit, over HTTP: the searches, and get_example, which scans the index
    # for every chunk of a file.
    takes_slot: bool

    @cached_property
    def input_schema(self) -> dict[str, Any]:
        return self.input_model.model_json_schema()


async def _handle_check_deprecation_registry(
    arguments: dict[str, Any], retriever: Retriever
) -> str:
    """Registry adapter for the deprecation handler's front-door context.

    MCP and CLI add their indexed-version resolution around this handler, but
    the registry still exposes a callable for parity and discovery.
    """
    from pipecat_context_hub.server.tools import check_deprecation

    dep_map = getattr(retriever, "deprecation_map", None)
    return await check_deprecation.handle_check_deprecation(arguments, dep_map)


async def _handle_search_docs(arguments: dict[str, Any], retriever: Retriever) -> str:
    from pipecat_context_hub.server.tools import search_docs

    return await search_docs.handle_search_docs(arguments, retriever)


async def _handle_get_doc(arguments: dict[str, Any], retriever: Retriever) -> str:
    from pipecat_context_hub.server.tools import get_doc

    return await get_doc.handle_get_doc(arguments, retriever)


async def _handle_search_examples(arguments: dict[str, Any], retriever: Retriever) -> str:
    from pipecat_context_hub.server.tools import search_examples

    return await search_examples.handle_search_examples(arguments, retriever)


async def _handle_get_example(arguments: dict[str, Any], retriever: Retriever) -> str:
    from pipecat_context_hub.server.tools import get_example

    return await get_example.handle_get_example(arguments, retriever)


async def _handle_get_code_snippet(arguments: dict[str, Any], retriever: Retriever) -> str:
    from pipecat_context_hub.server.tools import get_code_snippet

    return await get_code_snippet.handle_get_code_snippet(arguments, retriever)


async def _handle_search_api(arguments: dict[str, Any], retriever: Retriever) -> str:
    from pipecat_context_hub.server.tools import search_api

    return await search_api.handle_search_api(arguments, retriever)


async def _handle_hub_status_front_door_only(
    _arguments: dict[str, Any], _retriever: Retriever
) -> str:
    raise RuntimeError("get_hub_status requires an index store")


_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        "search_docs",
        "Search Pipecat documentation for conceptual questions, guides, configuration, and API "
        "references. Use for 'how do I...?' questions. Returns ranked doc hits with evidence. "
        f"Use `area` to narrow by docs path prefix, whole path segments (e.g. {SEARCH_DOCS_AREA_EXAMPLES}). "
        "For multiple topics, use ` + ` or ` & ` delimiters (e.g. 'TTS + STT').",
        SearchDocsInput,
        _handle_search_docs,
        takes_slot=True,
    ),
    ToolDefinition(
        "get_doc",
        "Retrieve a specific Pipecat documentation page by chunk ID or path. "
        "Use `doc_id` (from a search_docs result) or `path` for direct lookup. "
        f"{GET_DOC_PATH_RULE} "
        f"Use `section` to extract a specific heading. {GET_DOC_SECTION_NOTE}",
        GetDocInput,
        _handle_get_doc,
        takes_slot=False,
    ),
    ToolDefinition(
        "search_examples",
        "Find working Pipecat code examples by task, modality, or component. "
        "Use when the user needs runnable code patterns. "
        "Filter by `repo`, `tags` (capability tags), `foundational_class`, `language`, `domain` "
        "(backend/frontend/config/infra), or `execution_mode`. "
        "Pass `pipecat_version` (e.g. '0.0.95') to score results for compatibility "
        "and annotate with `version_compatibility`. Use `version_filter='compatible_only'` "
        "to exclude results requiring a newer version. "
        "For multiple topics, use ` + ` or ` & ` delimiters (e.g. 'idle timeout + function calling').",
        SearchExamplesInput,
        _handle_search_examples,
        takes_slot=True,
    ),
    ToolDefinition(
        "get_example",
        "Retrieve the source file that a search_examples hit comes from, by its example_id. "
        "Other files of the example are named in metadata.key_files. files[0].scope says what "
        "content holds: 'full_file', 'excerpt' (a long file: to read on, call again with "
        "line_start set to line_end + 1, until line_end equals total_lines; 1 starts at the "
        "top) or 'chunk' (only the indexed part). citation.line_range gives the lines of the "
        "hit's chunk, without its overlap with the chunk before it, where the match can also be.",
        GetExampleInput,
        _handle_get_example,
        takes_slot=True,
    ),
    ToolDefinition(
        "get_code_snippet",
        "Get a targeted code snippet by symbol name, intent, or file path + line range. "
        "Symbol lookups search framework source (class/method definitions); "
        "intent lookups search example code. "
        "Use `module` to scope symbol lookups (e.g. module='pipecat.runner.daily' with symbol='configure'). "
        "Use `class_name` to scope to a specific class (prefix match, e.g. 'DailyTransport' matches DailyTransportClient). "
        "Use `content_type='source'` with intent to search framework code instead of examples. "
        "Pass `pipecat_version` (e.g. '0.0.95') to score results for compatibility. "
        "For multiple topics, use ` + ` or ` & ` delimiters.",
        GetCodeSnippetInput,
        _handle_get_code_snippet,
        takes_slot=True,
    ),
    ToolDefinition(
        "search_api",
        "Search Pipecat framework internals — class definitions, method signatures, constructors, "
        "base classes, and frame types. Use when you need implementation details, type information, "
        "or inheritance hierarchies. "
        "Filter by `module` (path prefix, e.g. 'pipecat.services'), `class_name` (prefix match, e.g. 'DailyTransport' matches DailyTransportClient), "
        "`chunk_type` ('module_overview', 'class_overview', 'method', 'function', 'type_definition'), or `is_dataclass`. "
        "Pass `pipecat_version` (e.g. '0.0.95') to score results for compatibility. "
        "Use `version_filter='compatible_only'` to exclude results requiring a newer version. "
        "For multiple topics, use ` + ` or ` & ` delimiters (e.g. 'BaseTransport + WebSocketTransport').",
        SearchApiInput,
        _handle_search_api,
        takes_slot=True,
    ),
    ToolDefinition(
        "check_deprecation",
        "Check if a pipecat module path, class, or import is deprecated. "
        "Use when you see pipecat imports to verify they are current. "
        "Returns replacement path if deprecated. " + BARE_NAME_RULE + " "
        "E.g., check_deprecation(symbol='pipecat.services.grok.llm') → deprecated, use pipecat.services.xai.llm.",
        CheckDeprecationInput,
        _handle_check_deprecation_registry,
        takes_slot=False,
    ),
)

HUB_STATUS_TOOL = ToolDefinition(
    "get_hub_status",
    "Get index health: last refresh time, record counts by type, indexed pipecat version, "
    "commit SHAs, and repo coverage (indexed repos, configured repos with no records, "
    "catalog groups not indexed). Use to check if the index is fresh, or covers a repo, "
    "before answering questions. Keep `indexed_repos` and `configured_no_records` out of a "
    "public bug report or issue: they name every repo configured on this machine, which may "
    "include private ones.",
    GetHubStatusInput,
    _handle_hub_status_front_door_only,
    takes_slot=False,
)


def iter_tool_definitions(*, include_hub_status: bool = False) -> Iterator[ToolDefinition]:
    yield from _TOOL_DEFINITIONS
    if include_hub_status:
        yield HUB_STATUS_TOOL


def parse_arguments(name: str, arguments: dict[str, Any]) -> BaseModel:
    """*arguments* as the input model of tool *name*.

    Both front doors do this before anything else looks at the arguments: a
    client may send megabytes, and only the model limits their length. Raises
    ``ValidationError``, or ``ValueError`` for an unknown tool.
    """
    for definition in iter_tool_definitions(include_hub_status=True):
        if definition.name == name:
            return definition.input_model.model_validate(arguments)
    raise ValueError(f"Unknown tool: {name}")


def get_tool_handler(name: str) -> ToolHandler | None:
    return next(
        (definition.handler for definition in _TOOL_DEFINITIONS if definition.name == name), None
    )


# Compatibility views for callers/tests that inspect the registration surface.
BASE_TOOLS = [(d.name, d.description, d.input_schema) for d in _TOOL_DEFINITIONS]
HUB_STATUS_TOOL_TUPLE = (
    HUB_STATUS_TOOL.name,
    HUB_STATUS_TOOL.description,
    HUB_STATUS_TOOL.input_schema,
)
TOOL_REGISTRY = _TOOL_DEFINITIONS
