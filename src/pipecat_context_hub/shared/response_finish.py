"""What both front doors add to a tool's JSON response, in two steps.

MCP's ``call_tool`` (``server/main.py``) and the CLI's ``_invoke``
(``cli_query.py``) both call :func:`read_index_notes` before the tool reads the
index, and :func:`finish_response` on its result, so the two give identical
JSON by construction. Anything new to add belongs here, not in either door.

``shared/`` imports nothing from ``services/`` at runtime; the index store is
typed under ``TYPE_CHECKING`` only.
"""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from pipecat_context_hub.shared.corpus_hint import attach_corpus_hint, corpus_hint
from pipecat_context_hub.shared.staleness import annotate_response, staleness_info

if TYPE_CHECKING:
    from pipecat_context_hub.shared.interfaces import ServingIndex

# The status tool *is* the staleness report and never hints.
_UNFINISHED_TOOLS = frozenset({"get_hub_status"})


@dataclass(frozen=True)
class IndexNotes:
    """What a response will say about the index."""

    staleness: dict[str, Any] | None = None
    hint: dict[str, Any] | None = None


def read_index_notes(
    index_store: ServingIndex,
    *,
    tool: str,
    request: BaseModel,
    configured_repos: Set[str],
    tainted_repos: Set[str],
) -> IndexNotes:
    """The staleness footer and the corpus hint for one tool call. Never raises.

    Call it before the tool reads the index. A refresh can finish during the
    call, and notes read afterwards would describe the new index: results from
    the old one would then look fresh. Read first, the notes can only be too
    old, so at worst fresh results carry a note that no longer holds.

    *request* is the parsed input, not the raw arguments, because the hint
    searches its text and only the input model limits the length of that.
    """
    if tool in _UNFINISHED_TOOLS:
        return IndexNotes()
    return IndexNotes(
        staleness=staleness_info(index_store),
        hint=corpus_hint(
            index_store,
            tool=tool,
            args=request.model_dump(),
            configured_repos=configured_repos,
            tainted_repos=tainted_repos,
        ),
    )


def finish_response(result_json: str, notes: IndexNotes) -> str:
    """*result_json* with *notes* added, footer first. Never raises."""
    return attach_corpus_hint(annotate_response(result_json, notes.staleness), notes.hint)
