"""Which command downloads the models, and environment defaults for loading them quietly offline.

``refresh``, ``builds create`` and ``builds fetch-models`` download them
(``services.embedding.download_models``). The CLI query commands and ``serve`` only *load* what
is there, and only those two call :func:`quiet_model_loading`: offline mode would break a download.
"""

from __future__ import annotations

import os

from pipecat_context_hub.shared.config import configured_index_version
from pipecat_context_hub.shared.versioning import LOCAL_INDEX


def download_command() -> str:
    """The command that downloads the models on this machine. ``refresh`` refuses to run where
    ``PIPECAT_HUB_INDEX_VERSION`` names a version, and would build an index that nobody reads."""
    command = "refresh" if configured_index_version() == LOCAL_INDEX else "builds fetch-models"
    return f"pipecat-context-hub {command}"


def quiet_model_loading() -> None:
    """Silence third-party model-loading noise and skip HF revalidation.

    Must run before the ONNX backend imports ``huggingface_hub``.
    ``setdefault`` throughout, so an explicitly set environment always wins
    (e.g. ``HF_HUB_OFFLINE=0`` to force revalidation).

    - ``HF_HUB_OFFLINE=1`` skips huggingface_hub's ~20 HEAD revalidation
      requests per model load — seconds of latency and a network dependency
      that loading a *cached* model shouldn't have. An index in the data dir
      implies that ``refresh`` downloaded the models on this machine. One in
      Postgres doesn't: another machine may have built it. Then, and if the
      cache was wiped, the message names :func:`download_command`.
    - Progress bars are an interactive affordance; in captured CLI output
      they are agent-context noise, and in ``serve``'s MCP logs they bury the
      one-line telemetry operators grep for.

    ``TRANSFORMERS_VERBOSITY`` was set here while the hub loaded models
    through ``sentence-transformers``. The ONNX backend does not import
    ``transformers``, so the variable no longer has a reader and is not set.
    """
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
