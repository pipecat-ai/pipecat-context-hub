"""Dependency-free definitions shared by the config model, the env loader and their consumers.

A leaf module (standard library only, imports nothing from this package), so
``shared/config.py`` (the model) and ``shared/env_loading.py`` (the loader) can
both import it without either importing the other, and the catalog renderer
can name the key without loading the env loader.
"""

from __future__ import annotations

__all__ = [
    "DATABASE_URL_ENV",
    "EXTRA_REPOS_ENV",
    "INDEX_VERSION_ENV",
    "TAINTED_REFS_ENV",
    "TAINTED_REPOS_ENV",
    "split_csv",
]

# Postgres address; when set, the index lives there instead of in the data dir.
DATABASE_URL_ENV = "PIPECAT_HUB_DATABASE_URL"
# Which index of that database to read: a version, or the one that `refresh` writes.
INDEX_VERSION_ENV = "PIPECAT_HUB_INDEX_VERSION"
# The single definitions of the list-valued key literals.
EXTRA_REPOS_ENV = "PIPECAT_HUB_EXTRA_REPOS"
# Repos skipped entirely by local policy (comma-separated `owner/repo`).
TAINTED_REPOS_ENV = "PIPECAT_HUB_TAINTED_REPOS"
# Specific upstream refs skipped (`org/repo@ref,org/repo@other-ref`).
TAINTED_REFS_ENV = "PIPECAT_HUB_TAINTED_REFS"


def split_csv(raw: str) -> list[str]:
    """Split a comma-separated value into trimmed non-empty entries.

    The one CSV rule for every list-valued ``PIPECAT_HUB_*`` setting
    (``shared/config.py`` reads ``os.environ`` through it; the loader's
    ``config_list_value`` applies it to a ``config.toml`` value, and its
    shadowed-taint warning to the winning layer's value).
    """
    return [part.strip() for part in raw.split(",") if part.strip()]
