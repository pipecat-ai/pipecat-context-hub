# Postgres is an optional storage that gives the same answers

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/services/index/*, src/pipecat_context_hub/shared/config.py, src/pipecat_context_hub/shared/env_loading.py, src/pipecat_context_hub/cli.py, src/pipecat_context_hub/cli_query.py, dashboard/scripts/*, pyproject.toml
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261228-feature-postgres-storage.md

## Decision

`PIPECAT_HUB_DATABASE_URL` moves the whole index, vectors and keywords, to Postgres with pgvector. Without it nothing changes: Chroma and SQLite stay the default, and the driver is an optional extra. Both storages have to give the same answers.

## Why

- Several hubs that share one database start faster and all see a new index at the same moment.
- The default needs no server.
- As an option in the local hub, the storage is tested on real indexes before anything depends on it.

## Alternatives rejected

- **Postgres as the default.** Each local user would have to run a server.
- **Letting a project's `.env` set the address.** A project's files can come from anyone. The hub would then connect to a server of their choice and could send it the user's own password, from `~/.pgpass` or `PGPASSWORD`.

## Consequences

- A change to filters, tokenizer or scoring in `fts.py` or `vector.py` needs the same change in `postgres.py`. `tests/unit/test_postgres_index.py` compares the two, and needs `PIPECAT_HUB_TEST_DATABASE_URL`.
- Vector results differ in one way: Postgres returns the exact nearest records, where Chroma's approximate index can miss one.
- A change to the Postgres tables, or to what they hold, needs a new `_FORMAT`.
- The address can hold a password. Only `describe_database()` may be shown, and the driver's messages go to the log, not to MCP clients.
- The deprecation map stays a file in the data directory, so every machine that serves has to run `refresh` too.
