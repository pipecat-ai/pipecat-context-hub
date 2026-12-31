"""An example README is stored once, not in the metadata of every chunk of its example.

The two functions here are the one rule for both storages: the key and stored form of a
README, and how it goes back into the metadata of a record.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def split_readme(metadata: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """``(metadata_json, readme_id, stored)`` of a record's *metadata*, which is not changed.

    Only a string that is not empty is moved: anything else stays in ``metadata_json``, and the
    other two are ``None``. The stored form is what ``json.dumps`` writes, which is ASCII and so
    keeps NUL and lone surrogates; its SHA-256 is the key.
    """
    text = metadata.get("readme_content")
    if not isinstance(text, str) or not text:
        return json.dumps(metadata), None, None
    stored = json.dumps(text)
    rest = {key: value for key, value in metadata.items() if key != "readme_content"}
    return json.dumps(rest), hashlib.sha256(stored.encode("ascii")).hexdigest(), stored


def restore_readme(metadata: dict[str, Any], stored: str | None) -> None:
    """Put the *stored* README back into *metadata*.

    A README that *metadata* has itself counts first: an index of an older hub has it there.
    """
    if stored is not None and not metadata.get("readme_content"):
        metadata["readme_content"] = json.loads(stored)
