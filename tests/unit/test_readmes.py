"""Example READMEs in the SQLite index."""

from __future__ import annotations

import asyncio
from pathlib import Path

from pipecat_context_hub.services.index.store import IndexStore
from pipecat_context_hub.shared.config import StorageConfig
from tests.unit._readme_cases import README_CASE_RECORDS, assert_frozen_answers


def test_get_example_answers_as_frozen(tmp_path: Path) -> None:
    store = IndexStore(StorageConfig(data_dir=tmp_path), create=True)
    try:
        asyncio.run(store.upsert(README_CASE_RECORDS))
        assert_frozen_answers(store)
    finally:
        store.close()
