"""How example code is cut into chunks, and how a file is put together again from them.

A leaf: ingest cuts with :func:`chunk_code`, retrieval rebuilds with :func:`join_chunks`.
The two change together, or files in an index that was built before are not rebuilt.
"""

from __future__ import annotations

import re

# Patterns that mark a logical boundary in Python code.
_BOUNDARY_RE = re.compile(
    r"^(?:def |class |async def |@)",
    re.MULTILINE,
)


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token."""
    return len(text) // 4


def chunk_code(
    source: str,
    *,
    max_tokens: int = 256,
    overlap_tokens: int = 25,
    prefer_boundaries: bool = True,
) -> list[str]:
    """Split source code into chunks respecting function/class boundaries.

    Falls back to line-based splitting when boundary-aware splitting isn't
    feasible.
    """
    if _estimate_tokens(source) <= max_tokens:
        return [source]

    lines = source.splitlines(keepends=True)

    if prefer_boundaries:
        chunks = _chunk_by_boundaries(lines, max_tokens=max_tokens, overlap_tokens=overlap_tokens)
        if chunks:
            return chunks

    # Fallback: simple line-based chunking.
    return _chunk_by_lines(lines, max_tokens=max_tokens, overlap_tokens=overlap_tokens)


def _chunk_by_boundaries(
    lines: list[str],
    *,
    max_tokens: int,
    overlap_tokens: int,
) -> list[str]:
    """Split at function/class boundaries.

    Returns empty list if no boundaries found (caller should fall back).
    """
    boundary_indices: list[int] = []
    for i, line in enumerate(lines):
        if _BOUNDARY_RE.match(line):
            boundary_indices.append(i)

    if not boundary_indices:
        return []

    # Build segments between boundaries.
    segments: list[list[str]] = []
    for idx, start in enumerate(boundary_indices):
        end = boundary_indices[idx + 1] if idx + 1 < len(boundary_indices) else len(lines)
        segments.append(lines[start:end])

    # Prepend any leading lines (imports, module docstring) to first segment.
    if boundary_indices[0] > 0:
        preamble = lines[: boundary_indices[0]]
        segments[0] = preamble + segments[0]

    # Merge small adjacent segments so we don't create tiny chunks.
    merged: list[str] = []
    buf: list[str] = []
    for seg in segments:
        candidate = buf + seg
        if _estimate_tokens("".join(candidate)) > max_tokens and buf:
            merged.append("".join(buf))
            buf = seg[:]
        else:
            buf = candidate
    if buf:
        merged.append("".join(buf))

    # Apply overlap: prepend last N tokens worth of the previous chunk.
    if overlap_tokens > 0 and len(merged) > 1:
        overlap_chars = overlap_tokens * 4
        result: list[str] = [merged[0]]
        for i in range(1, len(merged)):
            prev = merged[i - 1]
            overlap_text = prev[-overlap_chars:] if len(prev) > overlap_chars else prev
            result.append(overlap_text + merged[i])
        return result

    return merged


def _chunk_by_lines(
    lines: list[str],
    *,
    max_tokens: int,
    overlap_tokens: int,
) -> list[str]:
    """Simple line-based chunking with overlap."""
    max_chars = max_tokens * 4
    overlap_chars = overlap_tokens * 4

    chunks: list[str] = []
    buf: list[str] = []
    buf_chars = 0

    for line in lines:
        line_chars = len(line)
        if buf_chars + line_chars > max_chars and buf:
            chunks.append("".join(buf))
            # Keep overlap from end of buffer.
            overlap_buf: list[str] = []
            overlap_count = 0
            for prev_line in reversed(buf):
                if overlap_count + len(prev_line) > overlap_chars:
                    break
                overlap_buf.insert(0, prev_line)
                overlap_count += len(prev_line)
            buf = overlap_buf + [line]
            buf_chars = overlap_count + line_chars
        else:
            buf.append(line)
            buf_chars += line_chars

    if buf:
        chunks.append("".join(buf))

    return chunks


def _overlap_by_boundaries(piece: str, overlap_chars: int) -> str:
    """What :func:`_chunk_by_boundaries` repeats of *piece* in the next chunk."""
    return piece[-overlap_chars:] if overlap_chars > 0 else ""


def _overlap_by_lines(chunk: str, overlap_chars: int) -> str:
    """What :func:`_chunk_by_lines` repeats of *chunk* in the next one: whole last lines."""
    start = len(chunk)
    for line in reversed(chunk.splitlines(keepends=True)):
        if len(chunk) - start + len(line) > overlap_chars:
            break
        start -= len(line)
    return chunk[start:]


def join_chunks(
    chunks: list[str],
    *,
    max_tokens: int,
    overlap_tokens: int,
    prefer_boundaries: bool,
) -> list[str] | None:
    """The pieces of the source that *chunks* were cut from, one for each, without overlap.

    Joined, they are the source. The chunks do not say how they were cut, so the overlap is
    removed in both ways that the chunker adds it. A result counts only if cutting it again
    gives exactly *chunks*. None if no result does, or two different ones do.

    Chunks missing at the start or the end can go unnoticed, because what is left can be a
    whole shorter file. The caller has to know that it has them all.
    """

    def cut_again(text: str) -> list[str]:
        return chunk_code(
            text,
            max_tokens=max_tokens,
            overlap_tokens=overlap_tokens,
            prefer_boundaries=prefer_boundaries,
        )

    if len(chunks) < 2:
        return list(chunks) if chunks and cut_again(chunks[0]) == chunks else None

    overlap_chars = overlap_tokens * 4
    found: list[list[str]] = []
    for at_boundaries in (True, False):
        pieces = [chunks[0]]
        for previous, chunk in zip(chunks, chunks[1:], strict=False):
            overlap = (
                _overlap_by_boundaries(pieces[-1], overlap_chars)
                if at_boundaries
                else _overlap_by_lines(previous, overlap_chars)
            )
            if not chunk.startswith(overlap):
                break
            pieces.append(chunk[len(overlap) :])
        else:
            text = "".join(pieces)
            has_boundary = any(map(_BOUNDARY_RE.match, text.splitlines()))
            if at_boundaries == (prefer_boundaries and has_boundary) and cut_again(text) == chunks:
                found.append(pieces)
    return found[0] if len(found) == 1 else None
