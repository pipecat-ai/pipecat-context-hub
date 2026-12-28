"""Tests for the choice of the text that the cross-encoder scores."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

import pytest

from pipecat_context_hub.services.retrieval.rerank_window import best_window
from pipecat_context_hub.shared.types import ChunkedRecord

_LONG_NAME = "x" * 400

# Real chunk text from pipecat 8ffe5512, for smoke item 67.
_APPEND_TO_AUDIO_CONTEXT = '''\
# TTSService.append_to_audio_context
Module: pipecat.services.tts_service

Append a frame or word-timestamp entry to an existing audio context queue.

Passing a ``frame`` of ``None`` signals end-of-context (used by remove_audio_context
to mark the queue for deletion). If the context no longer exists but the context_id
matches the active turn, the context is transparently recreated before appending.

Args:
    context_id: The context to append to. ``None`` is accepted as a no-op
        (with a debug log) so callers can pass through values from
        ``get_active_audio_context_id()`` without an explicit guard.
    frame: The frame, word-timestamp entry, or ``None`` (end-of-context sentinel)
        to append.

```python
    async def append_to_audio_context(
        self, context_id: str | None, frame: Frame | WordTimestamp | None
    ):
        """Append a frame or word-timestamp entry to an existing audio context queue.

        Passing a ``frame`` of ``None`` signals end-of-context (used by remove_audio_context
        to mark the queue for deletion). If the context no longer exists but the context_id
        matches the active turn, the context is transparently recreated before appending.

        Args:
            context_id: The context to append to. ``None`` is accepted as a no-op
                (with a debug log) so callers can pass through values from
                ``get_active_audio_context_id()`` without an explicit guard.
            frame: The frame, word-timestamp entry, or ``None`` (end-of-context sentinel)
                to append.
        """
        if not context_id:
            logger.debug(f"{self} unable to append audio to context: no context ID provided")
            return
        # Sometimes the HTTP service can take more than 3 seconds without sending
        # any audio, so the context is recreated while we are in the same turn.
        # An end marker (None) never recreates it.
        if (
            not self.audio_context_available(context_id)
            and context_id == self._turn_context_id
            and frame
        ):
            logger.debug(f"{self} recreating audio context {context_id}")
            await self.create_audio_context(context_id)

        if self.audio_context_available(context_id):
            logger.trace(f"{self} appending audio {frame} to audio context {context_id}")
            await self._audio_context_manager.append(context_id, frame)
        else:
            logger.debug(f"{self} unable to append audio to context {context_id}")
```

## Calls
audio_context_available, create_audio_context
'''


def _chunk(
    content: str,
    content_type: Literal["doc", "code", "readme", "source"] = "readme",
    path: str = "src/bot.py",
    metadata: dict[str, Any] | None = None,
) -> ChunkedRecord:
    return ChunkedRecord(
        chunk_id="c",
        content=content,
        content_type=content_type,
        source_url="https://example.com",
        path=path,
        indexed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        metadata=metadata or {},
    )


def _filler(length: int) -> str:
    return ("- " * length)[:length]


def _with_word(length: int, offset: int, word: str = "zebra") -> str:
    text = _filler(length)
    return text[:offset] + word + text[offset + len(word) :]


@pytest.mark.parametrize("length", [0, 1, 999, 1000])
def test_short_chunk_is_sent_unchanged(length: int) -> None:
    content = _filler(length)
    assert best_window(_chunk(content, "code"), "zebra dash") == content


@pytest.mark.parametrize("query", ["zebra", "", "a b", "音声の遅延", "!?"])
def test_no_better_window_sends_the_start(query: str) -> None:
    content = _filler(5000)
    assert best_window(_chunk(content, "code"), query) == content[:1000]


def test_tie_goes_to_the_start() -> None:
    content = "zebra" + _filler(2000) + "zebra" + _filler(2000)
    assert best_window(_chunk(content, "code"), "zebra") == content[:1000]


def test_tie_between_later_windows_goes_to_the_earlier() -> None:
    content = _filler(2000) + "zebra ONE" + _filler(2000) + "zebra TWO" + _filler(500)
    text = best_window(_chunk(content), "zebra")
    assert "ONE" in text and "TWO" not in text


def test_distinct_words_beat_repeats() -> None:
    content = "zebra " * 100 + _filler(2000) + "zebra giraffe" + _filler(500)
    assert "giraffe" in best_window(_chunk(content), "Zebra GIRAFFE")


@pytest.mark.parametrize("prefix_path", [None, _LONG_NAME])
@pytest.mark.parametrize("length", [1000, 1001, 1800, 1801, 3000])
def test_every_offset_is_reachable(length: int, prefix_path: str | None) -> None:
    """A gap between windows would hide a match from the reranker."""
    for offset in range(length - len("zebra") + 1):
        content = _with_word(length, offset)
        if prefix_path is None:
            chunk = _chunk(content)
        else:
            chunk = _chunk(content, "code", path=prefix_path)
        text = best_window(chunk, "zebra")
        assert "zebra" in text, offset
        assert len(text) <= 1000, offset


@pytest.mark.parametrize(
    ("content_type", "metadata", "expected"),
    [
        (
            "source",
            {"module_path": "pipecat.a", "class_name": "B", "method_name": "run"},
            "# pipecat.a.B.run\n",
        ),
        (
            "source",
            {"module_path": "pipecat.a", "class_name": "", "method_name": "f"},
            "# pipecat.a.f\n",
        ),
        ("source", {"module_path": None, "class_name": 3}, ""),
        ("code", {}, "# src/bot.py\n"),
        ("doc", {"title": "Turns", "section": "Usage"}, "# Turns - Usage\n"),
        ("doc", {"title": None, "section": "Usage"}, "# Usage\n"),
        ("doc", {}, ""),
        ("readme", {"title": "Turns"}, ""),
    ],
)
def test_prefix_names_the_chunk(
    content_type: Literal["doc", "code", "readme", "source"],
    metadata: dict[str, Any],
    expected: str,
) -> None:
    content = _with_word(3000, 1900)
    text = best_window(_chunk(content, content_type, metadata=metadata), "zebra")
    assert text == expected + content[1600 : 1600 + 1000 - len(expected)]


def test_prefix_is_capped() -> None:
    text = best_window(_chunk(_with_word(3000, 1900), "code", path=_LONG_NAME), "zebra")
    assert text.index("\n") + 1 == 160
    assert len(text) == 1000


def test_prefix_words_do_not_win_a_window() -> None:
    content = _filler(3000)
    chunk = _chunk(content, "code", path="src/zebra.py")
    assert best_window(chunk, "zebra") == content[:1000]


def test_very_long_line() -> None:
    assert "zebra" in best_window(_chunk("y" * 90_000 + " zebra", "code"), "zebra")


def test_frozen_live_failure_smoke_item_67() -> None:
    """This method was missing from the top 10 for a comment in its own body."""
    query = "Sometimes the HTTP service can take more than 3 seconds without sending"
    metadata = {
        "module_path": "pipecat.services.tts_service",
        "class_name": "TTSService",
        "method_name": "append_to_audio_context",
    }
    chunk = _chunk(_APPEND_TO_AUDIO_CONTEXT, "source", metadata=metadata)
    assert query not in chunk.content[:1000]
    text = best_window(chunk, query)
    assert query in text
    assert text.startswith("# pipecat.services.tts_service.TTSService.append_to_audio_context\n")
