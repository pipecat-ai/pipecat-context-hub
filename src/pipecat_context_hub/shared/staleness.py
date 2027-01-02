"""Index-staleness annotation for tool responses.

The local index is a snapshot that silently ages, and the failure mode is
invisible: queries keep succeeding with quietly outdated results — the one
failure a freshness tool shouldn't have. Rather than relying on callers to
poll ``get_hub_status``, both front doors (the MCP server's ``call_tool`` and
the CLI's ``_dispatch``) annotate every tool response with an
``index_staleness`` object once the index is older than a threshold::

    {"hits": [...], "index_staleness": {
        "last_refresh_at": "2026-05-22T...",
        "age_days": 21,
        "hint": "Index is 21 days old; run 'pipecat-context-hub refresh' to update it."
    }}

The field is **absent** when the index is fresh (or its age is unknown), so
the common case carries zero noise. In a version that ``builds create`` made, the age counts
from when it was last compared with its sources (``last_checked_at``), or if it never was from
when its build went live (``last_checked_at`` is then null), and the hint names
``builds create``, because ``refresh`` never changes a version. A frozen one is never stale. The signal arrives exactly where an agent
is already looking — inside the response it asked for — with the remediation
command attached, mirroring the CLI's exit-2 "run refresh" contract.

``get_hub_status`` is never annotated: it *is* the staleness report.
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from pipecat_context_hub.shared.interfaces import IndexUnavailableError

if TYPE_CHECKING:
    from pipecat_context_hub.shared.interfaces import ServingIndex

logger = logging.getLogger(__name__)

# Days after which tool responses start carrying the staleness annotation.
# Override with PIPECAT_HUB_STALE_AFTER_DAYS; <= 0 disables the annotation.
_DEFAULT_STALE_AFTER_DAYS = 7.0
_STALE_AFTER_ENV = "PIPECAT_HUB_STALE_AFTER_DAYS"


def _stale_after_days() -> float:
    """Resolve the staleness threshold, env override first."""
    raw = os.environ.get(_STALE_AFTER_ENV, "").strip()
    if not raw:
        return _DEFAULT_STALE_AFTER_DAYS
    try:
        value = float(raw)
    except ValueError:
        value = None
    # Reject non-numeric AND non-finite (nan/inf): `inf` would make every index
    # look fresh (age < inf is always true) and `nan` would annotate even a
    # fresh one (all nan comparisons are false), silently defeating the warning.
    if value is None or not math.isfinite(value):
        logger.warning(
            "Invalid %s=%r — using default of %s days",
            _STALE_AFTER_ENV,
            raw,
            _DEFAULT_STALE_AFTER_DAYS,
        )
        return _DEFAULT_STALE_AFTER_DAYS
    return value


def staleness_info(index_store: ServingIndex) -> dict[str, Any] | None:
    """Return the ``index_staleness`` payload, or None when fresh/unknown.

    Reads ``last_refresh_at`` per call rather than caching, so a long-lived
    ``serve`` reflects a concurrent ``refresh`` immediately. Unknown or
    unparseable timestamps return None, as does any failure: the annotation
    must never nag when it can't substantiate the claim, and never cost a
    response.
    """
    try:
        return _staleness_info(index_store)
    except IndexUnavailableError:
        # A refresh started, or a reopen is pending: an expected race, not a
        # failure worth a traceback.
        logger.debug("Skipping the staleness annotation: index unavailable", exc_info=True)
    except Exception:
        logger.exception("Failed to read the index age")
    return None


def _age_days(since: datetime) -> float:
    return (datetime.now(timezone.utc) - since).total_seconds() / 86400


def _staleness_info(index_store: ServingIndex) -> dict[str, Any] | None:
    threshold = _stale_after_days()
    if threshold <= 0:
        return None

    version = index_store.served_version()
    if version is not None:
        if version.frozen:
            return None
        checked_at = version.checked_at
        age_days = _age_days(checked_at or version.published_at)
        if age_days < threshold:
            return None
        since = "was last" if checked_at else "has never been"
        built = "" if checked_at else ", and was built"
        return {
            "last_checked_at": checked_at.isoformat() if checked_at else None,
            "age_days": round(age_days, 1),
            "hint": (
                f"{version.name} {since} compared with its sources{built} {age_days:.0f} days "
                "ago. The operator of this hub can update it with 'pipecat-context-hub builds create "
                f"--version {version.name}'."
            ),
        }

    last_refresh_at = index_store.get_all_metadata().get("last_refresh_at")
    if not last_refresh_at:
        return None
    try:
        refreshed = datetime.fromisoformat(last_refresh_at)
    except ValueError:
        return None
    # The stored text can have any length: the parser accepts endless zeros.
    shown = refreshed.isoformat()
    if refreshed.tzinfo is None:
        refreshed = refreshed.replace(tzinfo=timezone.utc)

    age_days = _age_days(refreshed)
    if age_days < threshold:
        return None

    return {
        "last_refresh_at": shown,
        "age_days": round(age_days, 1),
        "hint": (
            f"Index is {age_days:.0f} days old; run 'pipecat-context-hub refresh' to update it."
        ),
    }


def annotate_response(result_json: str, staleness: dict[str, Any] | None) -> str:
    """Inject :func:`staleness_info`'s payload into a tool handler's JSON response.

    Returns the input unchanged when there is none (the index is fresh), when
    the response isn't a JSON object, or when anything at all goes wrong — the
    annotation is best-effort and must never cost a response. Both front doors
    reach this through ``finish_response``, on the handler's raw JSON string —
    this module carries no front-door-specific parameters, so there is exactly
    one representation of the payload to reason about here.
    """
    if staleness is None:
        return result_json
    try:
        payload = json.loads(result_json)
        if not isinstance(payload, dict):
            return result_json
        payload["index_staleness"] = staleness
        return json.dumps(payload)
    except Exception:
        logger.exception("Failed to annotate response with staleness info")
        return result_json
