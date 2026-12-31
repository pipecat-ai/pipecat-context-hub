# Task: Stateless HTTP transport for `serve`

**Status**: Complete
**Component**: server (mcp sdk)
**Plan format**: 2
**Assigned to**: vr000m
**Priority**: High
**Branch**: feature/stateless-http-transport
**Created**: 2026-12-26
**Completed**: 2026-12-27
**Review Gates**: full

## Objective

Let `serve` answer MCP over stateless HTTP, as an opt-in alternative to stdio, and keep it responsive and bounded in memory when many clients search at once. stdio stays the default. Its commands, protocol, tool output, and process lifetime do not change; it does get the reranker settings from Phase 1.

## Context

`serve` speaks stdio only, so each client starts its own process with its own copy of the models and index. MCP 2026-07-28 makes every call a self-contained POST with no session, and the installed SDK (`mcp` 2.2.0) serves both that protocol and handshake-era clients from one endpoint.

A throwaway spike on 2026-12-26 showed that the existing `create_server(...)` works unchanged behind `Server.streamable_http_app(stateless_http=True, json_response=True)`: old and new clients both worked, no `mcp-session-id` was issued, and a second server process answered calls from a client that had initialised on the first.

The same tests showed that sharing one process needs more than a new transport:

| Clients | Settings | Searches/s | p50 | RSS |
|---|---|---|---|---|
| 1 | current | 3.0 | 0.33 s | 2.5 GB |
| 1 | rerank batch 4, 1 thread, 8 searches at once | 3.2 | 0.32 s | 1.0 GB |
| 16 | current | 5.7 | 2.4 s | 8.9 GB |
| 16 | rerank batch 4, 1 thread, 8 searches at once | 9.3 | 1.7 s | 2.2 GB |
| 100 | current | 5.4 | 17.7 s | 10.5 GB |
| 100 | rerank batch 4, 1 thread, 8 searches at once | 9.4 | 7.2 s | 2.3 GB |

**These numbers are provisional.** They come from four-second runs on a busy 16-core M4 Max, the three settings changed together, and the scripts were lost. Phase 1 measures the reranker settings one at a time before changing them, and Phase 4 measures the finished server. The "current" rows are history: once Phase 1 lands, the HTTP benchmark cannot reproduce them.

Rerank batches of 4 gave the same order as 32 in 86 of 90 searches, with a largest score difference of 8.2e-07.

## Requirements

- `serve --transport http [--host HOST] [--port PORT] [--allowed-host HOST[:PORT]]...`; `serve` with no options is stdio.
- One endpoint, `/mcp`, stateless, JSON responses to POST, for both protocol eras.
- Binds to `127.0.0.1:8000` by default. Host and Origin checks are always on.
- `localhost` and any address in `127.0.0.0/8` or `::1` count as loopback. Everything else, including `0.0.0.0` and `::`, requires at least one `--allowed-host`; otherwise `serve` exits 1 and says why. A non-loopback bind also logs a warning that the endpoint has no authentication.
- `--allowed-host` values follow the rules under Host and Origin rules below. An invalid value exits 1.
- HTTP options given without `--transport http` exit 1.
- "Search" below means one call to `search_docs`, `search_examples`, `search_api`, or `get_code_snippet`, however many concepts it contains. At most 8 searches run at once over HTTP, and at most 8 reranks run at once across all of them.
- A search that waits longer than 5 seconds for a slot gets a tool error asking the agent to retry.
- The search limit, search wait, and shutdown wait are configurable. The defaults are 8, 5 seconds, and 8 seconds.
- No tool call blocks the event loop on index, lock, or metadata work, including while the index reopens.
- Calls that do not search stay responsive while every search slot is taken.
- SIGTERM and Ctrl-C stop new work, turn away searches still waiting for a slot, let running calls finish within the shutdown wait, close the index, and exit 0. If a call outlasts the wait, or a second signal arrives, the process logs it and exits 0 without closing the index under that call.
- Query text is never logged at the default log level, and uvicorn's access log is off.
- stdio may change in memory use, latency, and the order of near-tied results, because of Phase 1. Its single-search p50 may rise by at most 10%.
- Out of scope: Docker, health endpoints, version addresses, read-only index opening, authentication, rate limiting, and registering HTTP servers through `install`.

## Review Focus

- MCP 2026-07-28 and 2025-11-25 Streamable HTTP: status codes, headers, and Host/Origin rules. The SDK owns these; check that we don't override them.
- In JSON mode the SDK does not cancel a search when its client disconnects. When a request is cancelled another way, for example by uvicorn's shutdown timeout, the worker thread keeps running. The slot and the index use must be held until that thread finishes.
- uvicorn restores the previous signal handlers and re-raises the captured signal after shutdown (`Server.capture_signals`). With the default SIGTERM handler, the process dies before `serve` closes the index.
- `uvicorn.Server.run` and `asyncio.run` both wait for worker threads before returning: up to 300 seconds on Python 3.12, by its documentation. The shutdown deadline must therefore be enforced inside the event loop.
- `_OnnxSession` is shared by the embedding model and the reranker. `refresh` depends on embedding batches of 32 and up to 4 threads, so the new settings must apply to the reranker only.
- `check_deprecation` takes the exclusive cross-process index lock on every call (`server/main.py`), so overlapping calls run one at a time.
- `asyncio.to_thread` uses a pool of `min(32, cpu_count + 4)` threads, which is 6 on a 2-core machine. Searches must not be able to starve short calls.
- AGENTS.md records several accepted risks on the basis that the hub never serves HTTP. Each needs re-checking.

## Implementation Checklist

### Phase 1: Bound the reranker's memory and CPU

**Impl files:** `src/pipecat_context_hub/services/onnx_backend.py, justfile`
**Test files:** `tests/unit/test_onnx_backend.py, tests/integration/test_onnx_parity.py, tests/benchmarks/test_rerank_settings.py`
**Test command:** `uv run pytest tests/unit/test_onnx_backend.py tests/integration/test_onnx_parity.py -v`
**Validation cmd:** `just benchmark-rerank`
**Goal:** Reranking uses less memory for every transport without changing results beyond floating-point noise; embedding and `refresh` are untouched.

- Make batch size and thread count constructor arguments of `_OnnxSession` and the cross-encoder, with today's values as defaults, so that old and new settings can be compared in one run.
- Add the opt-in `benchmark-rerank`: 20 real candidates per query, batch 32 and 4, 1 and 4 threads, each combination at 1 and 8 concurrent reranks. Report p50, throughput, and peak RSS, using a separate process for each combination so that the memory figures are independent.
- Run it before changing the defaults, and record the table under Findings. Then set the cross-encoder to batch 4 and 1 thread. If the p50 at 1 rerank would raise a single search by more than 10%, stop and choose the settings again from the table.
- Keep `_BATCH_SIZE = 32` and `min(4, cpu_count)` threads for embeddings.
- Test that each model gets its own settings.
- Test that batch sizes 4 and 32 agree on real weights, with at least 33 pairs ranging from a few tokens to the truncation limit. The existing fixture has only 4 documents, so it cannot show a difference. Scores must agree within 1e-5, and order must match wherever scores differ by more than that. Skip when weights are not cached, as `tests/integration/test_concurrent_model_load.py` does.
- Correct the comment above the session options so that it describes both models.

### Phase 2: Make concurrent calls safe

**Impl files:** `src/pipecat_context_hub/server/main.py, src/pipecat_context_hub/server/search_limit.py, src/pipecat_context_hub/server/tools/get_hub_status.py, src/pipecat_context_hub/services/index/reopening.py, src/pipecat_context_hub/services/index/store.py, src/pipecat_context_hub/services/retrieval/cross_encoder.py`
**Test files:** `tests/unit/test_server.py, tests/unit/test_search_limit.py, tests/unit/test_hub_status.py, tests/unit/test_reopening_drain.py, tests/unit/test_index_lock.py`
**Test command:** `uv run pytest tests/unit/test_server.py tests/unit/test_search_limit.py tests/unit/test_hub_status.py tests/unit/test_reopening_drain.py tests/unit/test_index_lock.py -v`
**Validation cmd:** `uv run pytest tests/integration/test_mcp_v2_compat.py tests/integration/test_serve_lifetime.py -v`
**Goal:** The event loop never waits on index work, and a slot or index handle is released only when the work using it has ended.

- Add synchronous vector and keyword search methods to `IndexStore`. In `ReopeningIndexStore.vector_search` and `keyword_search`, run acquire, search, and release inside one worker-thread function. Today acquire can reopen the index on the event loop, and release runs when the caller is cancelled rather than when the read ends. This covers every caller, including `get_doc` and `get_example`, on both transports.
- Give the server a small executor of its own for short work: `unavailable_reason()`, the index reads in `handle_get_hub_status`, and the metadata reads in `check_deprecation`. Searches never use it.
- Put an `asyncio.Lock` around the locked section of `check_deprecation`, so that waiting calls do not each hold a thread.
- Add `SearchLimit(max_running, max_wait_secs)`. It runs a search as its own task, shielded from request cancellation, and frees the slot when the task ends. When the wait runs out, it raises an error that `call_tool` turns into a tool error with retry advice.
- Add `SearchLimit.stop()`, which refuses new searches and turns away waiting ones without blocking, and `SearchLimit.drain(wait_secs)`, which calls `stop()` and returns whether the running ones finished in time. It tracks whole searches, because a search between two index reads holds no index handle.
- Add an optional `search_limit` argument to `create_server`, applied to the four search tools. stdio passes none.
- Add an optional cap on concurrent reranks to `CrossEncoderReranker`. Wait for it with an `asyncio` semaphore before taking a thread. stdio passes none.
- Change `ReopeningIndexStore.close` to `close(wait_secs=None)`. `None` keeps today's immediate close. A number, including 0, refuses new calls at once, waits up to that long for current users, and returns `False` without closing if any remain.
- Test the event loop: a slow gate and a slow reopen started by another call each leave `tools/list` prompt.
- Test the limits: neither is exceeded with five-concept searches; cancelling a request keeps its slot until its thread ends; a timed-out waiter leaks nothing; `drain` returns `False` while a search runs and turns waiters away.
- Test index use: cancel a blocked `keyword_search`, and separately a blocked `get_doc`, and check that `close(0)` returns `False` until the thread ends.
- Test starvation: with 8 blocked searches and a default pool of 6 threads, `get_hub_status`, `check_deprecation`, and the retry answer still return promptly. 16 overlapping `check_deprecation` calls all succeed.

### Phase 3: Add the HTTP transport

**Impl files:** `src/pipecat_context_hub/server/http_transport.py, src/pipecat_context_hub/cli.py, src/pipecat_context_hub/shared/config.py, src/pipecat_context_hub/shared/env_loading.py, pyproject.toml, uv.lock, config.toml.example, docs/configuration.md, .github/workflows/ci.yml`
**Test files:** `tests/integration/test_http_transport.py, tests/unit/test_http_transport.py, tests/unit/test_config.py, tests/unit/test_cli.py, tests/unit/test_audit_sync.py`
**Test command:** `uv run pytest tests/integration/test_http_transport.py tests/unit/test_http_transport.py tests/unit/test_config.py tests/unit/test_cli.py tests/unit/test_audit_sync.py -v`
**Validation cmd:** `uv run pytest tests/integration/test_mcp_v2_compat.py tests/integration/test_serve_lifetime.py -v`
**Goal:** Any server process can answer any request, and stdio keeps its commands, protocol, output, and lifetime.

Settings and options:

- Widen `ServerConfig.transport` to `Literal["stdio", "http"]`. Add host, port, allowed hosts, search limit, search wait, and shutdown wait.
- Add the four `serve` options, and give `start` the same ones.
- Add `PIPECAT_HUB_MAX_CONCURRENT_SEARCHES`, `PIPECAT_HUB_SEARCH_WAIT_SECS`, and `PIPECAT_HUB_SHUTDOWN_WAIT_SECS` to the config model, `_KNOWN_KEYS`, `config.toml.example`, and `docs/configuration.md` together. Transport, host, and port are command options only, so a global config file cannot switch an agent's stdio server to HTTP.
- Handle invalid values as `effective_idle_timeout_secs` does: warn and use the default. The search limit must be at least 1. The waits must be finite and at least 0, where 0 means do not wait.

App:

- Build the app with `streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True, transport_security=...)`. Pass explicit `TransportSecuritySettings` for every bind address, built by the Host and Origin rules.
- Run uvicorn with its access log off and `log_config=None`, so that logs keep the hub's terminal-safe formatting.
- Skip the parent-death and idle watchdogs, and pass no `IdleTracker`. Both belong to a server owned by one client.
- Set the event loop's default executor to at least twice the search limit in threads, so that a small machine can serve the configured limit. Pass the search limit as the rerank cap too.

Shutdown, following the Shutdown order below:

- Await `uvicorn.Server.serve()` from the hub's own coroutine instead of calling `Server.run()`. Set `timeout_graceful_shutdown` from the shutdown wait.
- uvicorn replaces signal handlers while it serves, so override `Server.handle_exit` in a small subclass: start the deadline, tell the search limit to refuse and turn away searches, then call the original.
- Before loading models, install SIGTERM and SIGINT handlers that record the signal and set `should_exit` on the server once it exists. They also absorb the signal that uvicorn re-raises.
- After `serve()` returns, drain the search limit and close the index within what is left of the deadline.
- If either fails, or a new signal arrives, log it, call `_run_atexit_bounded`, and `os._exit(0)` before `asyncio.run` can join the worker threads.

Dependencies:

- Declare `uvicorn` and `starlette` as direct dependencies with published floors, raise the `mcp` floor to 2.2, and remove the `starlette` constraint and its comment.
- In the same commit, update `tests/unit/test_audit_sync.py`. Two of its tests pin the `mcp>=2.0` range and the `starlette` constraint. Move those floors, and the new `uvicorn` one, into the test of published metadata.
- Add `tests/unit/test_http_transport.py` to the `windows-smoke` list in `ci.yml`.

Tests over real sockets with real processes (POSIX only):

- Both protocol eras complete a search; no session header is sent; a client that initialised on one process can call another; a call with no handshake works.
- Exact status codes, in both eras where the SDK has separate code: 421 for an unlisted Host, 403 for an unlisted Origin, 413 for an oversized body, 202 for a notification. GET returns 405 for 2026-07-28 and an open event stream for 2025-11-25.
- Accepted requests too: a listed host with and without a port, and a proxied request that keeps the public Host.
- Clients that disconnect while their search waits and while it runs: every slot comes back.
- A search containing a marker string: the marker appears nowhere in the captured output.
- Port in use exits 1 with a clear message; a running `refresh` gives the retry message.
- Shutdown: SIGTERM and SIGINT during a search exit 0 after it finishes; a queued search gets the retry answer; a search that outlasts the wait still lets the process exit 0 on time; a second Ctrl-C exits at once; SIGTERM before the port listens exits 0. A small launcher script in `tests/integration/` wraps the retriever so that a test can hold a search open and release it.

Unit tests, with a stub server and no index, so that they also run on Windows:

- Host and Origin rules, bind rules, the no-authentication warning, invalid settings, HTTP options without `--transport http`, and `start` accepting the same options as `serve`.

### Phase 4: Measure it and update the docs

**Impl files:** `justfile, AGENTS.md, CHANGELOG.md, docs/cli.md, docs/troubleshooting.md, docs/smoke-test.md, docs/CONTRIBUTING.md, docs/security/threat-model.md, src/pipecat_context_hub/shared/config.py, config.toml.example, docs/configuration.md`
**Test files:** `tests/benchmarks/test_http_load.py, tests/unit/test_config.py`
**Test command:** `uv run pytest tests/ -q`
**Validation cmd:** `just benchmark-http-load`
**Goal:** Anyone with a built index can measure the finished server, and the defaults follow from those measurements.

- Before starting, merge `main` into this branch once PR #173 (the `orjson` audit ignores) has landed. It edits four of the same files, and this branch's PR fails CI without it.
- Add an opt-in benchmark that starts `serve --transport http` and runs 1, 4, 16, and 100 clients for at least 20 seconds each, in two mixes: single-concept searches, and one five-concept search in every four.
- Report searches per second, p50, p95, peak RSS, and p95 for `tools/list` and `get_hub_status`. Count results, retry answers, and every other outcome, and fail if the last count is not zero.
- Run it with a search wait long enough to queue everything, then with the default. Record both under Findings. Change the search limit or wait if most agents would be turned away at 16 clients or if memory passes 3 GB. If a default changes, update `config.py`, `config.toml.example`, `docs/configuration.md`, and `test_config.py` together.
- Add the HTTP boundary to the threat model: no authentication, DNS rebinding, request size, slow clients, event streams left open by older clients, searches that continue after a disconnect, and what the index reveals.
- Re-check each AGENTS.md accepted risk that relies on stdio only, and update its wording. `starlette` is now reachable. `python-multipart` is installed but never called, because the SDK parses forms only in its authentication routes; revisit that if authentication is added.
- Leave tool output unchanged, and note in the threat model that `get_hub_status` returns the index path.
- Add HTTP items to `docs/smoke-test.md`, and run the live checks when the PR opens.

## Technical Specifications

### Files to Modify

- `src/pipecat_context_hub/services/onnx_backend.py` - `_BATCH_SIZE` (line 77), session options (306), cross-encoder loop (388)
- `src/pipecat_context_hub/services/index/store.py` - synchronous search methods
- `src/pipecat_context_hub/services/index/reopening.py` - `vector_search`, `keyword_search`, `close`
- `src/pipecat_context_hub/services/retrieval/cross_encoder.py` - rerank cap
- `src/pipecat_context_hub/server/main.py` - `create_server`, the gate at the start of `call_tool`, `check_deprecation`
- `src/pipecat_context_hub/server/tools/get_hub_status.py` - synchronous index reads
- `src/pipecat_context_hub/cli.py` - `serve`, `start`
- `src/pipecat_context_hub/shared/config.py`, `shared/env_loading.py` - settings and allowed keys
- `pyproject.toml`, `uv.lock` - direct dependencies and floors
- `tests/unit/test_audit_sync.py` - dependency floors
- `.github/workflows/ci.yml` - Windows test list
- `justfile` - two benchmark recipes

### New Files to Create

- `src/pipecat_context_hub/server/http_transport.py` - app construction, bind and host rules, uvicorn lifecycle, shutdown
- `src/pipecat_context_hub/server/search_limit.py` - the search limit
- `tests/unit/test_search_limit.py`, `tests/unit/test_reopening_drain.py`, `tests/unit/test_http_transport.py`
- `tests/integration/test_http_transport.py`, and the launcher script it uses
- `tests/benchmarks/test_rerank_settings.py`, `tests/benchmarks/test_http_load.py`

### Host and Origin rules

The SDK compares each header with a list, either exactly or, for an entry ending in `:*`, by host with any port.

| Setting | Hosts allowed | Origins allowed |
|---|---|---|
| Loopback bind | `127.0.0.1`, `localhost`, `[::1]`, and the bind address, with or without a port | the same hosts over `http`, with or without a port |
| `--allowed-host hub.example.com` | `hub.example.com`, with or without a port | the same host over `http` and `https`, with or without a port |
| `--allowed-host hub.example.com:8443` | `hub.example.com:8443` only | the same host and port over `http` and `https` |

- `--allowed-host` adds to the loopback entries on a loopback bind. On any other bind, only the listed hosts are allowed.
- Values are lower-cased. IPv6 addresses need brackets. A scheme, path, `*`, or empty value is invalid.
- Requests without an Origin header are accepted, as the SDK does; coding agents do not send one.

### Shutdown order

One deadline, set when the signal arrives, covers every step. The default of 8 seconds fits inside the 10 seconds that common supervisors allow before SIGKILL.

1. uvicorn stops accepting connections. The search limit refuses new searches and turns waiting ones away.
2. uvicorn waits for open requests, up to `timeout_graceful_shutdown`, then cancels them. Shielded searches keep running.
3. `SearchLimit.drain(remaining)` waits for whole searches.
4. `close(remaining)` waits for other index reads, then closes the index.
5. All done: return normally and exit 0. Otherwise: log, run the bounded `atexit` step, and `os._exit(0)`.

Step 1 runs from `handle_exit`, when the signal arrives. If it ran after `serve()` returned, waiting searches would use up the deadline.

### Architecture Decisions

- **Use the SDK's HTTP app.** It already handles both protocol eras, sessionless requests, and Host/Origin checks. Writing our own route would mean tracking the spec ourselves.
- **Accept the SDK's answer to GET.** It refuses GET for 2026-07-28 and opens an idle event stream for 2025-11-25. The older spec allows either, and changing it would override the SDK. In a probe, an open stream did not delay shutdown.
- **Limit searches in the tool dispatcher, not with uvicorn's `limit_concurrency`.** That setting would also refuse `tools/list` and returns a bare 503, which gives an agent nothing to act on.
- **One slot per tool call, plus a cap on reranks.** A five-concept call runs five searches, and reranking is the part that uses the memory and CPU. A slot per concept could admit half a call, and shutdown needs to track whole calls.
- **Accept that an abandoned search still runs.** The SDK does not report disconnects in JSON mode. The cost is bounded: the search keeps its slot until it finishes, and one still waiting gives up after the search wait.
- **Leave stdio unlimited.** One client owns the process, and a new retry answer would change existing behaviour.
- **Apply the reranker settings to every transport.** They cut stdio's memory too, and one code path is easier to test. Phase 1 checks the latency first.
- **Keep SQLite, Chroma, and the reranker model.** In the spike, index lookups took about 26 ms of a 320 ms search.
- **Keep one process.** In the spike, four processes gave no more throughput than one, because they shared the same cores.

### Dependencies

- `mcp>=2.2,<3.0` (locked 2.2.0)
- `uvicorn` (locked 0.41.0) and `starlette` (locked 1.3.1), now direct. Set the floors no lower than the first releases without known advisories, and check them with `pip-audit`.
- PR #173 must merge before this branch's PR opens. Until then the dependency audit fails on `main` because of three `orjson` advisories (#134).

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Search limit | Phase 2, `SearchLimit` | Phase 3, `serve` | `None` means unlimited; a slot is held until the search's last worker thread ends |
| Search drain | Phase 2, `SearchLimit.stop()` and `drain(wait_secs)` | Phase 3, shutdown | `stop()` refuses new and waiting searches at once and is safe to call from a signal handler; `drain` returns `False` if a whole search is still running |
| Index close | Phase 2, `close(wait_secs)` | Phase 3, shutdown | `None` closes at once. A number, including 0, never closes under a running read; it returns `False` instead |
| Rerank cap | Phase 2, `CrossEncoderReranker` | Phase 3, `serve` | `None` means unlimited; waiting uses no thread |
| Tool server | existing `create_server` | Phase 3, HTTP app | No per-connection state in handlers |
| Settings | Phase 3, `ServerConfig` | Phase 4, benchmark | Limits can be set through the environment |

## Architecture & Call Flow

```mermaid
graph LR
    C[MCP client] -->|"POST /mcp"| U[uvicorn and SDK app]
    C -->|stdio| S[Existing stdio transport]
    U -->|"Host, Origin, size checks"| T[create_server dispatcher]
    S --> T
    T -->|gate, status, metadata| X[Short-work threads]
    X --> I[ReopeningIndexStore]
    T -->|search tools, HTTP only| L[SearchLimit]
    L --> R[HybridRetriever]
    T -->|search tools, stdio| R
    T -->|"get_doc, get_example"| R
    R --> M[Embedding model]
    R -->|"capped over HTTP"| K[Reranker]
    R --> I
    F[refresh process] -->|refresh lock and generation| I
```

```mermaid
sequenceDiagram
    participant C as Client
    participant H as HTTP app
    participant D as Dispatcher
    participant X as Short-work threads
    participant L as SearchLimit
    participant W as Search threads
    C->>H: POST tools/call
    H->>D: call_tool
    D->>X: check the index is available
    X-->>D: ready
    D->>L: wait for a slot
    alt slot free within the search wait
        L->>W: embed, look up, rerank (capped)
        W-->>L: result, slot released
        L-->>D: result
        D-->>C: 200 JSON result
    else still full, or shutting down
        L-->>D: busy
        D-->>C: 200 JSON tool error with retry advice
    end
```

| Step | Trigger | Enters context | Cleared/persisted | Turn boundary |
|------|---------|----------------|-------------------|---------------|
| 1 | `serve --transport http` | Settings, models, open index | Kept for the life of the process | Port is listening |
| 2 | POST arrives | One request and its headers | Dropped with the response; no session | Response sent |
| 3 | Search admitted | One slot; an index user for each read | Slot released when the search's last thread ends; index user when each read ends | Search ends |
| 4 | `refresh` starts | Refresh lock held | Calls get retry advice; index reopens afterwards | Next call after `refresh` |
| 5 | SIGTERM or Ctrl-C | Deadline | Index closed if running calls finish in time; left alone if not | Process exits |

## Testing Notes

### Test Approach

- Unit tests for the limits, drain, settings, and host rules, using events rather than sleeps to control timing.
- Integration tests with real processes and sockets, using the seeded index from `test_mcp_v2_compat.py`.
- The existing stdio contract and lifetime tests run unchanged as the regression check, in both Phase 2 and Phase 3.
- Windows cannot open the persisted index, so it runs only the unit tests that need no index.

### Test Results

- (fill in during implementation)

### Edge Cases Tested

- (fill in during implementation)

## Acceptance Criteria

- `serve` with no options passes every existing stdio test unmodified, and the Phase 1 benchmark keeps stdio within its latency bound.
- A 2026-07-28 client and a 2025-11-25 client both complete a search over HTTP, and a client that initialised on one process gets answers from another.
- No more than 8 searches and 8 reranks run at once (unit tests in Phase 2).
- With 100 clients in either mix, peak RSS stays under 3 GB on the test laptop, and every request gets a result or retry advice (HTTP benchmark).
- p95 for `tools/list` and `get_hub_status` stays under 100 ms while searches are saturated (HTTP benchmark).
- SIGTERM during a search returns that search's result, closes the index, and exits 0. A search that never finishes cannot hold the process past the shutdown wait plus the bounded `atexit` step.
- Unlisted Hosts get 421, unlisted Origins get 403, and every form of `--allowed-host` accepts the requests its table row describes.
- `ruff`, `mypy`, and the full test suite pass, and the live smoke checks have been run.
- Documentation and accepted risks match the new transport.

<!-- reviewed: 2026-12-27 @ 55c88a2867861c5ccef101a61bdba2dfc6dd29dd -->

<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [x] Phase 1: Bound the reranker's memory and CPU
- [x] Phase 2: Make concurrent calls safe
- [x] Phase 3: Add the HTTP transport
- [x] Phase 4: Measure it and update the docs

## Findings

- 2026-12-26: `/review-plan` ran five lenses and a contradiction pass (1 Critical, 23 Important, 9 Minor). All were accepted and are reflected above; none were waived.
- 2026-12-27, Phase 1: `just benchmark-rerank` on a 16-core M4 Max that was busy with other programs, before the defaults changed. The absolute times are high for that reason; compare rows only.

  | Batch | Threads | Concurrency | p50 ms | p95 ms | Reranks/s | Peak RSS MB | Est. search p50 ms | Change |
  |---|---|---|---|---|---|---|---|---|
  | 32 | default (4) | 1 | 639 | 882 | 1.5 | 1478 | 792 | +0.0% |
  | 32 | 1 | 1 | 1210 | 1421 | 0.9 | 1480 | 1363 | +72.1% |
  | 4 | default (4) | 1 | 488 | 630 | 2.0 | 506 | 642 | -19.0% |
  | 4 | 1 | 1 | 746 | 1152 | 1.3 | 510 | 900 | +13.6% |
  | 32 | default (4) | 8 | 1750 | 2511 | 4.2 | 5118 | - | - |
  | 32 | 1 | 8 | 1682 | 2242 | 4.3 | 5207 | - | - |
  | 4 | default (4) | 8 | 1361 | 1773 | 5.4 | 1276 | - | - |
  | 4 | 1 | 8 | 1226 | 1907 | 5.6 | 1442 | - | - |

- 2026-12-27, Phase 1, change from the plan: the cross-encoder uses batch 4 but keeps the default thread count (at most 4) instead of 1. One thread raised the estimated single-search p50 by 13.6%, over the 10% limit, and the plan says to choose again from the table in that case. The batch size gives the memory saving on its own, and throughput at 8 reranks is nearly the same.
- 2026-12-27, Phase 1, repeat runs: over three full runs on the same busy machine, batch 4 with the default threads changed the estimated single-search p50 by -19%, -21%, and -31%. Batch 4 with one thread gave +14%, +40%, and +9%. One run with a 0.05 s duration failed an assertion that was not captured, probably the 10% latency check, so do not shorten the runs.
- 2026-12-27, Phase 2, additions to the plan: `services/retrieval/hybrid.py` now waits for every concept before it raises, because `asyncio.gather` returned at the first failure and would have freed the slot while other concepts still ran. stdio's final close first waits up to 5 seconds for a running index read, because the new short-work threads outlive the event loop. Breaking each of 15 guarantees in a scratch copy made a test fail every time.
- 2026-12-27, Phase 2 review, for Phase 3: size the default thread pool for five-concept searches, not only for twice the search limit, or `get_doc` queues behind them. `close(0)` can also return `False` when another thread only holds the lock briefly, so shutdown should pass a small minimum wait. A short-work thread can wait for the index lock while a `refresh` runs, and neither `drain` nor `close` waits for it, so it must not be able to hold up the exit.
- 2026-12-27, Phase 3, signals: `ShutdownSignals` keeps the handlers for the whole run and uvicorn's `capture_signals` is overridden, so uvicorn never raises a signal again. A repeat within 1 second of the first is ignored: under `uv run`, SIGTERM to the process group reached the hub twice (once directly, once forwarded by uv), which had skipped the clean shutdown.
- 2026-12-27, Phase 3, additions to the plan: `--allowed-host HOST:443` (or `:80`) also accepts the host without the port, because clients leave out a default port. SDK and uvicorn request loggers keep an exception's type and frames but drop its message, which can hold query text. The SDK's `Terminating session: None` line, once per request, is silenced at INFO.
- 2026-12-27, Phase 3, known limit: on Linux two processes can bind a port that neither listens on yet (from the kernel's bind rules, not run), so a second hub started while the first loads models fails only when it starts to listen. It exits 1 and says another server took the port.
- 2026-12-27, Phase 3: a test fails for each of 17 guarantees broken one at a time in a scratch copy. The HTTP unit tests have not run on Windows yet; CI does that.
- 2026-12-27, Phase 4, HTTP load benchmark (`just benchmark-http-load`, 20 s per step, 62,990 index records, M4 Max with 16 CPUs, macOS). Other programs kept the machine busy (load average 20 to 60), so an idle one should be faster. The last four rows were measured again on their own, because the load average rose to 178 during them; under that load 47% of answers at 16 clients were retry advice. No request failed in either run. Peak RSS is per server process and includes the earlier steps of its mix.

  | Search wait | Mix | Clients | Searches/s | p50 ms | p95 ms | Retry answers | `tools/list` p95 ms | `get_hub_status` p95 ms | Peak RSS MB |
  |---|---|---|---|---|---|---|---|---|---|
  | 600 s | single | 1 | 2.1 | 390 | 540 | 0% | 6 | 10 | 918 |
  | 600 s | single | 4 | 5.0 | 773 | 920 | 0% | 8 | 17 | 1222 |
  | 600 s | single | 16 | 5.6 | 2482 | 2922 | 0% | 24 | 24 | 1617 |
  | 600 s | single | 100 | 6.3 | 13671 | 15757 | 0% | 20 | 27 | 1633 |
  | 600 s | five-concept, one in four | 1 | 1.6 | 403 | 1154 | 0% | 5 | 4 | 1456 |
  | 600 s | five-concept, one in four | 4 | 3.0 | 1295 | 1662 | 0% | 10 | 22 | 1839 |
  | 600 s | five-concept, one in four | 16 | 2.4 | 5216 | 6726 | 0% | 21 | 26 | 1947 |
  | 600 s | five-concept, one in four | 100 | 3.2 | 22194 | 29801 | 0% | 16 | 32 | 2012 |
  | 5 s (default) | single | 1 | 2.3 | 374 | 469 | 0% | 4 | 4 | 903 |
  | 5 s (default) | single | 4 | 4.8 | 691 | 874 | 0% | 7 | 9 | 1214 |
  | 5 s (default) | single | 16 | 5.7 | 2571 | 3040 | 0% | 9 | 23 | 1646 |
  | 5 s (default) | single | 100 | 5.5 | 6132 | 6724 | 57.6% | 23 | 28 | 1656 |
  | 5 s (default) | five-concept, one in four | 1 | 1.6 | 370 | 1192 | 0% | 9 | 29 | 1451 |
  | 5 s (default) | five-concept, one in four | 4 | 2.1 | 1658 | 2307 | 0% | 14 | 21 | 1798 |
  | 5 s (default) | five-concept, one in four | 16 | 2.5 | 5434 | 6137 | 0% | 28 | 31 | 1967 |
  | 5 s (default) | five-concept, one in four | 100 | 2.5 | 6977 | 8613 | 75.8% | 40 | 34 | 2022 |

  The defaults stay (8 searches, 5 s): nobody is turned away at 16 clients, and memory stays under 3 GB.
- 2026-12-27, Phase 4, what the first full run found. It failed, and three things changed before the run above:
  - Peak RSS reached 4.8 GB. ONNX Runtime keeps working memory for every thread that has run a model, and capped reranks ran on the event loop's 88 threads. They now have as many threads as the cap. In isolation, 8 reranks at once peaked near 4.1 GB on 88 threads and 1.9 GB on 8, at the same speed. stdio has no rerank cap and still uses the default pool, so it probably has the same growth (not measured).
  - One request in about 1,200 was lost: uvicorn closes an idle connection after 5 seconds, just as a client may reuse it. The server now waits 75 seconds.
  - `get_hub_status` and `tools/list` reached a p95 of 0.4 to 0.8 seconds with 100 clients, because the benchmark's clients started, timed out, and retried in the same instant. They now start over 5 seconds and vary the pause. A real burst of 100 requests at once would still see that delay.
  - The benchmark also left out searches that finished after their step, which hid the longest waits. It now counts them.
- 2026-12-27, Phase 4: `get_hub_status` counted the whole index twice per call (0.4 s). The counts are now kept until another process writes the keyword index or the index is reopened.
- 2026-12-27, review round 1, decisions. 17 findings were fixed, none were turned down:
  - Shutdown has one deadline, counted from the first signal, and it now holds in every state once the port is bound, model loading and a stuck index close included. A thread of its own waits for the signals and ends the process, because the main thread runs signal handlers only between Python instructions. After the deadline, only the exit hooks get up to 1 second more. With a wait of 0 the process exits at once and may leave the index open.
  - A disconnect cancels a request of MCP 2026-07-28 or later, which that protocol asks for and the SDK does only for streamed responses. A search still in the queue never starts; a running one keeps its slot until its threads end. Older protocols say a disconnect is not a cancellation, so nothing changes for them. For new clients this replaces the trade-off above, "Accept that an abandoned search still runs".
  - All index reads of one search, for every concept and every `get_code_snippet` step, come from one opened index. A search that a finished `refresh` overtakes fails with the existing retry message. It holds no use of the index between reads, so it does not delay the reopen; it keeps the first handle only to notice one. Search latency did not change (one concept p50 185 ms against 196 ms before, five concepts 427 ms against 426 ms, real index).
  - uvicorn uses its h11 parser with a limit of 64 KiB on unfinished headers, because httptools has no limit: 32 MiB of headers took 1.6 GB of memory, and now the connection is closed after the first few buffers. h11 is a direct dependency, from 0.16 for CVE-2025-43859.
  - A request that repeats `Host` or `Origin` gets 400 on every path. The bound addresses, not the name, decide whether `--allowed-host` is needed. Exception messages are dropped for every logger under `mcp` and `uvicorn` (`_REQUEST_LOGGERS`) where log records are made, and for asyncio in the event loop's exception handler.
  - 28 guarantees broken one at a time in a scratch copy each made a test fail. Not tested here: Windows (CI runs the unit tests there), and a native call that never lets another Python thread run, which would hold up the exit.
- 2026-12-27, review round 1, load benchmark repeated once after these fixes, with the settings of the Phase 4 table (load average 4 to 18, against 20 to 60 then, so the rows are faster mostly for that reason). No request failed.

  | Search wait | Mix | Clients | Searches/s | p50 ms | p95 ms | Retry answers | `tools/list` p95 ms | `get_hub_status` p95 ms | Peak RSS MB |
  |---|---|---|---|---|---|---|---|---|---|
  | 600 s | single | 1 | 2.4 | 299 | 378 | 0% | 3 | 2 | 905 |
  | 600 s | single | 4 | 7.9 | 451 | 527 | 0% | 4 | 4 | 1295 |
  | 600 s | single | 16 | 10.8 | 1353 | 1569 | 0% | 6 | 9 | 1623 |
  | 600 s | single | 100 | 11.2 | 8704 | 9397 | 0% | 5 | 19 | 1667 |
  | 600 s | five-concept, one in four | 1 | 2.2 | 310 | 799 | 0% | 3 | 8 | 1552 |
  | 600 s | five-concept, one in four | 4 | 3.9 | 836 | 1223 | 0% | 5 | 9 | 1871 |
  | 600 s | five-concept, one in four | 16 | 3.5 | 4325 | 4772 | 0% | 12 | 27 | 1944 |
  | 600 s | five-concept, one in four | 100 | 3.2 | 21195 | 28825 | 0% | 15 | 37 | 1954 |
  | 5 s (default) | single | 1 | 3.5 | 250 | 406 | 0% | 9 | 8 | 902 |
  | 5 s (default) | single | 4 | 5.1 | 664 | 799 | 0% | 7 | 19 | 1267 |
  | 5 s (default) | single | 16 | 6.6 | 2240 | 2460 | 0% | 13 | 27 | 1559 |
  | 5 s (default) | single | 100 | 7.0 | 5949 | 6362 | 50.0% | 19 | 34 | 1574 |
  | 5 s (default) | five-concept, one in four | 1 | 2.4 | 349 | 948 | 0% | 7 | 5 | 1459 |
  | 5 s (default) | five-concept, one in four | 4 | 3.5 | 953 | 1335 | 0% | 6 | 9 | 1761 |
  | 5 s (default) | five-concept, one in four | 16 | 4.0 | 3642 | 3941 | 0% | 10 | 23 | 1891 |
  | 5 s (default) | five-concept, one in four | 100 | 3.6 | 6613 | 7873 | 68.5% | 11 | 14 | 1958 |

  h11 made no visible difference to search speed or memory (peaks within about 7% of the Phase 4 ones, mostly lower). Its cost shows only without a search: `tools/list` against a stub server fell from about 4,600 to 3,800 requests per second, p50 1.7 to 2.0 ms.
- 2026-12-27, review round 2, superseded text above the marker: Phase 3 "Shutdown", bullets 2, 3 and 5 (`handle_exit`, signal handlers that set `should_exit`, `os._exit` only on failure), and "Shutdown order", step 5 and the last paragraph. The first decision of review round 1 replaces them: a thread takes the signals, and the process always ends with `os._exit`.
- 2026-12-27, review round 2, decisions. 14 findings, all accepted; one is answered with documentation only:
  - A read is refused if the `refresh` generation changed since the index was opened, checked after the read. `refresh` changes it when it takes its lock, before its first write, so an unchanged generation means only old records. The check before the read could not see a refresh that started in between. Known gap: a `refresh` that cannot use its lock file changes no generation. SQLite's data version would not close it, because deletes change the vectors before the keyword rows. The one-shot CLI queries do not make this check.
  - The staleness footer and the corpus hint are read before the tool reads the index, for both front doors. Read afterwards, they described the index as it was after a `refresh`, and old results looked fresh. Now fresh results can carry an outdated note in the opposite race, which is the safe side.
  - `localhost` that is bound to a network address gets no implicit loopback `Host` and `Origin` entries. One rule now decides those entries and whether `--allowed-host` is needed.
  - One function gives the canonical form of a host, for `--allowed-host` and for both headers, so every spelling of an IPv6 address matches. A header value that is not a host goes to the SDK as before.
  - A disconnect is noticed even when more bytes follow the request. The server keeps reading while it answers, and closes a connection that has sent more than 64 KiB beyond the request, so the memory per connection stays bounded. That close loses the answer of a client that pipelines more than that, which no MCP client is known to do.
  - The shutdown deadline does not cover the lookup of a `--host` name, before the port is bound. Nothing is open then: SIGTERM ends the process at once, and Ctrl-C when the lookup returns. The code stays as it is.
  - `check_deprecation` reads have a pool of one thread, like the capped reranks, instead of a lock and a callback. `snapshot()` is part of the `IndexReader` protocol. A test sends each protocol header through the SDK's session manager, so that an SDK change to the routing rule fails here.
  - The 64 KiB header limit applies to headers that have not ended after a read. 100 KB of headers that arrived at once were accepted, so the smoke test now sends 400 KB.
- 2026-12-27: PR #173 has merged (9c2c907) and is in this branch, so its two mentions above the marker ("Before starting", "Dependencies") no longer block anything.
- 2026-12-27, review round 3, decisions. 16 findings (two pairs were duplicates): 15 accepted, 1 refuted.
  - Both front doors parse a tool's arguments with its input model before anything else reads them (`parse_arguments`), and the step that reads the index notes takes the parsed input. The hint had searched the raw text before its limit was checked: a 4 MB query took 2.2 s, and 8 at once took 18 s with stalls of 2.4 s. Now they take 4 ms and 28 ms. The other design, reading the indexed repos on every search and matching the hint afterwards, would add 82 ms to each one-shot search of about 1.2 s. An invalid search also no longer waits for a slot.
  - Every index read, for `get_hub_status` and metadata too, goes through one function that compares the `refresh` generation after the read, whether it returned or failed. A read that failed because a `refresh` had deleted its collection used to return the raw Chroma error.
  - The hub refuses a `Host` (421) or `Origin` (403) that does not parse, on every path. This replaces "goes to the SDK as before" in round 2: the SDK compares `localhost:*` by prefix, so `localhost:abc` passed. An empty port (`localhost:`) is refused too.
  - The 64 KiB limit on bytes after a request now holds in every h11 state except the request body, which uvicorn limits. After `Connection: close`, one read could leave up to 256 KiB. That was bounded, and a disconnect was noticed, but the limit was not the documented one. The check also runs when a pipelined request starts, not only when data arrives.
  - `bind` in `http_transport.py` binds, applies the bind rule to the bound addresses, and returns the sockets with their header rules as one object.
  - The time kept back for closing the index is at most half of the shutdown wait, so a wait of 0.25 s or less still gives calls some time.
  - stdio no longer closes the index under a read that outlasts its 5 seconds. Python waits for that thread before it exits in either case; the forced close only made the read fail, and an index that was only read needs no close.
  - Refuted: that the SDK never parses forms. Its authentication routes do (`mcp/server/auth`), so the `python-multipart` entry in AGENTS.md stands.
  - Search latency did not change (real index, p50: one concept 121 ms against 120 ms before, five concepts 443 ms against 441 ms).
- 2026-12-27, review round 4, decisions. 9 findings: 7 accepted (one with documentation only), 2 refuted.
  - The three index reads of `get_hub_status` are one use of the index (`ServingIndex.one_state`), so the check at its end covers all of them. Each read had passed its own check, but a whole `refresh` fits between two of them, and the answer then gave old counts with the new timestamp. A `refresh` that begins during the last read now gives the retry message too; before, the answer left out the repos.
  - No path closes the index under a running read. The stdio watchdog did; it now waits at most 0.5 seconds, less than the 1 second its forced exit allows for this step, and then leaves the index open. The "close now" mode of `ReopeningIndexStore.close` had no other user and is gone.
  - A repeated `Origin` gets 403 with the SDK's text. This replaces the 400 of round 1: MCP requires 403 for any invalid `Origin` that is present. A repeated `Host` stays 400, as HTTP requires. `Host` is now judged first, so a bad `Host` with a repeated `Origin` gets the `Host` answer.
  - An empty `Origin` is still accepted, as decided in round 3: the SDK treats it like an absent one, and browsers do not send it. The docs now say so.
  - Refuted: that the SDK has no `Terminating session` message (it is in `mcp/server/streamable_http.py`), and that the threat model says other paths skip the header checks (the sentence before says that they do not).
- 2026-12-27, review round 5, decisions. 9 findings: 7 accepted (four with documentation only), 2 left as they are.
  - `check_deprecation` reads its notes, the deprecation map and the framework version inside `ServingIndex.one_state`, on the short-work threads, like `get_hub_status`. The index lock that it took did not exclude `refresh`, which takes only `refresh.lock`, so a `refresh` between two reads could pair the old map with the new version. The lock and its pool of one thread are gone from the server. This replaces the round 2 decision about that pool, the Phase 2 review's note that a short-work thread can wait for the index lock, and, above the marker, the "Review Focus" bullet about that lock and the Phase 2 step that puts an `asyncio.Lock` around it. The one-shot CLI has its own path and still makes no such check (the known gap of round 2). `services/index/locking.py`, which predates this branch, now has no caller; it is left for a separate change.
  - uvicorn is told to use one worker. Otherwise it reads `WEB_CONCURRENCY`, and an empty or non-numeric value stopped the start. The only other variable that its `Config` reads, in 0.31.1 and in 0.41.0, is `FORWARDED_ALLOW_IPS`. It stays: it changes only the client address, which the hub does not use, and the scheme in the redirect from `/mcp/`, which an operator behind a TLS proxy may want.
  - The signals are taken before the warning about a non-loopback address, because writing to a full stderr pipe blocks, and a signal then ended the process at once.
  - "`Host` is judged first" in round 4 holds for a `Host` that does not parse or is repeated. One that is only not listed is refused later, by the SDK, so a repeated or invalid `Origin` is answered before it. Both are refusals, so the code stays.
  - A `Host` that does not parse gets 421, although RFC 9112 section 3.2 names 400. That is on purpose: it is the SDK's answer for a `Host` that is not listed.
  - The threat model's sentence about other paths, which round 4 defended, was true but was misread again. It is reworded: every path refuses a malformed or repeated value, and only `/mcp` compares the values with the allowed lists.
  - Accepted: the watchdog's wait can exceed 0.5 seconds when closing a retired index stalls, because the wait needs the lock that this close holds. The watchdog's own forced exit bounds it.
  - Accepted: status calls that arrive together right after a `refresh` can each count the index once. A count is short, and this happens only once per `refresh`.
- 2026-12-27, live smoke run over HTTP after review round 5, on the real index (62,990 records, pipecat 1.18.0), read-only. The checklist items that need no `refresh` passed through the MCP SDK's client, except that item 35 still expected a replacement that pipecat has since deprecated (corrected). The same 166 calls gave identical answers over 2026-07-28 HTTP, 2025-11-25 HTTP and stdio. Items 63 to 66 passed, with Claude Code as the real client. Not covered: items that need a `refresh`, and a live corpus hint, because every vendor queried is indexed. Opening the index adds a row to Chroma's own `acquire_write` table; no other table changed.

## Promoted Decisions

- `docs/decisions/20261231-http-uses-the-sdk-app.md`: Serve HTTP with the MCP SDK's stateless app, as an option
- `docs/decisions/20261231-limit-whole-tool-calls.md`: Limit whole tool calls over HTTP, in the tool dispatcher
- `docs/decisions/20261231-one-index-state-per-call.md`: All results of one tool call come from one state of the index

## Issues & Solutions

## Final Results
