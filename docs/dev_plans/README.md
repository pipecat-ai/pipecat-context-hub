# Development Plans

## Current Tasks
| Date | Type | Name | Status | Assignee | Branch | Plan |
|---|---|---|---|---|---|---|
| 2026-12-28 | feature | Versioned builds and release rollover for the global hub (plan 2): locked builds, version list, 1.19 stops refreshing when 1.20 ships | Phase 1 approved (2027-01-01) | vr000m | `feature/versioned-builds` _(not started)_ | `20261228-feature-versioned-builds.md` |
| 2026-10-15 | feature | Windows index locking: shared locks via `LockFileEx`, `--reset-index` vs running `serve`, Windows CI for the lock path | Planned (design notes) | vr000m | _(not started)_ | `20261015-feature-windows-index-locking.md` |
| 2026-10-17 | feature | Repo catalog PR 1: catalog, generator and the `repos` command | Complete (signed off 2026-10-17; Phases 1, 2a-2d implemented; PR #144 merged) | vr000m | `feature/repo-catalog-pr1` | `20261017-feature-repo-catalog-pr1-catalog-and-repos.md` |

## Completed Tasks
| Date | Type | Name | Status | Assignee | Branch | Plan |
|---|---|---|---|---|---|---|
| 2027-01-01 | fix | Index the example folders whose code is only in subfolders, in repos without `examples/` | Complete (PR #188) | vr000m | `claude/project-thread-fmj6qx` | _(no plan file)_ |
| 2026-12-30 | refactor | Store each example README once instead of in every chunk, in SQLite and Postgres | Completed | vr000m | `refactor/readme-stored-once` | `20261230-refactor-readme-stored-once.md` |
| 2026-12-30 | fix | `get_example` returned one chunk as the file; rebuild the whole file from the index, say what an answer holds (`scope`), read long files with `line_start` | Completed | vr000m | `fix/get-example-full-file` | `20261230-fix-get-example-full-file.md` |
| 2026-12-31 | chore | Release 0.11.0: Postgres storage, HTTP transport, reranking of the best window, whole files from `get_example` | Complete (v0.11.0) | vr000m | `release/0.11.0` | _(no plan file)_ |
| 2026-12-30 | fix | `get_doc` showed the text that two chunks share twice | Complete (PR #181) | vr000m | `fix/get-doc-repeated-text` | _(no plan file)_ |
| 2026-12-30 | fix | Keep field names in docs pages and label source with its Pipecat version | Complete (PR #179) | vr000m | `fix/docs-fields-and-source-version` | _(no plan file)_ |
| 2026-12-28 | feature | Optional Postgres storage for the index, chosen by `PIPECAT_HUB_DATABASE_URL`; Chroma with SQLite stays the default | Completed | vr000m | `claude/project-thread-teki3y` | `20261228-feature-postgres-storage.md` |
| 2026-12-27 | feature | Rerank the best-matching window of each chunk instead of its first 1,000 characters | Complete | vr000m | `feature/rerank-best-window` | `20261227-feature-rerank-best-window.md` |
| 2026-12-26 | feature | Stateless HTTP transport for `serve` (opt-in; stdio stays the default), with a search limit and lower reranker memory use | Complete | vr000m | `feature/stateless-http-transport` | `20261226-feature-stateless-http-transport.md` |
| 2026-11-17 | fix | `search_docs` misses cross-provider additions (speaker diarization, 1.16); document the limitation and add an advisory server-instructions paragraph (no ranking change; table compaction deferred to a follow-up plan) | Complete (PR #170; 7 review-gauntlet rounds) | vr000m | `fix/search-docs-cross-provider-recall` | `20261117-fix-search-docs-cross-provider-recall.md` |
| 2026-11-17 | fix | `check_deprecation` gives no signal for bare member names (e.g. `trigger_user_turn_stopped`); hint with qualified candidates, never assert | Complete (4/4 phases implemented; 6-round review gauntlet run; PR #169) | vr000m | `fix/check-deprecation-bare-member-names` | `20261117-fix-check-deprecation-bare-member-names.md` |
| 2026-11-13 | fix | Raise OpenTelemetry API security floor for CVE-2026-126360 | Complete (PR #165) | vr000m | `fix/opentelemetry-api-cve-2026-126360` | `20261113-fix-opentelemetry-api-cve-2026-126360.md` |
| 2026-10-16 | feature | Repo catalog, `repos list/add/remove` and corpus hints for vendor/example questions | Complete (design of record, signed off 2026-10-17; delivered as two PRs via the two plans below, PR 1 merged (#144), PR 2 merged (#147); #145 follow-up: PR #151; identifier-aware corpus hints, #148: PR #152) | vr000m | `feature/repo-catalog-pr1` | `20261016-feature-repo-catalog-and-repos-command.md` |
| 2026-10-18 | fix | `refresh` docs re-crawl no longer deletes README-fallback chunks (issue #146) | Complete (PR #150) | vr000m | fix/refresh-readme-chunks | _(no plan file)_ |
| 2026-10-17 | feature | Repo catalog PR 2: indexed-repo status, corpus hints and catalog health (merges after PR 1) | Complete (phases 3a, 3b, 3c, 4, 5 and 4b implemented; merged as #147) | vr000m | `feature/repo-catalog-pr2` | `20261017-feature-repo-catalog-pr2-hints-and-health.md` |
| 2026-10-14 | fix | Index write guards: post-write HNSW size check, refresh disk preflight, refresh/serve locks (runaway 325 GB `link_lists.bin`) | Complete (PR #139) | Claude | `fix/index-write-guards` | `20261014-fix-index-write-guards.md` |
| 2026-10-16 | feature | ChatGPT plugin 0.2.4 visibility and setup refinement | Complete — 0.2.4 submitted for review; follow-up fixes require 0.2.5 | Codex | `chore/plugin-024-cli-compat` | `20261016-feature-chatgpt-plugin-0-2-4.md` |
| 2026-10-02 | Feature | CLI-first Pipecat plugin: setup, explore, build and deploy | Complete — 0.2.3 accepted/published (user-confirmed); fresh setup/Work activation unqualified | Codex | `feature/chatgpt-local-plugin` | [Plan](20261002-feature-chatgpt-local-plugin.md) |
| 2026-10-02 | chore | Security update: PyJWT 2.15.0; integrates PR #137 (PR #136) | Complete (v0.8.1; PR #136) | Dependabot / vr000m | `dependabot/uv/pyjwt-2.15.0` | _(no plan file)_ |
| 2026-10-02 | chore | Security updates: urllib3 2.8.0 and OAuthLib 4.0.0 (PR #137) | Complete (v0.8.1; PR #137; integrated via #136) | Dependabot / vr000m | `dependabot/uv/urllib3-2.8.0` | _(no plan file)_ |
| 2026-09-09 | chore | Migrate `mcp` Python SDK 1.x → 2.x (lowlevel `Server` API rewrite; issue #127) | Complete (v0.8.0; PR #132) | Claude | `chore/mcp-sdk-2x-migration` | `20260909-chore-mcp-sdk-2x-migration.md` |
| 2026-08-27 | feature | `install` registers Claude Code at `user` scope so the server covers every directory (an existing entry is still repaired at its current scope); hardened through a review-gauntlet pass (cwd module-shadowing RCE fix, cwd `.env` allowlist fix, `unknown`-state correctness fix) | Complete (v0.6.0; PR #121) | markbackman | `mb/register-claude-at-user-scope` | `20260803-fix-mcp-server-command-pinning.md` |
| 2026-08-22 | docs | Clarify uv install step + generic MCP client wiring in `docs/README.md` | Complete (PR #118) | vr000m | `docs/mcp-install-clarity` | _(no plan file)_ |
| 2026-08-18 | feature | `--framework-version latest` resolves the newest release tag; hardened through an 11-round adversarial review gauntlet (deprecation-map/provenance crash-safety, tag-resolution edge cases, cleanup bookkeeping) | Complete (PR #116) | vr000m | `feature/framework-version-latest` | `20260331-feature-version-aware-indexing.md` |
| 2026-08-07 | feature | Global `config.toml` fallback for machine-scoped hub installs + `refresh` prune safety | Complete | vr000m | `feature/global-config-toml` | `20260807-feature-global-config-toml.md` |
| 2026-08-03 | feature | CLI/MCP self-report guidance parity (shared issue-template URLs, CLI bug-report hints, reranker `not_cached` warning) | Complete (PR #111) | vr000m | `feature/self-report-guidance-parity` | `20260803-feature-cli-mcp-report-hint-parity.md` |
| 2026-08-03 | chore | Replace sentence-transformers/torch with ONNX Runtime (Linux install 5.1 GB → 351 MB; fixes multi-concept CLI crash) | Complete (v0.5.0; PR #107) | markbackman | `chore/onnx-runtime-migration` | `20260803-chore-onnx-runtime-migration.md` |
| 2026-08-03 | fix | Pin the registered MCP server command to the installed interpreter (bare console-script name fails to start outside the installing shell) | Complete (PR #109) | markbackman | `fix/mcp-server-command-pinning` | `20260803-fix-mcp-server-command-pinning.md` |
| 2026-07-27 | chore | Release 0.4.0 — rename the CLI bridge to `pipecat context-hub` (alias `ch`) | Complete (PR #106) | markbackman | `rename/context-hub-command` | _(no plan file)_ |
| 2026-07-26 | chore | Release 0.3.0 — `pipecat mcp` CLI bridge, `install` command, indexed-framework-version tracking, version-aware `check_deprecation` | Complete (v0.3.0) | vr000m | `release/0.3.0` | _(no plan file)_ |
| 2026-07-25 | feature | Expose the hub as an external API and mount it in the Pipecat CLI (`pipecat mcp`) | Complete (hub side; v0.3.0; PR #101 merged); pipecat-side work pending | markbackman | `feature/indexed-framework-version` | `20260725-feature-pipecat-cli-plugin.md` |
| 2026-06-14 | chore | Release 0.2.1 — registry-backed `check_deprecation` + `get_doc` section/title fixes | Complete (v0.2.1) | vr000m | `chore/release-0-2-1` | _(no plan file)_ |
| 2026-06-13 | feat | Consume upstream `deprecations.json` as the deprecation source (prose parser removed) | Complete (v0.2.1; PR #85) | vr000m | `feat/deprecation-registry` | `20260612-feature-deprecations-json-consumer.md` |
| 2026-06-13 | fix | `get_doc()` sections always empty — derive from page headings (fence-aware, no re-index) | Complete (v0.2.1; PR #83) | vr000m | `fix/get-doc-sections-from-headings` | _(no plan file)_ |
| 2026-06-12 | chore | Release 0.2.0 — first PyPI publish (`pipecat-ai-context-hub` under the `pipecat` org) | Complete (v0.2.0) | vr000m | `release/0.2.0` | `20260612-chore-release-0-2-0.md` |
| 2026-06-12 | feat | PyPI trusted-publishing release workflow + dist rename to `pipecat-ai-context-hub` | Complete (v0.2.0) | vr000m | `feat/pypi-release-workflow` | _(no plan file)_ |
| 2026-06-12 | docs | Agent-oriented CLI `--help` (exit codes, filter enum values, chaining hints) | Complete (v0.2.0) | markbackman | `docs/agent-oriented-cli-help` | _(no plan file)_ |
| 2026-06-12 | feat | Staleness footer on tool responses (both front doors) | Complete (v0.2.0) | markbackman | `feat/staleness-footer` | _(no plan file)_ |
| 2026-06-12 | feat | One-shot CLI query subcommands (every MCP tool as a shell command) | Complete (v0.2.0) | markbackman | `feat/cli-query-subcommands` | `20260612-feature-cli-query-subcommands.md` |
| 2026-06-06 | feat | Add RN transports to default ingest; keep pipecat-cli opt-in; pip-audit fix + justfile↔CI ignore parity | Complete (v0.2.0) | vr000m | `feat/ingest-rn-transports-and-cli` | _(no plan file)_ |
| 2026-05-30 | chore | chromadb 1.x migration + Python 3.14 prep (format break) | Complete (v0.1.0) | vr000m | `chore/chromadb-1x-python-314` | `20260529-chore-chromadb-1x-python-314.md` |
| 2026-05-30 | fix | Bound `serve` lifetime to real client under `uv run` (grandparent-death watchdog) | Complete (v0.1.0) | vr000m | `fix/serve-uv-run-grandparent-watchdog` | `20260530-fix-serve-uv-run-grandparent-watchdog.md` |
| 2026-04-21 | bug | Bound `serve` process lifetime to its client (parent-death watchdog) | Complete (v0.0.18) | vr000m | `feature/serve-orphan-watchdog` | `20260421-bug-serve-orphan-watchdog.md` |
| 2026-04-20 | feature | Reranker Startup Telemetry (banner, HF cache-path diagnostics, degraded-hub guideline) | Complete (v0.0.17) | vr000m | `feature/reranker-startup-telemetry` | _(no plan file)_ |
| 2026-04-20 | feature | Fail-fast on empty or unopenable index in `serve` | Complete (v0.0.17) | vr000m | `feature/fail-fast-empty-index` | _(no plan file)_ |
| 2026-04-20 | feature | Configurable Cross-Encoder Reranker Model Selection | Complete (v0.0.17) | vr000m | `feature/reranker-model-selection` | `20260420-feature-reranker-model-selection.md` |
| 2026-04-20 | bug | Windows Refresh Resilience (corrupt clone recovery + non-UTF-8 console) | Complete (v0.0.17) | vr000m | `bug/windows-refresh-resilience` | `20260420-bug-windows-refresh-resilience.md` |
| 2026-03-31 | feature | Version-Aware Indexing Phase 1a+1b+2 | Complete (v0.0.15) | vr000m | `feature/version-aware-indexing` | `20260331-feature-version-aware-indexing.md` |
| 2026-03-31 | feature | Phase 2: Tree-sitter TypeScript Extraction | Complete (v0.0.13) | vr000m | `feature/tree-sitter-ts-phase2` | `20260330-feature-tree-sitter-ts-phase2.md` |
| 2026-03-30 | feature | Phase 1: Multi-Language API Extraction | Complete (v0.0.12) | vr000m | `feature/multi-language-parsing-plan` | `20260218-design-pipecat-context-hub.md` |
| 2026-03-25 | chore | MCP Server Audit & Hardening | Complete | vr000m | `chore/mcp-server-audit` | `20260325-chore-mcp-server-audit-hardening.md` |
| 2026-03-24 | bug | Chroma Index Recovery & Benchmark Hardening | Complete | vr000m | `feature/daily-python-indexing` | `20260324-bug-chroma-index-recovery.md` |
| 2026-03-24 | feature | Language & Domain Filtering for search_examples | Complete | vr000m | `feature/language-domain-filtering` | `20260218-design-pipecat-context-hub.md` |
| 2026-03-24 | feature | Advanced Reranking & Retrieval Quality | Complete | vr000m | `feature/advanced-reranking` | `20260218-design-pipecat-context-hub.md` |
| 2026-03-23 | feature | Per-method import extraction for dependency_notes | Complete | vr000m | `feature/per-method-imports` | `20260218-design-pipecat-context-hub.md` |
| 2026-03-22 | feature | Snippet Enrichment (dependency_notes, companion_snippets, interface_expectations) | Complete | vr000m | `feature/snippet-enrichment` | `20260218-design-pipecat-context-hub.md` |
| 2026-02-28 | feature | Multi-Concept Query Decomposition | Complete (v0.0.5) | vr000m | `feature/multi-concept-search` | `20260218-design-pipecat-context-hub.md` |
| 2026-02-18 | design | Pipecat Context Hub | Complete (v0.0.4) | vr000m | `main` | `20260218-design-pipecat-context-hub.md` |
