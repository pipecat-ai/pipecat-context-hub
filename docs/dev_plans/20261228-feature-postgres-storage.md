# Task: Optional Postgres storage for the index

**Status**: In review
**Component**: services/index, shared/config, cli
**Assigned to**: vr000m
**Priority**: High
**Branch**: claude/project-thread-teki3y
**Created**: 2026-12-28

## Objective

Let the hub keep its index in Postgres 18 with pgvector when `PIPECAT_HUB_DATABASE_URL` is
set. When it is not, nothing changes: Chroma and SQLite, no new dependency, same behaviour.

## Context

Several hubs that share one database start faster and all see a new index at the same moment.
The same storage is useful to someone who already runs Postgres locally. Adding it as an option
to the local hub first tests it on real indexes before anything depends on it.

Only the storage is in scope. Several versions side by side, freezing a version, and how a
shared hub is hosted are not.

## Requirements

- One setting chooses the storage for `refresh`, `serve`, the query commands and the dashboard
  scripts. The password in it never reaches a log, an error or a tool answer. A project's
  `.env` cannot set it.
- The driver is an optional extra. Without it, the error says what to install.
- Keyword results are identical to today's. Vector results are the exact nearest records.
- `serve` answers normally during a refresh, and no search mixes two indexes.
- A refresh that fails or is stopped leaves the index in use unchanged.
- Two refreshes cannot write to one database at once, also from two machines.

## Design

- **A build for each refresh.** `chunk_<n>` (text and metadata), `vec_<n>` (vectors) and
  `post_<n>` (words with positions) hold one complete index. A refresh copies the live build,
  changes the copy and publishes it by updating one row (`live`) in one transaction. The
  build before it is kept for searches that are still running; older ones are dropped. A failure
  to drop them does not fail the refresh, and the next one tries again.
- **Separate tables, not partitions of shared ones.** Dropping a build is then a plain
  `DROP TABLE` that never locks the live one.
- **The writer** (`PostgresIndexStore`) uses one connection that holds an advisory lock. An
  unpublished build that it finds when it opens is an interrupted refresh, and is continued.
  It ignores the time limits that the role or the database sets, which are meant for readers.
- **What may be published.** In a published build, each source is complete at the revision that
  its marker names, or it is exactly as in the live build, marker included, or it is absent,
  because it was removed on purpose or never was complete. No record is there without a marker.
  One function (`_settle_sources`) makes this true, just before publishing and also when an
  interrupted build is opened. It takes back from the live build what a refresh did not complete.
  A repo's marker is written in the transaction that clears its pending flag, so finished sources
  are not indexed again. Policy is checked there too: what is excluded by now is not taken back.
- **A `--reset-index` build** has nothing to take back from. It is published without the sources
  that failed, never with half of one, and the exit code is the usual one. A later plain `refresh`
  fetches them (owner's decision, 2026-12-28).
- **An empty build** replaces the live one only if every source was removed on purpose. Then no
  build is live. If failures made it empty, the live one stays.
- **The reader** (`PostgresServingIndex`) looks up the live build once for each tool call and
  stays on it, for the deprecation map too. It needs neither the refresh lock nor reopening. A
  one-shot command and an export stay on one build for all their reads.
- **Slow searches** cannot block other calls. A read stops after 8 seconds unless Postgres sets
  another limit, a search starts no read after 15 seconds, and searches together use at most six
  of the eight connections.
- **pgvector can be in any schema.** Each session looks up which one, and its search path is
  `pg_catalog` and that schema only.
- **Locks in the data directory.** Every refresh takes `clones.lock`, because refreshes share the
  clones. Only one that writes the embedded index takes `refresh.lock` as well.
- **The address** is checked in one place (`_location`), against a strict pattern and then
  against what the driver parsed. What does not pass is refused, and nothing else is ever shown.
  The driver's own messages go to the log, not to MCP clients.
- **Vectors are compared one by one.** At 28,000 records this takes about 30 ms, and an HNSW
  index lost matches in filtered searches. All filters are part of the query, so the nearest
  records are chosen among those that match.
- **Keywords** use FTS5's tokenizer, run in memory, and FTS5's BM25 formula written in SQL. A
  word that the query repeats is looked up once, and its score is multiplied.
- **The deprecation map** stays a file in the data directory, one for each Pipecat commit. It is
  written before the build is published, and the build's metadata names it, so both change in the
  same step. Several databases can share a data directory.

## Results

Measured on 2026-12-28 with Postgres 18.6 and pgvector 0.8.6 in a container on a 4-core Linux
machine, with the default corpus (28,392 records). The reranker was not available there.

| Check | Result |
|---|---|
| Keyword search, 56 queries with each of 6 filters | Same records, order and scores as SQLite in all 336 |
| Vector search, same queries | Every record that both returned had the same content and score. The lists differ where Chroma's approximate index misses a near match |
| Median and slowest keyword search | 13 to 26 ms and 456 ms (SQLite: 1 to 3 ms and 11 ms) |
| Median and slowest vector search | 21 to 32 ms and 41 ms (Chroma: 13 to 71 ms and 828 ms) |
| Full `refresh` into an empty database | 28,392 records, no errors, 725 s (670 s into Chroma and SQLite) |
| `refresh` with nothing to update | 19 s, of which about 7 s copies the live build |
| 2,029 calls to `serve --transport http` while a refresh ran and published | No errors; median 82 ms |
| `refresh --force` killed after 40 s | The live index was unchanged, and the next refresh continued |
| Database stopped and started under a running `serve` | A tool error after 10 s, then answers again without a restart |

## Known limits

- `refresh` has to run on each machine that serves, because of the deprecation map file. After a
  refresh elsewhere moved to another Pipecat commit, `check_deprecation` reports that its data is
  missing until the machine has refreshed too.
- Old deprecation map files (about 0.6 MB each) are not deleted, because another database may
  use them.
- A search that is still running after two more refreshes were published fails, and asks for a
  retry.
- If a refresh is interrupted after it indexed a new Pipecat commit, and the next one cannot
  fetch Pipecat, the commit before it is published again, because the version of the new one was
  not recorded.
- If every source fails in a `refresh --reset-index`, the live index stays, with the repos that
  are excluded by now. The next plain `refresh` removes them.
- The `metadata.db` read contract covers only the embedded index.
- Keyword searches are slower than SQLite's (see Results).
- `get_hub_status` shows the database's host name to every client. A hub open to others may want
  to hide it.

## Acceptance Criteria

- [x] The same tests pass on both kinds of storage, on Postgres 18 with pgvector.
- [x] CI runs them against a Postgres service.
- [x] A real `refresh`, `status`, search and `serve` work with the index in Postgres.
- [x] `serve` answers every call during a `refresh`.
