"""An example README is stored once, not in the metadata of every chunk of its example.

This module is the one rule for both storages: the key and stored form of a README, and how it
goes back into the metadata of a record.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from typing import Any


def _readme(metadata: dict[str, Any]) -> str | None:
    """The README that is moved out of *metadata*: only a string that is not empty."""
    text = metadata.get("readme_content")
    return text if isinstance(text, str) and text else None


def _stored(text: str) -> tuple[str, str]:
    """``(readme_id, stored)`` of the README *text*.

    The stored form is what ``json.dumps`` writes, which is ASCII and so keeps NUL and lone
    surrogates; its SHA-256 is the key.
    """
    stored = json.dumps(text)
    return hashlib.sha256(stored.encode("ascii")).hexdigest(), stored


def split_readme(metadata: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """``(metadata_json, readme_id, stored)`` of a record's *metadata*, which is not changed.

    Without a README to move, the other two are ``None``: anything else under its name stays in
    ``metadata_json``.
    """
    text = _readme(metadata)
    if text is None:
        return json.dumps(metadata), None, None
    rest = {key: value for key, value in metadata.items() if key != "readme_content"}
    return json.dumps(rest), *_stored(text)


def different_readmes(metadata: Iterable[dict[str, Any]]) -> Iterator[tuple[str, str]]:
    """``(readme_id, stored)`` of each README in *metadata*, made when it is asked for.

    A text that comes again is skipped without making its stored form. Only the texts are kept,
    which the caller holds anyway.
    """
    seen: set[str] = set()
    for one in metadata:
        text = _readme(one)
        if text is not None and text not in seen:
            seen.add(text)
            yield _stored(text)


def restore_readme(metadata: dict[str, Any], stored: str | None) -> None:
    """Put the *stored* README back into *metadata*.

    A README that *metadata* has itself counts first: an index of an older hub has it there.
    """
    if stored is not None and not metadata.get("readme_content"):
        metadata["readme_content"] = json.loads(stored)
