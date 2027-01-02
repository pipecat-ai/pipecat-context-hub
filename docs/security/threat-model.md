# MCP Server Threat Model

## Scope

This document covers the Pipecat Context Hub MCP server and its refresh/runtime
pipeline:

- `pipecat-context-hub refresh`
- `pipecat-context-hub builds create`, which builds one Pipecat version in Postgres
- `pipecat-context-hub serve`, over stdio or HTTP (`--transport http`)
- local Chroma/SQLite persistence under `storage.data_dir`
- the optional index in Postgres (`PIPECAT_HUB_DATABASE_URL`)
- remote documentation ingestion
- remote GitHub repository ingestion
- local model loading for embeddings and optional reranking

Out of scope for this document unless they directly affect the server runtime:

- dashboard static assets and visualization scripts
- client configuration templates
- downstream editor/agent behavior after MCP responses leave this process

## Security Goals

- Remote content must remain data-only. Fetching docs, repositories, or model
  artifacts must not create an execution path for untrusted code.
- Filesystem writes and deletes must remain scoped to the configured local data
  directory.
- A compromised or suspicious upstream repository or ref must be skippable by
  local policy without forcing users to ingest it.
- Long-lived server resources must not accumulate across repeated refresh or
  serve cycles.
- Developer setup and review workflows must be reproducible from the repo's
  locked dependency state.

## Assets To Protect

- local developer machine integrity
- local index data under `~/.pipecat-context-hub/` or configured override
- the index in Postgres, and the database password in its address
- repo metadata and cached commit SHAs
- MCP responses returned to coding agents
- CPU, memory, threads, file descriptors, and disk usage on the developer host

## Trust Boundaries

### Boundary 1: Remote docs to local index

Path:

- `docs.pipecat.ai/llms-full.txt`, or for `builds create` the same file at a pinned
  commit of `pipecat-ai/docs`
- [`docs_crawler.py`](../../src/pipecat_context_hub/services/ingest/docs_crawler.py)
- local chunking and index writes

Risks:

- malicious content attempting prompt or agent injection
- unexpectedly large responses causing memory or disk pressure
- malformed markdown or tags triggering parser bugs

Current controls:

- fetched content is treated as text and chunked, not executed
- HTTP client lifetime is explicit and closable
- `llms-full.txt` is fetched with a maximum payload-size guard
- docs are stored in the local index, not imported as code

Follow-up checks:

- revisit the payload-size cap if real-world corpus growth approaches it

### Boundary 2: Remote GitHub repos to local clone and index

Path:

- configured default repos plus `PIPECAT_HUB_EXTRA_REPOS`
- [`github_ingest.py`](../../src/pipecat_context_hub/services/ingest/github_ingest.py)
- [`source_ingest.py`](../../src/pipecat_context_hub/services/ingest/source_ingest.py)

Risks:

- path traversal or clone-directory escape
- tainted upstream commits or releases
- symlink escape during file reads
- indexing large or adversarial repos that stress memory or storage

Current controls:

- repo slug sanitization and resolved-path containment for clones
- source-ingest guards against symlinks and resolved paths outside the clone
- example discovery, the taxonomy builder and the source ingester refuse a symlinked example, topic or `examples/` directory and a symlinked file (tested on POSIX; Windows junctions are skipped by the same check but untested, and the nested-junction walk in the taxonomy builder is unverified: dev plan `20261015` W9/R8)
- tainted upstream repos can be skipped via `PIPECAT_HUB_TAINTED_REPOS`
- tainted upstream refs can be skipped via `PIPECAT_HUB_TAINTED_REFS`
- fetched refs are now evaluated before local checkout is updated

Residual risks:

- refresh still trusts configured repo owners and the Git transport itself
- extra repos from environment config widen the trust boundary intentionally

Operational policy:

- review upstream release notes or security advisories before removing a repo or
  ref from the taint list
- prefer denylisting an exact tag or commit when possible; denylist the whole
  repo when compromise scope is unclear

### Boundary 3: Model download and local inference

Path:

- HuggingFace Hub model downloads and cache (ONNX weights + tokenizer)
- embedding model load
- optional cross-encoder reranker load

Risks:

- compromised model artifacts
- unexpected memory growth during repeated load/use cycles
- arbitrary model names creating unexpected downloads

Current controls:

- cross-encoder models are allowlisted
- embedding and reranker load locally on CPU
- reranker can be disabled by config or env
- runtime stability is covered by an opt-in benchmark for repeated refresh,
  serve, and concurrent retrieval rounds

Residual risks:

- embedding model name is configurable and not currently allowlisted
- the runtime benchmark is opt-in and not yet wired into CI artifact capture

### Boundary 4: Local persistence and destructive operations

Path:

- `storage.data_dir`
- Chroma persistence
- SQLite metadata store
- reset/delete operations in refresh and recovery flows

Risks:

- deletion outside intended storage root
- index divergence between vector and keyword backends
- stale metadata causing unsafe skips
- resource leaks on shutdown

Current controls:

- storage paths are derived from a dedicated config root
- reset/rebuild flow is explicit through CLI flags
- store close/reset lifecycle exists
- read-path search calls are offloaded to threads to avoid blocking the event loop
- shared Chroma and SQLite clients are now serialized with per-process locks
  so concurrent MCP requests do not drive unsafe native access

Follow-up checks:

- extend the stability benchmark duration or artifact capture if long-run growth
  appears in real-world use

### Boundary 5: MCP stdio server to local agent

Path:

- [`server/main.py`](../../src/pipecat_context_hub/server/main.py)
- [`server/transport.py`](../../src/pipecat_context_hub/server/transport.py)
- local IDE or agent client over stdio

Risks:

- prompt injection through retrieved content
- malformed output breaking clients
- concurrent request behavior causing lifecycle or state bugs

Current controls:

- server exposes explicit MCP tools and typed inputs
- tool descriptions instruct agents to treat the hub as retrieval context, not
  executable content
- read paths use async thread offload for blocking backends
- concurrent retrieval now serializes access to the shared embedding model and
  local index backends to avoid unsafe native concurrency

Residual risks:

- response content is still untrusted input to the downstream agent
- the concurrency benchmark is opt-in and currently runs only on demand

### Boundary 6: MCP HTTP server to network clients

Only with `serve --transport http`; stdio is the default.

Path:

- [`server/http_transport.py`](../../src/pipecat_context_hub/server/http_transport.py)
- [`server/search_limit.py`](../../src/pipecat_context_hub/server/search_limit.py)
- the MCP SDK's HTTP app, served by uvicorn
- any client that can reach the listening address

Risks:

- use by anyone who can reach the port, including other users of the same
  machine on a loopback bind
- DNS rebinding: a web page reaching the server through the user's browser
- large, frequent or slow requests exhausting memory, threads or connections
- work that continues after its client has gone
- disclosure through tool results: everything indexed, private repos included,
  and `get_hub_status`, which returns the names of the configured and indexed
  repos and the full index path (by default `.pipecat-context-hub` in the user's
  home directory, so the path shows where that is and usually the account name)

Current controls:

- binds `127.0.0.1` by default; a non-loopback address needs `--allowed-host`
  and logs a warning. The addresses actually bound decide, not the name
- every path refuses a `Host` (421) or `Origin` (403) that is not a valid host or
  origin, a repeated `Origin` (403) and a repeated `Host` (400). `/mcp` then also
  compares both with the allowed lists and refuses one that is not listed (421 and
  403), which covers DNS rebinding. Other paths do not compare them: they answer
  404, or 307 for `/mcp/`, and reach no tool and no data. A request with no
  `Origin` is accepted, and so is an empty one, which browsers do not send
- the transport, address and port are command options only, so a config file
  cannot turn a stdio server into an HTTP one
- a connection that holds more than 64 KiB of unfinished headers, or of bytes
  that follow a request still being answered, is closed. The size is checked after
  each read of up to 256 KiB, so that much more can be held, and headers that end
  in that read are accepted. Request bodies over 4 MiB are refused with 413 (the
  SDK's limit)
- the length of a tool's arguments is checked before anything else reads them and
  before a call takes a slot
- searches and `get_example` calls running at once are capped, and so are reranks;
  a call that gets no slot in time is turned away
- a search keeps its slot until its threads end, so a disconnect cannot start
  more work than the cap. A disconnect cancels the call of an MCP 2026-07-28
  client; an older client's abandoned search still runs to the end
- one shutdown deadline, counted from the stop signal, that holds from the moment
  the port is bound, model loading included (before that, nothing is open and the
  default signal handling applies); the index is not closed under a running read
- uvicorn's access log is off, and exception messages, which can hold query
  text, are removed from everything the SDK, uvicorn and asyncio log

Not mitigated:

- **no authentication**: every client that can connect can call every tool.
  `--allowed-host` does not restrict clients, which can send any `Host`
- **no TLS**: queries and results cross the network in clear text
- **no rate limit**: the search cap bounds work in progress, not the number of
  requests, waiting searches or calls to the other tools
- **no connection cap**
- **slow clients**: there is no timeout on receiving a request or sending a
  response while the server is running
- **event streams**: clients older than MCP 2026-07-28 can open a GET stream
  that stays open until they close it or the server stops

To serve beyond one trusted machine, put something in front that provides the
missing controls.

### Boundary 7: Hub to Postgres database

Only when `PIPECAT_HUB_DATABASE_URL` is set; files are the default.

Path:

- [`services/index/postgres.py`](../../src/pipecat_context_hub/services/index/postgres.py)
- [`shared/env_loading.py`](../../src/pipecat_context_hub/shared/env_loading.py)
- a database server, which can be on another machine and can have other users

Risks:

- disclosure of the database password in messages, logs or tool results
- a project that redirects the hub to a database of its choice
- another database user whose objects run code with the rights of the hub's user:
  through the schema `pipecat_hub`, its tables, or pgvector
- reading or changing the traffic between the hub and the server
- a failed or interrupted refresh that replaces a good index with a partial one

Current controls:

- the address is held as a secret, and only the host, port and database name (or
  the name of the libpq service) are shown. An address with characters that are not
  percent-encoded is refused, because part of a password could be read as the host
- MCP clients get a general reason when the database fails. What the driver said
  goes to the hub's log, and `refresh` can show it to the user who runs it
- a project's `.env` cannot set the address, and neither can a `config.toml` that
  the `.env` named
- every connection sets its search path to `pg_catalog, pg_temp` first, and the hub
  names the schema of its own tables and of pgvector in each statement
- `refresh` stops before its first write unless the schema and its shared tables
  belong to its own user or to a superuser
- pgvector is used only if its extension and its schema belong to the hub's own
  user, a superuser or the owner of the database. Readers also accept the owner of
  the schema `pipecat_hub`
- each refresh fills a separate build and makes it live in one step, so an
  interrupted one changes nothing. `refresh --reset-index` can publish a partial
  index, and its summary says which sources failed
- `builds create` takes its sources only from `data/hosted_sources.toml`. A lock, from a
  file or from the database, may name no others, and its Pipecat commit must be the one
  of the release tag. Any ingest error or failed check stops it from being published
- the ownership check also covers the tables that versions share

Not mitigated:

- **encryption is the operator's choice**: the driver's default, `sslmode=prefer`,
  accepts an unencrypted connection and does not check the server. Use
  `sslmode=verify-full` for a database on another machine
- **readers trust the owner of the index**: `serve` and the query commands do not
  check who made the schema. Its owner decides what they answer, and can make a read
  run code with the rights of the reading user
- **database rights**: the hub cannot tell if an administrator granted too much.
  `TRIGGER` on its tables lets another user run code with the rights of the user that
  runs `refresh`
- **commits of forks**: GitHub also gives the commits of a fork by their SHA. A lock from a
  file can name one for a source other than Pipecat. `builds create` warns and builds it
- **the log can name the database user and the server's IP address**

[Keeping the index in Postgres](../configuration.md#keeping-the-index-in-postgres)
says how to set up the users and the encryption.

## Assumptions

- the developer intentionally trusts the local Python runtime and package manager
- every client that can reach an HTTP server is trusted to read the whole index
- the administrators of a Postgres database that holds the index are trusted
- default upstream repos are maintained by trusted organizations unless marked
  tainted locally
- network compromise and package registry compromise are outside the scope of
  this application alone and must be mitigated partly through dependency and
  review gates

## Required Review Gates

- quality: `ruff`, `mypy`, `pytest`
- dependency audit: `pip-audit`
- static security scan: `bandit`
- SBOM generation: `cyclonedx-py`

These gates do not replace manual review. They reduce obvious regressions and
provide repeatable evidence during release review.

Current exceptions:

- `pip-audit` ignores four ChromaDB HTTP-server advisories (`CVE-2026-45829`,
  `CVE-2026-45830`, `CVE-2026-45831`, `CVE-2026-45833`) because no fixed
  release exists and the hub runs only the embedded `PersistentClient` (no
  ChromaDB server or endpoint; the hub's HTTP transport serves MCP only). It also ignores three `orjson` advisories
  (`CVE-2026-111182`, `CVE-2026-111189`, `CVE-2026-120506`): no fixed release
  exists, and only ChromaDB's HTTP server and clients call `orjson`. The ignore set lives in `ci.yml` and the
  `justfile` (kept identical by a test); the accepted risk is tracked in
  [AGENTS.md](../../AGENTS.md) and should be revisited as soon as upstream
  publishes a fix.

## Residual Risks

- the runtime stability harness is opt-in rather than CI-enforced or scheduled
- no immutable upstream pinning yet beyond local taint denylisting
- no repo-local automation yet for upstream advisory ingestion; operators still
  need to decide which repos or refs to taint

## Next Hardening Steps

- decide whether to run the runtime stability benchmark in scheduled CI or only
  on demand
- decide whether to add optional ref pinning in addition to denylisting
