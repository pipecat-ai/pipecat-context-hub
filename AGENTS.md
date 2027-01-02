# Agents Guide

Project conventions and decisions for AI coding agents working on this codebase. Local-first MCP server providing Pipecat docs, examples, and API context.

## Stack

- **Python 3.11+** (no upper cap; CI covers 3.12 and 3.14), `uv` package manager, `hatchling` build
- **Embeddings:** `all-MiniLM-L6-v2` (ONNX Runtime, local, CPU)
- **Vector store:** ChromaDB | **Keyword index:** SQLite FTS5 | **Optional, for both:** Postgres with pgvector (`PIPECAT_HUB_DATABASE_URL`)
- **AST parsing:** Python `ast` module + `tree-sitter` (TypeScript/TSX)
- **Transport:** stdio (default) or stateless HTTP (`serve --transport http`), MCP JSON-RPC

## Commands

```bash
uv run pytest tests/ -v                             # full test suite
uv run ruff check src/ tests/                       # lint
uv run mypy src/ tests/                             # type check
uv run pipecat-context-hub refresh                  # incremental rebuild
uv run pipecat-context-hub refresh --force          # full re-ingest + compacts the vector graph; prefer it after a pipecat upgrade
uv run pipecat-context-hub refresh --force --reset-index  # recover unhealthy local Chroma state
uv run pipecat-context-hub refresh --framework-version v0.0.96  # index framework at a specific tag
uv run pipecat-context-hub refresh --framework-version head     # ...or at its default branch (default: latest release tag)
uv run pipecat-context-hub serve                    # start MCP server (`start` is an alias)
uv run pipecat-context-hub serve --transport http   # same over HTTP, http://127.0.0.1:8000/mcp (no auth; docs/cli.md)
uv run pipecat-context-hub builds create --version 1.19  # shared hubs, Postgres only: build, check and publish one version (or head); `builds show [--json]` lists them (docs/cli.md)
uv run pipecat-context-hub builds fetch-models      # download the two models, for a machine that only serves versions
uv run pipecat-context-hub install --print-config   # show MCP client config; change nothing
uv run pipecat-context-hub repos list [--groups]    # effective repos (default/catalog/unlisted) and the catalog groups
uv run pipecat-context-hub repos add <slug>         # edit PIPECAT_HUB_EXTRA_REPOS in config.toml, or the file PIPECAT_HUB_CONFIG_FILE names (--unlisted, --group NAME, --config-only); also `remove`
uv run pipecat-context-hub audit extract -i <transcripts> --out <dir> [--since YYYY-MM-DD] [--anonymize]  # participant: scrubbed share/ bundle + tarball; sends nothing
uv run pipecat-context-hub audit gist <dir> [--yes] [--allow-empty]  # secret (unlisted) gist of share/; preview without --yes (also: repack, discard, ingest)
just catalog-regen                                  # regenerate .env.example / docs from data/repo_catalog.toml (--check, --bump-verified)
just catalog-health                                 # network: flag private/missing/archived/renamed catalog repos (weekly in catalog-health.yml)
just catalog-curate                                 # network, report-only: per-repo stats + code-search vendor candidates (needs a GitHub token)
```

Exit codes: `catalog-health` 0 all ok, 1 a private/missing/archived/renamed
entry, 2 only inconclusive lookups (rate limit, 5xx, network), 3 catalog
unloadable. `catalog-curate` 0 complete report, 1 no GitHub token, 2 report
printed but incomplete (search failed, capped or malformed; a repo's stats
unreadable or its tree truncated), 3 catalog unloadable.

Installed alongside `pipecat-ai[cli]`, every command is also reachable as
`pipecat context-hub <command>` — the same click group, bridged into the Pipecat CLI by
`plugin.py`. See "Typer bridge" below.

Use `refresh --force --reset-index` when the persisted local Chroma index is
unhealthy and needs a clean rebuild.

`refresh`'s repo-cleanup pass warns instead of deleting by default: a repo
absent from *this invocation's* config (but possibly configured elsewhere —
e.g. `config.toml` shadowed by a narrower project `.env`) has its indexed
records left in place, with a warning naming the repo and record count. Pass
`--prune`, or set `PIPECAT_HUB_PRUNE=1` (invocation-scoped only — not
readable from `config.toml`), to actually delete that data. Tainted repos
(`PIPECAT_HUB_TAINTED_REPOS`) are always cleaned up regardless of `--prune`.

`refresh` refuses to start with under 5 GB free on the data-dir volume;
`PIPECAT_HUB_MIN_FREE_GB` (invocation-scoped like `PIPECAT_HUB_PRUNE`) changes
the threshold, `0` disables it.

Every MCP tool is also a **one-shot CLI subcommand** (same handlers, JSON on
stdout, logs on stderr — see `cli_query.py`):

```bash
uv run pipecat-context-hub --version                        # package version; no index/model load
uv run pipecat-context-hub check-deprecation PipelineTask   # <1s (no model load)
uv run pipecat-context-hub check-deprecation PipelineTask --at-version 2.0.0  # lifecycle at a version
uv run pipecat-context-hub check-deprecation trigger_user_turn_stopped  # bare member name: no verdict, lists qualified candidates
uv run pipecat-context-hub status                           # index health; <1s
uv run pipecat-context-hub search-api "WebsocketServerParams" --limit 3   # ~3s (loads models)
uv run pipecat-context-hub search-docs "TTS + STT"
uv run pipecat-context-hub get-doc --path /api-reference/server/frames/system-frames.md
```

Exit codes (`shared/exit_codes.py`): 0 success, 1 invalid input (also
`refresh`'s low-disk refusal, and `--reset-index` when index files survive its delete), 2 index missing, empty, unreadable or incompatible
(stderr says what to run; `refresh` also exits 2 when a fatal index error, such as
a tripped HNSW write guard or a compaction swap that left no `latest`, stops it; when
its open cannot restore an interrupted compaction, finds the keyword database
corrupt or with an unusable schema, or, even with `--force`, finds it missing or empty
beside vector records, saying to run `refresh --force --reset-index`; and,
without `--force`, when the vector collection is missing or empty beside a populated
keyword index: it leaves the vector half untouched and says to run `refresh --force`),
75 a `refresh` is rewriting the index (stderr says to retry in 60-120 seconds;
`refresh` itself also exits 75 when another `refresh` or a reader holds a lock that it needs). A parity test (`tests/unit/test_cli_query.py`) enforces that
every MCP tool has a CLI command.

A `justfile` is also available as a task runner:

```bash
just check              # lint + format check + typecheck
just test               # run tests on 4 processes (`just test -n 0` for one)
just audit              # pip-audit + bandit
just sbom               # generate CycloneDX SBOM
just benchmark-stability  # opt-in refresh/serve/search stability benchmark
just benchmark-rerank     # opt-in reranker batch size/thread comparison
just benchmark-rerank-window  # opt-in: best-matching window vs first 1,000 characters; run after changing rerank_window.py or cross_encoder.py
just benchmark-http-load  # opt-in load test of `serve --transport http`
just dashboard-refresh  # refresh index + rebuild all dashboard data
just dashboard-build    # rebuild dashboard data without re-indexing
just dashboard-serve    # serve dashboard on localhost:8765
```

## Config Sourcing

`PIPECAT_HUB_*` settings resolve in three layers, first-writer-wins: real env
vars > cwd `.env` > `~/.config/pipecat-context-hub/config.toml` (machine-global,
optional, see `config.toml.example`; `PIPECAT_HUB_CONFIG_FILE` overrides the path, `repos add|remove` included) > `HubConfig` field defaults. Every entry
point — `cli.py:main()`, the dashboard scripts, `scripts/smoke_check_removals.py`
— calls `shared/env_loading.py`'s `load_env_layers()` (which runs
`load_cwd_dotenv()` then `load_global_config()`) before constructing config, so
they all resolve identically. It also has one process-wide side effect, first:
it installs the terminal-safe output boundary (`shared/terminal.py`'s
`install_output_escaping`: a log record class and, unless a host replaced it,
`sys.excepthook`), since it is the one bootstrap every entry point already calls
before anything logs; tests reset both around every test
(`tests/conftest.py::_stdlib_output_hooks`). Don't hand-replicate the two calls in a new entry
point — a source-parity test (`tests/unit/test_config.py`) fails if you do. `PIPECAT_HUB_DATABASE_URL` can hold a password: `StorageConfig` keeps it as a
`SecretStr`, and only `describe_database()` may be shown. Full precedence
details and the Windows lookup path: `docs/configuration.md`'s "Config precedence"
section (the variable table sits just above it).

`PIPECAT_HUB_DATABASE_URL` is the one key that a project cannot set: `load_cwd_dotenv()` skips it,
and `load_global_config()` does too when the cwd `.env` named the config file. Both loaders compare
a key only as `_environment_key()` returns it: Windows ignores the case of variable names. `config_key_spellings()` finds a
setting in `config.toml` by that rule, for the loader and the writer. A script that must
use only its own data dir takes its environment from `scratch_env()`, because the data dir alone
no longer isolates a `refresh`.

## Pipecat Version of a Chunk

`pipecat_version_pin` says which Pipecat version a chunk is for. Three places decide it:

- `framework_release` in `pipecat_versions.py` decides which release the framework commit is, or how
  many commits it is past one, as a `FrameworkVersion`. `refresh` and `builds create` each ask it once,
  after the fetch. Both ingesters, `indexed_framework_version` and the skip check all use this one
  `FrameworkVersion`, also if it says that no release is known. The skip check compares it with the
  label stored under `repo_version_key`, because a tag can be added to a commit that is indexed already.
- `PipecatVersions` in `pipecat_versions.py` labels the chunks, for both ingesters. Of a checkout past a
  release, examples get that release and API source gets none. In other repos, a file gets the
  `pipecat-ai` requirement of the nearest dependency file, from its own directory up, and only one
  without an environment marker counts (`_pipecat_pin`). An example file without one gets the
  `@pipecat-ai/client-js` version that its example asks for. Anyone who can commit to an indexed repo
  writes these files, so every version goes through `_usable`, and whatever cannot be parsed is none.
- `compute_version_compatibility` in `rerank.py` compares it with the user's version.

## Storage Backends

The default index is Chroma plus SQLite; Postgres is opt-in. `tests/unit/test_postgres_index.py`
holds the two to the same answers. Its database tests are skipped unless
`PIPECAT_HUB_TEST_DATABASE_URL` names a server with pgvector (CI provides one), so set it
when you touch `services/index/`:

```bash
docker run -d --rm -e POSTGRES_PASSWORD=test -p 127.0.0.1:5432:5432 pgvector/pgvector:pg18
export PIPECAT_HUB_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5432/postgres
```

A change to the filters, tokenizer or scoring in `fts.py` or `vector.py` needs the same change in
`postgres.py` (it takes the filter keys from `vector.py`'s `EXACT_FILTER_KEYS` / `POST_FILTER_KEYS`;
`source_url` is in neither, because `IndexQuery` allows it only with `filter_only`).
A change to its tables, or to what they hold, needs a new `_FORMAT`.

An example README is stored once, in a table of its own, in both storages. The ingesters still put it
into `readme_content` of every chunk's metadata, and the storage takes it out: `readmes.py` alone
decides the key and the stored form. Only a lookup by `chunk_id` returns it. At every commit, each
`readme_id` has its README, and each README has a chunk that refers to it (in Postgres the second
holds once a build is published). So a new write writes the README first, and a new delete in
`fts.py` runs `_SWEEP_READMES_SQL` in its transaction; `upsert` does so only if a row lost its README.
The one exception: a hub before 0.11.0 that writes to a converted file can leave a README that no
chunk refers to, until the next delete or `convert_readmes`. That method is for indexes that such a
hub wrote, and `refresh` calls it at every open.

Versioned builds (`builds/`, `services/index/postgres_versions.py`) share the database with the
`local` index of `refresh`: each version is an address of its own. They never use the live build as a
start, `_settle_sources` or `SourceConfig.effective_repos`, and any ingest error fails them. What
decides their content is the lock alone, and `builds/choose.py`'s `choose_lock` alone decides which
lock: from a file, the stored one, or the sources now. It checks the one it chose, wherever it came
from. A frozen version follows no branch: it is built from its stored lock, or looked up only as of
the first later release. If its lock is refused, a version that has ended is frozen all the same.
`_create` freezes one that has a row before it downloads the models and takes the lock that builds share.
Only a lock from the newest commits sets `checked_at`. `publish_version` locks the row of the version
and refuses if its state changed, so a freeze needs no other lock. `VersionIndexStore` and `confirm_up_to_date` take the row
that the run read, and refuse a version that has changed since. A command that writes reads with
`read_versions(to_write=True)`, which checks the owners of the tables before it reads them, but
after it has looked whether they exist. A table that builds share goes into `_SHARED_TABLES`, and is
created in `_prepare` under the `pipecat_hub:setup` lock, because `refresh` and a versioned build hold
different write locks. A versioned build drops the unused builds of every version, never those of `local`. The metadata keys that `refresh` and the builder both write
are in `shared/index_metadata.py`. An answer from a version (`IndexReader.served_version`) must not
advise `refresh`, which never changes one; for the models, `model_loading.download_command` names
the command.

Four rules, each enforced in one place:

- What a `refresh` with Postgres may publish: `cli.py`'s `_settle_sources`, just before `publish()`
  (a versioned build is published only by `publish_version`, after its own checks). Every
  source is complete at the revision its marker names, or as it is in the live build, or absent
  with its marker and all other metadata about it (`_FRAMEWORK_PROVENANCE_METADATA_KEYS` and
  `repo_version_key` are the framework's), and none is excluded. An interrupted refresh is dropped,
  never continued. An error, not a count, says that an ingest failed, so an ingester reports every
  file that it cannot read and every directory that it cannot list, and the docs crawler a text
  without a page. An empty build goes live too, unless `_keep_live_index`, right after it, finds
  that only failures made it empty or that the live build has another `_FORMAT`;
  `PostgresServingIndex._latest_reader` alone says that a build without records is no index. An
  error handler around an index write must let `FatalIndexError` through.
- One tool call reads one build: `PostgresServingIndex.one_call`, around the whole call in
  `create_server`. Reads whose results are combined go in `one_state`, which also fails when a
  caller swallowed the refusal of one of them (`indexed_repos` does). The deprecation map is loaded for the build that the call reads, never cached
  for the server. A read of a table that all builds share goes through `_BuildReader.shared_rows`,
  so that it fails once the build is dropped.
- Searches, and the read of a whole file for `get_example`, use at most `_SEARCH_CONNECTIONS` of
  the pool: `_Snapshot._search`. Add no slow read that goes around it.
- A name in a query never finds an object that another database user put in a schema that both can
  use: `_configure` sets the search path to `pg_catalog, pg_temp` before any other statement. So
  write pgvector's schema before each of its names: `{pgvector}.vector`,
  `OPERATOR({pgvector}.<=>)`. Take that schema only from `_checked_pgvector` (through
  `_find_pgvector` for the writer and `_live_build` for readers): the owner of the schema or of the
  extension could put something else under the name, so both must be the hub's own user, a superuser
  or the owner of the database, or for a reader the owner of `pipecat_hub`. Keep the types of the
  arguments exactly pgvector's, or an overload by someone who may write to that schema could fit better. The objects of the schema `pipecat_hub` are named with it. The writer
  uses them only if its own user or a superuser owns the schema and the shared tables
  (`_refuse_unsafe_objects`, before its first write; a new shared table goes into that check).
  Readers do not check: they may be another user, and trust the owner of the index.

In `postgres.py`, `_location()` alone decides whether an address is accepted and what is shown of
it. A message that reaches an MCP client never quotes the driver: use `_unavailable()`, which logs
what it said.

## MCP Tools — Multi-Concept Queries

When calling search tools (`search_docs`, `search_examples`, `search_api`, `get_code_snippet`), use ` + ` or ` & ` to search for multiple concepts at once:

```
search_docs("TTS + STT")
search_examples("idle timeout + function calling + Gemini")
search_api("BaseTransport + WebSocketTransport")
```

Each concept is searched independently and results are interleaved for balanced coverage. Do NOT stuff multiple concepts into a single natural-language query — that clusters results around whichever concept dominates the embedding.

## Example Search Filters

`search_examples` supports domain and language filters to reduce noise:

- `domain="backend"` — Python pipeline/bot code only
- `domain="frontend"` — JS/TS client code only
- `domain="config"` — YAML/TOML/JSON config
- `domain="infra"` — Docker/CI infrastructure
- `language="python"` — filter by programming language
- `language="typescript"` — filter by programming language
- `execution_mode="local"` / `"cloud"` — inferred from capability tags
- `foundational_class=…` — legacy filter; only pre-reorg examples carry it, so
  it silently excludes new-layout examples. Prefer `domain`/`tags`.
- Combine: `search_examples("TTS pipeline", domain="backend", language="python")`

## Versioning

The version lives in **two places** — both must be updated together on every release:

1. `pyproject.toml` → `[project].version`
2. `src/pipecat_context_hub/server/main.py` → `_SERVER_VERSION`

A test (`tests/unit/test_server.py::TestVersionConsistency`) enforces they match.
The release tag must be `v<that version>` — the Release workflow
(`.github/workflows/release.yml`) refuses to publish to PyPI on a mismatch.

## Project Layout

```
src/pipecat_context_hub/
├── cli.py                    # CLI entry point (serve + refresh)
├── cli_query.py              # One-shot query subcommands (the MCP tools as shell commands)
├── cli_install.py            # `install` — register the MCP server with a coding agent
├── cli_audit.py              # `audit extract|repack|gist|discard|ingest` — review how agents used Context Hub in real sessions (participant side is the CLI alone; the skill adds organizer judgment)
├── cli_repos.py              # `repos list|add|remove` — edit PIPECAT_HUB_EXTRA_REPOS in config.toml (check order, shadow refusal, hand-edit advice naming the resolved config path, `parseable = false` add warning)
├── cli_builds.py             # `builds create|show|fetch-models` — versioned builds for shared hubs (hidden group; exit codes)
├── builds/                   # lock.py (one commit per source, its digest and strict parser), sources.py (data/hosted_sources.toml), resolve.py (version to lock: release tags from `ls-remote`, listed before and after the branches), choose.py (`choose_lock`: which lock a run builds, and the one check of it), builder.py (fills, checks and publishes one build), checks.py (the checks, and `Report` with its one reader), versions.py (the public versions.json)
├── data/hosted_sources.toml  # what every versioned build is made from: the docs repo with its branches, the repos, the check searches; the only list of them
├── data/repo_catalog.toml    # curated public repos by vendor/topic; source for generated .env.example / docs sections
├── plugin.py                 # Typer bridge: mounts this CLI as `pipecat context-hub`
├── shared/                   # Pydantic data contracts, interfaces, config
│   ├── types.py              # Pydantic models (MCP I/O, chunks, evidence); shared description constants (BARE_NAME_RULE, SEARCH_DOCS_AREA_EXAMPLES, GET_DOC_PATH_RULE, GET_DOC_SECTION_NOTE)
│   ├── config.py             # HubConfig + env-aware computed fields
│   ├── env_loading.py        # load_env_layers (the bootstrap every entry point calls) = load_cwd_dotenv + load_global_config — three-layer precedence; returns the layer provenance map; read_trusted_config / parse_global_config / check_config_write_target (the one trust seam), config_list_value (the one list rule: what the loader uses) / config_list_entries (its lenient view: what the file holds, for naming an entry the loader skips)
│   ├── config_writer.py      # update_extra_repos — atomic, comment-preserving (tomlkit) edit of PIPECAT_HUB_EXTRA_REPOS through the reader's trust seam
│   ├── repo_catalog.py       # load_catalog / parse_catalog (schema + invariants); member_skip_reason / actionable_members — the one group-member eligibility rule (`repos add --group` and the corpus hint skip tainted and `parseable = false`; `for_removal=True`, used by `repos remove --group`, skips tainted only)
│   ├── repo_access.py        # clone_failure_message — the one "Failed to clone/fetch <slug>: <exc>" message, plus the access hint when a git CommandError in the exception chain carries a GitHub refusal in its stderr (the clone target removed; no other exception's text counts; `_ACCESS_PATTERNS` is the one pattern list) (GitHub shows an unreadable private repo as not found); cli.py and github_ingest.py both call it
│   ├── repo_slug.py          # REPO_SLUG_RE / is_valid_repo_slug / slug_key / dedupe_slugs — the one owner/repo grammar, the one slug identity (casefolded; every default/taint/dedupe/writer/catalog comparison) and the one slug-list dedupe (leaf: ingester, catalog, repos, writer)
│   ├── exclusion_folds.py    # EXCLUSION_FOLDS / exclusion_fold — the one per-key entry fold for the taint lists (slug_key for repos, exact for refs; unknown key raises); SourceConfig and the loader's shadowed-exclusion warning both use it; taint_matcher — the one taint-matching rule (SourceConfig.is_tainted and corpus_hint)
│   ├── env_keys.py           # EXTRA_REPOS_ENV / TAINTED_REPOS_ENV / TAINTED_REFS_ENV / split_csv — the list-key literals and CSV rule (leaf: config model and env loader both import it)
│   ├── repo_catalog_render.py # pure renderers + splice for the generated catalog sections; `python -m` entry behind `just catalog-regen`
│   ├── interfaces.py         # IndexWriter/Reader (a search reads through `IndexReader.snapshot()`), ServingIndex (`one_state()` for several synchronous reads whose results are combined), Retriever, Ingester; FatalIndexError (ingesters re-raise: stops refresh), IndexUnavailableError (message for the caller)
│   ├── tracking.py           # Runtime helpers (IdleTracker)
│   ├── reranker.py           # probe_reranker — shared serve/CLI reranker startup decision
│   ├── index_metadata.py     # the metadata keys that refresh and builds create both write (run_metadata, repo_sha_key, ...), ServedVersion, rebuild_command
│   ├── model_loading.py      # download_command (which command that downloads the models to advise here); quiet_model_loading — offline-first HF env defaults (serve + CLI)
│   ├── paths.py              # redact_home / redact_home_in_text (log redaction), shown_path (the one rule for naming a configured path: redact_home + shown) + same_dir / is_inside / resolution_chain / lookup_target (filesystem-identity predicates shared by every deletion, trust and write guard; lookup_target is the config writer's target, walked as the kernel does)
│   ├── terminal.py           # the output boundary, one enforcement point per kind (leaf, stdlib only at import): echo (human text: escape_controls, every non-printable char but newline/tab) and echo_json (JSON stdout: escape_json, \uXXXX inside strings, value-preserving) are the only click.echo in src/ (pinned by test_terminal); escaped_click_errors behind cli.TerminalSafeGroup (click's own ClickException rendering); install_output_escaping (record class escaping message/exc_text/stack_info on read, a foreign factory's records re-classed; default sys.excepthook wrapped; load_env_layers installs it first); shown flags one configured slug/path as repr + [invalid]
│   ├── index_lock.py         # clones.lock (exclusive for every refresh) / refresh.lock (exclusive for a refresh that writes the index in the data dir; readers hold it shared while opening: refresh_excluded) / serve.lock (shared) advisory flocks; serve_is_running
│   ├── exit_codes.py         # EXIT_INVALID_INPUT (1) / EXIT_INDEX_UNREADY (2) / EXIT_REFRESH_IN_PROGRESS (75), shared by serve, refresh and the CLI queries
│   ├── staleness.py          # staleness_info (reads the index age, never raises) / annotate_response — index-age footer on tool responses
│   ├── corpus_hint.py        # indexed_repos / groups_not_indexed (the one "not indexed" predicate, shared with get_hub_status) + corpus_hint / attach_corpus_hint
│   ├── response_finish.py    # read_index_notes (corpus hint, staleness footer; called before the tool reads the index, so results from an old index never look fresh, and given the parsed input, `server/dispatch.py`'s `parse_arguments`, so nothing searches text of unchecked length) + finish_response (adds them) — the two steps both front doors call; inputs from SourceConfig.repo_sets()
│   ├── support_links.py      # RETRIEVAL_QUALITY_ISSUE_URL / BUG_REPORT_ISSUE_URL — single source for MCP + CLI report-hint URLs
│   ├── code_chunks.py        # chunk_code (how ingest cuts example code) and join_chunks, its inverse, which get_example uses to rebuild the file; change them together, and a changed cut makes files of older indexes come back as a chunk until a `refresh --force`
│   ├── markdown.py           # fence-aware heading utils (fenced_ranges: the one rule for what is a code block; inside_fence, iter_headings, extract_section, heading_titles) — shared by docs ingest + retrieval
│   └── versioning.py         # LATEST_SENTINEL / HEAD_SENTINEL / DEFAULT_FRAMEWORK_PIN / is_latest_sentinel / is_head_sentinel / canonicalize_framework_pin / parse_release_version / exact_release_version — shared tag/version helpers for `--framework-version` (pin, the `latest`/`head` sentinels, the default pin, and provenance stamping); LOCAL_INDEX / is_version_name / version_name / version_order — the names of versioned builds
├── audit/                    # extract.py (Claude Code/Codex/pi adapters, heuristic flags, scrubbed share/ bundle + deterministic tarball, repack), shell.py (leaf: which commands a shell line runs, quote/comment/substitution-aware tokenizer for hub CLI calls that fails closed on any construct it does not model, with a per-launcher option grammar (`env -u`, `sudo -u`, `timeout -s`; `command -v` runs nothing; an unknown launcher option fails closed); also the one hub tool/subcommand vocabulary and its search/fetch/versioned groups), bundle.py (leaf: THE bundle contract: SCHEMA_VERSION, BUNDLE_FILES, size limits, required row/manifest keys and types incl. `ANALYSIS_SHAPE`, one JSON decoder refusing repeated keys, `decode_manifest` (the one manifest decoder), `load_files` (the one whole-bundle validator extract/repack/gist/ingest all run), row counts and the `is_empty` (the one empty-file rule: omission, digest, rows) / `has_content` / `missing_file_allowed` / `omitted_when_posting` predicates), sharedir.py (share/ on disk: `read_share` / `SafeDir.read_bundle`, the one reader gist/repack/ingest use; `SafeDir.write`, the one no-follow writer (O_NOFOLLOW directory, O_EXCL temp file renamed over the target; path checks on Windows) extract/repack/discard/ingest output use; `check_share`, the one send-side verdict (leak check + `load_files` + report.md re-rendered byte for byte, so an edit without `repack` is refused) run before anything is written or posted; `expected_report`, the one recipe for the report.md a bundle's rows render to (extract, repack and check_share); the output lifecycle (`refuse_extract_target`: --out never is, contains or sits inside an input, decided by `shared.paths.is_inside` (filesystem identity: device, inode) so a case-flipped or symlinked spelling is the same directory, and holds only extract's files; `generated_paths` / `discard`); `gist_plan`; deterministic in-memory `tar_bytes` / `write_tarball`; the private `staged` copy gh posts from; every path spelled through `SHARE_DIR` / `LOCAL_OUTPUTS`), flags.py (leaf: every heuristic flag declared once: outcome class, owner, severity weight, glossary; the outcome classes with their descriptions (`OUTCOMES`) and the heuristic thresholds the glossaries quote), analysis.py (the four audit questions as coded signals: no_use_signals, improvement backlog; `triage_order` and `latency_stats` (median, nearest-rank p90), the one ordering and latency formula), egress.py (the one place text becomes safe to share: `sanitize` over every string and dict key of every share file, one credential-label model (segment recogniser `is_credential_name`; the grammar as a list of syntactic forms, `LABEL_FORMS`, from which the tests are generated: a new form is one row there plus its helper, used by both locators; context-aware value extent; placeholder rule `is_placeholder`; `names_credential_pair`, the one name/value-pair rule of sanitize's structured walk and the tripwire's decoded walk; also the one harness tool vocabulary, `STANDARD_TOOLS` with the shell, read-only and JS-batch groups) for dict keys, flags and labels in text, located by sanitize and the tripwire with independent code, `verify_files` tripwire over the bytes about to be written or posted that checks JSON decoded (every string, key and repeated key), `report.md` one table cell at a time (`report_units`) and `SCHEMA.md` whole, and fails the build, `gist` and `repack` closed; a new sink must go through it), report.py (renderer only, no redaction: the one `report.md`, the answers section included; `repack` regenerates from calls.jsonl, never patches), ingest.py (validate/merge untrusted bundles: streamed tar read with constant limits on archive size, members, member size and decompressed bytes (the last two are bundle.py's, read at call time), rows namespaced by source bundle digest, collisions reported)
├── services/
│   ├── embedding.py          # EmbeddingService; download_models (both models, for refresh, builds create and builds fetch-models)
│   ├── onnx_backend.py       # ONNX Runtime inference (bi-encoder + cross-encoder); repo-id resolution, cache probe
│   ├── ingest/               # Docs crawler, GitHub ingester, Python AST, TS tree-sitter, taxonomy, pipecat_versions (which Pipecat version the code of a repo is for: the one rule of both ingesters, and the release that `refresh` stamps), deprecation map
│   ├── index/                # ChromaDB vector, SQLite FTS5, IndexStore, readmes (split_readme / different_readmes / restore_readme: the one key and stored form of a README, for both storages), postgres (both halves in Postgres, imported only when `PIPECAT_HUB_DATABASE_URL` is set: PostgresIndexStore writes a separate build and `publish()` makes it live, PostgresServingIndex reads the live build, one for each tool call; the build's metadata names its deprecation map, `StorageConfig.deprecation_map_for`), postgres_versions (the versions beside `local`: read_versions, freeze, VersionIndexStore with publish_version), reopening (open_serving_index / open_index_for_reading: pick the storage for serve / for the CLI and dashboard scripts; open_ready_index_store: the one reader open for serve + CLI; ReopeningIndexStore: serve's drop-and-reopen handle; its snapshot() is the reader for one search, whose reads all come from one index that no refresh has begun to change, or fail with a retry message: the refresh generation is compared after every read; one_state() does the same for the combined reads of get_hub_status and check_deprecation; close() never closes an index that a call still uses), hnsw_validation (open-time + post-write runaway link_lists.bin guard), chroma_schema (query_chroma_sqlite, the one raw read of Chroma's schema; chromadb_format_verified), errors (FatalIndexError subclasses incl. CompactionSwapError / CompactionRestoreError; InterruptedCompactionError, IndexNotBuiltError / MissingVectorCollectionError / MissingKeywordIndexError: readers never create the index, and IndexStore refuses a missing or empty vector half beside keyword records unless `refresh --force`; LostKeywordIndexError: IndexStore refuses a keyword half with no records beside vector records on every open, exit 2 with the reset remedy; CorruptKeywordIndexError: an unreadable keyword database, exit 2 with the reset remedy)
│   └── retrieval/            # HybridRetriever, decompose, rerank, rerank_window (best_window: the one choice of the text that the cross-encoder scores), example_file (what get_example returns of a file: the lines around the match, and the one size limit of its answer), evidence
└── server/
    ├── main.py               # MCP server setup (_SERVER_VERSION here; INSTRUCTIONS_CLIENT_WINDOW / INSTRUCTIONS_TRUST_PHRASES guard the 4096-char instructions window)
    ├── transport.py          # stdio transport + parent-death / grandparent-death watchdogs (idle = fallback)
    ├── http_transport.py     # stateless HTTP transport: `bind` (sockets plus the bind and Host/Origin rules that follow from their addresses, as one `HttpBinding`; one canonical host form for `--allowed-host` and both headers, and a header that does not parse is refused), _HubProtocol (header and trailing-byte limit; keeps reading so that a disconnect is noticed), cancel on disconnect, ShutdownSignals (the one shutdown deadline), log redaction
    ├── search_limit.py       # SearchLimit: cap on concurrent searches and get_example calls (`ToolDefinition.takes_slot`; HTTP only)
    └── tools/                # Per-tool handler modules

scripts/                      # Not packaged; scripts run by `just` recipes and workflows (partial list)
├── check_repo_catalog.py     # `just catalog-health` / catalog-health.yml: weekly existence check of catalog repos
├── curate_repo_catalog.py    # `just catalog-curate`: report-only curation (file counts, code-search vendor candidates)
└── catalog_script_common.py  # shared by both: catalog loading, GitHub headers, validated_body (the one response validator)

.claude/skills/context-hub-session-audit/SKILL.md   # agent front end for `audit`: share-or-discard flow, organizer judgment rubric

dashboard/
├── public/                   # Served by `just dashboard-serve`
│   ├── index.html            # Stats dashboard (loads dashboard_data.json)
│   └── latent-space.html     # 3D embedding space explorer (Three.js)
└── scripts/                  # Data extraction pipeline
    ├── extract_embeddings.py # ChromaDB → UMAP 3D → embeddings_3d.json
    ├── compute_clusters.py   # K-means clustering → clusters.json
    └── extract_dashboard.py  # Index stats → dashboard_data.json
```

Entries an ingest walk discovers inside a cloned repo (files and directories under the clone root) are filtered with `is_plain_file` / `is_plain_dir` (`services/ingest/ingest_filters.py`), never `Path.is_file` / `is_dir` / `exists`: a committed symlink can point outside the clone, and those calls follow links (and on Python 3.11-3.13 raise `PermissionError` on an untraversable target). Management checks on the clone root itself and `.git` are exempt. Discovery uses `is_plain_*`, and lists directories only with `list_dir` / `walk` from the same module, never `rglob`, `glob` or `iterdir`: those leave out a directory that they cannot list, or abort the refresh, and an ingester has to report it, and an entry that it cannot look at, as an error of the repo (`unlisted_errors`). A file that cannot be read goes into the same `Unlisted`, by its path (`read_file`), so that it is one error however many readers it has; `refresh` compares the paths of both ingesters (`IngestResult.unread`). `list_dir` and `walk` leave out `.git` at every depth. The code-file, version-file and `source_ingest.py` read sites additionally keep a `resolve()`-within-root check (plus `is_symlink()` where present) as defense in depth; the taxonomy README and `.py` readers and the README fallback under the clone root rely on `is_plain_file` alone. Which files the example ingest reads is decided by `_is_code_file` in `github_ingest.py` alone; discovery asks it too, so that a file that is never indexed, such as a lockfile, cannot make its folder an example. Which directories are indexed as examples is decided by `_find_example_dirs` in the same module alone, the repo root included: the ingester calls it once for a repo and gives the list to the taxonomy builder, which makes an entry for each. Neither adds a directory of its own. Which files belong to one example is decided by `_example_files` in the same module alone, in every layout: the chunks, the tags that the taxonomy infers and `key_files` all come from its list, and no caller gives it a depth. Only the repo root and `examples/` can hold other examples. Whom a README describes is decided by `TaxonomyBuilder._read_readme` alone, also for a group: if two or more examples with source code are in its folder (the folder itself counts), it is kept as `readme_content` but gives no tags. An example in a root-level group that has no README gets that of the group: `build_from_directory` alone decides that.

## Typer Bridge (`pipecat context-hub`)

The Pipecat CLI mounts plugins with `Typer.add_typer`, so a plugin must expose a
`typer.Typer`; this CLI is click. `plugin.py` registers one passthrough Typer
command per click command and hands raw argv to the click group, which does all
the parsing.

The reason parsing must stay wholly inside click: typer vendors a private copy
of click (`typer._click`) whose exception types are *not* the ones a real
`click.Command` raises. Passing argv across the boundary — rather than letting
typer dispatch real click commands — is what keeps usage errors, subcommand
`--help`, and exit codes identical through either front door.

Two things break quietly if changed:

- **`help_option_names: []`** in the passthrough context settings. Without it,
  `pipecat context-hub <cmd> --help` renders the empty stub's help instead of the real
  command's. Pinned by `test_subcommand_help_is_the_real_one`.
- **Command parity.** Registration is generated from `hub_cli.commands`, so a new
  command appears automatically; `test_every_click_command_is_bridged` fails if
  that ever stops being true.

`typer` is a peer dependency, supplied at runtime by `pipecat-ai[cli]`. It is in
the `dev` extra only so the bridge is tested rather than skipped — do **not**
add it to `[project.dependencies]`.

## Pre-Merge Live MCP Smoke Test

Run populated-index, serve, watchdog, and semantic-query smoke items on POSIX
systems only. Windows intentionally fails these operations closed because the
descriptor-relative no-reparse filesystem contract is unavailable; Windows CI
covers package and path-safety checks.

For any PR that touches retrieval, tool handlers, index backends, or types,
run the offline smoke (`uv run pytest tests/smoke/ -v`) and these queries against
the live local index **when you open the PR**, not only before merging, so a
regression surfaces while the change is still fresh. Run them again before
merging if the diff changed since. Unit tests mock the retrieval layer and
cannot catch page assembly, filter semantics, schema issues, or stale tool
metadata that only surface against real indexed data.

The MCP client launches the *installed* tool, not the working tree. Install the
branch first (`uv tool install --force .`), then reconnect (`/mcp`) and confirm
the new code is running before trusting a result; restore the released tool
afterwards. The one-shot CLI (`uv run pipecat-context-hub search-api ...`) runs
the working tree directly and shares the handlers, so it is a quicker check.

**When a live failure is found in the field, freeze it twice:** a unit
regression test (with the real input text frozen into the test) *and* the
failing query added here as a numbered item — so any future change to the
harness gets re-checked against the exact query that once broke.

The numbered checklist lives in [docs/smoke-test.md](docs/smoke-test.md).

## Upstream Drift Check

Offline smoke tests in `tests/smoke/` exercise the taxonomy builder against
vendored snapshots of the upstream pipecat and pipecat-examples repos. They
run on every `pytest` invocation and have no `smoke` marker — no opt-in
needed. The Seam 1 contract (every dir returned by
`_find_example_dirs` has a matching `taxonomy_lookup[rel]` entry) is
what these tests enforce. `assert_discovery_yields_code_files` fails if no discovered
example has source code: the others pass then. `assert_no_example_dir_missed` checks the other
direction: no source file of an example, the repo root included, is outside the
discovered dirs.
`assert_capability_tags_non_empty` wants tags only of an example with source code.

- **PR gate (offline, always runs):** `uv run pytest tests/smoke/ -v`
- **Scaffold unit coverage:** `uv run pytest tests/unit/test_smoke_scaffold.py -v`
  (root-layout refresh, SHA-vs-named-ref clone argv, symlink rejection).
- **Scheduled drift check (live network):** `.github/workflows/smoke-drift.yml`
  runs the invariants against a fresh clone of each upstream repo every 5
  days (`cron: '0 6 */5 * *'`). The same checks are runnable locally:

  ```bash
  # Branch or tag ref (default --ref main)
  uv run python scripts/check_pipecat_drift.py --repo pipecat-ai/pipecat --ref main
  # Pinned commit SHA (branch/tag refs use --branch; SHAs use init+fetch+checkout)
  uv run python scripts/check_pipecat_drift.py --repo pipecat-ai/pipecat --ref ef7fa07b
  ```
- **Refresh vendored fixtures:** when upstream changes layout, run
  `uv run python tests/smoke/refresh_fixtures.py` (optionally with
  `--ref <sha|branch|tag>` to pin the snapshot) to regenerate the
  snapshots in `tests/fixtures/smoke/`. The refresher is layout-aware:
  it copies `examples/` for topic-layout repos and, for root-layout repos
  (pipecat-examples), every top-level dir that is not hidden or in its
  `_ROOT_LAYOUT_SKIP` (`src/`, `tests/`, `docs/`, …). See
  `tests/smoke/README.md` for the refresh cadence and pin-bump triage.

## Pre-Merge Quality Gate

Run the full CI gate locally before merging any PR. Do not rely on tests
alone — mypy and ruff catch issues that only surface in CI.

```bash
uv run ruff check src/ tests/
uv run mypy src/ tests/
uv run pytest tests/ -q
```

The PR template's **Not run** section is part of this gate: resolve every
item listed there — run it, or accept the gap with a stated reason — before
merging. A skipped check left unresolved is the highest-signal predictor of
a bug in the next PR (see PR #116 → PR #122).

## Review Checklist

Findings that have been reviewed and deliberately accepted. Do not re-flag these
in future reviews unless the underlying circumstances change.

- **[Architecture] won't-fix**: CodeSnippet enrichment fields (`dependency_notes`, `companion_snippets`, `interface_expectations`) use different names than ApiHit's raw fields (`imports`, `calls`, `yields`, `base_classes`). This is intentional — ApiHit is a raw API surface for exploration, CodeSnippet is an agent-facing enriched view with qualified names and human-readable formatting. Revisit if a third tool type needs the same data. (2026-03-22)

- **[Architecture] won't-fix**: `get_code_snippet` enrichment logic (line_sliced detection, module_overview guard, metadata mapping) is inline in the method rather than extracted into helpers. The method is ~50 lines with clear comments. Extract helpers if enrichment gains more suppression conditions or new enrichment fields. (2026-03-22)

- **[Security] won't-fix**: Chunk metadata values (class_name, calls, yields, etc.) flow unsanitized into MCP JSON-RPC responses. The AST ingester constrains these to valid Python identifiers; the TS tree-sitter parser extracts names from cloned GitHub repo source (not user input). No executable sink exists. Add input validation if user-supplied metadata or external API sources are introduced. (2026-03-22, updated 2026-03-30) Over `serve --transport http` (2026-12-27) the same JSON reaches network clients; there is still no executable sink.

- **[Architecture] won't-fix**: `ApiHit.imports` has mixed precision by chunk type — per-method for method/function chunks, module-level pipecat imports for class_overview, full imports (including stdlib) for module_overview. This is a deliberate layering: `source_ingest._build_chunks` populates each chunk type differently, and `hybrid.py` passes the field through unchanged. The `ApiHit.imports` description documents the per-chunk-type semantics. Revisit only if a consumer needs uniform precision across chunk types. (2026-03-23)

- **[Logic] won't-fix**: Confidence scores are optimistic on weak `search_examples` results — noisy keyword matches from large repos (e.g., gradient-bang frontend files) score high via RRF + dual-hit bonus, driving confidence to ~0.95 even when results are semantically irrelevant. This is a retrieval quality issue, not a confidence calibration bug. The cross-encoder (enabled by default) directly addresses this by scoring query-result *pairs* for semantic relevance. Without cross-encoder, confidence reflects score distribution, not true relevance. Follow-up: example corpus weighting / repo scoring to reduce noise from non-pipeline code. (2026-03-24)

- **[Logic] won't-fix**: `search_docs` for the speaker-diarization query returns no Settings chunk at `limit=5` and at most four of twelve pages at the default `limit=10`, and `low_confidence` stays `false`; the mitigations are the server-instructions paragraph "Provider settings" (advisory; agent behaviour not measured), `limit=20` and `get_doc` with `--section Settings` (the PR description, smoke item 61). Revisit if table chunks are compacted at ingest or a response-level hint is added. (2026-11-19)

- **[Security] resolved**: `pygments` CVE-2026-4539 resolved by upgrading to 2.20.0 via PR #34 (2026-03-31). `--ignore-vuln` entry removed from CI and justfile.

- **[Security] resolved**: `lxml` GHSA-vfmq-68hx-4jfw / CVE-2026-41066 (XXE via default `iterparse()` / `ETCompatXMLParser()` config) resolved by pinning `lxml>=6.1.0` in the dev group and bumping `cyclonedx-bom` from `>=4.1,<5.0` to `>=7.3,<8.0` (cyclonedx-bom 4.x transitively pinned `lxml<6`). Landed via PR #50 (2026-04-22).

- **[Security] resolved**: `pip` CVE-2026-3219 resolved by bumping the pinned pip version to `26.1.1` via PR #57 (2026-05-07).

- **[Security] resolved**: `gitpython` path-traversal advisory in reference APIs (arbitrary file write/delete outside the repository) resolved by raising the floor to `>=3.1.49` (lock resolves to `3.1.50`) via PR #59 (2026-05-08). Closes Dependabot alert #12.

- **[Security] resolved**: Dependency Audit findings for `certifi` PYSEC-2026-4320, `gitpython` CVE-2026-114145, and `opentelemetry-api` CVE-2026-114603 were fixed on 2026-10-23; the later opentelemetry-api CVE-2026-126360 was fixed on 2026-11-13. `gitpython`, `certifi`, and `opentelemetry-api` now have published dependency floors of `>=3.2.1`, `>=2026.10.19`, and `>=1.45.2`, respectively. The lockfile resolves `certifi 2026.10.23`, `gitpython 3.2.1`, `opentelemetry-api` and `opentelemetry-sdk` at `1.45.2`, and `opentelemetry-semantic-conventions` at `0.66b2` (the exporter and proto packages stay at `1.45.1`/`0.66b1`, which their pins still accept). A fresh unfiltered `pip-audit` on 2026-11-13 reports only the ChromaDB server-mode advisories that CI ignores (CVE-2026-45829/-45830/-45831/-45833, listed as five rows because `PYSEC-2026-311` appears twice), tracked in issue #134. The `PYSEC-2026-3721` pip ignore was stale (the lockfile has resolved the fixed pip 26.2 since PR #125, so pip was never flagged) and was removed.

- **[Security] resolved**: `python-multipart` DoS advisory (unbounded multipart part headers) resolved by bumping the transitive lock entry to `0.0.27` via Dependabot PR #61 (2026-05-08). Closes Dependabot alert #13. No top-level pin required — `mcp` already constrains `python-multipart>=0.0.9`, and the resolver picks the latest compatible version on re-lock. Update (2026-12-27): with `serve --transport http` the hub serves HTTP, but `python-multipart` is installed and never called, because the MCP SDK parses forms only in its authentication routes, which the hub does not set up. Revisit if authentication is added.

- **[Security] resolved**: `urllib3` high-severity advisories GHSA-mf9v-mfxr-j63j (decompression-bomb safeguard bypass in the streaming API) and GHSA-qccp-gfcp-xxvc (sensitive-header forwarding on cross-origin `ProxyManager` redirects) resolved by bumping the transitive lock entry to `2.7.0` via Dependabot PR #62 (2026-05-13). Closes Dependabot alerts #15 and #16. No top-level pin required — `urllib3` is reached only via `chromadb` → `kubernetes` / `posthog` → `requests`, and the resolver picks the latest compatible version on re-lock. No exploitable path from hub code: outbound HTTP uses `httpx`, and the codebase never calls `urllib3` / `ProxyManager` APIs directly.

- **[Security] resolved**: `idna` medium-severity advisory CVE-2026-45409 / GHSA-65pc-fj4g-8rjx (specially crafted inputs to `idna.encode()` bypass the CVE-2024-3651 mitigation, enabling quadratic-time processing) resolved by bumping the transitive lock entry to `3.15` via Dependabot PR #64 (2026-05-24). Closes Dependabot alert #17. No top-level pin required — `idna` is reached only via `anyio` / `httpx` / `requests`, and the resolver picks the latest compatible version on re-lock. No exploitable path from hub code: the codebase never calls `idna` directly, and hostnames resolved via `httpx` / `requests` are fixed, trusted endpoints (GitHub, docs sources), not attacker-controlled input.

- **[Security] resolved**: `starlette` medium-severity advisory PYSEC-2026-161 / GHSA-86qp-5c8j-p5mr (missing Host-header validation poisons `request.url.path`, bypassing path-based security checks) resolved by flooring the transitive entry to `starlette>=1.0.1` (lock resolves to `1.1.0`) via PR #64 (2026-05-24). Unlike the other transitive bumps this one **requires a `[tool.uv] constraint-dependencies` entry**, not a lock-only bump: a plain re-lock regresses to the vulnerable `0.52.1` because the prior `fastapi 0.129.0` capped starlette below `1.0`. The constraint forces the resolver to also lift `fastapi` to `0.136.3`. `starlette` is reached only via `mcp` / `fastapi` / `sse-starlette`; no exploitable path from hub code — the hub speaks MCP over stdio and never serves HTTP via Starlette. Update (2026-12-27): no longer true that the hub never serves HTTP: `serve --transport http` runs the SDK's Starlette app on uvicorn, so Starlette is reachable by any client of that server. `starlette>=1.3.1` is now a published direct dependency floor, which replaces the `[tool.uv] constraint-dependencies` entry.

- **[Security] resolved**: Batch advisory bumps (PR #93) — `cryptography` 46.0.7→49.0.0 (GHSA-537c-gmf6-5ccf), `python-multipart` 0.0.27→0.0.32 (CVE-2026-53538 / CVE-2026-53539 / CVE-2026-53540), `msgpack` 1.1.2→1.2.1 (GHSA-6v7p-g79w-8964), `pydantic-settings` 2.13.0→2.14.2 (GHSA-4xgf-cpjx-pc3j); `starlette` 1.1.0→1.3.1 rides along (no CVE). **`cryptography` is a direct dependency**, so its published floor was raised `>=46.0.7`→`>=48.0.1` (the GHSA fix floor) — a lock-only bump would leave `pyproject.toml` metadata admitting the vulnerable `46.0.7` for consumers who install from PyPI rather than this lockfile. The other four are **transitive with open upper bounds**: nothing in the tree caps them below the fix (verified — a re-lock pulls latest freely), so they follow the established no-pin pattern (same as the `pip`/`pyjwt` and `urllib3`/`idna`/`python-multipart#61` bumps) — a fresh `uvx`/`pip` resolve picks the latest compatible (patched) version. Deliberately **not** pinned in `[project.dependencies]` or `[tool.uv] constraint-dependencies`: unlike the `starlette`/`fastapi` case above, no intermediate caps them, so re-lock cannot regress. A Codex adversarial review flagged the lockfile-vs-published-metadata gap; accepted for the open-upper-bound transitives, fixed for the direct `cryptography` dep. (2026-06-19)

- **[Security] resolved**: `torch` advisory PYSEC-2026-139 / CVE-2026-4538 — resolved by removing `torch` from the dependency tree entirely. Embedding and cross-encoder inference moved to ONNX Runtime against the same model weights (`services/onnx_backend.py`), so `sentence-transformers` — the only path that reached `torch` — is gone. The `--ignore-vuln PYSEC-2026-139` entry was removed from the PR-gating `pip-audit` (ci.yml) and the `audit-deps` justfile recipe. Verified: `pip-audit` reports no findings with only the chromadb ignore. (resolved 2026-08-02)

- **[Security] resolved**: `torch` advisory CVE-2025-3000 / GHSA-rrmf-rvhw-rf47 / PYSEC-2025-194 — resolved the same way as PYSEC-2026-139: `torch` left the tree when embedding and reranking moved to ONNX Runtime. The `--ignore-vuln CVE-2025-3000` entry was removed from ci.yml and the justfile `audit-deps` recipe (parity enforced by `tests/unit/test_audit_sync.py`, which now sees a single-entry ignore set). (resolved 2026-08-02)

- **[Security] accepted**: `services/onnx_backend.py::_download` carries a `# nosec B615` on its unpinned fallback. Every model the hub ships with is pinned to an immutable commit SHA in `_PINNED_REVISIONS` (supply-chain safety, and it stops an upstream re-export of `onnx/model.onnx` silently shifting the embedding space out from under an existing index). The fallback only fires for a caller-supplied `EmbeddingConfig.model_name`, for which no pin can exist; that value comes from local config, not untrusted input, and the previous sentence-transformers backend resolved *every* model unpinned. bandit will re-flag this on each run — the pin table plus the `test_every_shipped_model_is_pinned` guard is the mitigation. (2026-08-03)

- **[Architecture] won't-fix**: `chromadb` hard-depends on `kubernetes` (~41 MB), `grpc` and `opentelemetry` for its client-server mode, none of which the hub can reach — it runs the embedded `PersistentClient` only. Verified unreachable by uninstalling `kubernetes` and confirming `PersistentClient` still opens, queries, and persists. Not removable from our side: they are unconditional dependencies of `chromadb`, not an extra, so `pyproject.toml` cannot express the exclusion and a post-install prune would only work for container builds, not `pip`/`uvx` users. Worth an upstream issue; do not re-flag as install-size debt we can fix here. (2026-08-03)

- **[Packaging] accepted**: `requires-python` is deliberately unbounded above (`>=3.11`), matching `pipecat-ai`. A cap is viral for anyone installing this alongside `pipecat-ai[cli]`: once a new Python gains wheels, a capped hub would be the sole reason that combination fails to resolve, until a hub release shipped. The accepted cost is that an unsupported Python produces resolver backtracking rather than a clean "requires-python" rejection — on 3.15 today, `pipecat-ai[cli]` already silently resolves to `pipecat-ai==0.0.101` for exactly this reason, driven by `onnxruntime~=1.24.3` in pipecat's own core dependencies. Do not re-add a cap in response to a missing-wheel report. (2026-08-03)

- **[Security] won't-fix**: `chromadb` CVE-2026-45829 / GHSA-f4j7-r4q5-qw2c — pre-authentication code injection in chromadb's HTTP **server** mode (arbitrary code execution via the `/api/v2/.../collections` endpoint with a malicious model repo and `trust_remote_code=true`). Affects 1.0.0–1.5.9 with no fixed release yet (1.5.9 is the latest 1.x). Unreachable here: the hub runs the embedded `PersistentClient` only (no ChromaDB server or endpoint) and never uses chromadb's embedding functions / `trust_remote_code`. Ignored via `--ignore-vuln CVE-2026-45829` in the PR-gating `pip-audit` (ci.yml) and the `audit-deps` justfile recipe (parity enforced by `tests/unit/test_audit_sync.py`). The unfiltered biweekly `security-audit.yml` job keeps surfacing it; remove the ignore once a patched chromadb release ships. The same gate also ignores three sibling chromadb server-mode advisories (CVE-2026-45830, CVE-2026-45831, CVE-2026-45833) for the same reason: no fixed release, embedded `PersistentClient` only. (2026-06-06) Update (2026-12-27): `serve --transport http` does open a listener, but it serves only the hub's MCP tools, never chromadb's API; chromadb still runs embedded only, so the reasoning holds.

- **[Security] won't-fix**: `orjson` CVE-2026-111182 / PYSEC-2026-4403 (`loads()` reuses a cached object key on a hash collision), CVE-2026-111189 / PYSEC-2026-4405 (`loads()` reads freed memory from a released `memoryview`) and CVE-2026-120506 / PYSEC-2026-4406 (`dumps()` writes past its buffer on nested arrays). All three affect every release through 3.13.0, the latest, so there is no version to move to. `orjson` is a hard dependency of `chromadb`, which calls it only from its HTTP server (`chromadb/server/fastapi`) and HTTP clients (`chromadb/api/fastapi.py`, `async_fastapi.py`, `base_http_client.py`). The hub uses the embedded `PersistentClient` only and never imports `orjson` itself; a run that counted calls through create, upsert, query, get and delete on a `PersistentClient` saw none. The only other user is the dev tool `mypy`, which reads its own local cache with it. Ignored in the PR-gating `pip-audit` (ci.yml) and the `audit-deps` justfile recipe; the unfiltered `security-audit.yml` job keeps reporting them in issue #134. Remove the ignores once a fixed `orjson` ships, and re-check this entry if the hub ever talks to Chroma over HTTP. (2026-12-26)

- **[Security] resolved**: `transformers` CVE-2026-1839 — resolved by `sentence-transformers` lifting its `transformers<5.0` pin; the tree now resolves `transformers 5.5.0` (>=5.0 carries the fix). The advisory no longer surfaces under `pip-audit` (verified with zero ignores), so the `--ignore-vuln CVE-2026-1839` entry was removed from the justfile `audit-deps` recipe; CI no longer references it either. The `audit-deps` recipe and the ci.yml "Dependency Audit" step now carry reciprocal KEEP-IN-SYNC notes. (resolved 2026-06-06)

- **[Architecture] won't-fix**: Removing `pipecat_context_hub.services.ingest.ts_source_parser` is intentional. The module is treated as internal implementation detail, not supported public API, and no external consumers are expected to import it directly. Revisit only if ingestion parser modules become documented extension points. (2026-03-30)

- **[Security] won't-fix**: TypeScript import metadata currently stores raw `import_statement` text from indexed repos. This matches the existing model where source-derived metadata is returned verbatim and no executable sink exists. Revisit if user-supplied repos or prompt-sensitive metadata consumers are introduced. (2026-03-30) Update (2026-12-27): `serve --transport http` sends the same JSON to network clients. The reasoning holds: they still cannot choose what is indexed, and there is still no executable sink.

- **[Architecture] won't-fix**: The TypeScript parser-to-chunk contract is intentionally direct for Phase 2: `ts_tree_sitter_parser.py` emits the declaration/member fields that `source_ingest._build_ts_chunks` needs, mirroring the current Python `_build_chunks` pattern. Extract a normalization layer only if later language phases need a shared intermediate representation. (2026-03-30)

- **[Security] won't-fix**: `DeprecationEntry.note` stores raw release-note prose from `pipecat-ai/pipecat` and returns it verbatim via `check_deprecation`. The source is the trusted upstream framework repo (not user input), and MCP JSON-RPC has no executable sink. Revisit if user-supplied repos are introduced as deprecation sources. (2026-04-07) Update (2026-12-27): `serve --transport http` sends the same JSON to network clients. The reasoning holds: they still cannot choose what is indexed, and there is still no executable sink.

- **[Architecture] won't-fix**: `_fetch_release_notes()` shells out to `gh` directly from `deprecation_map.py` rather than going through an adapter in the orchestration layer. The function already handles missing CLI, auth failures, and timeouts gracefully with warning-level logging. Extract to a dedicated adapter only if other modules need GitHub release data. (2026-04-07)

- **[Logic] won't-fix**: Multi-item replacement paths from release notes are collapsed into a single comma-joined string assigned to all deprecated paths in the same bullet. This is informational metadata — users see all possible replacements rather than a potentially incorrect positional guess. Improve to positional pairing only if release notes adopt a consistent 1:1 format. (2026-04-07)

- **[Logic] won't-fix**: `DeprecationMap.check()` reverse-prefix matching (`pipecat.services` matches `pipecat.services.grok`) returns the first matching entry, which may be arbitrary when multiple children exist. This is documented behavior for broad queries. Callers should use specific module paths for precise results. (2026-04-07)

- **[Architecture] won't-fix**: Release-note entries do not override an existing `new_path` from source-derived mappings. Source-parsed `DeprecatedModuleProxy` mappings are module-to-module precise, while release notes may list multiple replacement paths. Keeping source-derived `new_path` as authoritative preserves precision. Revisit if source parsing is fully removed. (2026-04-07)

- **[Logic] won't-fix**: `shared/repo_access.py` removes only the git command's last argument (the clone target) from stderr before matching. The one `git fetch` in an existing clone, `_fetch_origin_tags` in `github_ingest.py`, runs `git fetch origin --tags --prune [--prune-tags]` (GitPython appends the positional arguments in call order; checked against the `command` of a real `GitCommandError`), so its last argument is an option, not the clone directory, and git can still name that directory in a local error (a ref lock, say), so a refusal phrase such as "authentication failed" inside the user's own data-dir path still adds the access hint to a local failure. Accepted: it needs a marker phrase in the user's own path, and the only effect is one extra hint line under an unchanged first line. A full fix needs each producer to pass the local clone path in, a contract change not worth it. Revisit if a producer starts passing the clone path, or the message gains a consumer that parses it. (2026-11-24)

- **[Logic] won't-fix**: The access hint in `shared/repo_access.py` is advisory text chosen by heuristic substring patterns over git's stderr, so some failures that are not GitHub refusing the account still get it: a proxy's block page with `returned error: 403`, an unreadable client certificate (`http.sslCert`) that makes git print `Authentication failed`, a checkout error naming a file called `Authentication Failed`. Accepted: a false positive costs one extra paragraph under an unchanged first line, and that paragraph still says what the hub clones as and what to check. Telling a proxy, a client certificate or a filename apart from a real refusal needs structured diagnostics that git and GitPython do not give. GitHub Enterprise refusal forms (a SAML login redirect, `unable to update url base from redirection`) and its token variables (`GH_ENTERPRISE_TOKEN`) are out of scope: the hub clones `https://github.com/{slug}.git` and reaches GitHub Enterprise only through a user's own `insteadOf` rewrite; revisit those if the hub gains a GitHub Enterprise host setting. A refusal with a different cause, such as an organization's IP allow list (a network-origin block, not an account one), has no pattern of its own: it gets the hint only when its stderr also carries a matched marker (such as `returned error: 403`), and the plain message otherwise. Rarer refusal texts fall back to the plain message; revisit if users report them. Revisit if the hint starts to drive an automated action, the message gains a consumer that parses it, or GitPython exposes a structured signal for the cause. (2026-11-24)
