"""What ``get_example`` returns of a file: all of it, or the lines that fit.

Works on text only; reading the index is up to the caller. Sizes are counted as
``json.dumps`` writes text by default, because the staleness footer encodes a finished
response again that way, and then a character that is not ASCII takes six or twelve.

Who gets how much of an answer, first to last (``fit_example``):

1. The fields that are never cut, such as the path. Only if they leave less than one character
   is the answer longer than ``MAX_RESPONSE_CHARS``.
2. ``_MIN_FILE_CHARS`` for the file.
3. ``_README_CHARS`` for the README.
4. ``_NAMES_CHARS`` for each list of names.
5. The file gets the rest, and the README what the file leaves.

Nothing is kept for a part that cannot use it: steps 2 and 3 keep the size of the lines that
would be shown in that space.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

# Claude Code moves a longer result to a file.
MAX_RESPONSE_CHARS = 50_000
# For the notes that are added after the tool (``shared/response_finish.py``), and for the line
# numbers, which are not known when the other fields are counted.
_NOTES_CHARS = 2_000
# The most that the file and the README get together.
_TEXT_CHARS = 45_000
_MIN_FILE_CHARS = 5_000
_README_CHARS = 8_000
_NAMES_CHARS = 8_000
# The most that one character takes. With less the content could be empty.
_ONE_CHAR = 12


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
    names: list[list[str]]


def escaped_size(text: str) -> int:
    """The characters that *text* takes in a response, without the quotes."""
    return len(json.dumps(text)) - 2


def text_space(other_fields_chars: int) -> int:
    """What the fields that are never cut leave for the others. Can be below 0."""
    return MAX_RESPONSE_CHARS - _NOTES_CHARS - other_fields_chars


def fit_names(names: list[str], *, count: int = 100, chars: int = _NAMES_CHARS) -> list[str]:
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
    names: Sequence[list[str]] = (),
) -> ExampleText:
    """The file, the README and the lists of *names* in *space* characters, shared out as the
    module says.

    *pieces* are the file, cut where its chunks begin, and *matched* is the index of the one
    that was asked for. Without *pieces* the answer is *chunk*. The README belongs to the
    first part of a file only, so that it is not sent again with every step.
    """
    if line_start is not None and line_start > 1:
        readme = None
    text = chunk if pieces is None else "".join(pieces)

    def cut(chars: int) -> Excerpt:
        chars = max(_ONE_CHAR, chars)
        if pieces is None:
            return _cut_chunk(text, chars)
        start = len("".join(pieces[:matched]))
        return _cut_file(text, start, pieces[matched], line_start, chars)

    least = cut(min(_MIN_FILE_CHARS, space))
    file_min = escaped_size(least.content)
    reserved = 0
    if readme:
        reserved = escaped_size(_cut_readme(readme, min(_README_CHARS, space - file_min))[0])
    kept = []
    for some in names:
        fitting = fit_names(some, chars=min(_NAMES_CHARS, space - file_min - reserved))
        space -= len(json.dumps(fitting)) - 2
        kept.append(fitting)
    space = min(space, _TEXT_CHARS)
    file = cut(space - reserved)
    if escaped_size(file.content) < file_min:  # other lines around the match, which fit worse
        file = least
    lines = None if pieces is None else _line_range(pieces, matched)
    readme_truncated = False
    if readme:
        readme, readme_truncated = _cut_readme(readme, space - escaped_size(file.content))
    return ExampleText(file, lines, readme, readme_truncated, kept)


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
    part = ""
    if sizes[count] > space:
        part = _cut_line(lines[count], space - sum(sizes[:count]))
    content = "".join(lines[:count]) + part
    return Excerpt(content, "chunk", line_truncated=bool(part), chunk_cut=True)


def _cut_readme(readme: str, space: int) -> tuple[str, bool]:
    lines = _split_lines(readme)
    count = _count_fitting([escaped_size(line) for line in lines], space)
    return "".join(lines[:count]), count < len(lines)
