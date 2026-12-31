# Serve HTTP with the MCP SDK's stateless app, as an option

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/server/http_transport.py, src/pipecat_context_hub/server/transport.py, src/pipecat_context_hub/server/main.py, src/pipecat_context_hub/cli.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261226-feature-stateless-http-transport.md

## Decision

`serve --transport http` runs the MCP SDK's own Streamable HTTP app: stateless, JSON answers, one endpoint (`/mcp`), one process. stdio stays the default. The endpoint has no authentication, so it binds to loopback by default, always checks `Host` and `Origin`, and refuses any other bind without `--allowed-host`.

## Why

- With stdio each client starts a process with its own copy of the models and the index. One HTTP server shares them.
- The SDK already serves both protocol eras (2025-11-25 and 2026-07-28), requests without a session, and the `Host` and `Origin` checks.
- Without sessions, any server process can answer any call.
- Four processes gave no more throughput than one, because they shared the same cores.

## Alternatives rejected

- **An HTTP route of our own.** The hub would have to follow the MCP specification itself.
- **Refusing GET for old clients.** The SDK opens an idle event stream for 2025-11-25. The specification allows that, and changing it would override the SDK.
- **Several workers.** No gain, and each holds its own models. The hub tells uvicorn to use one, or it would read `WEB_CONCURRENCY`.
- **uvicorn's default parser (httptools).** It has no header limit: 32 MiB of headers took 1.6 GB of memory. The hub uses h11, with a limit of 64 KiB.

## Consequences

- The hub adds only what the SDK lacks: refusal of headers that do not parse or are repeated, the header limit, cancellation when a client of the 2026-07-28 protocol disconnects, and shutdown within one deadline.
- The addresses that are really bound decide whether `--allowed-host` is needed, not the name that was given.
- Query text must not reach the log at the default level. Exception messages of `mcp` and `uvicorn` are dropped for that reason.
- An accepted risk in `AGENTS.md` can no longer rest on "the hub never serves HTTP".
