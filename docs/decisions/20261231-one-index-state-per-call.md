# All results of one tool call come from one state of the index

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/services/index/*, src/pipecat_context_hub/services/retrieval/hybrid.py, src/pipecat_context_hub/server/main.py, src/pipecat_context_hub/server/tools/*, src/pipecat_context_hub/shared/interfaces.py, src/pipecat_context_hub/shared/response_finish.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261226-feature-stateless-http-transport.md

## Decision

Everything that one tool call reads and combines comes from one state of the index. If a `refresh` gets in between, the call fails with a message to retry. It never returns a mix.

## Why

- `serve` keeps answering while a `refresh` rewrites the index. A search makes several reads, and a whole `refresh` fits between two of them.
- A mixed answer looks right. It had shown old counts with a new timestamp, and could pair an old deprecation map with a new Pipecat version. A retry costs one more call.

## Alternatives rejected

- **A check before each read.** It cannot see a `refresh` that starts right after it, so the check comes after the read.
- **Holding the index open for the whole search.** That would delay the reopen after a `refresh`.
- **SQLite's data version.** Deletes change the vectors before the keyword rows, so it changes too late.

## Consequences

- A search reads through `snapshot()`. Several reads that are combined go through `one_state()`. A new tool that reads twice must use one of them.
- With Chroma and SQLite, the generation that `refresh` changes before its first write is compared after every read. With Postgres, the call stays on one build (`20261231-postgres-build-per-refresh.md`).
- The staleness footer and the corpus hint are read before the tool reads the index. New results can then carry an old note, but old results never look fresh.
- Known gaps with Chroma and SQLite: a `refresh` that cannot use its lock file is not noticed, and the one-shot CLI commands do not make this check.
