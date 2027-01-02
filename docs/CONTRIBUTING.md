# Contributing to Pipecat Context Hub

## Development Setup

```bash
# Clone and install dev dependencies from the lockfile
git clone https://github.com/pipecat-ai/pipecat-context-hub.git
cd pipecat-context-hub
uv sync --extra dev --group dev

# Run tests
uv run pytest tests/ -v

# Lint + typecheck
uv run ruff check src/ tests/
uv run mypy src/ tests/
```

A [`justfile`](https://github.com/casey/just) provides common tasks
(`brew install just`):

```bash
just check    # lint + format check + typecheck
just test     # run tests on 4 processes (`just test -n 0` for one)
just ci       # run check, test and audit together
just audit    # pip-audit + bandit
just sbom     # generate CycloneDX SBOM
```

## Architecture

```
Ingestion:
  DocsCrawler (llms-full.txt)    ──┐
  GitHubRepoIngester (N repos)   ──┤→ EmbeddingIndexWriter → IndexStore
  SourceIngester (AST + tree-sitter)─┤   (ONNX Runtime)            (ChromaDB + FTS5)
  TaxonomyBuilder (auto-infer)   ──┘

Retrieval:
  MCP Tool Call → HybridRetriever → decompose_query (split on + / &)
                    ↓                     ↓
              single-concept         multi-concept (parallel per-concept)
                    ↓                     ↓
              vector + keyword      round-robin interleave + dedup
                    ↓                     ↓
                  rerank (RRF + cross-encoder + heuristics)
                    ↓
                  Cited response with EvidenceReport
```

### Technology Stack

- **Embeddings:** `all-MiniLM-L6-v2` via ONNX Runtime on CPU (local, no API key)
- **AST parsing:** Python `ast` module (Python), `tree-sitter` (TypeScript/TSX)
- **Vector store:** ChromaDB with cosine distance
- **Keyword index:** SQLite FTS5 with porter tokenizer
- **Reranking:** Reciprocal Rank Fusion + code-intent heuristics + cross-encoder
  (enabled by default) + result diversity penalties
- **Transport:** stdio (default) or stateless HTTP (MCP JSON-RPC)

### Data Sources

- `https://docs.pipecat.ai/llms-full.txt` — primary documentation
- `pipecat-ai/pipecat` — framework repo (Python AST-indexed)
  - Supports flat file layout and subdirectory layout in `examples/`
  - Includes Pipecat Flows (`pipecat.flows`, examples under `examples/flows/`);
    the standalone `pipecat-ai/pipecat-flows` repo is archived and not indexed
- `pipecat-ai/pipecat-examples` — project-level examples
- `daily-co/daily-python` — Daily Python SDK (`.pyi` stubs + RST type definitions)
- **TypeScript SDK repos** (default since v0.0.12):
  - `pipecat-ai/pipecat-client-web`, `pipecat-ai/pipecat-client-web-transports`,
    `pipecat-ai/pipecat-client-react-native-transports`,
    `pipecat-ai/pipecat-ui`, `pipecat-ai/pipecat-prebuilt`
  - Tree-sitter-extracted: interfaces, classes, types, functions, enums, const exports
    with individual method chunks and full signatures
- Additional repos via `PIPECAT_HUB_EXTRA_REPOS` (env var, `.env`, or `config.toml`, which `repos add` edits)
  - Adjacent pipecat-ai repos that parse cleanly but are opt-in (use the full
    `org/repo` slug in `PIPECAT_HUB_EXTRA_REPOS`):
    `pipecat-ai/pipecat-mcp-server` (Python), `pipecat-ai/pipecat-flows-editor` (TS)
  - `pipecat-ai/pipecat-cli` is archived: the CLI now lives in `pipecat-ai/pipecat`
    (already indexed), and its command reference is indexed from `docs.pipecat.ai`
    (`/api-reference/cli/*`). Don't add the archived repo back.
  - Only list public, non-archived repos in `.env.example`: a private repo cannot
    be cloned without access. Recheck the list when you edit it.
  - Swift/Kotlin/C++ client SDKs (`pipecat-client-ios`, `pipecat-client-android`,
    `pipecat-client-cxx`, `pipecat-esp32`) are **not** source-indexable — no grammar
    for those languages; adding them clones but yields zero source/API chunks (only
    a few README/config fallback chunks), so they never reach `search_api`
  - Repos with `src/` layouts are Python AST-indexed for `search_api`
  - Repos with `.pyi` stubs at root are also AST-indexed
  - Repos with `package.json`/`tsconfig.json` are tree-sitter-indexed
  - Users add extra repos with `pipecat-context-hub repos add <owner/repo>` (a
    catalog repo; a slug outside the catalog needs `--unlisted`) or
    `repos add --group NAME`, which edit `config.toml`; setting the env var or a
    `.env` still works
  - The curated bundles (by topic and by vendor: NVIDIA, Google, AWS, other
    providers) live in `src/pipecat_context_hub/data/repo_catalog.toml`. The
    `.env.example` block and the `docs/configuration.md` section are generated
    from it: edit the catalog, then run `just catalog-regen` (a test fails on
    drift). Do not hand-edit the generated blocks
  - Catalog rules, enforced by the parser (`just catalog-regen --check`
    validates them, and so does the test suite):
    - Top-level `verified` is a plain ISO date (`YYYY-MM-DD`, not a timestamp);
      the only top-level keys are `verified` and `groups`.
    - Group names (`[groups.<name>]`) are lowercase letters, digits and `-`,
      starting with a letter or digit. Each group has `kind` (`vendor` or
      `topic`), a non-empty `description`, a non-empty `aliases` list of
      non-empty strings, and at least one `[[repos]]` entry; no other keys.
    - Each repo has a `slug` (`owner/repo`, the grammar `refresh` clones) and
      optionally `note` (a non-empty string), `parseable` and `maintainer`
      (booleans). `private`, `archived` and `status` are refused: visibility
      is the health check's job.
    - A slug appears in one group only and is never a default repo; an alias
      belongs to one group only. Both compare case-insensitively.
    - No text (slug, note, kind, description, alias) may hold any control
      (Unicode category Cc) or format (Cf: bidi, zero-width, BOM) character,
      U+2028 / U+2029 (Zl / Zp), or anything `str.splitlines()` splits on; a
      `description` may not hold `|`; and no text may hold `BEGIN GENERATED`
      or `END GENERATED`.

## Project Structure

```
src/pipecat_context_hub/
├── cli.py                          # CLI entry point (serve + refresh)
├── shared/
│   ├── types.py                    # 25+ Pydantic models (data contracts)
│   ├── interfaces.py               # Service protocols
│   ├── code_chunks.py              # Cuts example code into chunks at ingest, and joins them again for get_example
│   └── config.py                   # Configuration models
├── services/
│   ├── embedding.py                # EmbeddingService + EmbeddingIndexWriter
│   ├── onnx_backend.py             # ONNX Runtime inference (bi-encoder + cross-encoder)
│   ├── ingest/
│   │   ├── ast_extractor.py        # Python AST (classes, methods, imports, yields, calls)
│   │   ├── docs_crawler.py         # llms-full.txt ingester + markdown chunker
│   │   ├── github_ingest.py        # Git clone/fetch + example code records
│   │   ├── pipecat_versions.py     # Which Pipecat version the code of a repo is for
│   │   ├── source_ingest.py        # Source code chunking + module metadata
│   │   ├── ingest_filters.py       # Per-file filters shared by github/source ingest (Storybook exclusion, content-hash dedup; for the examples also the lockfile exclusion: `package-lock.json`, `pnpm-lock.yaml` and others, see `is_lockfile`) + `is_plain_file`/`is_plain_dir` (refuse a symlinked example path; Windows junctions are skipped by the same check but untested)
│   │   ├── ts_tree_sitter_parser.py # TypeScript/TSX tree-sitter extraction
│   │   └── taxonomy.py             # Automated capability inference
│   ├── index/
│   │   ├── vector.py               # ChromaDB vector index
│   │   ├── fts.py                  # SQLite FTS5 keyword index
│   │   ├── readmes.py              # How both storages keep the README of an example once
│   │   └── store.py                # Unified IndexStore facade
│   └── retrieval/
│       ├── decompose.py            # Multi-concept query decomposition
│       ├── example_file.py         # What get_example returns of a file, within its size limit
│       ├── hybrid.py               # HybridRetriever (8 tool methods)
│       ├── rerank.py               # RRF + code-intent reranking
│       ├── cross_encoder.py        # Cross-encoder reranker
│       ├── rerank_window.py        # best_window: the part of a chunk the cross-encoder scores
│       └── evidence.py             # Citation + evidence assembly
└── server/
    ├── main.py                     # MCP server setup
    ├── transport.py                # stdio transport
    ├── http_transport.py           # stateless HTTP transport, Host rules, shutdown
    ├── search_limit.py             # cap on concurrent searches and get_example calls (HTTP only)
    └── tools/                      # Per-tool handler modules

dashboard/
├── public/                         # Served by `just dashboard-serve`
│   ├── index.html                  # Stats dashboard (loads dashboard_data.json)
│   └── latent-space.html           # 3D embedding space explorer (Three.js)
└── scripts/                        # Data extraction pipeline
    ├── extract_embeddings.py       # ChromaDB → UMAP 3D projection
    ├── compute_clusters.py         # K-means clustering for LOD
    └── extract_dashboard.py        # Index stats extraction
```

## Dashboard

Interactive dashboard for understanding the index — what's in it, how chunks
distribute, and how concepts relate in embedding space.

- **Index Explorer** (`dashboard/public/index.html`) — treemap, content type
  breakdown, AST chunk types, method length histogram

  ![Index Explorer](sshot-dashboard-index.jpg)

- **Latent Space Explorer** (`dashboard/public/latent-space.html`) — 3D point
  cloud of all chunks via UMAP projection (Three.js)

  ![Latent Space Explorer](sshot-dashboard-latent-space.png)

```bash
just dashboard-build     # rebuild dashboard data from current index
just dashboard-refresh   # refresh index + rebuild dashboard
just dashboard-serve     # serve on localhost:8765
```

## Benchmarking

Benchmarks:

- **Latency** (`tests/benchmarks/test_latency.py`) — component and end-to-end
  latency on a seeded local corpus
- **Retrieval quality** (`tests/benchmarks/test_retrieval_quality.py`) — measures
  result relevance against the current local index
- **Runtime stability** (`tests/benchmarks/test_runtime_stability.py`) — repeated
  refresh/serve cycles, concurrent retrieval, RSS/thread/FD growth
- **Rerank settings** (`tests/benchmarks/test_rerank_settings.py`) — reranker
  batch size and thread count against latency, throughput and memory
- **Rerank window** (`tests/benchmarks/test_rerank_window.py`) — compares
  reranking the best-matching part of each chunk with its first 1,000 characters
  on known-target queries, and fails when an acceptance limit is missed
- **HTTP load** (`tests/benchmarks/test_http_load.py`) — starts
  `serve --transport http` and runs concurrent clients against it, reporting
  throughput, latency and memory

```bash
# Retrieval quality (run after `pipecat-context-hub refresh`)
just benchmark-quality

# Runtime stability (opt-in soak/leak pass)
just benchmark-stability

# Reranker settings and HTTP load (need a built index and cached models)
just benchmark-rerank
just benchmark-http-load

# Rerank window: run after changing rerank_window.py or cross_encoder.py
# (the default repositories are too few; index more with `repos add`, then `refresh`)
just benchmark-rerank-window

# Rerank window: also write per-query ranks to a JSON report
PIPECAT_HUB_RERANK_WINDOW_OUTPUT=window.json just benchmark-rerank-window

# Reranker settings: change the seconds per setting (default 3; shorter runs are unreliable)
PIPECAT_HUB_RERANK_BENCHMARK_SECS=10 just benchmark-rerank

# HTTP load: change the seconds per step and the client counts
PIPECAT_HUB_HTTP_LOAD_SECS=60 PIPECAT_HUB_HTTP_LOAD_CLIENTS=1,16 just benchmark-http-load

# Persist a versioned report for comparison
PIPECAT_HUB_BENCHMARK_OUTPUT=artifacts/benchmarks/quality-0.0.16.json just benchmark-quality
```

Benchmark reports include `server_version`, `last_refresh_at`,
`docs_content_hash`, `repo_shas`, and per-case scores for version-to-version
tracking.

If extra repos are present, threshold failures are downgraded to warnings
(corpus no longer comparable to the default baseline).

## Versioning

The version lives in **two places** — both must be updated together on every
release:

1. `pyproject.toml` → `[project].version`
2. `src/pipecat_context_hub/server/main.py` → `_SERVER_VERSION`

A test (`tests/unit/test_server.py::TestVersionConsistency`) enforces they match.

## Maintainer Setup (first release only)

PyPI publishing uses [trusted publishing](https://docs.pypi.org/trusted-publishers/)
(OIDC — **no API tokens or passwords are stored anywhere**, not in repo secrets
either; PyPI validates the workflow's identity directly). The package is
published under the **[`pipecat` PyPI organization](https://pypi.org/org/pipecat/)**,
so an owner/maintainer of that PyPI org must register the GitHub trusted
publisher once on each index.

The trusted-publisher fields below describe the **GitHub** side (where the
workflow runs) — note `Owner` here is the GitHub org `pipecat-ai`, which is
distinct from the `pipecat` PyPI org that owns the project:

| Field | Value |
| --- | --- |
| Owner | `pipecat-ai` (GitHub org) |
| Repository | `pipecat-context-hub` |
| Workflow | `release.yml` |
| Environment | `pypi` (on pypi.org) / `testpypi` (on test.pypi.org) |

**First release (`pipecat-ai-context-hub` does not exist on PyPI yet):** the
project has no "Publishing" settings page to configure, so register it as a
[pending publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
from the **`pipecat` PyPI org's** settings → "Publishing" → "Add a pending
publisher" (registering from the org, not a personal account, is what makes the
new project org-owned) — using the fields above plus the project name
`pipecat-ai-context-hub`. PyPI creates the project under the `pipecat` org
automatically on the first successful publish. After that, the same config is
editable from the project's own "Publishing" settings.

Until this exists, the publish jobs fail with an OIDC error — the build job
still validates the artifacts. The same configuration is documented in the
comment block at the top of `.github/workflows/release.yml`.

## Release Process

Use the [Release Notes Template](#release-notes-template) below for the
standardised format. Every release needs:

1. Update `CHANGELOG.md` (change "Unreleased" → date)
2. Bump version in both locations above
3. Commit and merge via PR
4. Create GitHub release via `gh release create vX.Y.Z`
5. Publishing the release triggers the **Release workflow**
   (`.github/workflows/release.yml`), which builds the sdist + wheel, verifies
   them (metadata check, tag-matches-version guard, a clean-venv smoke test of
   the built wheel), and uploads to **PyPI** via trusted publishing. Watch the
   run; a tag/version mismatch fails the build job before anything is
   published.

To dry-run the publish pipeline without touching PyPI, trigger the Release
workflow manually (`workflow_dispatch`) — it publishes to **TestPyPI**
instead. Note TestPyPI rejects re-uploads of an existing version.

## Release Notes Template

GitHub releases must follow this format for consistency. Pull content from
`CHANGELOG.md` — the release note is a reader-friendly version, not a copy-paste.

```markdown
## What's New

[1-2 sentence summary of the release theme — what capability does this add or what problem does it solve?]

### Added
- **Feature name** — description

### Changed (if applicable)
- ...

### Fixed (if applicable)
- ...

---

**Upgrade:** `uv sync --extra dev --group dev` then `uv run pipecat-context-hub refresh --force`
**Full changelog:** https://github.com/pipecat-ai/pipecat-context-hub/compare/vPREVIOUS...vCURRENT
```

Rules:
- **Title:** version tag only (e.g., `v0.0.17`). No descriptive suffixes.
- **Sections:** use Keep a Changelog categories (`Added`, `Changed`, `Fixed`, `Security`, `Removed`). Only include sections that apply.
- **Upgrade line:** always present. Use `uv sync` (not `pip install`).
- **Full changelog link:** always present (except v0.0.1). Use GitHub compare URL.
- Do NOT add `Test Coverage`, `Index Impact`, or `Example Queries` sections — these belong in PR descriptions, not releases.

## Repo Catalog Maintenance

Maintainers keep the [repo catalog](https://github.com/pipecat-ai/pipecat-context-hub/blob/main/docs/configuration.md#repo-catalog) current with two
network-only recipes, never run in PR CI: `just catalog-health` (private, missing,
archived or renamed entries; run weekly by `catalog-health.yml`) and
`just catalog-curate` (report-only per-repo stats and vendor candidates).
