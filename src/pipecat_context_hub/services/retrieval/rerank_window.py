"""Choose which part of a chunk the cross-encoder scores.

The cross-encoder reads a limited amount of text, and a chunk can be a whole
function or class. Scoring only the start of a chunk ranks a correct hit low
when its match comes later, so ``best_window`` returns the part that shares the
most words with the query.
"""

from __future__ import annotations

import re

from pipecat_context_hub.shared.types import ChunkedRecord

WINDOW_CHARS = 1000
_STEP_CHARS = 800
# Later windows start with a short label, so that the model still knows which
# function, file or page it reads. WINDOW_CHARS - _MAX_PREFIX_CHARS must be at
# least _STEP_CHARS, or text between two windows would never be scored.
_MAX_PREFIX_CHARS = 160

_WORD_RE = re.compile(r"[a-z0-9]{3,}")


def _words(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def _prefix(chunk: ChunkedRecord) -> str:
    """One line naming the chunk, or ``""`` when its type has no name to give."""
    meta = chunk.metadata
    if chunk.content_type == "source":
        parts = [meta.get("module_path"), meta.get("class_name"), meta.get("method_name")]
        separator = "."
    elif chunk.content_type == "code":
        parts = [chunk.path]
        separator = ""
    elif chunk.content_type == "doc":
        parts = [meta.get("title"), meta.get("section")]
        separator = " - "
    else:
        return ""
    label = separator.join(part for part in parts if isinstance(part, str) and part)
    return f"# {label}"[: _MAX_PREFIX_CHARS - 1] + "\n" if label else ""


def best_window(chunk: ChunkedRecord, query: str) -> str:
    """Return at most ``WINDOW_CHARS`` characters of ``chunk`` to score for ``query``.

    The result is the start of the content unless a later window contains more
    distinct query words. The earliest window wins a tie.
    """
    content = chunk.content
    first = content[:WINDOW_CHARS]
    if len(content) <= WINDOW_CHARS:
        return first
    wanted = _words(query)
    if not wanted:
        return first

    prefix = _prefix(chunk)
    size = WINDOW_CHARS - len(prefix)
    best, best_score = first, len(wanted & _words(first))
    start = _STEP_CHARS
    while best_score < len(wanted):
        window = content[start : start + size]
        # The prefix is not counted: it is the same in every later window.
        score = len(wanted & _words(window))
        if score > best_score:
            best, best_score = prefix + window, score
        if start + size >= len(content):
            break
        start += _STEP_CHARS
    return best
