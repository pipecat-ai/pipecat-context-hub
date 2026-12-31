"""Fence-aware markdown heading utilities.

Shared by the docs ingester and the retrieval layer so that heading detection
is consistent everywhere: headings inside fenced code blocks (``` or ~~~) are
never mistaken for real document headings, and only valid ATX heading syntax
(``#{1,6}`` followed by whitespace) counts.

Layering note: this lives in ``shared/`` so both ``services.ingest`` and
``services.retrieval`` may depend on it (``retrieval`` must not import from
``ingest``).
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Iterator

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)

# These read a line whose tabs are expanded, from the column where a container puts its text.
_QUOTE_RE = re.compile(r" *+> ?")
_LIST_MARKER_RE = re.compile(r" *+(?:[-*+]|\d{1,9}[.)])(?= |$)")
_FENCE_RE = re.compile(r" *+(`{3,}+(?=[^`]*$)|~{3,}+)")

# Block quotes and list items inside each other. More than any page has, and a limit on the
# work for each line.
_MAX_CONTAINERS = 20


def fenced_ranges(markdown: str) -> list[tuple[int, int]]:
    """Return (start, end) character ranges of fenced code blocks.

    The one rule for what is a code block, by CommonMark: a fence is three or more backticks
    or tildes at the start of a line, also of one in a block quote or list item, and also
    after the ``>`` or list marker itself. It closes on a line that has nothing but at
    least as many of the same character. Without one, the block ends with the quote or item
    that holds it, or with the document.

    An opening fence may be indented by any width, as in MDX: the docs indent what is inside a
    tag. A closing one may be indented by at most three columns more than that, so a fence in
    an indented string of a code sample does not end the sample.

    A range goes from the fence to the end of the last line. The ranges are sorted by start
    offset and do not overlap — :func:`inside_fence` relies on this for its binary search.
    """
    ranges: list[tuple[int, int]] = []
    containers: list[int] = []  # the columns that a list item indents its text by; 0: a quote
    fence, fence_indent, start = "", 0, 0
    line_start = 0
    for line in markdown.split("\n"):
        columns = line.expandtabs(4)
        at = still_open = 0
        for indent in containers:
            if indent:
                if columns[at : at + indent].strip():
                    break
                at += indent
            elif quote := _QUOTE_RE.match(columns, at):
                at = quote.end()
            else:
                break
            still_open += 1

        if fence and still_open == len(containers):
            text = columns[at:].lstrip()
            closing = text.rstrip()
            if (
                len(closing) >= len(fence)
                and not closing.strip(fence[0])
                and len(columns) - at - len(text) <= fence_indent + 3
            ):
                ranges.append((start, line_start + len(line)))
                fence = ""
        else:
            if fence:
                ranges.append((start, line_start - 1))
                fence = ""
            del containers[still_open:]
            while len(containers) < _MAX_CONTAINERS:
                if quote := _QUOTE_RE.match(columns, at):
                    containers.append(0)
                    at = quote.end()
                elif marker := _LIST_MARKER_RE.match(columns, at):
                    text = columns[marker.end() :].lstrip()
                    after = len(columns) - len(text)
                    # Without text, or with text that is indented inside the item.
                    if not text or after - marker.end() > 4:
                        after = marker.end() + 1
                    containers.append(after - at)
                    at = after
                else:
                    break
            if opening := _FENCE_RE.match(columns, at):
                fence, fence_indent = opening[1], opening.start(1) - at
                start = line_start + line.index(fence)
        line_start += len(line) + 1
    if fence:
        ranges.append((start, len(markdown)))
    return ranges


def inside_fence(pos: int, ranges: list[tuple[int, int]]) -> bool:
    """Check if a position falls inside any fenced code block.

    ``ranges`` must be the output of :func:`fenced_ranges` (sorted by start,
    non-overlapping). Binary-searches for the last range starting at or before
    ``pos`` — O(log n) per call, so callers scanning every heading position stay
    O(n log n) rather than O(n*m).
    """
    # Largest range whose start <= pos. ``(pos, inf)`` sorts after every
    # ``(start, end)`` with start == pos, so bisect_right-1 lands on it.
    idx = bisect.bisect_right(ranges, (pos, float("inf"))) - 1
    return idx >= 0 and ranges[idx][1] > pos


def iter_headings(content: str) -> Iterator[tuple[int, str, int]]:
    """Yield ``(level, title, line_index)`` for each real markdown heading.

    Headings inside fenced code blocks are skipped, and only valid ATX syntax
    (``#{1,6}`` + whitespace + title) is matched. ``line_index`` is the 0-based
    index of the heading line in ``content.split("\n")`` (newline count before
    the heading) — callers slicing by it must split on ``"\n"`` too, not
    ``str.splitlines`` (which breaks on additional Unicode separators).
    """
    fences = fenced_ranges(content)
    # Count newlines incrementally as the regex walks forward (matches are in
    # increasing position order) instead of rescanning from offset 0 per heading
    # — keeps the whole pass O(n log m) rather than O(n*m) on heading-dense docs.
    nl_count = 0
    last_pos = 0
    for match in _HEADING_RE.finditer(content):
        start = match.start()
        nl_count += content.count("\n", last_pos, start)
        last_pos = start
        if inside_fence(start, fences):
            continue
        level = len(match.group(1))
        title = match.group(2).strip()
        yield level, title, nl_count


def extract_section(content: str, section_name: str) -> str | None:
    """Extract a named section's markdown from ``content``.

    Finds the first heading whose title matches ``section_name``
    (case-insensitive) and returns its block — from that heading up to the next
    heading of equal-or-higher level (or end of document). Headings inside
    fenced code blocks are ignored, so every title from :func:`heading_titles`
    round-trips through this function. Returns ``None`` if no heading matches.
    """
    # Split on "\n" only (not str.splitlines, which also breaks on \v, \f,
    # \x1c-\x1e, \x85, \u2028, \u2029): iter_headings reports line_index as a
    # count of "\n" characters, so the slice array must use the same scheme or
    # the boundaries drift when the body contains those separators.
    lines = content.split("\n")
    target = section_name.lower()
    start_idx: int | None = None
    start_level = 0

    for level, title, line_index in iter_headings(content):
        if start_idx is None:
            if title.lower() == target:
                start_idx = line_index
                start_level = level
            continue
        if level <= start_level:
            return "\n".join(lines[start_idx:line_index])

    if start_idx is not None:
        return "\n".join(lines[start_idx:])

    return None


def heading_titles(content: str) -> list[str]:
    """List a page's heading titles in document order, dedup case-insensitively.

    Skips headings inside fenced code blocks. Duplicate titles that would
    resolve to the same section (case-insensitive) are collapsed to their first
    occurrence, producing a stable table of contents rather than a raw dump.
    """
    titles: list[str] = []
    seen: set[str] = set()
    for _level, title, _line_index in iter_headings(content):
        if not title:
            continue
        key = title.lower()
        if key not in seen:
            seen.add(key)
            titles.append(title)
    return titles
