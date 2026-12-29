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

# Almost every chunk has these, so they do not show which part matches. A later
# window's label often repeats the names in the query, and then one "and" that
# the start lacks would be enough to score a part that has nothing to do with it.
COMMON_WORDS = frozenset(
    "the and for with that this from are was not you your can how what when where which who why "
    "has have had but its into than then them they there their will would should could does did "
    "been being each other any all one out use used using only also more most some such".split()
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

    The result is the start of the content unless the text of a later window, its
    label included, has more distinct query words. A later window must also have
    a query word that the start lacks, so a label alone never wins. The start
    wins a tie; between later windows, the one with more query words below its
    label does, then the earliest. Only whole words of ASCII letters and digits
    count, and ``COMMON_WORDS`` do not. Windows start at every multiple of
    ``_STEP_CHARS``, and also at each query word that crosses one, so that every
    query word of up to ``_STEP_CHARS`` characters is whole in at least one
    window.
    """
    content = chunk.content
    first = content[:WINDOW_CHARS]
    if len(content) <= WINDOW_CHARS:
        return first
    wanted = {word.lower() for word in _WORD_RE.findall(query) if word.isascii()} - COMMON_WORDS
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

    def found(start: int, end: int) -> set[str]:
        return set(words[bisect_left(starts, start) : bisect_right(ends, end)])

    reachable = set(words)
    at_start = found(0, WINDOW_CHARS)
    if reachable == at_start:
        return first

    prefix = _prefix(chunk)
    size = WINDOW_CHARS - len(prefix)
    # Counted for later windows because the model reads it there. Otherwise, for
    # "TTSService reconnect", the start of a method of that class would tie with
    # the window that has "reconnect" below a label naming the class.
    label = wanted.intersection(word.lower() for word in _WORD_RE.findall(prefix))
    best, best_score = first, (len(at_start), len(at_start))
    highest = (len(reachable | label), len(reachable))
    for edge in range(_STEP_CHARS, len(content), _STEP_CHARS):
        if best_score == highest:
            break
        # The window before may cut the end of a word that crosses this edge, so
        # a window from the start of that word is scored too, never instead.
        cut = bisect_right(ends, edge)
        crossing = starts[cut] if cut < len(starts) else edge
        for start in (min(crossing, edge), edge):
            here = found(start, start + size)
            score = (len(here | label), len(here))
            if score > best_score and not here <= at_start:
                best, best_score = prefix + content[start : start + size], score
    return best
