"""Shared env-var / config-file loading, used by every entry point.

Precedence (highest to lowest): real environment variables > cwd ``.env`` >
``~/.config/pipecat-context-hub/config.toml`` > :class:`HubConfig` field
defaults. Both loaders in this module follow the same first-writer-wins
pattern: a key already present in ``os.environ`` (from a real env var, or
from an earlier loader call) is never overwritten. One key is the exception:
``PIPECAT_HUB_DATABASE_URL`` is never taken from a project (see
:func:`_warn_project_database_url`).

Every entry point that constructs ``StorageConfig``/``HubConfig`` — the CLI
group callback, the dashboard scripts, and ``scripts/smoke_check_removals.py``
— must call :func:`load_env_layers`, which performs both loader calls in the
required order, so all of them see the same layering. The individual loaders
stay public for tests, but no entry point should hand-replicate the ordering.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import Final, Literal

from pipecat_context_hub.shared.env_keys import (
    DATABASE_URL_ENV,
    EXTRA_REPOS_ENV,
    INDEX_VERSION_ENV,
    TAINTED_REFS_ENV,
    TAINTED_REPOS_ENV,
    split_csv,
)
from pipecat_context_hub.shared.exclusion_folds import EXCLUSION_FOLDS, exclusion_fold
from pipecat_context_hub.shared.paths import (
    LookupMismatch,
    is_inside,
    lookup_target,
    redact_home_in_text,
    resolution_chain,
    shown_path,
)
from pipecat_context_hub.shared.terminal import install_output_escaping, shown
from pipecat_context_hub.shared.versioning import LOCAL_INDEX

_module_logger = logging.getLogger(__name__)


# Default lookup path for the machine-global config file. Read via
# `resolve_global_config_path()` (module-attribute lookup at call time, not a
# captured default or an aliased import) so `monkeypatch.setattr(env_loading,
# "DEFAULT_CONFIG_PATH", ...)` is observed by every consumer of that helper.
#
# Computed at import time, but guarded: `Path.home()` raises `RuntimeError`
# when the home directory can't be determined (e.g. a hardened container
# running as an arbitrary UID with no matching /etc/passwd entry). Every
# other `Path.home()` call site in this codebase is lazy (inside a function
# body); this one can't be, because tests need to monkeypatch it as a plain
# attribute. A None fallback here means "no default config.toml location
# available" rather than crashing every entry point that imports this module
# (cli.py's console-script entry point among them) before argv is even
# parsed.
try:
    DEFAULT_CONFIG_PATH: Path | None = (
        Path.home() / ".config" / "pipecat-context-hub" / "config.toml"
    )
except RuntimeError as _home_exc:
    _module_logger.warning(
        "Could not determine home directory (%s); config.toml auto-discovery is "
        "disabled unless PIPECAT_HUB_CONFIG_FILE is set",
        _home_exc,
    )
    DEFAULT_CONFIG_PATH = None

# Single source of truth for the PIPECAT_HUB_PRUNE literal, referenced (not
# re-hardcoded) by _INVOCATION_SCOPED_KEYS below and by Phase 4's
# --prune/_prune_enabled() wiring in cli.py.
PRUNE_ENV_VAR = "PIPECAT_HUB_PRUNE"

# Single source of truth for the PIPECAT_HUB_DEBUG_PROBE literal, referenced
# (not re-hardcoded) by _INVOCATION_SCOPED_KEYS below and by cli.py's
# serve-time debug-probe gate — the structural sibling of PRUNE_ENV_VAR.
DEBUG_PROBE_ENV_VAR = "PIPECAT_HUB_DEBUG_PROBE"

# Single source of truth for the PIPECAT_HUB_MIN_FREE_GB literal, referenced
# (not re-hardcoded) by _INVOCATION_SCOPED_KEYS below and by cli.py's
# refresh free-disk check.
MIN_FREE_GB_ENV_VAR = "PIPECAT_HUB_MIN_FREE_GB"

_ENV_PREFIX = "PIPECAT_HUB_"

# The three provenance labels `load_env_layers` can return (parent plan
# Decision 9). One definition, so a consumer cannot misspell a label and fail
# open; `SHADOWING_LAYERS` are the ones that outrank config.toml.
ProvenanceLayer = Literal["env", ".env", "config.toml"]
LAYER_ENV: Final = "env"
LAYER_DOTENV: Final = ".env"
LAYER_CONFIG_TOML: Final = "config.toml"
SHADOWING_LAYERS: Final[frozenset[str]] = frozenset({LAYER_ENV, LAYER_DOTENV})


# Declared above the frozensets below (rather than after them) so those sets
# reference these constants instead of re-hardcoding the same literals — the
# same single-source-of-truth rule PRUNE_ENV_VAR/DEBUG_PROBE_ENV_VAR follow.
_CONFIG_FILE_ENV_VAR = "PIPECAT_HUB_CONFIG_FILE"
# The value of the variable above, if a project's .env set it. In the environment, so that
# a later load and a child process know it too. Without the prefix of our settings, so
# that neither a .env nor a config file can set it.
_PROJECT_CONFIG_FILE_ENV_VAR = "_PIPECAT_CONTEXT_HUB_PROJECT_CONFIG_FILE"
_DATA_DIR_ENV_VAR = "PIPECAT_HUB_DATA_DIR"

# Keys that look like PIPECAT_HUB_* but must never be set from config.toml,
# each for its own one-clause reason (see dev plan Phase 1): PRUNE keeps
# refresh's deletion behavior an explicit per-run choice; DEBUG_PROBE must
# never be persistently enabled by a machine-global file; CONFIG_FILE is the
# loader's own lookup-path seam (honoring it from inside the file it locates
# would be circular); the two STABILITY_* vars are pytest-invocation-only dev
# controls for the opt-in stability benchmark suite; MIN_FREE_GB is a per-run
# override of refresh's free-disk safety check, so a machine-global file must not
# be able to switch the check off for every later refresh.
_INVOCATION_SCOPED_KEYS = frozenset(
    {
        PRUNE_ENV_VAR,
        DEBUG_PROBE_ENV_VAR,
        _CONFIG_FILE_ENV_VAR,
        "PIPECAT_HUB_ENABLE_STABILITY_BENCHMARK",
        "PIPECAT_HUB_STABILITY_OUTPUT",
        MIN_FREE_GB_ENV_VAR,
    }
)

# The documented settings registry — every key in `config.toml.example` and
# docs/configuration.md's Environment Variables table. Pinned against both by
# `tests/unit/test_config.py::TestConfigTomlExampleParity`, so this set cannot
# silently drift from the documented one.
#
# Used only to *warn* about an unrecognized key (e.g. a typo'd
# `PIPECAT_HUB_DATADIR`), never to skip it: warn-and-set keeps a config.toml
# written for a newer hub version forward-compatible with an older binary.
_KNOWN_KEYS = frozenset(
    {
        DATABASE_URL_ENV,
        _DATA_DIR_ENV_VAR,
        EXTRA_REPOS_ENV,
        "PIPECAT_HUB_FRAMEWORK_VERSION",
        "PIPECAT_HUB_IDLE_TIMEOUT_SECS",
        INDEX_VERSION_ENV,
        "PIPECAT_HUB_MAX_CONCURRENT_SEARCHES",
        "PIPECAT_HUB_PARENT_WATCH_INTERVAL",
        "PIPECAT_HUB_RERANKER_ENABLED",
        "PIPECAT_HUB_RERANKER_MODEL",
        "PIPECAT_HUB_SEARCH_WAIT_SECS",
        "PIPECAT_HUB_SHUTDOWN_WAIT_SECS",
        "PIPECAT_HUB_STALE_AFTER_DAYS",
        TAINTED_REFS_ENV,
        TAINTED_REPOS_ENV,
        "PIPECAT_HUB_WARMUP",
    }
)

# Exclusion controls: a higher-precedence layer *replaces* these rather than
# adding to them (first-writer-wins applies uniformly), so a config.toml entry
# that is shadowed by a real env var or cwd `.env` is worth saying out loud —
# an operator who deliberately excluded a repo machine-globally should learn
# that this invocation is not honouring that list.
# The keys of `exclusion_folds.EXCLUSION_FOLDS`, which owns each key's matching rule.
_EXCLUSION_KEYS = frozenset(EXCLUSION_FOLDS)

# Scalar TOML value types accepted as-is (coerced via str()) or as elements
# of a homogeneous array.
_SCALAR_TYPES = (str, int, float, bool)


# Windows ignores the case of variable names, and ``os.environ`` upper-cases them there.
_ENV_IGNORES_CASE = os.name == "nt"


def _environment_key(name: str) -> str:
    """*name* as ``os.environ`` stores it.

    Both loaders compare only this form. Otherwise, on Windows, a differently cased key
    would pass every check on its name and still set the variable.
    """
    return name.upper() if _ENV_IGNORES_CASE else name


def _warn_project_database_url(source: str) -> None:
    """Say that the database address in *source* is not used. Never shows the address.

    A project's files can come from anyone, and the address decides where the Postgres
    driver connects. It can name a server and leave the password out, and the driver
    then sends that server the user's own, from ``~/.pgpass`` or ``PGPASSWORD``.
    """
    _module_logger.warning(
        "Ignoring %s from %s: a project cannot choose the index database. "
        "Set it as an environment variable or in your own config.toml",
        DATABASE_URL_ENV,
        source,
    )


def load_cwd_dotenv() -> dict[str, str]:
    """Load ``.env`` file from the current directory if it exists.

    Only sets variables that are not already in the environment so that
    explicit env vars always take precedence.  Supports quoted values
    and inline comments::

        KEY="value"          # ok
        KEY='value'          # ok
        KEY=value            # ok
        KEY="value" # note   # inline comment stripped
        KEY=value # note     # inline comment stripped

    Returns the keys actually set (blank values included), mapped to the value
    set; a key already in ``os.environ`` is not in the result.

    Only ``PIPECAT_HUB_*``-prefixed keys are read from this file — any other key
    is silently skipped, not set into ``os.environ``. This file can live in any
    directory a coding agent is launched from (e.g. a user-scope MCP
    registration invokes this hub's ``serve``/``refresh`` from whatever cwd the
    agent happens to have), so a cwd ``.env`` is a much broader attack/leak
    surface than the machine-global ``config.toml``: it is frequently a
    project's *own* dotenv, shared with unrelated tools and holding secrets
    (``OPENAI_API_KEY``, database URLs, etc.) that this loader has no business
    promoting into its own process environment. The prefix filter is this
    module's existing allowlist discipline (see ``_KNOWN_KEYS``'s comment)
    applied at the file level rather than the per-key level — no warning is
    emitted for a skipped non-prefixed key, since the overwhelming majority of
    keys in a real-world ``.env`` are for other tools, and warning on every one
    would be noise on the common case. ``PIPECAT_HUB_DATABASE_URL`` is skipped
    too, with a warning.

    Never raises — neither the cwd lookup nor the file read. ``Path.cwd()`` is
    not infallible — it raises
    ``FileNotFoundError`` when the process's working directory has been
    unlinked (a real case for a long-lived MCP server whose launching project
    directory is deleted or moved), and ``OSError``/``RuntimeError`` on other
    ``getcwd`` failures. Since this runs from ``load_env_layers()`` before argv
    is dispatched, in every entry point (CLI, dashboard scripts,
    ``smoke_check_removals.py``), an uncaught raise here would take down the
    whole process before it could report anything useful — violating this
    module's "entry points never crash on a bad config" contract. No cwd means
    no cwd ``.env``, which is exactly the "file absent" case handled below.
    The same call is guarded for the same reason in ``cli.py``'s
    ``_log_serve_cwd`` / ``_write_serve_debug_probe`` and in
    ``shared/paths.py``'s ``resolution_chain``.
    """
    applied: dict[str, str] = {}
    try:
        env_path = Path.cwd() / ".env"
        if not env_path.is_file():
            return applied
    except (OSError, ValueError, RuntimeError):
        return applied
    # The read is guarded for the same reason as the cwd lookup above, and
    # mirrors `load_global_config()`'s already-guarded read: a `.env` that
    # exists but is unreadable (PermissionError / ENOENT from a concurrent
    # delete) or is not valid UTF-8 (UnicodeDecodeError — a file saved as
    # UTF-16 or latin-1, or a stray binary) must degrade to "no cwd .env",
    # not abort every entry point before argv is dispatched. `exc` is
    # redacted alongside the path: OSError's __str__ appends the absolute
    # filename, which carries the home directory and OS username.
    try:
        content = env_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError) as exc:
        _module_logger.warning(
            "Failed to read .env at %s: %s; no cwd .env values were applied",
            shown_path(env_path),
            redact_home_in_text(str(exc)),
        )
        return applied
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        key = _environment_key(key.strip())
        if not key:
            continue
        # Allowlist by prefix, not by key: a cwd `.env` is a shared, multi-tool
        # file (see docstring) — only PIPECAT_HUB_* is this loader's business.
        # Silent skip, not a warning: non-prefixed keys are the expected majority.
        if not key.startswith(_ENV_PREFIX):
            continue
        value = value.strip()
        # Quoted value: extract content between matching quotes.
        if value and value[0] in ('"', "'"):
            quote = value[0]
            end = value.find(quote, 1)
            value = value[1:end] if end != -1 else value[1:]
        else:
            # Unquoted: strip inline comments (# preceded by whitespace).
            idx = value.find(" #")
            if idx != -1:
                value = value[:idx].rstrip()
        if key == DATABASE_URL_ENV:
            if value.strip() and key not in os.environ:
                _warn_project_database_url(".env")
            continue
        if key not in os.environ:
            try:
                os.environ[key] = value
            except ValueError as exc:
                # Same guard as `load_global_config()`'s assignment: putenv
                # rejects an embedded NUL or `=` in the key/value with
                # ValueError. A hand-edited `.env` carrying one must skip that
                # line, not abort the whole loader (and with it every entry
                # point) before argv is dispatched.
                _module_logger.warning(
                    ".env key %r could not be set as an environment variable (%s); skipping",
                    key,
                    exc,
                )
            else:
                applied[key] = value
                if key == _CONFIG_FILE_ENV_VAR:
                    os.environ[_PROJECT_CONFIG_FILE_ENV_VAR] = value
    return applied


def _project_chose_config_file() -> bool:
    chosen = os.environ.get(_CONFIG_FILE_ENV_VAR)
    return chosen is not None and chosen == os.environ.get(_PROJECT_CONFIG_FILE_ENV_VAR)


def scratch_env(data_dir: Path) -> dict[str, str]:
    """This process's environment, for a hub command that must use only *data_dir*.

    For scripts and benchmarks that run ``refresh`` on a throwaway directory. The
    directory alone does not isolate them: a database address, from the environment or
    from ``config.toml``, would send the ``refresh`` to the operator's index in Postgres.
    ``config.toml`` has to be switched off for that, because a blank value does not
    outrank it.
    """
    return {
        **os.environ,
        _DATA_DIR_ENV_VAR: str(data_dir),
        DATABASE_URL_ENV: "",
        INDEX_VERSION_ENV: LOCAL_INDEX,  # a version needs that database
        _CONFIG_FILE_ENV_VAR: "",
    }


def resolve_global_config_path() -> Path | None:
    """Resolve the machine-global config file path.

    Honors ``PIPECAT_HUB_CONFIG_FILE`` if set to a non-blank value, else falls
    back to ``DEFAULT_CONFIG_PATH``. A *blank* override is "load nothing", not
    "use the default" — see the guard below. That override is invocation-scoped (hence its
    place in ``_INVOCATION_SCOPED_KEYS``, and its deliberate absence from
    ``_KNOWN_KEYS`` / ``config.toml.example`` / the README's Environment
    Variables table), but it is a real operator-visible capability, not merely
    a test seam — it is documented in docs/troubleshooting.md
    alongside ``PIPECAT_HUB_DEBUG_PROBE``. Reads ``DEFAULT_CONFIG_PATH`` via module-attribute
    lookup so a test-time ``monkeypatch.setattr(env_loading,
    "DEFAULT_CONFIG_PATH", ...)`` is observed. Returns ``None`` only when no
    override is set and ``DEFAULT_CONFIG_PATH`` itself is ``None`` (home
    directory could not be determined at import time) — callers must treat
    that the same as "no config file available", not an error.
    """
    raw_override = os.environ.get(_CONFIG_FILE_ENV_VAR)
    # Stripped once, and used stripped everywhere below. Testing `.strip()` for
    # blankness but building the `Path` from the raw value made a value with
    # surrounding whitespace (trivially produced by a `.env` line or a shell
    # heredoc) resolve to a path that includes the space, which then fails to
    # open and takes the *silent* missing-file branch — an explicitly-set
    # override loading nothing, with no warning. Every other `PIPECAT_HUB_*`
    # consumer in `shared/config.py` strips before use.
    override = raw_override.strip() if raw_override is not None else None
    if override is not None and not override:
        # Present but blank (`PIPECAT_HUB_CONFIG_FILE=` in a `.env`, or an
        # exported-but-empty shell var). Distinguished from *unset*: the
        # operator set the override, so falling through to DEFAULT_CONFIG_PATH
        # would load the very machine-global file they asked this invocation
        # not to use. Treated like every other unusable override — warn, load
        # nothing — matching docs/troubleshooting.md's documented contract.
        _module_logger.warning(
            "Ignoring %s: set but empty; no config.toml will be loaded "
            "(unset it to use the default location)",
            _CONFIG_FILE_ENV_VAR,
        )
        return None
    if override:
        # expanduser so a `~`-rooted override resolves to a real path instead
        # of a literal `~` directory that silently takes the missing-file
        # branch (no warning, no config).
        #
        # Guarded for the same reason DEFAULT_CONFIG_PATH's `Path.home()` is:
        # `expanduser()` raises RuntimeError when the home directory of the
        # named user can't be determined — `~nosuchuser/config.toml`, or a
        # bare `~` in a container with no passwd entry. An uncaught raise here
        # would crash *every* CLI command before argv is even dispatched,
        # violating this module's "entry points never crash on a bad config"
        # contract. Degrade to "no config file available" instead of silently
        # falling back to DEFAULT_CONFIG_PATH: the operator asked for a
        # specific file, and quietly reading a different one would be worse
        # than reading none.
        try:
            return Path(override).expanduser()
        except (RuntimeError, ValueError, OSError) as exc:
            _module_logger.warning(
                "Ignoring %s=%r: not a usable path (%s); no config.toml will be loaded",
                _CONFIG_FILE_ENV_VAR,
                raw_override,
                exc,
            )
            return None
    return DEFAULT_CONFIG_PATH


def _config_source_collides_with_dir(source_path: Path, candidate_dir: Path) -> Path | None:
    """Return a location of ``source_path`` inside ``candidate_dir``, or ``None``.

    The shared body behind :func:`config_collides_with_dir` (machine-global
    ``config.toml``) and :func:`dotenv_collides_with_dir` (project-local cwd
    ``.env``). Both config *sources* are equally real and equally destroyed by
    ``rmtree(candidate_dir)``, so they get one predicate rather than two
    hand-kept-in-sync ones — the same reason ``load_global_config()``'s own
    ``PIPECAT_HUB_DATA_DIR`` skip and ``cli.py``'s reset-path guard already
    share a single function.

    Checks *every* filesystem location ``source_path`` stands on while
    it resolves — the path as given plus each intermediate symlink hop, via
    :func:`shared.paths.resolution_chain` — because each of those is a
    directory entry ``rmtree(candidate_dir)`` would delete, and deleting any
    one of them severs the operator's path to their config. Checking only the
    two endpoints (as this function once did) misses the middle: a chain that
    enters ``candidate_dir`` and leaves again has both endpoints outside it
    while still being destroyed by the delete.

    The fully-resolved target is re-checked explicitly afterwards as a floor,
    since ``resolution_chain`` is bounded and truncates on a cycle.

    The path's *lexical* form (``abspath``: absolute and ``..``-collapsed, with
    no symlink dereference) is deliberately **not** among the checked
    locations. It is computed only as the fallback spelling for ``resolved``
    when full resolution fails. Collapsing ``..`` lexically names a location
    the kernel never visits — for ``<dirlink>/../config.toml`` the lexical form
    is a sibling of the *link*, not of its target — so testing it against
    ``candidate_dir`` would both miss real collisions and invent phantom ones.

    Returns ``None`` if nothing collides or the file doesn't exist — a
    nonexistent or unresolvable config source can't be protected from, matching
    the loader's own missing-file-silent contract.

    ``candidate_dir`` is normalized here (``expanduser`` +
    ``resolve(strict=False)``) rather than at the call sites: this is a
    safety-critical predicate that fails *open* (silent non-detection) when
    handed an unnormalized path, so it must not depend on every caller —
    present and future — getting that right. Normalization is idempotent, so
    callers that already normalize are unaffected.
    """
    config_path = source_path

    try:
        candidate_dir = Path(candidate_dir).expanduser().resolve(strict=False)
    except (ValueError, OSError, RuntimeError):
        candidate_dir = Path(os.path.abspath(candidate_dir))

    # Lexical: absolute + '..'/'.'-normalized, zero syscalls, zero symlink
    # deref. Kept only as the fallback spelling when full resolution fails —
    # never as an existence test (see the `is_file()` gate below).
    lexical = Path(os.path.abspath(config_path))

    # Target: full dereference — the floor beneath the chain walk, and the
    # mirror-image hazard in its own right (config path lives OUTSIDE
    # candidate_dir but is a symlink whose real content lives INSIDE it, so
    # rmtree destroys the actual config content, not just a path entry).
    #
    # RuntimeError is caught alongside ValueError/OSError: on Python <=3.12
    # `Path.resolve(strict=False)` raises RuntimeError — not an OSError
    # subclass — for a symlink loop. A `PIPECAT_HUB_CONFIG_FILE` pointing into
    # a loop would otherwise abort `refresh --reset-index` with an uncaught
    # traceback instead of degrading to "no collision detected", breaking this
    # project's "entry points never crash on a bad config" rule.
    try:
        resolved = config_path.resolve(strict=False)
    except (ValueError, OSError, RuntimeError):
        resolved = lexical

    # Existence is tested on the path *as the kernel resolves it*, not on its
    # lexically-collapsed spelling. `os.path.abspath` folds `..` away before
    # any symlink is expanded, so for a path like `<dirlink>/../config.toml`
    # the lexical form names a location that need not exist at all — and this
    # gate would short-circuit the whole deletion guard to "no collision" for a
    # config file that is genuinely inside `candidate_dir`.
    try:
        if not config_path.is_file():
            return None
    except (OSError, ValueError):
        # `is_file()` swallows OSError for most failures, but not every one on
        # every platform (e.g. ELOOP / ENAMETOOLONG on some libc versions).
        # An unstattable config path can't be protected; treat as absent.
        return None

    # Root-first, so the reported collision is the outermost path entry the
    # delete would take out — the most actionable one to name in the warning.
    for location in resolution_chain(config_path):
        if is_inside(location, candidate_dir):
            return location
    if is_inside(resolved, candidate_dir):
        return resolved
    return None


def config_collides_with_dir(candidate_dir: Path) -> Path | None:
    """Return an active-``config.toml`` location inside ``candidate_dir``, or ``None``.

    See :func:`_config_source_collides_with_dir` for the predicate. Returns
    ``None`` additionally when the active config path can't be resolved at all
    (no home directory). Shared by this module's own ``PIPECAT_HUB_DATA_DIR``
    skip below and ``cli.py``'s ``_delete_local_index_storage()`` reset-path
    guard, so both stay in lockstep on the same predicate.
    """
    config_path = resolve_global_config_path()
    if config_path is None:
        return None
    return _config_source_collides_with_dir(config_path, candidate_dir)


def dotenv_collides_with_dir(candidate_dir: Path) -> Path | None:
    """Return the active cwd ``.env``'s location inside ``candidate_dir``, or ``None``.

    The project-local sibling of :func:`config_collides_with_dir`. ``.env`` is a
    first-class config layer here (see :func:`load_cwd_dotenv`), so
    ``refresh --reset-index`` owes it the same deletion protection the
    machine-global ``config.toml`` already had. Without this, the single most
    natural way to write the hazard — a project ``.env`` containing
    ``PIPECAT_HUB_DATA_DIR=.`` — put the *whole working tree*, config file
    included, under ``shutil.rmtree``, and the ``config.toml`` guard never
    fired because the machine-global file was somewhere else entirely.

    The ``.env`` location is ``Path.cwd() / ".env"``, exactly as
    :func:`load_cwd_dotenv` computes it, so the file protected here is the
    file that was actually read. ``Path.cwd()`` is guarded for the same reason
    it is there: an unlinked working directory raises, and no cwd means no cwd
    ``.env`` — the "file absent" case, not an error.

    Deliberately *not* extended to refusing any data dir that merely contains
    the working directory when no ``.env`` is present: that is a policy change
    (an operator who ``cd``s into their own data dir before running
    ``--reset-index`` is indistinguishable from the hazard case), and the
    documented guarantee this restores is config preservation. The
    catastrophic-scope floors — filesystem root, home, ancestors of home —
    remain ``cli.py``'s ``_refuse_unsafe_data_dir()``'s job.
    """
    try:
        dotenv_path = Path.cwd() / ".env"
    except (OSError, ValueError, RuntimeError):
        return None
    return _config_source_collides_with_dir(dotenv_path, candidate_dir)


def load_env_layers() -> dict[str, ProvenanceLayer]:
    """Load every config layer below real env vars, in precedence order.

    The single bootstrap entry point: ``load_cwd_dotenv()`` (cwd ``.env``)
    then ``load_global_config()`` (machine-global ``config.toml``). Every
    entry point that constructs ``StorageConfig``/``HubConfig`` outside
    ``cli.py:main()`` — the dashboard scripts, ``scripts/smoke_check_removals.py``
    — calls this rather than hand-replicating the two-call ordering, so the
    contract is enforced by the code path instead of by convention.

    Returns the provenance map: for each ``PIPECAT_HUB_*`` key, the layer that
    supplied its FINAL NON-BLANK value (``env``, ``.env`` or ``config.toml``).
    A key whose final value is blank (empty after ``.strip()``) is omitted, so
    blankness is encoded in the map and no caller consults ``os.environ``.
    Callers that do not need it ignore the return value.

    The map is accurate for the FIRST call in a process only: the loaders write
    the keys they set into ``os.environ``, so a second call snapshots them as
    layer ``env``. Every entry point calls this once, before constructing any
    config (``main()`` stores the result in ``ctx.obj["env_provenance"]``).

    The individual loaders remain public for tests that exercise one layer.

    Side effect, process-wide and first: it installs the terminal-safe output
    boundary (:func:`terminal.install_output_escaping`): a log record factory
    whose records escape their message, traceback and stack text on read, and,
    unless a host replaced it, a ``sys.excepthook`` that escapes an uncaught
    traceback. It lives here because this is the one bootstrap every entry
    point already calls, before anything can log: the loaders' warnings name
    configured paths and entries, and an entry point that never configures
    logging prints them through ``logging.lastResort``. Idempotent.
    """
    install_output_escaping()
    env_layer = {k: v for k, v in os.environ.items() if k.startswith(_ENV_PREFIX) and v.strip()}
    dotenv_layer = load_cwd_dotenv()
    global_layer = load_global_config()
    merged: dict[str, str] = {}
    provenance: dict[str, ProvenanceLayer] = {}
    layers: tuple[tuple[ProvenanceLayer, dict[str, str]], ...] = (
        (LAYER_ENV, env_layer),
        (LAYER_DOTENV, dotenv_layer),
        (LAYER_CONFIG_TOML, global_layer),
    )
    for label, layer in layers:
        for key, value in layer.items():
            merged[key] = value
            provenance[key] = label
    return {key: label for key, label in provenance.items() if merged[key].strip()}


def _stringify_scalar_array(value: list[object], key: str, *, warn: bool = True) -> str | None:
    """Coerce a homogeneous scalar array to a CSV string, or None to skip.

    Losslessly equivalent to the existing CSV parser (`shared/config.py`)
    only when no stringified element contains a comma — that parser has no
    escaping/quoting syntax, so a comma-bearing element would otherwise split
    into multiple values on read-back.
    """
    stringified = [str(v) for v in value]
    if any("," in s for s in stringified):
        if warn:
            _module_logger.warning(
                "config.toml key %r: array element contains a comma, which the CSV "
                "parser cannot escape; skipping",
                key,
            )
        return None
    return ",".join(stringified)


def _coerce_config_value(key: str, value: object, *, warn: bool) -> str | None:
    """The string ``load_global_config`` sets for a raw config.toml value, or ``None`` (skipped).

    The one coercion rule: a scalar via ``str()``, a homogeneous scalar array
    joined with commas (no element may contain one); anything else is skipped. So
    is a version of the index that is not a string.
    ``warn`` is False for read-only callers that report the skip themselves.
    """
    if _environment_key(key) == INDEX_VERSION_ENV and not isinstance(value, str):
        if warn:
            _module_logger.warning(
                'config.toml key %r needs quotes, such as "1.20": without them TOML reads the '
                "number 1.2, which is another version; skipping",
                key,
            )
        return None
    if isinstance(value, list):
        if not _is_homogeneous_scalar_array(value):
            if warn:
                _module_logger.warning(
                    "config.toml key %r has a non-homogeneous or non-scalar array value; skipping",
                    key,
                )
            return None
        return _stringify_scalar_array(value, key, warn=warn)
    if isinstance(value, _SCALAR_TYPES):
        return str(value)
    if warn:
        # Name the actual type: this branch is reached by every non-scalar,
        # non-list TOML type, including the native date/time/datetime ones —
        # reporting "table" for a bare date sends the operator hunting for
        # a syntax problem they don't have.
        _module_logger.warning(
            "config.toml key %r has an unsupported value type (%s); skipping",
            key,
            type(value).__name__,
        )
    return None


def config_list_value(key: str, value: object) -> list[str] | None:
    """The list a raw config.toml value of list-valued ``key`` yields once loaded.

    Exactly what ``load_global_config`` (coercion) followed by
    ``shared/config.py`` (:func:`split_csv`) produce, so ``repos list`` and the
    writer agree with the reader. ``None`` means the loader skips the value.
    Never logs.
    """
    coerced = _coerce_config_value(key, value, warn=False)
    return None if coerced is None else split_csv(coerced)


def config_list_entries(value: object) -> list[str]:
    """Every entry a hand edit of config.toml would find in a list-valued ``value``.

    The lenient counterpart of :func:`config_list_value`: that one yields what the
    loader *uses* and is ``None`` for a value it skips whole (an array with a
    comma-bearing element, a mixed or nested array); this one yields what the file
    *holds*, for a caller that must name an entry the loader ignores. A scalar, or
    each scalar element of an array, goes through ``str()``; the entries are its
    :func:`split_csv` parts (what the CSV rule would read back) **and**, for an array
    element, the whole trimmed text when that differs (what the file literally holds,
    e.g. ``"bad,slug/repo"``), so a caller matching either spelling finds it. Non-scalar
    elements are dropped. Never logs, never ``None``.
    """
    is_array = isinstance(value, list)
    items = value if isinstance(value, list) else [value]
    entries: list[str] = []
    for item in items:
        if not isinstance(item, _SCALAR_TYPES):
            continue
        text = str(item).strip()
        parts = split_csv(text)
        entries.extend(parts)
        # A bare string is the CSV list itself; only an array element is one entry.
        if is_array and text and text not in parts:
            entries.append(text)
    return entries


def _file_kind(mode: int) -> str:
    """Human-readable name for a non-regular file's type, for warnings."""
    for predicate, name in (
        (stat.S_ISDIR, "directory"),
        (stat.S_ISFIFO, "named pipe (FIFO)"),
        (stat.S_ISSOCK, "socket"),
        (stat.S_ISCHR, "character device"),
        (stat.S_ISBLK, "block device"),
        (stat.S_ISLNK, "symbolic link"),
    ):
        if predicate(mode):
            return name
    return "not a regular file"


def _refuse(message: str, *args: object) -> str:
    """Log a trust refusal as a warning and return its text (the ``ConfigNotTrusted`` reason)."""
    # Callers pass each path through `shown_path`; the text is escaped at the
    # output boundary (the log record, `repos`' echo), never as a whole here,
    # so the remedy text stays readable and a path is never escaped twice.
    text = message % args
    _module_logger.warning("%s", text)
    return text


def _link_owner_refusal(config_path: Path, uid: int) -> str | None:
    """A refusal (logged) when any symlink on the config path was planted by another user.

    ``fstat`` on the opened file describes the *target*, never the link, so a
    foreign-owned symlink pointing at a victim-owned file would otherwise pass
    every check. Symlink mode bits are meaningless (0777 on Linux/macOS), so
    only ownership is tested — and symlinked config paths are otherwise
    allowed, since pointing the config at a dotfiles checkout is a legitimate
    setup.

    Every location on the resolution chain is ``lstat``'d, not just the final
    component: a foreign-owned *directory* symlink partway up the path (say
    ``~/.config`` itself) redirects the lookup exactly as effectively as a
    foreign-owned leaf, and every stat after that hop just follows it to a
    target tree that looks perfectly fine.

    ``config_path`` itself is appended as an independent floor rather than
    relied on being the chain's last element. The chain is best-effort by
    contract — bounded, and truncating on any per-component ``OSError`` — so a
    truncated or (as round 6 found) mis-seeded walk could otherwise silently
    drop the single most attackable component, the leaf the loader actually
    opened, and this guard would report "trusted" having examined none of it.
    Re-``lstat``ing one path is not worth making that failure mode possible.
    """
    chain = resolution_chain(config_path)
    seen: set[str] = set()
    locations: list[Path] = []
    for candidate in [*chain, config_path]:
        marker = str(candidate)
        if marker not in seen:
            seen.add(marker)
            locations.append(candidate)

    for location in locations:
        try:
            lst = os.lstat(location)
        except (OSError, ValueError):
            # Unstattable component: the open() already succeeded, so don't
            # invent a refusal from a check that couldn't be performed.
            continue
        if not stat.S_ISLNK(lst.st_mode):
            continue
        if lst.st_uid in (uid, 0):
            continue
        return _refuse(
            "Ignoring config.toml at %s: path component %s is a symlink owned by uid %d, "
            "not the current user (uid %d). Another local account could redirect this "
            "hub's settings.",
            shown_path(config_path),
            shown_path(location),
            lst.st_uid,
            uid,
        )
    return None


def _config_parent_refusal(config_path: Path, uid: int, *, resolved: Path) -> str | None:
    """A refusal (logged) when any directory on config.toml's path is another user's to rewrite.

    A per-file mode check cannot see this: write permission on a *directory*
    is what authorizes unlink-and-replace, so a ``0600`` file in a
    world-writable directory is still fully controllable by any local
    principal. World-writable **sticky** directories (``/tmp``) are exempt —
    the sticky bit is precisely what withdraws that unlink permission.

    The set of directories that must be trusted is "every directory that holds
    a path entry the lookup depends on". That is not the same as the ancestors
    of either endpoint, because a symlink hop moves the walk into a different
    tree: the ancestors of the *lexical* path stop being examined the moment
    a directory symlink is followed (``stat`` sees through it to a target that
    may be impeccably permissioned), and the ancestors of the *resolved*
    target never included the tree the walk came from. Write access on any
    directory in either tree is enough to substitute a hop and redirect the
    whole lookup.

    So the check is driven by :func:`shared.paths.resolution_chain`: every
    location the path stands on while resolving, and every ancestor of each,
    up to the filesystem root. The resolved parent is appended as a floor,
    since the chain walk is bounded and truncates on a cycle.

    The group-writable *warning* (allow, don't refuse) is emitted only for the
    two directories that directly hold the file — the lexical parent and the
    resolved one. A per-ancestor version would be noise on any machine with a
    group-writable dir anywhere in ``/``.

    ``resolved`` is where the lookup ends: ``paths.lookup_target(config_path)``,
    the one method that decides where ``open(path)`` lands. The reader
    (:func:`_config_fd_refusal`), :func:`check_config_write_target` and the
    writer all pass it, so there is no second (``realpath``) answer.
    """
    checked: set[str] = set()
    directories: list[tuple[Path, bool]] = []

    lexical_parent = Path(os.path.abspath(config_path)).parent
    real_parent = resolved.parent

    # Warn-worthy holders first, so the dedup set records them with
    # `warn_group=True` before the ancestor sweep can claim them with False.
    directories.append((lexical_parent, True))
    directories.append((real_parent, True))

    for location in resolution_chain(config_path):
        directories.extend((ancestor, False) for ancestor in location.parents)
    directories.append((real_parent, False))
    directories.extend((ancestor, False) for ancestor in real_parent.parents)

    for directory, warn_group in directories:
        marker = str(directory)
        if marker in checked:
            continue
        checked.add(marker)
        refusal = _config_dir_refusal(config_path, directory, uid, warn_group=warn_group)
        if refusal is not None:
            return refusal
    return None


def _config_dir_refusal(
    config_path: Path, parent: Path, uid: int, *, warn_group: bool
) -> str | None:
    """One directory's leg of :func:`_config_parent_refusal`."""
    try:
        pst = os.stat(parent)
    except (OSError, ValueError):
        # Unstattable directory: the open() already succeeded, so don't invent
        # a refusal from a check we couldn't perform.
        return None

    if pst.st_uid not in (uid, 0):
        return _refuse(
            "Ignoring config.toml at %s: its directory is owned by uid %d, not the "
            "current user (uid %d). Another local account could replace the file.",
            shown_path(config_path),
            pst.st_uid,
            uid,
        )
    if pst.st_mode & stat.S_IWOTH and not pst.st_mode & stat.S_ISVTX:
        return _refuse(
            "Ignoring config.toml at %s: its directory %s is world-writable without the "
            "sticky bit (mode %o), so any local account could replace the file. "
            "Run `chmod 755 %s` and retry.",
            shown_path(config_path),
            shown_path(parent),
            stat.S_IMODE(pst.st_mode),
            shown_path(parent),
        )
    if warn_group and pst.st_mode & stat.S_IWGRP and not pst.st_mode & stat.S_ISVTX:
        _module_logger.warning(
            "config.toml's directory %s is group-writable (mode %o); anyone in group %d "
            "can replace this hub's settings file. Consider `chmod 755 %s`.",
            shown_path(parent),
            stat.S_IMODE(pst.st_mode),
            pst.st_gid,
            shown_path(parent),
        )
    return None


def _open_config_fd(config_path: Path) -> int:
    """Open ``config_path`` read-only, without blocking on a special file.

    ``O_NONBLOCK`` is the load-bearing flag: a plain ``open()`` on a FIFO
    blocks in the kernel until a writer appears, so a ``config.toml`` that is
    (accidentally or maliciously) a named pipe would hang *every* invocation
    of every entry point before argv is dispatched. With ``O_NONBLOCK`` the
    open returns immediately and :func:`_config_fd_refusal` rejects the
    non-regular file. On a regular file the flag is a no-op.

    Raises ``OSError`` (``FileNotFoundError`` included) for the caller to
    classify — mirroring the exception surface the previous ``open("rb")``
    call had.
    """
    flags = os.O_RDONLY
    for flag_name in ("O_NONBLOCK", "O_CLOEXEC", "O_NOCTTY", "O_BINARY"):
        flags |= getattr(os, flag_name, 0)
    return os.open(config_path, flags)


def _config_fd_refusal(fd: int, config_path: Path) -> str | None:
    """A refusal (logged) when the opened config file can be controlled by another principal.

    ``config.toml``'s contents are promoted straight into ``os.environ``
    (``PIPECAT_HUB_DATA_DIR``, ``PIPECAT_HUB_EXTRA_REPOS``, the taint lists),
    so a file another user can write is a persistent, machine-wide injection
    point into every invocation.

    Checks, in order:

    * **Refuse** anything that is not a regular file (FIFO, socket, device,
      directory). Every platform: a config file is a plain file by contract,
      and the FIFO case would otherwise hang or mis-parse.
    * **Refuse** a file that is world-writable, or not owned by the current
      user (nor by root). Both are unambiguously wrong for a per-user config.
    * **Refuse** a *containing directory* that is world-writable without the
      sticky bit, or owned by a foreign non-root user: either lets another
      local principal unlink-and-replace the config file wholesale, which the
      per-file mode check alone cannot see. ``/tmp``-style world-writable
      **sticky** directories are exempt — the sticky bit is exactly what stops
      that unlink.
    * **Refuse** a symlinked config path whose *link* is owned by a foreign
      non-root user (checked with ``lstat``, which the file ``fstat`` cannot
      see through). The symlink itself is honoured otherwise: pointing
      ``~/.config/pipecat-context-hub/config.toml`` at a dotfiles checkout
      (GNU stow et al.) is a legitimate, common setup.
    * **Allow with a warning** for a group-writable file or directory.
      Distributions using user-private groups (RHEL/Fedora's ``umask 002``)
      create ``0664`` files whose group contains only the owner — refusing
      those would break a correctly-configured machine, so the operator is
      told rather than overruled.

    The ownership/mode checks are POSIX-only (Windows' ACL model is not
    described by these mode bits); the regular-file check is not.

    Takes the *file descriptor*, not the path, so the bytes later handed to
    ``tomllib`` are the bytes that were validated — closing the TOCTOU window
    a ``stat(path)``-then-``open(path)`` sequence leaves open.
    """
    try:
        st = os.fstat(fd)
    except OSError:
        # Should not happen on a live fd; the caller's read reports it.
        return None

    if not stat.S_ISREG(st.st_mode):
        return _refuse(
            "Ignoring config.toml at %s: not a regular file (%s); config.toml must be a plain file",
            shown_path(config_path),
            _file_kind(st.st_mode),
        )

    if os.name != "posix":
        return None

    uid = os.getuid()
    # Where the open landed, by the same kernel walk the writer uses. The open
    # already succeeded, so the walk fails only on a race or the hop bound;
    # a target it cannot prove is not trusted.
    try:
        resolved = lookup_target(config_path)
    except LookupMismatch as exc:
        return _refuse(
            "Ignoring config.toml at %s: cannot prove where its lookup lands (%s)",
            shown_path(config_path),
            redact_home_in_text(str(exc)),
        )
    refusal = _link_owner_refusal(config_path, uid) or _config_parent_refusal(
        config_path, uid, resolved=resolved
    )
    if refusal is not None:
        return refusal

    if st.st_uid not in (uid, 0):
        return _refuse(
            "Ignoring config.toml at %s: owned by uid %d, not the current user (uid %d). "
            "Another local account could control this hub's settings.",
            shown_path(config_path),
            st.st_uid,
            uid,
        )
    if st.st_mode & stat.S_IWOTH:
        return _refuse(
            "Ignoring config.toml at %s: it is world-writable (mode %o). "
            "Run `chmod 600 %s` and retry.",
            shown_path(config_path),
            stat.S_IMODE(st.st_mode),
            shown_path(config_path),
        )
    if st.st_mode & stat.S_IWGRP:
        _module_logger.warning(
            "config.toml at %s is group-writable (mode %o); anyone in group %d can change "
            "this hub's settings. Consider `chmod 600 %s`.",
            shown_path(config_path),
            stat.S_IMODE(st.st_mode),
            st.st_gid,
            shown_path(config_path),
        )
    return None


def _shadowed_exclusion_entries(
    key: str, config_value: object, active_value: str
) -> list[str] | None:
    """Entries in a config.toml exclusion list that the winning layer drops.

    Both sides are read by the reader's own rules: the config.toml value by
    :func:`config_list_value` (so a shape the loader wouldn't accept yields
    ``None`` rather than an error; this runs on a value that lost precedence
    before validation), the winning value by :func:`split_csv`. Entries
    compare by the setting's own matching rule, :func:`exclusion_folds.exclusion_fold`
    (the map ``SourceConfig.is_tainted`` also matches through: :func:`slug_key`
    for ``PIPECAT_HUB_TAINTED_REPOS``, exact for ``PIPECAT_HUB_TAINTED_REFS``), so
    an entry the winning list still honours under another spelling is not
    reported lost.

    ``None`` (unreadable shape — nothing can be said about what survived) is
    distinct from ``[]`` (read fine, and the winning layer's list covers every
    configured entry, so nothing was lost). Collapsing the two into one empty
    list made the caller warn that machine-global exclusions were "NOT in
    effect" in the superset case, where they demonstrably all are.
    """
    # Lenient only about strings: a scalar or array the loader would stringify
    # (an int, say) is not an exclusion list anyone wrote on purpose.
    is_strings = isinstance(config_value, list) and all(isinstance(v, str) for v in config_value)
    configured = (
        config_list_value(key, config_value)
        if isinstance(config_value, str) or is_strings
        else None
    )
    if configured is None:
        return None
    fold = exclusion_fold(key)
    active = {fold(entry) for entry in split_csv(active_value)}
    return sorted({entry for entry in configured if fold(entry) not in active})


def _is_homogeneous_scalar_array(value: list[object]) -> bool:
    if not value:
        return True
    first_type = type(value[0])
    if first_type not in _SCALAR_TYPES:
        return False
    return all(type(v) is first_type for v in value)


class ConfigNotTrusted(Exception):
    """The config file exists but must not be read.

    Raised by :func:`read_trusted_config` for every trust-predicate refusal and
    every open/read/decode failure. ``logged`` is True when the trust predicate
    already emitted its own warning, so the :func:`load_global_config` wrapper
    does not warn twice.
    """

    def __init__(self, reason: str, *, logged: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.logged = logged


def read_trusted_config(path: Path) -> str | None:
    """Read ``path`` through the loader's trust checks; the one shared reader.

    Returns ``None`` for a missing file. Raises :class:`ConfigNotTrusted` for a
    trust-predicate refusal or any open/read/decode failure. Invalid TOML is
    not this function's concern (see :func:`parse_global_config`).
    """
    try:
        fd = _open_config_fd(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        # `exc` is redacted, not just the path: OSError's own __str__ appends
        # the absolute filename, which would leak the home directory.
        raise ConfigNotTrusted(redact_home_in_text(str(exc))) from exc

    # `fd` ownership transfers to `os.fdopen` on *entry*, not on success:
    # `io.open` closes the descriptor itself when construction fails. Clearing
    # the flag beforehand is the correct handoff point. Until that call, this
    # function closes it on every path.
    fd_owned = True
    try:
        refusal = _config_fd_refusal(fd, path)
        if refusal is not None:
            raise ConfigNotTrusted(refusal, logged=True)
        fd_owned = False
        with os.fdopen(fd, "rb") as f:
            return f.read().decode("utf-8")
    except (UnicodeError, OSError, ValueError) as exc:
        raise ConfigNotTrusted(redact_home_in_text(str(exc))) from exc
    finally:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)


def check_config_write_target(path: Path) -> None:
    """Raise :class:`ConfigNotTrusted` when a NEW file at ``path`` would be refused.

    For a config file that does not exist yet (:func:`read_trusted_config`
    returned ``None``, which runs no path-level check): applies the reader's
    own path-level predicates to the lookup ``path`` takes, so the writer
    cannot create a file the reader would then ignore — a dangling symlink
    planted by another user, a world-writable non-sticky or foreign-owned
    directory anywhere on the resolution chain or the would-be target's
    ancestors. Directories that do not exist yet are skipped here (the writer
    creates them 0700); the file-level predicates (regular file, owner, mode)
    are the writer's to satisfy, since it creates the file itself.
    The would-be target's directories come from :func:`paths.lookup_target`
    (the kernel's hop-by-hop walk the writer also uses), not ``realpath``, so
    the check vets the file the writer would create even when called alone; a
    lookup the walk cannot prove (a ``..`` after a non-directory, say) is
    refused. POSIX only, like the predicates it reuses.
    """
    if os.name != "posix":
        return
    try:
        resolved = lookup_target(path)
    except LookupMismatch as exc:
        raise ConfigNotTrusted(f"{shown_path(path)}: {redact_home_in_text(str(exc))}") from exc
    uid = os.getuid()
    refusal = _link_owner_refusal(path, uid) or _config_parent_refusal(path, uid, resolved=resolved)
    if refusal is not None:
        raise ConfigNotTrusted(refusal, logged=True)


def config_key_spellings(names: Iterable[str]) -> dict[str, str]:
    """The top-level keys *names* of a config file: each setting, and how the file spells it.

    The one rule by which the loader and the writer find a setting in the file. On
    Windows, where a file can hold one setting in two spellings, the first one counts.
    """
    spellings: dict[str, str] = {}
    for name in names:
        key = _environment_key(name)
        spellings.setdefault(key if key.startswith(_ENV_PREFIX) else name, name)
    return spellings


def parse_global_config(path: Path) -> dict[str, object]:
    """Read ``path`` via :func:`read_trusted_config` and parse it as TOML.

    Settings are named as the environment names them (:func:`config_key_spellings`).
    A missing file yields ``{}``. :class:`ConfigNotTrusted` propagates;
    invalid TOML raises ``tomllib.TOMLDecodeError`` unwrapped.
    """
    text = read_trusted_config(path)
    if text is None:
        return {}
    data = tomllib.loads(text)
    spellings = config_key_spellings(data)
    for name in data.keys() - set(spellings.values()):
        _module_logger.warning(
            "config.toml key %r repeats a setting that is already there in another spelling; "
            "skipping",
            name,
        )
    return {key: data[name] for key, name in spellings.items()}


def load_global_config() -> dict[str, str]:
    """Load ``PIPECAT_HUB_*`` keys from the machine-global ``config.toml``.

    Only sets variables not already in ``os.environ`` (first-writer-wins,
    same as `load_cwd_dotenv`). A missing file returns silently. Malformed or
    unreadable files log a warning and never raise. Returns the keys actually
    set, mapped to the value set.

    A file that a cwd ``.env`` named is no more trusted than that ``.env``, so it
    cannot set the database address either.
    """
    applied: dict[str, str] = {}
    config_path = resolve_global_config_path()
    if config_path is None:
        # Home directory couldn't be determined at import time (see
        # DEFAULT_CONFIG_PATH above) and no PIPECAT_HUB_CONFIG_FILE override
        # is set. Nothing to load; the warning was already logged once, at
        # import time.
        return applied
    try:
        data = parse_global_config(config_path)
    except ConfigNotTrusted as exc:
        if not exc.logged:
            _module_logger.warning(
                "Failed to read config.toml at %s: %s",
                shown_path(config_path),
                exc.reason,
            )
        return applied
    except tomllib.TOMLDecodeError as exc:
        _module_logger.warning(
            "Failed to read config.toml at %s: %s",
            shown_path(config_path),
            redact_home_in_text(str(exc)),
        )
        return applied

    loaded = 0
    for key, value in data.items():
        if not key.startswith(_ENV_PREFIX):
            if isinstance(value, dict):
                # A TOML *table* header, not a stray scalar. Settings written
                # under `[some_table]` are dropped wholesale, and naming only
                # the table would leave the operator with no idea which of
                # their settings went missing — so name the nested
                # PIPECAT_HUB_* keys explicitly. This is a likely first-attempt
                # TOML mistake (section headers are the format's idiom).
                nested = sorted(k for k in value if _environment_key(k).startswith(_ENV_PREFIX))
                if nested:
                    _module_logger.warning(
                        "config.toml table %r is not read; %s must be top-level "
                        "key(s), not nested under a section header — skipping",
                        key,
                        ", ".join(repr(k) for k in nested),
                    )
                    continue
            _module_logger.warning("config.toml key %r is not a PIPECAT_HUB_* var; skipping", key)
            continue
        # Invocation-scoped first: these keys are deliberately absent from
        # `_KNOWN_KEYS`, so checking typos first would emit two contradictory
        # warnings in sequence ("typo?; setting it anyway" immediately
        # followed by "invocation-scoped; skipping") for the same key.
        if key in _INVOCATION_SCOPED_KEYS:
            _module_logger.warning(
                "config.toml key %r is invocation-scoped, not machine config; skipping",
                key,
            )
            continue
        if os.environ.get(key, "").strip():
            # Deliberately *not* `key in os.environ`: a blank/whitespace-only
            # higher-layer value is inert, because every consumer in
            # `shared/config.py` reads its var as
            # `os.environ.get(NAME, "").strip()` and falls back to the field
            # default when that is empty. Treating `PIPECAT_HUB_DATA_DIR=`
            # as "present" would skip config.toml's value as shadowed while
            # the shadowing value itself does nothing — so neither layer
            # applies. Blank therefore means absent here, matching the
            # consumers.
            #
            # This applies uniformly, list-valued keys included
            # (`PIPECAT_HUB_EXTRA_REPOS`, `PIPECAT_HUB_TAINTED_REPOS`/`_REFS`),
            # and that is deliberate rather than an oversight for that key
            # class: those consumers read
            # `split_csv(os.environ.get(NAME, ""))`, so a blank yields the
            # empty list — bit-for-bit the same result as the key being unset.
            # A blank list key is therefore inert in exactly the same sense as
            # a blank scalar, and the "neither layer applies" outcome above is
            # the same one. The cost is real but is the lesser one: an operator
            # writing `PIPECAT_HUB_EXTRA_REPOS=` in a project `.env` to narrow
            # an inherited machine-global list to empty does not get that (the
            # `config.toml` list still wins); the remedy is to omit the repo
            # list rather than blank it, or to taint the unwanted entries.
            # Making blank shadow *only* for list keys was considered and
            # rejected: it splits one precedence rule into two by key class,
            # and the intent argument ("an explicit blank is a deliberate
            # override") is exactly as true for `PIPECAT_HUB_STALE_AFTER_DAYS=`,
            # where the uniform rule was already settled the other way and is
            # pinned by `TestBlankHigherLayerValueDoesNotShadow`.
            #
            # A real env var or cwd .env already won this key — nothing this
            # config.toml value could do (including a DATA_DIR collision
            # warning below) is actually going to apply, so don't validate
            # or warn about a value that was never eligible to be used.
            #
            # Exception: exclusion controls. Precedence is uniformly
            # first-writer-wins (a higher layer replaces, it does not union),
            # so a shadowed taint list means a deliberate machine-global
            # exclusion is silently not in effect this run. Say so.
            if key in _EXCLUSION_KEYS:
                lost = _shadowed_exclusion_entries(key, value, os.environ[key])
                if lost:
                    # Name the entries, not just the key: "your taint list is
                    # shadowed" is not actionable, "these repos are no longer
                    # excluded this run" is. This is the mitigation for the
                    # `.env`-clears-the-taint-list hazard that is compatible
                    # with the plan's uniform first-writer-wins precedence
                    # (a union would not be — see dev plan Objective:
                    # "whole-string override, not a list merge").
                    _module_logger.warning(
                        "config.toml key %r is shadowed by a higher-precedence layer "
                        "(real env var or cwd .env); these machine-global exclusions are "
                        "NOT in effect for this run: %s",
                        key,
                        ", ".join(shown(entry) for entry in lost),
                    )
                elif lost is None:
                    # The shadowed value's shape isn't one this loader reads
                    # (it lost precedence before coercion, so it was never
                    # validated). Nothing can be said about which exclusions
                    # survived, so keep the conservative wording.
                    _module_logger.warning(
                        "config.toml key %r is shadowed by a higher-precedence layer "
                        "(real env var or cwd .env); the machine-global exclusion list "
                        "is NOT in effect for this run",
                        key,
                    )
                else:
                    # Read fine, and every configured entry is also in the
                    # winning layer's list — the superset case. "NOT in effect"
                    # here would be simply false: each excluded repo is still
                    # excluded. Same reasoning as the blank-higher-layer case
                    # above, which likewise refuses to claim a loss that didn't
                    # happen (`test_blank_exclusion_list_emits_no_shadow_warning`).
                    # Still warned rather than silent: the operator's
                    # machine-global list is genuinely not the one in force, and
                    # editing it this run would have no effect.
                    _module_logger.warning(
                        "config.toml key %r is shadowed by a higher-precedence layer "
                        "(real env var or cwd .env), but every exclusion it names is "
                        "still covered by that layer; edits to the machine-global list "
                        "will not apply this run",
                        key,
                    )
            continue

        if key == DATABASE_URL_ENV and _project_chose_config_file():
            _warn_project_database_url("the config file that .env names")
            continue

        coerced = _coerce_config_value(key, value, warn=True)
        if coerced is None:
            continue

        if key == _DATA_DIR_ENV_VAR:
            try:
                candidate_dir = Path(coerced).expanduser().resolve(strict=False)
            except (ValueError, OSError, RuntimeError) as exc:
                # `exc` is redacted for the same reason the read-failure
                # warnings above are: `Path.resolve()`'s OSError/RuntimeError
                # text embeds the absolute path it was resolving (symlink loop,
                # ELOOP, ENAMETOOLONG), which puts the operator's home
                # directory — and OS username — straight into a startup log
                # line operators are asked to paste into bug reports.
                _module_logger.warning(
                    "config.toml key %r has a value that is not a usable path (%s); skipping",
                    key,
                    redact_home_in_text(str(exc)),
                )
                continue
            colliding_config_path = config_collides_with_dir(candidate_dir)
            if colliding_config_path is not None:
                _module_logger.warning(
                    "config.toml key %r would relocate the data dir to contain the "
                    "active config file (%s); skipping",
                    key,
                    shown_path(colliding_config_path),
                )
                continue

        if key not in _KNOWN_KEYS:
            # Warn, don't skip: an unrecognized key is far more often a typo
            # (`PIPECAT_HUB_DATADIR`) than a genuinely newer setting, but
            # skipping would break a config.toml written for a newer hub.
            #
            # Deliberately the *last* gate before the assignment, for the same
            # reason `_INVOCATION_SCOPED_KEYS` is checked before `_KNOWN_KEYS`:
            # "setting it anyway" must not be printed above a shadow / type /
            # collision warning that then skips the key, which would make the
            # pair contradict each other.
            _module_logger.warning(
                "config.toml key %r is not a recognized PIPECAT_HUB_* setting "
                "(typo?); setting it anyway",
                key,
            )

        try:
            os.environ[key] = coerced
        except ValueError as exc:
            _module_logger.warning(
                "config.toml key %r could not be set as an environment variable (%s); skipping",
                key,
                exc,
            )
            continue
        applied[key] = coerced
        loaded += 1

    if loaded:
        _module_logger.info("Loaded %d key(s) from %s", loaded, shown_path(config_path))
    return applied
