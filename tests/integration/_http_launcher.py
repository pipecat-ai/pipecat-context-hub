"""Run the real CLI with hooks that let a test hold work open and watch it.

Started as a script by ``test_http_transport.py``. The hooks talk through files
in ``HUB_TEST_CONTROL``:

- a search whose query contains ``HOLD-<name>`` writes ``started-<name>`` and
  waits in a worker thread for ``release-<name>``;
- with ``HUB_TEST_HOLD_WARMUP`` set, model loading writes ``warmup-started``
  and waits for ``release-warmup``;
- each index close appends its result to ``closes``;
- ``listening`` appears when uvicorn starts its servers.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Any

from pipecat_context_hub.shared.model_loading import quiet_model_loading

# Before the imports below, as in `serve`.
quiet_model_loading()

import uvicorn  # noqa: E402

from pipecat_context_hub.cli import main  # noqa: E402
from pipecat_context_hub.services.embedding import EmbeddingService  # noqa: E402
from pipecat_context_hub.services.index.reopening import ReopeningIndexStore  # noqa: E402
from pipecat_context_hub.services.retrieval.hybrid import HybridRetriever  # noqa: E402

CONTROL = Path(os.environ["HUB_TEST_CONTROL"])
_HOLD = re.compile(r"HOLD-([A-Za-z0-9]+)")


def _mark(name: str, text: str = "") -> None:
    with (CONTROL / name).open("a", encoding="utf-8") as stream:
        stream.write(text + "\n")


def _wait_for(name: str) -> None:
    # Bounded so that a child the test failed to kill still ends.
    deadline = time.monotonic() + 120
    while not (CONTROL / name).exists() and time.monotonic() < deadline:
        time.sleep(0.02)


def _hold_searches(method_name: str) -> None:
    original = getattr(HybridRetriever, method_name)

    async def held(self: HybridRetriever, args: Any) -> Any:
        match = _HOLD.search(getattr(args, "query", "") or "")
        if match:
            _mark(f"started-{match[1]}")
            await asyncio.to_thread(_wait_for, f"release-{match[1]}")
        return await original(self, args)

    setattr(HybridRetriever, method_name, held)


for _name in ("search_docs", "search_examples", "search_api"):
    _hold_searches(_name)

_embed_query = EmbeddingService.embed_query


def _embed(self: EmbeddingService, text: str) -> Any:
    if text == "warmup":
        _mark("warmup-started")
        if os.environ.get("HUB_TEST_HOLD_WARMUP"):
            _wait_for("release-warmup")
    return _embed_query(self, text)


EmbeddingService.embed_query = _embed  # type: ignore[method-assign, assignment]

_close = ReopeningIndexStore.close


def _recording_close(self: ReopeningIndexStore, wait_secs: float | None = None) -> bool:
    closed = _close(self, wait_secs)
    _mark("closes", str(closed))
    return closed


ReopeningIndexStore.close = _recording_close  # type: ignore[method-assign]

_startup = uvicorn.Server.startup


async def _recording_startup(self: uvicorn.Server, sockets: Any = None) -> None:
    _mark("listening")
    await _startup(self, sockets=sockets)


uvicorn.Server.startup = _recording_startup  # type: ignore[method-assign]

if __name__ == "__main__":
    main()
