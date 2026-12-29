"""Choose which part of a chunk the cross-encoder scores.

The cross-encoder reads a limited amount of text, and a chunk can be a whole
function or class. Scoring only the start of a chunk ranks a correct hit low
when its match comes later, so ``best_window`` returns the part that shares the
most words with the query.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right

from pipecat_context_hub.shared.types import ChunkedRecord

WINDOW_CHARS = 1000
_STEP_CHARS = 800
# Later windows start with a short label, so that the model still knows which
# function, file or page it reads. WINDOW_CHARS - _MAX_PREFIX_CHARS must be at
# least _STEP_CHARS, or text between two windows would never be scored.
_MAX_PREFIX_CHARS = 160

# Matched before lowercasing: ``lower()`` turns some other letters, such as the
# Kelvin sign, into ASCII ones, and can change the length of the text. Accented
# Latin letters and combining accents belong to the word, or "début" would
# contain the word "but". Other scripts do not, so "TTSの遅延" contains "TTS".
_WORD_RE = re.compile(
    r"[A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f\u0300-\u036f\u1e00-\u1eff]{3,}"
)


def _prefix(chunk: ChunkedRecord) -> str:
    """One line naming the chunk, or ``""`` when its type has no name to give."""
    meta = chunk.metadata
    if chunk.content_type == "source":
        parts = [meta.get("module_path"), meta.get("class_name"), meta.get("method_name")]
        separator = "."
    elif chunk.content_type in ("code", "doc"):
        # Not a page's title: only the keyword index returns it, so the text
        # would depend on which index found the chunk.
        parts = [chunk.path]
        separator = ""
    else:
        return ""
    # The vector index stores every value but ``None`` as text, and the keyword
    # index keeps its type, so apply the same rule before dropping empty names.
    names = [str(part) for part in parts if part is not None]
    # ``split``, because a path can contain a line break.
    label = " ".join(separator.join(name for name in names if name).split())
    return f"# {label}"[: _MAX_PREFIX_CHARS - 1] + "\n" if label else ""


def best_window(chunk: ChunkedRecord, query: str) -> str:
    """Return at most ``WINDOW_CHARS`` characters of ``chunk`` to score for ``query``.

    The result is the start of the content unless a later window contains more
    distinct query words. The earliest window wins a tie. Only whole words of
    ASCII letters and digits count. Windows start at every multiple of
    ``_STEP_CHARS``, and also at each query word that crosses one, so that every
    query word of up to ``_STEP_CHARS`` characters is whole in at least one
    window.
    """
    content = chunk.content
    first = content[:WINDOW_CHARS]
    if len(content) <= WINDOW_CHARS:
        return first
    wanted = {word.lower() for word in _WORD_RE.findall(query) if word.isascii()}
    if not wanted:
        return first

    words: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for match in _WORD_RE.finditer(content):
        word = match.group().lower()
        if word in wanted:
            words.append(word)
            starts.append(match.start())
            ends.append(match.end())

    def score(start: int, end: int) -> int:
        return len(set(words[bisect_left(starts, start) : bisect_right(ends, end)]))

    # The prefix is not counted: it is the same in every later window.
    prefix = _prefix(chunk)
    size = WINDOW_CHARS - len(prefix)
    best, best_score = first, score(0, WINDOW_CHARS)
    reachable = len(set(words))
    for edge in range(_STEP_CHARS, len(content), _STEP_CHARS):
        if best_score == reachable:
            break
        # The window before may cut the end of a word that crosses this edge, so
        # a window from the start of that word is scored too, never instead.
        cut = bisect_right(ends, edge)
        crossing = starts[cut] if cut < len(starts) else edge
        for start in (min(crossing, edge), edge):
            found = score(start, start + size)
            if found > best_score:
                best, best_score = prefix + content[start : start + size], found
    return best
