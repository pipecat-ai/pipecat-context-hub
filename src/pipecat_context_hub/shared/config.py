"""Configuration models for the Pipecat Context Hub.

Defines chunking policies, embedding settings, storage paths, and server config.
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, computed_field, model_validator

from pipecat_context_hub.shared.env_keys import (
    DATABASE_URL_ENV,
    EXTRA_REPOS_ENV,
    INDEX_VERSION_ENV,
    TAINTED_REFS_ENV,
    TAINTED_REPOS_ENV,
    split_csv,
)
from pipecat_context_hub.shared.exclusion_folds import taint_matcher
from pipecat_context_hub.shared.index_metadata import DEPRECATION_COMMIT_KEY
from pipecat_context_hub.shared.repo_slug import dedupe_slugs, slug_key
from pipecat_context_hub.shared.versioning import DEFAULT_FRAMEWORK_PIN, LOCAL_INDEX

logger = logging.getLogger(__name__)

# Environment variable for enabling cross-encoder reranking.
_RERANKER_ENABLED_ENV = "PIPECAT_HUB_RERANKER_ENABLED"

# Environment variable for selecting the cross-encoder reranker model.
_RERANKER_MODEL_ENV = "PIPECAT_HUB_RERANKER_MODEL"

# Default cross-encoder model used when no override is supplied.
_DEFAULT_RERANKER_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"

# Allowlisted cross-encoder models. Kept in the shared config layer so both
# the config resolver and the reranker service import it from the same place
# (single source of truth, upward dependency direction).
_ALLOWED_RERANKER_MODELS: frozenset[str] = frozenset(
    {
        _DEFAULT_RERANKER_MODEL,
        "cross-encoder/ms-marco-MiniLM-L-12-v2",
        "cross-encoder/ms-marco-TinyBERT-L-2-v2",
    }
)

# Environment variable for pinning the framework repo to a specific git tag.
_FRAMEWORK_VERSION_ENV = "PIPECAT_HUB_FRAMEWORK_VERSION"

# Environment variable for overriding the local data directory. Used to isolate
# refresh/serve/dashboard runs from the default ~/.pipecat-context-hub index
# (e.g. migration tests, perf baselines, throwaway corpora). An explicit
# StorageConfig(data_dir=...) still wins — the env var only sets the default.
_DATA_DIR_ENV = "PIPECAT_HUB_DATA_DIR"


def _default_database_url() -> SecretStr | None:
    """``PIPECAT_HUB_DATABASE_URL``, or None when it is unset or blank."""
    url = os.environ.get(DATABASE_URL_ENV, "").strip()
    return SecretStr(url) if url else None


def configured_index_version() -> str:
    """``PIPECAT_HUB_INDEX_VERSION``, or the index of ``refresh`` when it is unset or blank."""
    return os.environ.get(INDEX_VERSION_ENV, "").strip() or LOCAL_INDEX


def _default_data_dir() -> Path:
    """Resolve the default data dir, honouring ``PIPECAT_HUB_DATA_DIR``.

    Falls back to ``~/.pipecat-context-hub`` when the env var is unset or blank.
    ``~`` in the override is expanded so values like ``~/scratch`` work.
    """
    override = os.environ.get(_DATA_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".pipecat-context-hub"


# `serve` lifetime knobs. Idle timeout is user-facing (default 30 min;
# 0 disables). Parent-watch interval is hidden / for tests, but lives
# here for consistency with how every other env var is resolved.
_IDLE_TIMEOUT_ENV = "PIPECAT_HUB_IDLE_TIMEOUT_SECS"
_DEFAULT_IDLE_TIMEOUT_SECS = 1800.0
_PARENT_WATCH_INTERVAL_ENV = "PIPECAT_HUB_PARENT_WATCH_INTERVAL"
_DEFAULT_PARENT_WATCH_INTERVAL = 2.0
# Floor for the parent-watch interval when non-zero — prevents a
# misconfigured tiny value from CPU-spinning on os.getppid().
_PARENT_WATCH_INTERVAL_FLOOR = 0.1

# `serve --transport http` limits.
_MAX_CONCURRENT_SEARCHES_ENV = "PIPECAT_HUB_MAX_CONCURRENT_SEARCHES"
_DEFAULT_MAX_CONCURRENT_SEARCHES = 8
_SEARCH_WAIT_ENV = "PIPECAT_HUB_SEARCH_WAIT_SECS"
_DEFAULT_SEARCH_WAIT_SECS = 5.0
_SHUTDOWN_WAIT_ENV = "PIPECAT_HUB_SHUTDOWN_WAIT_SECS"
_DEFAULT_SHUTDOWN_WAIT_SECS = 8.0


def _parse_tainted_refs(raw: str) -> dict[str, list[str]]:
    """Parse org/repo@ref entries from an env var.

    Malformed entries are ignored rather than raising at config-load time.
    """
    parsed: dict[str, list[str]] = {}
    for entry in split_csv(raw):
        if "@" not in entry:
            continue
        repo_slug, ref = entry.rsplit("@", 1)
        repo_slug = repo_slug.strip()
        ref = ref.strip()
        if not repo_slug or not ref:
            continue
        refs = parsed.setdefault(repo_slug, [])
        if ref not in refs:
            refs.append(ref)
    return parsed


def _wait_secs(env: str, field: float, default: float) -> float:
    """A wait in seconds: *env* if finite and at least 0, else the field."""
    fallback = max(0.0, field) if math.isfinite(field) else default
    raw = os.environ.get(env, "").strip()
    if not raw:
        return fallback
    try:
        parsed = float(raw)
    except ValueError:
        parsed = math.nan
    if not (math.isfinite(parsed) and parsed >= 0):
        logger.warning(
            "Ignoring invalid %s=%r (need a finite number, at least 0); using %gs",
            env,
            raw,
            fallback,
        )
        return fallback
    return parsed


class ChunkingConfig(BaseModel):
    """Chunking policies for docs vs code."""

    doc_max_tokens: int = Field(default=512, description="Max tokens per doc chunk.")
    doc_overlap_tokens: int = Field(default=50, description="Token overlap between doc chunks.")
    code_max_tokens: int = Field(default=256, description="Max tokens per code chunk.")
    code_overlap_tokens: int = Field(default=25, description="Token overlap between code chunks.")
    code_prefer_function_boundaries: bool = Field(
        default=True,
        description="Try to split code at function/class boundaries when possible.",
    )


class EmbeddingConfig(BaseModel):
    """Embedding model settings."""

    model_name: str = Field(
        default="all-MiniLM-L6-v2",
        description=(
            "Model for local embeddings, loaded from its ONNX export. A bare name "
            "resolves against the sentence-transformers org on the HuggingFace Hub."
        ),
    )
    dimension: int = Field(default=384, description="Embedding vector dimension.")


class StorageConfig(BaseModel):
    """Local storage paths."""

    data_dir: Path = Field(
        default_factory=_default_data_dir,
        description=(
            "Root directory for all local data. Defaults to "
            "~/.pipecat-context-hub, overridable via PIPECAT_HUB_DATA_DIR."
        ),
    )
    sqlite_filename: str = Field(default="metadata.db", description="SQLite database filename.")
    chroma_dirname: str = Field(default="chroma", description="ChromaDB persistence directory.")
    database_url: SecretStr | None = Field(
        default_factory=_default_database_url,
        description=(
            "Postgres address (PIPECAT_HUB_DATABASE_URL). When set, the index lives there "
            "instead of in ChromaDB and SQLite; data_dir still holds the repo clones. "
            "Secret, because it can contain a password."
        ),
    )
    index_version: str = Field(
        default_factory=configured_index_version,
        description=(
            "Which index of the Postgres database to read (PIPECAT_HUB_INDEX_VERSION): a "
            "version that `builds create` made, such as 1.19, `head`, or `latest`. By "
            "default the one that `refresh` writes."
        ),
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def sqlite_path(self) -> Path:
        """Full path to SQLite database. Included in model_dump()/JSON."""
        return self.data_dir / self.sqlite_filename

    @computed_field  # type: ignore[prop-decorator]
    @property
    def chroma_path(self) -> Path:
        """Full path to ChromaDB directory. Included in model_dump()/JSON."""
        return self.data_dir / self.chroma_dirname

    @property
    def deprecation_map_path(self) -> Path:
        """The deprecation map of the index in the data dir."""
        return self.data_dir / "deprecation_map.json"

    def deprecation_map_for(self, metadata: Callable[[], Mapping[str, str]]) -> Path:
        """The deprecation map that belongs to the index whose *metadata* this reads.

        With Postgres storage there is one file for each Pipecat commit, which the
        index names. So a refresh can write the file before the index that needs it is
        live, and several databases can share one data dir. A name that is missing or
        malformed gives a file that does not exist.
        """
        if self.database_url is None:
            return self.deprecation_map_path
        commit = metadata().get(DEPRECATION_COMMIT_KEY, "")
        if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
            commit = "none"
        return self.data_dir / f"deprecation_map_pg_{commit}.json"

    @property
    def postgres_deprecation_maps(self) -> list[Path]:
        """Every deprecation map here that belongs to an index in Postgres."""
        found = self.data_dir.glob("deprecation_map_pg_*.json")
        # Not `Path.is_file`, which raises for a link that leads somewhere forbidden.
        return sorted(path for path in found if os.path.isfile(path))

    @property
    def index_artifact_paths(self) -> tuple[Path, ...]:
        """Every file ``serve`` reads as the built index.

        ``refresh --reset-index`` refuses to rebuild while any of them
        survives its delete: a survivor would be served beside the new index.
        """
        # The keyword database's SQLite sidecars count too: a surviving WAL or
        # journal would be recovered into the rebuilt database.
        sidecars = tuple(
            self.sqlite_path.with_name(self.sqlite_path.name + suffix)
            for suffix in ("-wal", "-shm", "-journal")
        )
        return (self.sqlite_path, *sidecars, self.chroma_path, self.deprecation_map_path)


class RerankerConfig(BaseModel):
    """Cross-encoder reranking settings.

    Enabled by default. Disable via the ``PIPECAT_HUB_RERANKER_ENABLED=0``
    environment variable or by setting ``enabled=False`` in Python.
    """

    enabled: bool = Field(
        default=True,
        description="Enable cross-encoder reranking (adds ~50-100ms latency). "
        "Set PIPECAT_HUB_RERANKER_ENABLED=0 to disable via env var.",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_enabled(self) -> bool:
        """Check both the field and the environment variable.

        The env var overrides the field in both directions:
        ``PIPECAT_HUB_RERANKER_ENABLED=0`` disables even if ``enabled=True``.
        """
        env = os.environ.get(_RERANKER_ENABLED_ENV, "").strip().lower()
        if env in ("0", "false", "no"):
            return False
        if env in ("1", "true", "yes"):
            return True
        return self.enabled

    cross_encoder_model: str = Field(
        default=_DEFAULT_RERANKER_MODEL,
        description="Cross-encoder model name, loaded from its ONNX export. "
        "Override via PIPECAT_HUB_RERANKER_MODEL env var.",
    )
    top_n: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Number of top candidates to score with cross-encoder.",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_model(self) -> str:
        """Resolve the active reranker model.

        Precedence: ``PIPECAT_HUB_RERANKER_MODEL`` env var >
        ``cross_encoder_model`` field > hardcoded default. Invalid values
        at either layer silently fall back — the server never fails to
        boot on a misconfigured env var or field. Warnings for invalid
        configuration are emitted once at construction time by
        ``_warn_on_invalid_model`` (a ``model_validator``); this property
        is a pure derivation so it is safe to call repeatedly (e.g. from
        ``model_dump()``).
        """
        env_value = os.environ.get(_RERANKER_MODEL_ENV, "").strip()
        if env_value and env_value in _ALLOWED_RERANKER_MODELS:
            return env_value
        if self.cross_encoder_model in _ALLOWED_RERANKER_MODELS:
            return self.cross_encoder_model
        return _DEFAULT_RERANKER_MODEL

    @property
    def requested_model(self) -> str:
        """The operator's raw requested model — env var over field, *before*
        allowlist validation/fallback.

        Distinct from :attr:`effective_model` (which silently falls back to an
        allowlisted value): this surfaces what the operator actually asked for,
        so ``get_hub_status`` can report a typo'd env var via ``configured_model``
        even when the active model fell back to the default. Both ``serve`` and
        the one-shot CLI read this instead of re-deriving the env-or-field value.
        """
        return os.environ.get(_RERANKER_MODEL_ENV, "").strip() or self.cross_encoder_model

    @model_validator(mode="after")
    def _warn_on_invalid_model(self) -> RerankerConfig:
        """Emit configuration warnings exactly once, at construction time.

        Keeps ``effective_model`` free of side effects so the property is
        safe for repeated access during serialization.
        """
        import logging

        log = logging.getLogger(__name__)
        allowed_list = ", ".join(sorted(_ALLOWED_RERANKER_MODELS))

        env_value = os.environ.get(_RERANKER_MODEL_ENV, "").strip()

        # Compute the true fallback target so warnings name the real value.
        if self.cross_encoder_model in _ALLOWED_RERANKER_MODELS:
            fallback = self.cross_encoder_model
        else:
            fallback = _DEFAULT_RERANKER_MODEL

        if env_value and env_value not in _ALLOWED_RERANKER_MODELS:
            log.warning(
                "Unknown %s value '%s' — falling back to '%s'. Allowed: %s",
                _RERANKER_MODEL_ENV,
                env_value,
                fallback,
                allowed_list,
            )
        if self.cross_encoder_model not in _ALLOWED_RERANKER_MODELS:
            log.warning(
                "RerankerConfig.cross_encoder_model '%s' is not allowlisted — "
                "using default '%s'. Allowed: %s",
                self.cross_encoder_model,
                _DEFAULT_RERANKER_MODEL,
                allowed_list,
            )
        return self


class ServerConfig(BaseModel):
    """MCP server settings."""

    transport: Literal["stdio", "http"] = Field(
        default="stdio", description="Transport type; `serve --transport` sets it."
    )
    host: str = Field(default="127.0.0.1", description="HTTP bind address (`serve --host`).")
    port: int = Field(default=8000, description="HTTP port (`serve --port`).")
    allowed_hosts: tuple[str, ...] = Field(
        default=(), description="HOST[:PORT] values accepted over HTTP (`serve --allowed-host`)."
    )
    max_concurrent_searches: int = Field(
        default=_DEFAULT_MAX_CONCURRENT_SEARCHES,
        description=(
            "HTTP only: search and get_example calls, and reranks, running at once. "
            "Override via PIPECAT_HUB_MAX_CONCURRENT_SEARCHES."
        ),
    )
    search_wait_secs: float = Field(
        default=_DEFAULT_SEARCH_WAIT_SECS,
        description=(
            "HTTP only: how long a search or get_example call waits for a slot before it is "
            "turned away. Override via PIPECAT_HUB_SEARCH_WAIT_SECS. 0 does not wait."
        ),
    )
    shutdown_wait_secs: float = Field(
        default=_DEFAULT_SHUTDOWN_WAIT_SECS,
        description=(
            "HTTP only: how long after a stop signal the process may still run, "
            "for calls to finish and the index to close. "
            "Override via PIPECAT_HUB_SHUTDOWN_WAIT_SECS. 0 does not wait."
        ),
    )
    log_level: str = Field(default="INFO", description="Logging level.")
    idle_timeout_secs: float = Field(
        default=_DEFAULT_IDLE_TIMEOUT_SECS,
        description=(
            "Exit `serve` if no MCP request arrives for this many seconds. "
            "Catches the orphan-process case where the parent-death watchdog "
            "cannot fire (e.g. under `uv run`, where uv stays alive as an "
            "intermediate parent). Override via PIPECAT_HUB_IDLE_TIMEOUT_SECS. "
            "Set to 0 to disable."
        ),
    )
    parent_watch_interval_secs: float = Field(
        default=_DEFAULT_PARENT_WATCH_INTERVAL,
        description=(
            "Polling interval for the parent-death watchdog inside `serve`. "
            "Hidden tuning knob — for tests. Override via "
            "PIPECAT_HUB_PARENT_WATCH_INTERVAL. Set to 0 to disable the "
            "watchdog entirely."
        ),
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_idle_timeout_secs(self) -> float:
        """Resolved idle timeout: env var > field > default. 0 disables."""
        raw = os.environ.get(_IDLE_TIMEOUT_ENV, "").strip()
        if not raw:
            return max(0.0, self.idle_timeout_secs)
        try:
            parsed = float(raw)
        except ValueError:
            logger.warning(
                "Ignoring invalid %s=%r (not a float); using %.0fs",
                _IDLE_TIMEOUT_ENV,
                raw,
                self.idle_timeout_secs,
            )
            return max(0.0, self.idle_timeout_secs)
        if not math.isfinite(parsed):
            logger.warning(
                "Ignoring non-finite %s=%r; using %.0fs",
                _IDLE_TIMEOUT_ENV,
                raw,
                self.idle_timeout_secs,
            )
            return max(0.0, self.idle_timeout_secs)
        return max(0.0, parsed)

    # Plain @property, not @computed_field: this is a meta-query about
    # configuration *intent*, not a resolved setting, so it is
    # deliberately excluded from model_dump() (unlike the effective_*
    # computed fields above). Do not promote it to @computed_field.
    @property
    def idle_timeout_explicitly_set(self) -> bool:
        """Whether the operator chose an idle timeout (vs. the default).

        ``serve`` disables the idle watchdog when reliable client-death
        detection is active (it would only kill a warm server during a
        quiet stretch of an active session). That auto-disable must
        never override an operator who deliberately configured a value —
        either via ``PIPECAT_HUB_IDLE_TIMEOUT_SECS`` or by setting the
        field away from its default.
        """
        if os.environ.get(_IDLE_TIMEOUT_ENV, "").strip():
            return True
        # `model_fields_set` is the precise pydantic signal for "the
        # caller passed this field" — it stays True even when the value
        # equals the default, so an embedder who deliberately pins the
        # default is still honored (a value comparison could not tell
        # that apart from "never set"). Env binding is handled above
        # because the timeout is read from os.environ, not pydantic.
        return "idle_timeout_secs" in self.model_fields_set

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_parent_watch_interval_secs(self) -> float:
        """Resolved watchdog interval: env var > field > default.

        0 disables the watchdog. Non-zero values are floored at
        `_PARENT_WATCH_INTERVAL_FLOOR` to prevent a misconfigured tiny
        value (e.g. ``0.0001``) from CPU-spinning on ``os.getppid()``.
        """
        raw = os.environ.get(_PARENT_WATCH_INTERVAL_ENV, "").strip()
        if not raw:
            value: float = max(0.0, self.parent_watch_interval_secs)
        else:
            try:
                parsed = float(raw)
            except ValueError:
                logger.warning(
                    "Ignoring invalid %s=%r (not a float); using %.1fs",
                    _PARENT_WATCH_INTERVAL_ENV,
                    raw,
                    self.parent_watch_interval_secs,
                )
                value = max(0.0, self.parent_watch_interval_secs)
            else:
                if not math.isfinite(parsed):
                    logger.warning(
                        "Ignoring non-finite %s=%r; using %.1fs",
                        _PARENT_WATCH_INTERVAL_ENV,
                        raw,
                        self.parent_watch_interval_secs,
                    )
                    value = max(0.0, self.parent_watch_interval_secs)
                else:
                    value = max(0.0, parsed)
        if value == 0.0:
            return 0.0
        return max(value, _PARENT_WATCH_INTERVAL_FLOOR)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_max_concurrent_searches(self) -> int:
        """Resolved search limit: env var > field > default. At least 1."""
        fallback = max(1, self.max_concurrent_searches)
        raw = os.environ.get(_MAX_CONCURRENT_SEARCHES_ENV, "").strip()
        if not raw:
            return fallback
        try:
            parsed = int(raw)
        except ValueError:
            parsed = 0
        if parsed < 1:
            logger.warning(
                "Ignoring invalid %s=%r (need a whole number, at least 1); using %d",
                _MAX_CONCURRENT_SEARCHES_ENV,
                raw,
                fallback,
            )
            return fallback
        return parsed

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_search_wait_secs(self) -> float:
        """Resolved search wait: env var > field > default. 0 does not wait."""
        return _wait_secs(_SEARCH_WAIT_ENV, self.search_wait_secs, _DEFAULT_SEARCH_WAIT_SECS)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_shutdown_wait_secs(self) -> float:
        """Resolved shutdown wait: env var > field > default. 0 does not wait."""
        return _wait_secs(_SHUTDOWN_WAIT_ENV, self.shutdown_wait_secs, _DEFAULT_SHUTDOWN_WAIT_SECS)


class SourceConfig(BaseModel):
    """Source repositories and docs URL.

    Extra repos can be added via the ``PIPECAT_HUB_EXTRA_REPOS`` environment
    variable (comma-separated slugs, e.g.
    ``PIPECAT_HUB_EXTRA_REPOS="vr000m/decartai-sidekick,vr000m/pipecat-mcp-server"``).
    They are appended to the default repos list.

    Adjacent pipecat-ai repos that parse cleanly (Python/TypeScript) but are
    niche enough to be opt-in rather than default:

    - ``pipecat-ai/pipecat-mcp-server`` (Python) — Pipecat MCP server
    - ``pipecat-ai/pipecat-flows-editor`` (TypeScript) — Flows web editor UI

    ``pipecat-ai/pipecat-cli`` is archived: the CLI now ships inside
    ``pipecat-ai/pipecat`` (already indexed) and its command reference is
    indexed from ``docs.pipecat.ai`` (``/api-reference/cli/*``), so the
    standalone repo is not a default and should not be added back.

    ``pipecat-ai/pipecat-flows`` is archived: as of pipecat 1.5.0 the flows
    framework ships inside ``pipecat-ai/pipecat`` as the ``pipecat.flows``
    package (with its examples under ``examples/flows/``), so it is indexed
    from the framework repo and the standalone repo is no longer a default.

    ``pipecat-ai/voice-ui-kit`` is superseded by ``pipecat-ai/pipecat-ui``, a
    shadcn-registry rebuild of the same components (installed as source via
    the shadcn CLI instead of the ``@pipecat-ai/voice-ui-kit`` npm package).
    ``pipecat-ui`` is the default; the legacy kit can be re-added via
    ``PIPECAT_HUB_EXTRA_REPOS`` while a project still depends on it.

    Only Python (``.py``/``.pyi``), TypeScript (``.ts``/``.tsx``), and RST
    (``docs/**.rst``) are parsed. Swift, Kotlin, and C++ client SDKs
    (``pipecat-client-ios``, ``pipecat-client-android``, ``pipecat-client-cxx``,
    ``pipecat-esp32``) clone but yield zero source/API chunks — the source
    parser produces nothing for them. They may still emit a handful of README
    and config-file (JSON/YAML/TOML) fallback chunks via the GitHub ingester,
    so ``search_api`` / ``get_code_snippet`` stay empty for these repos until a
    grammar for those languages is added.

    Entire repos can be skipped via ``PIPECAT_HUB_TAINTED_REPOS`` and
    specific upstream refs can be skipped via ``PIPECAT_HUB_TAINTED_REFS``
    using ``org/repo@ref`` entries where ``ref`` is a tag or commit SHA/prefix.
    """

    docs_url: str = Field(
        default="https://docs.pipecat.ai/",
        description="Base docs URL (used as canonical source identifier).",
    )
    docs_llms_txt_url: str = Field(
        default="https://docs.pipecat.ai/llms-full.txt",
        description="URL for the pre-rendered llms-full.txt docs file.",
    )
    repos: list[str] = Field(
        default=[
            # Core Python framework & SDKs
            "pipecat-ai/pipecat",
            "pipecat-ai/pipecat-examples",
            "daily-co/daily-python",
            # Core TypeScript SDKs
            "pipecat-ai/pipecat-client-web",
            "pipecat-ai/pipecat-client-web-transports",
            "pipecat-ai/pipecat-client-react-native-transports",
            "pipecat-ai/pipecat-ui",
            "pipecat-ai/pipecat-prebuilt",
        ],
        description="GitHub repos to ingest.",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_repos(self) -> list[str]:
        """Repos list with extra repos appended and tainted repos removed.

        Deduplicated by :func:`dedupe_slugs` (by :func:`slug_key`, the one
        slug identity), first spelling wins with the defaults first, so a case
        variant of a repo already listed is not cloned and indexed a second time.
        """
        result = dedupe_slugs(list(self.repos) + split_csv(os.environ.get(EXTRA_REPOS_ENV, "")))
        return [slug for slug in result if not self.is_tainted(slug)]

    def repo_sets(self) -> tuple[frozenset[str], frozenset[str]]:
        """``(configured, tainted)``: :attr:`effective_repos` and :attr:`tainted_repos`.

        The repo inputs of ``get_hub_status`` and the corpus hint. Both front
        doors (``serve`` and the one-shot CLI) capture them through this one
        accessor, so the two cannot drift on what they compare against.
        """
        return frozenset(self.effective_repos), frozenset(self.tainted_repos)

    def is_default(self, slug: str) -> bool:
        """The one default-repo rule: ``slug`` is in *this instance's* ``repos``.

        Compared by :func:`slug_key`, like :meth:`is_tainted`.
        ``repos add|remove|list`` ask the configured instance; the catalog
        parser asks ``SourceConfig()`` (the shipped defaults), because the
        catalog is validated against what ships, not against one machine's
        configuration.
        """
        key = slug_key(slug)
        return any(slug_key(r) == key for r in self.repos)

    def is_tainted(self, slug: str) -> bool:
        """The one taint-matching rule: compared by :func:`slug_key` (the one
        slug identity), so ``Foo/Bar`` cannot slip past a ``foo/bar`` taint.
        Every consumer of ``tainted_repos`` (``effective_repos``, refresh's
        cleanup, ``repos``) decides through this method; ``corpus_hint`` (the
        corpus hint and ``get_hub_status``) takes the taint list as data. Both
        call ``exclusion_folds.taint_matcher``, whose fold the loader's
        shadowed-taint warning also uses."""
        return taint_matcher(self.tainted_repos)(slug)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def tainted_repos(self) -> list[str]:
        """Repos explicitly blocked from refresh by local policy.

        Deduplicated by :func:`dedupe_slugs` (first spelling wins), so
        ``Foo/Bar,foo/bar`` is one entry, as :meth:`is_tainted` treats it.
        """
        return dedupe_slugs(split_csv(os.environ.get(TAINTED_REPOS_ENV, "")))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def tainted_refs_by_repo(self) -> dict[str, list[str]]:
        """Mapping of repo slug to tainted upstream refs to skip."""
        return _parse_tainted_refs(os.environ.get(TAINTED_REFS_ENV, ""))


class HubConfig(BaseModel):
    """Top-level configuration for the Pipecat Context Hub."""

    chunking: ChunkingConfig = Field(default_factory=ChunkingConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    sources: SourceConfig = Field(default_factory=SourceConfig)
    reranker: RerankerConfig = Field(default_factory=RerankerConfig)
    framework_version: str | None = Field(
        default=None,
        description="Pin the framework repo (pipecat-ai/pipecat) to a specific git tag "
        "(e.g. 'v0.0.96'), 'latest' to track its newest release tag, or 'head' for its "
        "default branch. Set via --framework-version CLI flag or "
        "PIPECAT_HUB_FRAMEWORK_VERSION env var; None means neither was given, and "
        "resolves to the default pin.",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_framework_version(self) -> str:
        """Resolve the framework pin from field, env var, or the default.

        CLI flag (stored in ``framework_version``) takes precedence over env
        var, which takes precedence over :data:`DEFAULT_FRAMEWORK_PIN`. Always
        a pin: indexing the framework at its default branch is reached through
        the ``head`` sentinel, not by leaving this unset.
        """
        if self.framework_version is not None:
            stripped = self.framework_version.strip()
            if stripped:
                return stripped
        env = os.environ.get(_FRAMEWORK_VERSION_ENV, "").strip()
        return env or DEFAULT_FRAMEWORK_PIN
