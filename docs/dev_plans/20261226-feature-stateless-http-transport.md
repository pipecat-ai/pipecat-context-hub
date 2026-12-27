# Task: Stateless HTTP transport for `serve`

**Status**: Not Started
**Component**: server (mcp sdk)
**Plan format**: 2
**Assigned to**: vr000m
**Priority**: High
**Branch**: feature/stateless-http-transport
**Created**: 2026-12-26
**Completed**: YYYY-MM-DD (fill when done)
**Review Gates**: full

## Objective

Let `serve` answer MCP over stateless HTTP, as an opt-in alternative to stdio, and keep it responsive and bounded in memory when many clients search at once. stdio stays the default and behaves as it does now.

## Context

`serve` speaks stdio only, so each client starts its own process with its own copy of the models and index. MCP 2026-07-28 makes every call a self-contained POST with no session, and the installed SDK (`mcp` 2.2.0) serves both that protocol and handshake-era clients from one endpoint.

A throwaway spike on 2026-12-26 showed that the existing `create_server(...)` works unchanged behind `Server.streamable_http_app(stateless_http=True, json_response=True)`: old and new clients both worked, no `mcp-session-id` was issued, and a second server process answered calls from a client that had initialised on the first.

The same tests showed that sharing one process needs more than a new transport:

| Clients | Settings | Searches/s | p50 | RSS |
|---|---|---|---|---|
| 16 | current | 5.7 | 2.4 s | 8.9 GB |
| 16 | rerank batch 4, 1 thread, 8 searches at once | 9.3 | 1.7 s | 2.2 GB |
| 100 | current | 5.4 | 17.7 s | 10.5 GB |
| 100 | rerank batch 4, 1 thread, 8 searches at once | 9.4 | 7.2 s | 2.3 GB |

These are four-second runs on a busy 16-core M4 Max. The scripts were lost, so Phase 4 rebuilds them as a repeatable benchmark. Rerank batches of 4 gave the same order as 32 in 86 of 90 searches, with a largest score difference of 8.2e-07.

## Requirements

- `serve --transport http [--host HOST] [--port PORT] [--allowed-host HOST]...`; `serve` with no options is stdio, unchanged.
- One endpoint, `/mcp`, stateless, JSON responses, for both protocol eras.
- Binds to `127.0.0.1:8000` by default. Host and Origin checks are always on.
- Binding to a non-loopback address requires at least one `--allowed-host`; otherwise `serve` exits 1 and says why. It also logs a warning that the endpoint has no authentication.
- At most 8 searches run at once over HTTP. A search that waits longer than 5 seconds for a slot gets a tool error asking the agent to retry. Both values are configurable.
- No tool call blocks the event loop on index, lock, or metadata work.
- SIGTERM and Ctrl-C stop new work, let running calls finish within a time limit, close the index, and exit 0.
- Query text is never written to the HTTP access log.
- Out of scope: Docker, health endpoints, version addresses, read-only index opening, authentication, rate limiting, and registering HTTP servers through `install`.

## Review Focus

- MCP 2026-07-28 and 2025-11-25 Streamable HTTP: status codes, headers, and Host/Origin rules. The SDK owns these; check that we don't override them.
- A search cancelled by the client keeps running in its worker thread. Its slot and its index use must be held until that thread finishes, not until the request ends.
- uvicorn restores the previous signal handlers and re-raises the captured signal after shutdown (`Server.capture_signals`). With the default SIGTERM handler, the process dies before `serve`'s `finally` closes the index.
- `_OnnxSession` is shared by the embedding model and the reranker. `refresh` depends on embedding batches of 32 and up to 4 threads, so the new settings must apply to the reranker only.
- `check_deprecation` takes the exclusive cross-process index lock on every call (`server/main.py`), so overlapping calls run one at a time.
- `asyncio.to_thread` uses a pool of `min(32, cpu_count + 4)` threads. On a small machine, searches could occupy it and delay short calls.
- AGENTS.md records several accepted risks on the basis that the hub never serves HTTP. Each needs re-checking.

## Implementation Checklist

### Phase 1: Bound the reranker's memory and CPU

**Impl files:** `src/pipecat_context_hub/services/onnx_backend.py`
**Test files:** `tests/unit/test_onnx_backend.py, tests/integration/test_onnx_parity.py`
**Test command:** `uv run pytest tests/unit/test_onnx_backend.py tests/integration/test_onnx_parity.py -v`
**Goal:** Reranking uses less memory for every transport without changing results beyond floating-point noise; embedding and `refresh` are untouched.

- Give the cross-encoder its own batch size of 4. Keep `_BATCH_SIZE = 32` for embeddings.
- Let `_OnnxSession` take a thread count. The cross-encoder passes 1; the embedding model keeps `min(4, cpu_count)`.
- Test that each model gets its own settings, and that batch sizes 4 and 32 give scores within 1e-5 on real weights. Follow the existing skip rule in `test_onnx_parity.py` when weights are not cached.
- Correct the comment above the session options so that it describes both models.

### Phase 2: Make concurrent calls safe

**Impl files:** `src/pipecat_context_hub/server/main.py, src/pipecat_context_hub/server/search_limit.py, src/pipecat_context_hub/server/tools/get_hub_status.py, src/pipecat_context_hub/services/index/reopening.py`
**Test files:** `tests/unit/test_server.py, tests/unit/test_search_limit.py, tests/unit/test_hub_status.py, tests/unit/test_reopening_drain.py`
**Test command:** `uv run pytest tests/unit/test_server.py tests/unit/test_search_limit.py tests/unit/test_hub_status.py tests/unit/test_reopening_drain.py -v`
**Goal:** The event loop never waits on index work, and a slot or index handle is released only when the work using it has ended.

- Run `unavailable_reason()` in a worker thread. It can reopen the index, which takes over a second.
- Run the index reads in `handle_get_hub_status` in a worker thread.
- Add `SearchLimit(max_running, max_wait_secs)`. It runs a search as its own task, shielded from request cancellation, and frees the slot when the task ends. When the wait runs out, it raises an error that `call_tool` turns into a tool error with retry advice.
- Add an optional `search_limit` argument to `create_server`. Apply it to `search_docs`, `search_examples`, `search_api`, and `get_code_snippet`. stdio passes none.
- Add `ReopeningIndexStore.close(wait_secs=0.0)`. It refuses new calls at once, then waits for current users to finish. The default keeps today's behaviour. It returns whether the store drained, and does not close a store that is still in use after a non-zero wait.
- Test: a slow gate does not delay `tools/list`; the limit is never exceeded; cancelling a request keeps its slot until its thread ends; a timed-out waiter leaks nothing; close waits for a running read; 16 overlapping `check_deprecation` calls all succeed.

### Phase 3: Add the HTTP transport

**Impl files:** `src/pipecat_context_hub/server/http_transport.py, src/pipecat_context_hub/cli.py, src/pipecat_context_hub/shared/config.py, src/pipecat_context_hub/shared/env_loading.py, pyproject.toml, uv.lock, config.toml.example, docs/configuration.md`
**Test files:** `tests/integration/test_http_transport.py, tests/unit/test_http_transport.py, tests/unit/test_config.py, tests/unit/test_cli.py`
**Test command:** `uv run pytest tests/integration/test_http_transport.py tests/unit/test_http_transport.py tests/unit/test_config.py tests/unit/test_cli.py -v`
**Validation cmd:** `uv run pytest tests/integration/test_mcp_v2_compat.py tests/integration/test_serve_lifetime.py -v`
**Goal:** Any server process can answer any request, and stdio behaves exactly as before.

- Widen `ServerConfig.transport` to `Literal["stdio", "http"]`. Add host, port, allowed hosts, search limit, search wait, and shutdown wait.
- Add the four `serve` options, and give `start` the same ones.
- Add `PIPECAT_HUB_MAX_CONCURRENT_SEARCHES` and `PIPECAT_HUB_SEARCH_WAIT_SECS` to the config model, `_KNOWN_KEYS`, `config.toml.example`, and `docs/configuration.md` together. Transport, host, and port are command options only, so a global config file cannot switch an agent's stdio server to HTTP.
- Build the app with `streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True, transport_security=...)`. Pass explicit `TransportSecuritySettings` for every bind address.
- Run uvicorn with its access log off and `log_config=None`, so that logs keep the hub's terminal-safe formatting.
- Skip the parent-death and idle watchdogs, and pass no `IdleTracker`. Both belong to a server owned by one client.
- Install a no-op SIGTERM and SIGINT handler before uvicorn starts, so that its re-raised signal does not end the process. Then drain and close the index. If the drain times out, log it and exit through the existing bounded `atexit` path without closing the native handles under a running call.
- Declare `uvicorn` and `starlette` as direct dependencies with published floors, raise the `mcp` floor to 2.2, and remove the `starlette` constraint that this replaces.
- Test over real sockets with real processes: both protocol eras; no session header; initialise on one process and call on another; a call with no handshake; bad Host and Origin rejected; oversized body rejected; GET refused; port in use exits 1 with a clear message; SIGTERM during a search exits 0 after it finishes; a running `refresh` gives the retry message; a non-loopback bind without `--allowed-host` refused.

### Phase 4: Measure it and update the docs

**Impl files:** `justfile, AGENTS.md, CHANGELOG.md, docs/cli.md, docs/troubleshooting.md, docs/smoke-test.md, docs/CONTRIBUTING.md, docs/security/threat-model.md`
**Test files:** `tests/benchmarks/test_http_load.py`
**Test command:** `uv run pytest tests/ -q`
**Validation cmd:** `just benchmark-http-load`
**Goal:** The numbers in Context can be reproduced by anyone with a built index.

- Add an opt-in benchmark that starts `serve --transport http` and runs 1, 4, 16, and 100 clients for at least 20 seconds each. Report searches per second, p50, p95, retry answers, peak RSS, and `tools/list` p95.
- Run it with a search wait long enough to queue everything, then with the 5-second default. Record both under Findings, and change the default if most agents would be turned away at 16 clients.
- Add the HTTP boundary to the threat model: no authentication, DNS rebinding, request size, slow clients, and what the index reveals.
- Re-check each AGENTS.md accepted risk that relies on stdio only, and update its wording. `starlette` and `python-multipart` are now reachable.
- Leave tool output unchanged, and note in the threat model that `get_hub_status` returns the index path.
- Add HTTP items to `docs/smoke-test.md`, and run the live checks when the PR opens.

## Technical Specifications

### Files to Modify

- `src/pipecat_context_hub/services/onnx_backend.py` - `_BATCH_SIZE` (line 77), session options (306), cross-encoder loop (388)
- `src/pipecat_context_hub/server/main.py` - `create_server`, the gate at the start of `call_tool`
- `src/pipecat_context_hub/server/tools/get_hub_status.py` - synchronous index reads
- `src/pipecat_context_hub/services/index/reopening.py` - `close`
- `src/pipecat_context_hub/cli.py` - `serve`, `start`
- `src/pipecat_context_hub/shared/config.py`, `shared/env_loading.py` - settings and allowed keys
- `pyproject.toml`, `uv.lock` - direct dependencies and floors

### New Files to Create

- `src/pipecat_context_hub/server/http_transport.py` - app construction, bind checks, uvicorn lifecycle
- `src/pipecat_context_hub/server/search_limit.py` - the search limit
- `tests/unit/test_search_limit.py`, `tests/unit/test_reopening_drain.py`, `tests/unit/test_http_transport.py`
- `tests/integration/test_http_transport.py`
- `tests/benchmarks/test_http_load.py`

### Architecture Decisions

- **Use the SDK's HTTP app.** It already handles both protocol eras, sessionless requests, and Host/Origin checks. Writing our own route would mean tracking the spec ourselves.
- **Limit searches in the tool dispatcher, not with uvicorn's `limit_concurrency`.** That setting would also refuse `tools/list` and returns a bare 503, which gives an agent nothing to act on.
- **Leave stdio unlimited.** One client owns the process, and a new retry answer would change existing behaviour. It still gains the lower memory use from Phase 1.
- **Keep SQLite, Chroma, and the reranker model.** Index lookups take about 26 ms of a 320 ms search.
- **Keep one process.** Four processes on the test laptop gave no more throughput than one, because they shared the same cores.

### Dependencies

- `mcp>=2.2,<3.0` (locked 2.2.0)
- `uvicorn` (locked 0.41.0) and `starlette` (locked 1.3.1), now direct. Set the floors no lower than the first releases without known advisories, and check them with `pip-audit`.
- The CI dependency audit has failed on `main` since 2026-12-12 because of three `orjson` advisories (#134). This branch's PR cannot go green until that is resolved separately.

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Search limit | Phase 2, `SearchLimit` | Phase 3, `serve` | `None` means unlimited; a slot is held until the worker thread ends |
| Index drain | Phase 2, `close(wait_secs)` | Phase 3, shutdown | New calls refused at once; returns `False` without closing if a call is still running |
| Tool server | existing `create_server` | Phase 3, HTTP app | No per-connection state in handlers |
| Settings | Phase 3, `ServerConfig` | Phase 4, benchmark | Limits can be set through the environment |

## Architecture & Call Flow

```mermaid
graph LR
    C[MCP client] -->|"POST /mcp"| U[uvicorn and SDK app]
    C -->|stdio| S[Existing stdio transport]
    U -->|"Host, Origin, size checks"| T[create_server dispatcher]
    S --> T
    T -->|search tools, HTTP only| L[SearchLimit]
    L --> R[HybridRetriever]
    T -->|other tools| I[ReopeningIndexStore]
    R --> M[Embedding model and reranker]
    R --> I
    F[refresh process] -->|refresh lock and generation| I
```

```mermaid
sequenceDiagram
    participant C as Client
    participant H as HTTP app
    participant D as Dispatcher
    participant L as SearchLimit
    participant W as Worker threads
    C->>H: POST tools/call
    H->>D: call_tool
    D->>W: check the index is available
    W-->>D: ready
    D->>L: wait for a slot
    alt slot free within 5 s
        L->>W: embed, look up, rerank
        W-->>L: result, slot released
        L-->>D: result
        D-->>C: 200 JSON result
    else still full
        L-->>D: busy
        D-->>C: 200 JSON tool error with retry advice
    end
```

| Step | Trigger | Enters context | Cleared/persisted | Turn boundary |
|------|---------|----------------|-------------------|---------------|
| 1 | `serve --transport http` | Settings, models, open index | Kept for the life of the process | Port is listening |
| 2 | POST arrives | One request and its headers | Dropped with the response; no session | Response sent |
| 3 | Search admitted | One slot, one index user | Released when the worker thread ends | Worker thread ends |
| 4 | `refresh` starts | Refresh lock held | Calls get retry advice; index reopens afterwards | Next call after `refresh` |
| 5 | SIGTERM or Ctrl-C | Shutdown flag | Index closed after running calls finish | Process exits |

## Testing Notes

### Test Approach

- Unit tests for the limit, drain, settings, and bind rules, using events rather than sleeps to control timing.
- Integration tests with real processes and sockets, using the seeded index from `test_mcp_v2_compat.py`.
- The existing stdio contract and lifetime tests run unchanged as the regression check.
- Windows: Ctrl-C and SIGTERM differ, so mark signal tests POSIX only and check that startup and requests work in Windows CI.

### Test Results

- (fill in during implementation)

### Edge Cases Tested

- (fill in during implementation)

## Acceptance Criteria

- `serve` with no options passes every existing stdio test unmodified.
- A 2026-07-28 client and a 2025-11-25 client both complete a search over HTTP, and a client that initialised on one process gets answers from another.
- With 100 clients, no more than 8 searches run at once, peak RSS stays under 3 GB on the test laptop, and every request gets a result or retry advice.
- `tools/list` p95 stays under 100 ms while searches are saturated.
- SIGTERM during a search returns that search's result, closes the index, and exits 0.
- Requests with an unlisted Host or Origin are rejected.
- `ruff`, `mypy`, and the full test suite pass, and the live smoke checks have been run.
- Documentation and accepted risks match the new transport.

<!-- reviewed: YYYY-MM-DD @ <hash> -->
<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 1: Bound the reranker's memory and CPU
- [ ] Phase 2: Make concurrent calls safe
- [ ] Phase 3: Add the HTTP transport
- [ ] Phase 4: Measure it and update the docs

## Findings

- (append findings here as work proceeds)

## Promoted Decisions

## Issues & Solutions

## Final Results
