"""Which catalog repos are indexed, and which catalog groups are not.

One predicate, :func:`groups_not_indexed`, decides "this group is not indexed"
for both the corpus hint and ``get_hub_status``. "Indexed" means a repo has at
least one record. Slugs are casefolded on both sides of every comparison:
GitHub slugs are case-insensitive while index keys are the configured slug
verbatim.

``shared/`` imports nothing from ``services/`` at runtime; the index store is
passed in and typed against a narrow protocol exposing only ``get_counts_by_repo``.

:func:`corpus_hint` / :func:`attach_corpus_hint` are the corpus hint itself: a
vendor question whose catalog repos are not indexed carries one compact,
deterministic ``corpus_hint`` object. No network, no embeddings, and no
dependence on result confidence (a 0.95 answer can still be a miss).
``shared/response_finish.py`` runs it as part of the one post-handler step
both front doors call.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Set
from typing import Any, Protocol

from pipecat_context_hub.shared.exclusion_folds import taint_matcher
from pipecat_context_hub.shared.index_metadata import ServedVersion
from pipecat_context_hub.shared.interfaces import DOCS_COUNT_KEY, IndexUnavailableError
from pipecat_context_hub.shared.repo_catalog import (
    Catalog,
    CatalogGroup,
    actionable_members,
    load_catalog,
)
from pipecat_context_hub.shared.repo_slug import slug_key
from pipecat_context_hub.shared.support_links import RETRIEVAL_QUALITY_ISSUE_URL

logger = logging.getLogger(__name__)


class _CountsSource(Protocol):
    """The one capability :func:`indexed_repos` needs from a serving index."""

    def get_counts_by_repo(self) -> dict[str, int]: ...


class _HintSource(_CountsSource, Protocol):
    def served_version(self) -> ServedVersion | None: ...


def indexed_repos(index_store: _CountsSource) -> frozenset[str] | None:
    """Casefolded slugs of repos with at least one record, or ``None``.

    ``None`` means the count was unreadable (missing method, any raise, or a
    non-``Mapping`` result such as a ``MagicMock``). It is never an empty set
    for that case: an empty set would make every catalog group look unindexed.
    """
    try:
        counts = index_store.get_counts_by_repo()
    except IndexUnavailableError:
        # A refresh started or a reopen is pending: an expected race, not a failure.
        logger.debug("Per-repo record counts unavailable: index unavailable", exc_info=True)
        return None
    except Exception as exc:  # noqa: BLE001 - any failure means "unreadable"
        logger.warning("Per-repo record counts unreadable (%s: %s)", type(exc).__name__, exc)
        return None
    if not isinstance(counts, Mapping):
        logger.warning(
            "Per-repo record counts unreadable (got %s, expected a mapping)",
            type(counts).__name__,
        )
        return None
    return frozenset(
        slug_key(str(slug))
        for slug, count in counts.items()
        if slug_key(str(slug)) != DOCS_COUNT_KEY and isinstance(count, int) and count > 0
    )


def configured_no_records(
    configured: Iterable[str],
    indexed: Set[str] | None,
    *,
    tainted: Set[str] = frozenset(),
) -> list[str]:
    """Untainted configured slugs (original case) with no indexed records; ``[]`` if unreadable.

    ``tainted`` is folded here, so callers may pass raw slugs.
    """
    if indexed is None:
        return []
    is_tainted = taint_matcher(tainted)
    return sorted(
        slug for slug in configured if slug_key(slug) not in indexed and not is_tainted(slug)
    )


def _fold(slugs: Iterable[str]) -> frozenset[str]:
    return frozenset(slug_key(s) for s in slugs)


def missing_repos(
    group: CatalogGroup, indexed: Set[str], *, tainted: Set[str] = frozenset()
) -> list[str]:
    """Actionable catalog slugs of ``group`` that have no indexed records.

    "Actionable" is ``repo_catalog.actionable_members`` (parseable, untainted),
    the set ``repos add --group`` acts on. ``tainted`` is matched by
    ``exclusion_folds.taint_matcher`` (the one taint rule), so callers may pass
    raw slugs.
    """
    return [
        r.slug
        for r in actionable_members(group, taint_matcher(tainted))
        if slug_key(r.slug) not in indexed
    ]


def groups_not_indexed(
    catalog: Catalog | None,
    indexed: Set[str] | None,
    *,
    tainted: Set[str] = frozenset(),
) -> list[str]:
    """Names of catalog groups with at least one parseable, untainted repo not indexed.

    Catalog order. A group whose repos are all ``parseable = false`` or tainted
    never fires. ``[]`` when there is no catalog or the count was unreadable.
    """
    if catalog is None or indexed is None:
        return []
    return [g.name for g in catalog.groups if missing_repos(g, indexed, tainted=tainted)]


# Which tool arguments carry the user's topic text, per tool. A path-only
# ``get_code_snippet`` lookup never hints. Pinned to the four search tools by a
# drift-guard test; deliberately not derived from the input models.
_HINT_TEXT_ARGS: dict[str, tuple[str, ...]] = {
    "search_docs": ("query",),
    "search_examples": ("query",),
    "search_api": ("query", "class_name", "module"),
    "get_code_snippet": ("symbol", "intent", "class_name", "module"),
}

_ADD_COMMAND = "pipecat-context-hub repos add --config-only --group {group}"
_REFRESH_COMMAND = "pipecat-context-hub refresh"


def _query_text(tool: str, args: Mapping[str, Any]) -> str | None:
    keys = _HINT_TEXT_ARGS.get(tool)
    if keys is None:
        return None
    parts = [v for k in keys if isinstance(v := args.get(k), str) and v.strip()]
    # A newline, not a space: a multi-word alias ("nova sonic") must not span two arguments.
    return "\n".join(parts) if parts else None


# A lower-case letter or digit followed by an upper-case one ("TavusVideo"), and an
# acronym followed by a capitalised word ("AWSBedrock").
_CAMEL_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_UNDERSCORES = re.compile(r"_+")


def _identifier_words(text: str) -> str:
    """``text`` with CamelCase runs and underscore runs split into space-separated words.

    A run of underscores is one separator, so ``nova__sonic`` still reads "nova sonic".
    """
    return _CAMEL_BREAK.sub(" ", _UNDERSCORES.sub(" ", text))


def _matchable(text: str) -> tuple[str, str]:
    """The two casefolded forms an alias is matched against: the text as typed, and split.

    The original is kept so the identifier split can only add matches: "iOS app" splits
    to "i OS app", which has no "ios" word.
    """
    # One ``.casefold`` call site: test_slug_identity_has_one_owner counts them in this file.
    original, split = (form.casefold() for form in (text, _identifier_words(text)))
    return original, split


def _alias_matches(alias: str, forms: tuple[str, ...]) -> bool:
    pattern = re.compile(rf"(?<!\w){re.escape(alias.casefold())}(?!\w)")
    return any(pattern.search(form) for form in forms)


def corpus_hint(
    index_store: _HintSource,
    *,
    tool: str,
    args: Mapping[str, Any],
    configured_repos: Set[str],
    tainted_repos: Set[str],
) -> dict[str, Any] | None:
    """The ``corpus_hint`` object for one search call, or ``None`` when none applies.

    Fires when a catalog group alias appears in the tool's query text (word
    boundary, case-insensitive, over the whole text including every ``+`` / ``&``
    concept; CamelCase and snake_case identifiers also match word by word, so
    ``TavusVideoService`` and ``aws_bedrock`` hint, ``LawsOfRobotics`` does not)
    and that group has a parseable, untainted repo with no indexed
    records. ``None`` (no key at all) for non-search tools, no alias match, no
    catalog, or an unreadable count. Never raises.

    ``repos_not_indexed`` lists missing repos that are not configured;
    ``repos_configured_no_records`` lists missing repos that are configured (a
    failed clone), so the two never overlap. Both spell slugs as the catalog
    does (unlike ``get_hub_status``'s casefolded ``indexed_repos``).
    ``add_command`` covers only groups with a repo that is neither configured
    nor tainted. An index of a version gets no command.
    """
    try:
        text = _query_text(tool, args)
        if text is None:
            return None
        catalog = load_catalog()
        if catalog is None:
            return None
        forms = _matchable(text)
        matched = [g for g in catalog.groups if any(_alias_matches(a, forms) for a in g.aliases)]
        if not matched:
            return None
        indexed = indexed_repos(index_store)
        if indexed is None:
            return None
        # What a version holds does not depend on this machine's settings, so neither
        # command below would add to it.
        versioned = index_store.served_version() is not None
        # Tainted repos never reach ``missing`` (``missing_repos`` drops them),
        # so ``configured`` needs no tainted subtraction of its own.
        configured = frozenset[str]() if versioned else _fold(configured_repos)

        groups: list[str] = []
        not_indexed: list[str] = []
        no_records: list[str] = []
        add_commands: list[str] = []
        for group in matched:
            missing = missing_repos(group, indexed, tainted=tainted_repos)
            if not missing:
                continue
            groups.append(group.name)
            fresh = [s for s in missing if slug_key(s) not in configured]
            not_indexed.extend(fresh)
            no_records.extend(s for s in missing if slug_key(s) in configured)
            if fresh and not versioned:
                add_commands.append(_ADD_COMMAND.format(group=group.name))
        if not groups:
            return None

        hint: dict[str, Any] = {
            "matched_groups": groups,
            "repos_not_indexed": not_indexed,
            "repos_configured_no_records": no_records,
        }
        if add_commands:
            hint["add_command"] = "; ".join(add_commands)
        if no_records:
            hint["refresh_command"] = _REFRESH_COMMAND
        hint["report_issue_url"] = RETRIEVAL_QUALITY_ISSUE_URL
        return hint
    except Exception:  # noqa: BLE001 - the hint must never cost a response
        logger.exception("Failed to compute the corpus hint")
        return None


def attach_corpus_hint(result_json: str, hint: dict[str, Any] | None) -> str:
    """Add ``corpus_hint`` to a tool's JSON response; unchanged when there is no hint.

    Best-effort like ``annotate_response``: a non-object payload or any failure
    returns the input untouched.
    """
    if hint is None:
        return result_json
    try:
        payload = json.loads(result_json)
        if not isinstance(payload, dict):
            return result_json
        payload["corpus_hint"] = hint
        return json.dumps(payload)
    except Exception:  # noqa: BLE001
        logger.exception("Failed to attach the corpus hint")
        return result_json
