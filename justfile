# Pipecat Context Hub — task runner
# https://github.com/casey/just

set dotenv-load

# List available recipes
default:
    @just --list

# ── Dev ──────────────────────────────────────────────

# Run the full test suite on 4 processes (`just test -n 0` for one)
test *args:
    uv run pytest tests/ -v -n 4 --dist worksteal {{args}}

# Run the live retrieval-quality benchmark against the local default index
benchmark-quality:
    PIPECAT_HUB_ENABLE_QUALITY_BENCHMARK=1 uv run pytest tests/benchmarks/test_retrieval_quality.py -m benchmark -v -s

# Run the runtime stability benchmark for repeated refresh/serve/search cycles
benchmark-stability:
    PIPECAT_HUB_ENABLE_STABILITY_BENCHMARK=1 uv run pytest tests/benchmarks/test_runtime_stability.py -m benchmark -v -s

# Run the runtime stability benchmark and persist a JSON report
benchmark-stability-report out="artifacts/benchmarks/runtime-stability.json":
    PIPECAT_HUB_ENABLE_STABILITY_BENCHMARK=1 PIPECAT_HUB_STABILITY_OUTPUT={{out}} uv run pytest tests/benchmarks/test_runtime_stability.py -m benchmark -v -s

# Run the chromadb performance benchmark and persist a JSON report
benchmark-perf-report out="artifacts/benchmarks/chromadb-perf.json":
    PIPECAT_HUB_ENABLE_PERF_BENCHMARK=1 PIPECAT_HUB_PERF_OUTPUT={{out}} uv run pytest tests/benchmarks/test_chromadb_perf.py -m benchmark -v -s

# Optional: PIPECAT_HUB_RERANK_BENCHMARK_SECS (seconds per setting, default 3).
# Compare reranker batch sizes and thread counts (needs a built index and cached models)
benchmark-rerank:
    PIPECAT_HUB_ENABLE_RERANK_BENCHMARK=1 uv run pytest tests/benchmarks/test_rerank_settings.py -m benchmark -v -s

# Optional: PIPECAT_HUB_RERANK_WINDOW_OUTPUT (path of a JSON report with per-query ranks).
# Compare reranking the best window of each chunk with its first 1,000 characters
# (needs cached models and an index with more than the default repositories)
benchmark-rerank-window:
    PIPECAT_HUB_ENABLE_RERANK_WINDOW_BENCHMARK=1 uv run pytest tests/benchmarks/test_rerank_window.py -m benchmark -v -s

# Optional: PIPECAT_HUB_HTTP_LOAD_SECS (seconds per step, default 20) and
# PIPECAT_HUB_HTTP_LOAD_CLIENTS (client counts, default 1,4,16,100).
# Load-test `serve --transport http` (needs a built index and cached models)
benchmark-http-load:
    PIPECAT_HUB_ENABLE_HTTP_LOAD_BENCHMARK=1 uv run pytest tests/benchmarks/test_http_load.py -m benchmark -v -s

# Lint with ruff
lint:
    uv run ruff check src/ tests/

# Format check with ruff
fmt-check:
    uv run ruff format --check src/ tests/

# Auto-format with ruff
fmt:
    uv run ruff format src/ tests/

# Type check with mypy
typecheck:
    uv run mypy src/ tests/

# Run lint + format check + type check
check: lint fmt-check typecheck

# Run the complete local CI gate
ci: check test audit

# Regenerate the .env.example block and docs section from the repo catalog.
# Pass --bump-verified only after a manual audit of the catalog.
catalog-regen *args:
    uv run python -m pipecat_context_hub.shared.repo_catalog_render {{args}}

# Weekly catalog health check (same invocation as .github/workflows/catalog-health.yml)
catalog-health:
    uv run python scripts/check_repo_catalog.py

# Report-only catalog curation (needs GITHUB_TOKEN or `gh auth login`); never edits the catalog
catalog-curate:
    uv run python scripts/curate_repo_catalog.py

# Dependency vulnerability audit
audit-deps:
    # KEEP IN SYNC with the "Dependency Audit" step in .github/workflows/ci.yml —
    # this recipe must mirror the CI gate exactly so a local `just audit-deps`
    # passes iff CI passes. The --ignore-vuln set and rationale live in ci.yml.
    # Enforced by tests/unit/test_audit_sync.py (drift fails the suite).
    #   CVE-2026-45829: chromadb HTTP-server pre-auth RCE — unreachable (embedded
    #                   PersistentClient only, no server/endpoint).
    #   CVE-2026-45830: chromadb HTTP-server cross-tenant collection read/write —
    #                   unreachable (no HTTP server, no multi-tenant auth surface).
    #   CVE-2026-45831: chromadb SimpleRBACAuthorizationProvider cross-tenant
    #                   action bypass — unreachable (no HTTP server, no RBAC
    #                   provider in play in embedded mode).
    #   CVE-2026-45833: chromadb HTTP-server code injection via
    #                   trust_remote_code — unreachable (no server, we never set
    #                   trust_remote_code).
    # All four chromadb CVEs affect every release through 1.5.9 (the latest);
    # no fixed version exists yet as of this writing.
    #   CVE-2026-111182, CVE-2026-111189, CVE-2026-120506: orjson memory-safety and
    #                   key-collision bugs — unreachable (only chromadb's HTTP
    #                   server and HTTP clients call orjson). No fixed release
    #                   through 3.13.0, the latest.
    # The two torch advisories (PYSEC-2026-139, CVE-2025-3000) were dropped when
    # torch left the tree — embedding and reranking now run on ONNX Runtime.
    uv run pip-audit --local --progress-spinner off --ignore-vuln CVE-2026-45829 --ignore-vuln CVE-2026-45830 --ignore-vuln CVE-2026-45831 --ignore-vuln CVE-2026-45833 --ignore-vuln CVE-2026-111182 --ignore-vuln CVE-2026-111189 --ignore-vuln CVE-2026-120506

# Static security scan for Python code
audit-security:
    uv run bandit -r src

# Generate a CycloneDX SBOM from the current locked environment
sbom out="artifacts/security/sbom.json":
    mkdir -p $(dirname {{out}})
    uv run cyclonedx-py environment --output-reproducible --of JSON -o {{out}}

# Run the local security gate
audit: audit-deps audit-security

# ── Server ───────────────────────────────────────────

# Start the MCP server
serve:
    uv run pipecat-context-hub serve

# Refresh the index (pass --force for full re-ingest)
refresh *args:
    uv run pipecat-context-hub refresh {{args}}

# ── Dashboard ────────────────────────────────────────

# Refresh index + rebuild all dashboard data
dashboard-refresh *args: (refresh args)
    @echo ""
    @echo "=== Extracting embeddings + UMAP 3D projection ==="
    uv run python dashboard/scripts/extract_embeddings.py
    @echo ""
    @echo "=== Computing K-means clusters ==="
    uv run python dashboard/scripts/compute_clusters.py
    @echo ""
    @echo "=== Extracting dashboard stats ==="
    uv run python dashboard/scripts/extract_dashboard.py
    @echo ""
    @echo "Done. Run 'just dashboard-serve' to view."

# Rebuild dashboard data without refreshing the index
dashboard-build:
    uv run python dashboard/scripts/extract_embeddings.py
    uv run python dashboard/scripts/compute_clusters.py
    uv run python dashboard/scripts/extract_dashboard.py

# Serve the dashboard on localhost:8765
dashboard-serve port="8765":
    python3 -m http.server {{port}} -d dashboard/public/
