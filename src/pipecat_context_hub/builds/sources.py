"""What a hosted hub is built from: ``data/hosted_sources.toml``.

Only this file decides it. ``PIPECAT_HUB_*`` settings do not, so that the private repos of
whoever runs a build cannot get into a public index.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from importlib.resources import files
from typing import Any

from pipecat_context_hub.services.ingest.pipecat_versions import _FRAMEWORK_REPO
from pipecat_context_hub.shared.repo_slug import is_valid_repo_slug

#: The tools that a check search can use.
SEARCH_TOOLS = ("docs", "api", "examples")


@dataclass(frozen=True)
class CheckSearch:
    """A search that must find something in every build."""

    tool: str
    query: str
    #: A part of the page's path, the symbol or the file that one of the results must have.
    finds: str


@dataclass(frozen=True)
class HostedSources:
    docs_repo: str
    docs_path: str
    docs_branch: str
    docs_head_branch: str
    #: Before this day the branch of the live docs did not say what was live.
    docs_reliable_since: datetime
    repos: tuple[str, ...]
    #: Repos of which few or no records are expected.
    may_be_empty: frozenset[str]
    searches: tuple[CheckSearch, ...]


def load_hosted_sources() -> HostedSources:
    text = files("pipecat_context_hub").joinpath("data/hosted_sources.toml").read_text("utf-8")
    return parse_hosted_sources(text)


def parse_hosted_sources(text: str) -> HostedSources:
    """Raises ``ValueError`` or ``KeyError`` for a file that is not as it should be."""
    data: dict[str, Any] = tomllib.loads(text)
    docs, repos = data["docs"], data["repos"]
    since = docs["reliable_since"]
    if not isinstance(since, date):
        raise ValueError("docs.reliable_since is not a date")
    for slug in (docs["repo"], *repos):
        if not is_valid_repo_slug(slug):
            raise ValueError(f"{slug!r} is not a repo")
    if _FRAMEWORK_REPO not in repos:
        raise ValueError(f"{_FRAMEWORK_REPO} is missing")
    searches = tuple(CheckSearch(**search) for search in data["searches"])
    if unknown := {search.tool for search in searches} - set(SEARCH_TOOLS):
        raise ValueError(f"no such search tool: {unknown}")
    return HostedSources(
        docs_repo=docs["repo"],
        docs_path=docs["path"],
        docs_branch=docs["branch"],
        docs_head_branch=docs["head_branch"],
        docs_reliable_since=datetime.fromisoformat(f"{since.isoformat()}T00:00:00+00:00"),
        repos=tuple(repos),
        may_be_empty=frozenset(slug for slug, repo in repos.items() if repo.get("may_be_empty")),
        searches=searches,
    )
