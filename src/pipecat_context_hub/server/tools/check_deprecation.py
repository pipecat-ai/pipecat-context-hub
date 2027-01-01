"""check_deprecation MCP tool handler."""

from __future__ import annotations

import keyword
from typing import Any

from pipecat_context_hub.services.ingest.deprecation_map import status_for
from pipecat_context_hub.shared.types import (
    DEPRECATION_CANDIDATE_CAP,
    CheckDeprecationInput,
    CheckDeprecationOutput,
    DeprecationCandidate,
)
from pipecat_context_hub.shared.index_metadata import DEPRECATION_COMMIT_KEY, FRAMEWORK_PIN_KEY
from pipecat_context_hub.shared.versioning import is_sentinel_pin


def resolve_framework_version(index_store: Any, deprecation_map: Any = None) -> str | None:
    """The indexed pipecat version, the default ``version`` for ``check_deprecation``.

    Shared by the MCP server and the one-shot CLI so both resolve the default the
    same way. Uses ``indexed_framework_version`` only when
    ``indexed_framework_commits_ahead`` is exactly zero: a ``head`` refresh
    records the nearest release as a floor, not the exact version of the
    indexed code. For a floor (or incomplete provenance), returning ``None`` lets
    the deprecation handler preserve the registry entry's intrinsic status instead
    of evaluating it against a potentially older release. Falls back to
    ``framework_version`` only when no indexed revision is recorded — and never
    to the ``latest`` or ``head`` sentinels, which metadata contract v2 permits
    that key to hold: they are pins, not versions, so they name no release to
    evaluate against.

    When ``deprecation_map`` is supplied, also cross-checks the metadata's
    ``deprecation_map_commit_sha`` stamp against the map's own
    ``pipecat_commit_sha``. A refresh crash between publishing the deprecation
    map and writing the provenance metadata can leave the two describing
    different revisions; when that divergence is detectable, this falls back to
    ``None`` rather than asserting version-exactness against a map that may not
    match. Missing/None on either side skips the check (fail open, matching the
    existing tolerance for missing provenance elsewhere).
    """
    if index_store is None:
        return None
    metadata = index_store.get_all_metadata()
    indexed = metadata.get("indexed_framework_version")
    if indexed is not None:
        try:
            commits_ahead = int(str(metadata.get("indexed_framework_commits_ahead")))
        except (TypeError, ValueError):
            commits_ahead = None
        if commits_ahead == 0:
            stamped_sha = metadata.get(DEPRECATION_COMMIT_KEY)
            loaded_sha = getattr(deprecation_map, "pipecat_commit_sha", None) or None
            if stamped_sha and loaded_sha and stamped_sha != loaded_sha:
                # The on-disk map and the indexed-version stamp were committed
                # in different runs (crash/failure between the two writes) —
                # don't assert version-exactness against a map that may not
                # match. Callers fall back to the entry's intrinsic status.
                return None
            return str(indexed)
        return None
    version = metadata.get(FRAMEWORK_PIN_KEY)
    if version is None or is_sentinel_pin(str(version)):
        return None
    return str(version)


def _unloadable_map_note(deprecation_map: Any) -> str | None:
    """Why the map could not be loaded, or ``None`` when it loaded.

    An unloadable map is indistinguishable from an empty one in every verdict,
    so each "not deprecated" answer would otherwise look trustworthy.
    """
    reason = getattr(deprecation_map, "load_error", None)
    if reason == "missing":
        what = "is missing"
    elif reason == "unreadable":
        what = "could not be read"
    else:
        return None
    return (
        f"Deprecation map {what}, so no symbol can be reported as deprecated. "
        f"Run `{deprecation_map.rebuilt_by}` to rebuild it."
    )


def _candidates(
    deprecation_map: Any,
    name: str,
    target_version: str | None,
) -> tuple[list[DeprecationCandidate], int]:
    """Candidates named ``name`` (capped), and the total before the cap.

    An exact bare-key hit is never among its own candidates: ``members_named``
    lists only dotted ``old_path`` entries, and a bare key's entry has none.
    Deprecated/removed candidates sort before current ones, then by symbol.
    """
    found = [
        (symbol, entry, status_for(entry, target_version))
        for symbol, entry in deprecation_map.members_named(name)
    ]
    found.sort(key=lambda item: (item[2] == "current", item[0]))
    candidates = [
        DeprecationCandidate(
            symbol=symbol,
            kind=entry.kind,
            status=status,
            deprecated_in=entry.deprecated_in,
            removed_in=entry.removed_in,
            replacement=entry.new_path,
        )
        for symbol, entry, status in found[:DEPRECATION_CANDIDATE_CAP]
    ]
    return candidates, len(found)


def _hint_output(
    symbol: str,
    candidates: list[DeprecationCandidate],
    total: int,
    target_version: str | None,
) -> CheckDeprecationOutput:
    """The no-verdict hint: ``status`` null, candidates listed."""
    shown = len(candidates)
    noun = "symbol" if total == 1 else "symbols"
    last = symbol.rsplit(".", 1)[-1]
    if "." in symbol:
        # A dotted miss: the registry holds the member only under another owner,
        # which says nothing about this owner unless it inherits the member.
        owner = symbol.rsplit(".", 2)[-2]
        others = ", ".join(f"`{c.symbol}`" for c in candidates)
        where = f"under another owner, {others}" if total == 1 else f"under other owners, {others}"
        note = (
            f"`{symbol}` is not in the deprecation registry. `{last}` is registered only "
            f"{where}. That does not make `{symbol}` deprecated unless `{owner}` inherits "
            f"the member; query {'the listed symbol' if total == 1 else 'a listed symbol'} "
            "for its verdict."
        )
    else:
        note = (
            f"`{symbol}` matched no symbol exactly. {total} {noun} named "
            f"`{last}` {'is' if total == 1 else 'are'} in the "
            f"deprecation registry (showing {shown}); query one of the listed symbols "
            "for a verdict."
        )
    if all(c.status == "current" for c in candidates):
        at = target_version if target_version else "the evaluated version"
        note += f" None is deprecated at {at}."
    return CheckDeprecationOutput(
        deprecated=False, note=note, candidates=candidates, candidates_total=total
    )


async def handle_check_deprecation(
    arguments: dict[str, Any],
    deprecation_map: Any,
    framework_version: str | None = None,
) -> str:
    """Check whether a symbol is deprecated or removed in the pipecat framework.

    Args:
        arguments: Raw tool arguments from MCP call.
        deprecation_map: A ``DeprecationMap`` instance (from the retriever).
        framework_version: The indexed pipecat version, used as the default when the
            caller doesn't pass ``version`` — so the answer reflects the indexed data.
    """
    inp = CheckDeprecationInput.model_validate(arguments)

    if deprecation_map is None:
        output = CheckDeprecationOutput(
            deprecated=False,
            status="current",
            note="Deprecation map not available. Run `refresh` to build it.",
        )
        return output.model_dump_json()

    entry = deprecation_map.check(inp.symbol)
    target_version = inp.version or framework_version
    if entry is None:
        unloadable = _unloadable_map_note(deprecation_map)
        if unloadable is not None:
            # No verdict: "current" would assert something the map never checked.
            return CheckDeprecationOutput(deprecated=False, note=unloadable).model_dump_json()
        symbol = inp.symbol
        if "." not in symbol:
            candidates, total = _candidates(deprecation_map, symbol, target_version)
            if candidates:
                return _hint_output(symbol, candidates, total, target_version).model_dump_json()
        else:
            parts = symbol.split(".")
            owner, last = parts[-2], parts[-1]
            # Every segment must be a plain identifier and not a Python keyword
            # (this also rejects an empty segment from a leading/trailing/doubled
            # dot, surrounding whitespace, ``()``, a hyphen and the like):
            # anything else is not a dotted symbol, so it matches nothing. The
            # owner must be class-like: an uppercase initial, after any leading
            # underscores (a private class such as ``_Base``).
            if (
                all(p.isidentifier() and not keyword.iskeyword(p) for p in parts)
                and owner.lstrip("_")[:1].isupper()
            ):
                candidates, total = _candidates(deprecation_map, last, target_version)
                # Hint only when the candidate list is complete: every owner fits
                # under the cap. A count-based gate such as "exactly one" would
                # drop the hint the moment a second owner registers the same name;
                # a name with more owners than the cap (``model``, ``params``) is
                # a parameter-style name and hinting on every ``X.model`` is noise.
                if 0 < total <= DEPRECATION_CANDIDATE_CAP:
                    return _hint_output(symbol, candidates, total, target_version).model_dump_json()
        return CheckDeprecationOutput(deprecated=False, status="current").model_dump_json()

    extra: dict[str, Any] = {}
    if "." not in inp.symbol:
        candidates, total = _candidates(deprecation_map, inp.symbol, target_version)
        if candidates:
            extra = {"candidates": candidates, "candidates_total": total}

    status = status_for(entry, target_version)

    if status == "current":
        # Known to the registry but not deprecated yet at the evaluated version.
        at = f" at {target_version}" if target_version else ""
        suffix = f" (deprecated in {entry.deprecated_in})." if entry.deprecated_in else "."
        output = CheckDeprecationOutput(
            deprecated=False,
            status="current",
            deprecated_in=entry.deprecated_in,
            note=f"`{inp.symbol}` is not deprecated{at}{suffix}",
            **extra,
        )
        return output.model_dump_json()

    note: str | None
    if status == "removed":
        replacement = f" Use `{entry.new_path}` instead." if entry.new_path else " No replacement."
        note = f"`{entry.old_path}` was removed in {entry.removed_in}.{replacement}"
    else:
        note = entry.note or None

    output = CheckDeprecationOutput(
        deprecated=True,
        status=status,
        replacement=entry.new_path,
        deprecated_in=entry.deprecated_in,
        removed_in=entry.removed_in,
        announced_removed_in=entry.announced_removed_in,
        note=note,
        kind=entry.kind,
        relation=entry.relation,
        location=entry.location,
        **extra,
    )
    return output.model_dump_json()
