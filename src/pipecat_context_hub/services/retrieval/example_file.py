"""What ``get_example`` returns of a file: all of it, or the lines that fit.

Works on text only; reading the index is up to the caller. Sizes are counted as
``json.dumps`` writes text by default, because the staleness footer encodes a finished
response again that way, and then a character that is not ASCII takes six or twelve.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from dataclasses import dataclass
from typing import Literal

# Claude Code moves a longer result to a file.
MAX_RESPONSE_CHARS = 50_000
# How it is shared out. What the other fields take beyond their part comes off the text's,
# and the notes are added after the tool (``shared/response_finish.py``).
_NOTES_CHARS = 2_000
_OTHER_FIELDS_CHARS = 3_000
_README_CHARS = 8_000
# Without this the file would vanish beside absurdly long names.
_MIN_TEXT_CHARS = 1_000


@dataclass(frozen=True)
class Excerpt:
    """Lines of a file, or a chunk whose place in its file is not known."""

    content: str
    scope: Literal["full_file", "excerpt", "chunk"]
    line_start: int | None = None
    line_end: int | None = None
    total_lines: int | None = None
    line_truncated: bool = False
    chunk_cut: bool = False


@dataclass(frozen=True)
class ExampleText:
    """The parts of an answer that have to share its space."""

    file: Excerpt
    matched_lines: tuple[int, int] | None
    readme: str | None
    readme_truncated: bool


def escaped_size(text: str) -> int:
    """The characters that *text* takes in a response, without the quotes."""
    return len(json.dumps(text)) - 2


def text_space(other_fields_chars: int) -> int:
    """What is left for the file and the README together."""
    space = MAX_RESPONSE_CHARS - _NOTES_CHARS - max(_OTHER_FIELDS_CHARS, other_fields_chars)
    return max(_MIN_TEXT_CHARS, space)


def fit_names(names: list[str], *, count: int = 100, chars: int = 8_000) -> list[str]:
    """The first of *names*, at most *count* of them in *chars* characters."""
    kept: list[str] = []
    for name in names[:count]:
        chars -= escaped_size(name) + 4  # quotes, comma and space
        if chars < 0:
            break
        kept.append(name)
    return kept


def fit_text(text: str, chars: int = 500) -> str:
    """*text*, or as much of its start as fits in *chars* characters with a "…" after it."""
    if escaped_size(text) <= chars:
        return text
    return _cut_line(text, chars - escaped_size("…")) + "…"


def fit_example(
    pieces: list[str] | None,
    matched: int,
    chunk: str,
    *,
    line_start: int | None,
    readme: str | None,
    space: int,
) -> ExampleText:
    """The file and the README in *space* characters.

    *pieces* are the file, cut where its chunks begin, and *matched* is the index of the one
    that was asked for. Without *pieces* the answer is *chunk*. The README belongs to the
    first part of a file only, so that it is not sent again with every step.
    """
    if line_start is not None and line_start > 1:
        readme = None
    reserved = min(_README_CHARS, escaped_size(readme), space // 2) if readme else 0
    if pieces is None:
        lines = None
        file = _cut_chunk(chunk, space - reserved)
    else:
        lines = _line_range(pieces, matched)
        start = len("".join(pieces[:matched]))
        file = _cut_file("".join(pieces), start, pieces[matched], line_start, space - reserved)
    readme_truncated = False
    if readme:
        readme, readme_truncated = _cut_readme(readme, space - escaped_size(file.content))
    return ExampleText(file, lines, readme, readme_truncated)


def _split_lines(text: str) -> list[str]:
    """The lines of *text* with their ends. Only ``\\n`` ends one, as in git and editors."""
    *ended, last = text.split("\n")
    lines = [line + "\n" for line in ended]
    return [*lines, last] if last or not lines else lines


def _line_range(pieces: list[str], index: int) -> tuple[int, int]:
    """The first and last line of one piece, counted from 1."""
    first = 1 + sum(piece.count("\n") for piece in pieces[:index])
    return first, first + pieces[index][:-1].count("\n")


def _count_fitting(sizes: list[int], space: int) -> int:
    """How many of *sizes*, from the first on, fit in *space*."""
    for count, size in enumerate(sizes):
        space -= size
        if space < 0:
            return count
    return len(sizes)


def _cut_line(line: str, space: int) -> str:
    """The longest start of *line* that fits."""
    lengths = range(min(len(line), space) + 1)
    return line[: bisect_right(lengths, space, key=lambda n: escaped_size(line[:n])) - 1]


def _cut_file(text: str, start: int, match: str, line_start: int | None, space: int) -> Excerpt:
    """All of *text* if it fits, else what is around *match*, which begins at *start*, or from
    line *line_start* on.

    Without *line_start* the excerpt holds the start of the match, up to its first character
    that ends no line, and as many whole lines after it as fit. Only a first line that alone is
    too long is not whole: the excerpt then begins at the match inside it, or at *line_start*,
    and goes on with the next lines if the rest of that line fits.
    """
    lines = _split_lines(text)
    sizes = [escaped_size(line) for line in lines]
    total = len(lines)
    if line_start is None:
        anchor = text.count("\n", 0, start)
        column = start - (text.rfind("\n", 0, start) + 1)
        blank = len(match) - len(match.lstrip("\n")) if match.strip("\n") else 0
    else:
        anchor, column, blank = min(line_start, total) - 1, 0, 0
    truncated = sizes[anchor] > space
    if truncated:
        lines[anchor] = lines[anchor][column:]
        sizes[anchor] = escaped_size(lines[anchor])
    if blank and sum(sizes[anchor : anchor + blank + 1]) > space:
        # The line ends that the match begins with would leave no room for its text.
        anchor, blank = anchor + blank, 0
        truncated = sizes[anchor] > space
    if sizes[anchor] > space:
        content = _cut_line(lines[anchor], space)
        return Excerpt(content, "excerpt", anchor + 1, anchor + 1, total, line_truncated=True)

    around = line_start is None and not truncated
    first = anchor
    if around:
        # A quarter for what comes before, more if the lines after leave it unused.
        before = max(space // 4, space - sum(sizes[anchor:]))
        before = min(before, space - sum(sizes[anchor : anchor + blank + 1]))
        first -= _count_fitting(sizes[:anchor][::-1], before)
    end = first + _count_fitting(sizes[first:], space)
    if around:  # what was too short for one more line after may do before
        rest = space - sum(sizes[first:end])
        first -= _count_fitting(sizes[:first][::-1], rest)
    whole = first == 0 and end == total and not truncated
    return Excerpt(
        "".join(lines[first:end]),
        "full_file" if whole else "excerpt",
        first + 1,
        end,
        total,
        line_truncated=truncated,
    )


def _cut_chunk(chunk: str, space: int) -> Excerpt:
    """The start of *chunk*: whole lines, and a part of a line that alone is too long.

    The rest cannot be asked for, so such a line is not left out as it is in an excerpt.
    """
    lines = _split_lines(chunk)
    sizes = [escaped_size(line) for line in lines]
    count = _count_fitting(sizes, space)
    if count == len(lines):
        return Excerpt(chunk, "chunk")
    content = "".join(lines[:count])
    truncated = sizes[count] > space
    if truncated:
        content += _cut_line(lines[count], space - sum(sizes[:count]))
    return Excerpt(content, "chunk", line_truncated=truncated, chunk_cut=True)


def _cut_readme(readme: str, space: int) -> tuple[str, bool]:
    lines = _split_lines(readme)
    count = _count_fitting([escaped_size(line) for line in lines], space)
    return "".join(lines[:count]), count < len(lines)
