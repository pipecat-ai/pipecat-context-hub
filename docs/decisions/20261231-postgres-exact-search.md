# Postgres compares every vector and repeats FTS5's keyword ranking

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/services/index/postgres.py, src/pipecat_context_hub/services/index/fts.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261228-feature-postgres-storage.md

## Decision

In Postgres, a vector search compares the query with every vector that passes the filters, without an approximate index. A keyword search uses SQLite FTS5's tokenizer and its BM25 formula, written in SQL.

## Why

- An HNSW index lost matches when a search was filtered. Comparing every vector takes about 30 ms for 28,000 records.
- Keyword results have to be the same as with SQLite. Postgres's `ts_rank` gave the same first 20 results in at most 12 of 56 test queries, and FTS5's formula in all 56.

## Alternatives rejected

- **HNSW in pgvector.** Fast, but wrong with filters, and most searches of the hub are filtered.
- **`tsvector` with `ts_rank`.** A different order, so the two storages would answer differently.

## Consequences

- The time of a vector search grows with the index. If the corpus gets many times larger, measure again before adding an approximate index, with filtered searches.
- Keyword searches are slower than SQLite's: a median of 13 to 26 ms against 1 to 3 ms.
- All filters are part of the query, so the nearest records are chosen among those that match.
- Searches do not use parallel query. With it, a few long queries used up the shared memory of a container, and searches of other clients failed.
