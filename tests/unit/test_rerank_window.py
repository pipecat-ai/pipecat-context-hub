"""Tests for the choice of the text that the cross-encoder scores."""

from __future__ import annotations

import json
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import pytest

from pipecat_context_hub.services.index.fts import FTSIndex
from pipecat_context_hub.services.index.vector import (
    _metadata_to_record_fields,
    _record_to_metadata,
)
from pipecat_context_hub.services.retrieval.rerank_window import best_window
from pipecat_context_hub.shared.types import ChunkedRecord, IndexQuery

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


@pytest.mark.parametrize("query", ["zebra", "", "a b", "音声の遅延", "!?", "\u212a\u212a\u212a"])
def test_no_better_window_sends_the_start(query: str) -> None:
    content = _with_word(5000, 3000, "kkk 音声の遅延 a b !?")
    assert best_window(_chunk(content, "code"), query) == content[:1000]


def test_tie_goes_to_the_start() -> None:
    content = "zebra" + _filler(2000) + "zebra" + _filler(2000)
    assert best_window(_chunk(content, "code"), "zebra") == content[:1000]


def test_tie_between_later_windows_goes_to_the_earlier() -> None:
    content = _filler(2000) + "zebra ONE" + _filler(2000) + "zebra TWO" + _filler(500)
    text = best_window(_chunk(content), "zebra")
    assert "ONE" in text and "TWO" not in text


def test_tie_on_different_words_goes_to_the_earliest() -> None:
    """No window has both words, so every window is compared."""
    start = "zebra" + _filler(3000) + "giraffe" + _filler(500)
    assert best_window(_chunk(start), "zebra giraffe") == start[:1000]
    later = _filler(1500) + "zebra" + _filler(3000) + "giraffe" + _filler(500)
    assert "zebra" in best_window(_chunk(later), "zebra giraffe")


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
        ("source", {"module_path": None, "class_name": 3}, "# 3\n"),
        ("source", {}, ""),
        ("code", {}, "# src/bot.py\n"),
        ("doc", {"title": "Turns", "section": "Usage"}, "# src/bot.py\n"),
        ("doc", {}, "# src/bot.py\n"),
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


@pytest.mark.parametrize("content_type", ["doc", "code", "source"])
@pytest.mark.parametrize("class_name", ["B", "", " ", None, 3, 0, 0.0, True, False, [], {}, ["B"]])
def test_window_is_the_same_from_either_index(
    content_type: Literal["doc", "code", "source"], class_name: Any, tmp_path: Path
) -> None:
    """The two indexes return different metadata for the same chunk."""
    metadata = {
        "title": "Turns",
        "section": "Usage",
        "module_path": "pipecat.a",
        "class_name": class_name,
        "method_name": "run",
    }
    chunk = _chunk(_with_word(3000, 1900), content_type, metadata=metadata)
    vector = _metadata_to_record_fields("c", chunk.content, _record_to_metadata(chunk))
    fts = FTSIndex(tmp_path / "metadata.db", create=True)
    try:
        fts.upsert([chunk])
        [hit] = fts.search(IndexQuery(query_text="zebra"))
    finally:
        fts.close()
    assert best_window(vector, "zebra") == best_window(hit.chunk, "zebra")
    assert "zebra" in best_window(vector, "zebra")


def test_prefix_is_capped() -> None:
    text = best_window(_chunk(_with_word(3000, 1900), "code", path=_LONG_NAME), "zebra")
    assert text.index("\n") + 1 == 160
    assert len(text) == 1000


def test_prefix_is_one_line() -> None:
    text = best_window(_chunk(_with_word(3000, 1900), "code", path="src/a\n b.py"), "zebra")
    assert text.startswith("# src/a b.py\n-")


def test_prefix_words_do_not_win_a_window() -> None:
    content = _filler(3000)
    chunk = _chunk(content, "code", path="src/zebra.py")
    assert best_window(chunk, "zebra") == content[:1000]


@pytest.mark.parametrize("query", ["TTSService reconnect", "reconnect in pipecat.a TTSService.run"])
def test_label_words_do_not_keep_the_start(query: str) -> None:
    """The later window names the class in its label, so it has every query word."""
    metadata = {"module_path": "pipecat.a", "class_name": "TTSService", "method_name": "run"}
    content = "# TTSService.run\nModule: pipecat.a\n" + _filler(3000)
    content = content[:1900] + "reconnect" + content[1909:]
    text = best_window(_chunk(content, "source", metadata=metadata), query)
    assert text.startswith("# pipecat.a.TTSService.run\n")
    assert {"ttsservice", "reconnect"} <= _whole_words(text)


@pytest.mark.parametrize("content_type", ["code", "doc"])
def test_label_word_that_the_start_lacks_still_counts(content_type: Literal["code", "doc"]) -> None:
    """The start does not have the words of the path, so a later match must be sent."""
    content = _with_word(3000, 1900, "daily transport")
    chunk = _chunk(content, content_type, path="daily-transport/bot.py")
    for query in ("daily", "daily transport"):
        assert "daily transport" in best_window(chunk, query)


def test_label_word_does_not_hide_another_late_word() -> None:
    content = _with_word(4000, 1100, "daily")
    content = content[:3000] + "token" + content[3005:]
    text = best_window(_chunk(content, "code", path="daily/bot.py"), "daily token")
    assert {"daily", "token"} <= _whole_words(text)


def test_later_tie_goes_to_more_words_below_the_label() -> None:
    content = _with_word(4000, 1100, "daily")
    content = content[:3000] + "daily transport" + content[3015:]
    text = best_window(_chunk(content, "code", path="daily-transport/bot.py"), "daily transport")
    assert "daily transport" in text


@pytest.mark.parametrize(
    "query", ["how does TTSService run and what does it use", "what are the other ones for", "and"]
)
def test_common_words_do_not_move_the_window(query: str) -> None:
    """The label repeats the names in the query, so "and" alone used to win."""
    metadata = {"module_path": "pipecat.a", "class_name": "TTSService", "method_name": "run"}
    content = "# TTSService.run\nModule: pipecat.a\n" + _filler(3000)
    content = content[:1900] + "how and what does the other" + content[1927:]
    assert best_window(_chunk(content, "source", metadata=metadata), query) == content[:1000]


def test_common_words_do_not_outweigh_the_word_that_matters() -> None:
    query = "what does the zebra use and when"
    content = _with_word(4000, 100, "what does the")
    content = content[:1100] + "the use and when" + content[1116:]
    content = content[:3000] + "zebra" + content[3005:]
    assert "zebra" in best_window(_chunk(content), query)


def _whole_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text.lower()))


@pytest.mark.parametrize(("part", "word"), [("zebra", "zebras"), ("zebra", "azebra")])
def test_part_of_a_word_never_counts(part: str, word: str) -> None:
    """A word that a window edge cuts must not look like a shorter word."""
    for offset in range(3000 - len(word)):
        content = _with_word(3000, offset, word)
        assert best_window(_chunk(content), part) == content[:1000], offset


@pytest.mark.parametrize(
    ("query", "part"),
    [
        ("d\u00e9but", "but"),
        ("de\u0301but", "but"),
        ("param\u00e8tre", "param"),
        ("chuy\u1ec3n", "chuy"),
    ],
)
def test_part_of_an_accented_word_never_counts(query: str, part: str) -> None:
    content = _with_word(3000, 1900, part)
    assert best_window(_chunk(content), query) == content[:1000]
    content = _with_word(3000, 1900, query)
    assert best_window(_chunk(content), part) == content[:1000]


@pytest.mark.parametrize(
    "query", ["TTS\u306e\u9045\u5ef6", "TTS\ub97c", "TTS\u00d72", "le d\u00e9but du TTS"]
)
def test_word_beside_other_letters_counts(query: str) -> None:
    content = _with_word(3000, 1900, "TTS")
    assert best_window(_chunk(content), query) == content[1600:2600]


def test_part_of_a_word_does_not_hide_the_word() -> None:
    content = _with_word(3000, 995, "zebras")
    content = content[:1901] + "zebra" + content[1906:]
    assert best_window(_chunk(content), "zebra") == content[1600:2600]


@pytest.mark.parametrize("path", ["", _LONG_NAME])
@pytest.mark.parametrize("length", [3, 41, 54, 300, 799, 800])
def test_every_word_is_whole_in_some_window(length: int, path: str) -> None:
    word = "z" * length
    for offset in range(0, 3400 - length, 1 if length < 60 else 7):
        text = best_window(_chunk(_with_word(3400, offset, word), "code", path=path), word)
        assert word in _whole_words(text), offset
        assert len(text) <= 1000, offset


def test_window_from_a_crossing_word_does_not_replace_a_better_one() -> None:
    content = _filler(3000)
    for offset, word in ((785, "audioContextManager"), (820, "watchdog"), (1625, "enable")):
        content = content[:offset] + word + content[offset + len(word) :]
    content = content[:1632] + "engine" + content[1638:]
    chunk = _chunk(content, "code", path=_LONG_NAME)
    text = best_window(chunk, "audioContextManager watchdog enable engine")
    assert {"watchdog", "enable", "engine"} <= _whole_words(text)


def test_tie_at_an_edge_goes_to_the_crossing_word() -> None:
    word = "z" * 60
    content = _filler(3000)
    content = content[:1590] + word + content[1650:2430] + "giraffe" + content[2437:]
    text = best_window(_chunk(content, "code", path=_LONG_NAME), f"{word} giraffe")
    assert _whole_words(text) & {word, "giraffe"} == {word}


def test_no_fixed_window_beats_the_choice() -> None:
    rng = random.Random(3)
    vocabulary = ["zebra", "giraffe", "watchdog", "q" * 60, "z" * 300, "zebras", "other"]
    query = "zebra giraffe watchdog " + "q" * 60 + " " + "z" * 300
    wanted = _whole_words(query)
    for _ in range(2000):
        content = ""
        while len(content) < 4000:
            content += rng.choice(vocabulary) + "-" * rng.randint(1, 500)
        path = rng.choice(["", "src/bot.py", "zebra/giraffe.py", _LONG_NAME])
        prefix = f"# {path}"[:159] + "\n" if path else ""
        text = best_window(_chunk(content, "code", path=path), query)
        spans = [(m.start(), m.end(), m.group()) for m in re.finditer(r"[a-z]{3,}", content)]

        # Counted in the whole chunk: a cut "zebras" in the window looks like "zebra".
        def matches(start: int, end: int) -> set[str]:
            return wanted & {word for low, high, word in spans if start <= low and high <= end}

        label = wanted & _whole_words(prefix)
        at_start = matches(0, 1000)
        if text == content[:1000]:
            chosen = len(at_start)
        else:
            at = content.index(text.removeprefix(prefix))
            here = matches(at, at + 1000 - len(prefix))
            assert here - at_start
            chosen = len(here | label)
            assert chosen > len(at_start)
        for start in range(800, len(content), 800):
            here = matches(start, start + 1000 - len(prefix))
            assert chosen >= len(here | label) or here <= at_start, start


@pytest.mark.parametrize("length", [801, 1000, 5000])
def test_word_too_long_for_the_guarantee_still_ends(length: int) -> None:
    word = "z" * length
    assert len(best_window(_chunk(_with_word(9000, 1500, word), "code"), word)) <= 1000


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


def _frozen_chunk(name: str, query: str) -> ChunkedRecord:
    """The real chunk that a live query of a smoke item has to find."""
    path = Path(__file__).parent.parent / "fixtures" / "rerank_window" / name
    real = json.loads(path.read_text(encoding="utf-8"))[query]
    return _chunk(
        real["content"], real["content_type"], path=real["path"], metadata=real["metadata"]
    )


@pytest.mark.parametrize(
    ("query", "late"),
    [
        # The start also has the word of the label, so it tied with the later window.
        ("TTSService pending", {"pending"}),
        ("worker falling", {"falling"}),
        # Both words are in the path, but the start has neither.
        ("transcription translation", {"transcription", "translation"}),
    ],
)
def test_frozen_live_queries_smoke_item_68(query: str, late: set[str]) -> None:
    """Each target left the results when the label's words were counted wrongly."""
    chunk = _frozen_chunk("smoke_item_68.json", query)
    assert not late & _whole_words(chunk.content[:1000])
    label, _, body = best_window(chunk, query).partition("\n")
    assert set(query.lower().split()) - late <= _whole_words(label)
    assert late <= _whole_words(body)


@pytest.mark.parametrize(
    "query",
    [
        "how does KrispVivaFilter filter work and what does it call",
        "how does MiniMaxHttpTTSService run tts work and what does it call",
    ],
)
def test_frozen_live_queries_smoke_item_69(query: str) -> None:
    """Each target fell from first place when "how" or "and" chose a later window."""
    chunk = _frozen_chunk("smoke_item_69.json", query)
    assert {"how", "and"} & _whole_words(chunk.content[1000:])
    assert best_window(chunk, query) == chunk.content[:1000]
