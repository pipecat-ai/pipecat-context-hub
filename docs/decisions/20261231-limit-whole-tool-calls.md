# Limit whole tool calls over HTTP, in the tool dispatcher

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/server/search_limit.py, src/pipecat_context_hub/server/dispatch.py, src/pipecat_context_hub/server/main.py, src/pipecat_context_hub/server/http_transport.py, src/pipecat_context_hub/services/retrieval/cross_encoder.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261226-feature-stateless-http-transport.md

## Decision

Over HTTP at most 8 searches run at once. One tool call takes one slot, however many concepts it contains, and keeps it until its threads end. A call that waits longer than 5 seconds gets a tool error that asks the agent to retry. The number of reranks at once has a cap of its own, equal to the search limit. stdio has no limit.

## Why

- Reranking uses most of the memory and CPU, and a call with five concepts reranks five times. A slot for each call alone would not bound it.
- Calls that do not search must stay fast while every slot is taken.
- Shutdown has to wait for whole calls.
- With these limits nobody was turned away at 16 clients, and memory stayed under 3 GB.

## Alternatives rejected

- **uvicorn's `limit_concurrency`.** It would also refuse `tools/list`, and answers with a bare 503 that tells an agent nothing.
- **A slot for each concept.** It could admit half a call.
- **A limit on stdio.** One client owns that process, and a new retry answer would change how it behaves.

## Consequences

- Each tool declares `takes_slot` in the dispatcher. A new tool that searches or reads much of the index sets it. `get_example` does, because it reads and rebuilds a whole file.
- Reranks run on as many threads as the cap. ONNX Runtime keeps working memory for every thread that ran a model: 8 reranks peaked near 4.1 GB on 88 threads and 1.9 GB on 8.
- The slot belongs to the thread, not to the request. A cancelled call keeps it until its work has ended.
