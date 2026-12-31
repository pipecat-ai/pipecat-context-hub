# Task: Optional Postgres storage for the index

**Status**: Completed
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
- A refresh that fails or is stopped leaves the index in use unchanged, and has no effect on what
  the next one publishes.
- Two refreshes cannot write to one database at once, also from two machines.

## Design

- **A build for each refresh.** `chunk_<n>` (text and metadata), `vec_<n>` (vectors),
  `post_<n>` (words with positions) and `readme_<n>` (the README of each example, once) hold one
  complete index. A refresh first drops every
  build but the live one and the one before it, so that whatever an interrupted one left, published
  or not, never takes the space that the copy needs. Then it copies the live build,
  changes the copy and publishes it by updating one row (`live`) in one transaction. The
  build before it is kept for searches that are still running; older ones are dropped. A failure
  to drop them does not fail the refresh, and the next one tries again.
- **Separate tables, not partitions of shared ones.** Dropping a build is then a plain
  `DROP TABLE` that never locks the live one. A read of a build also names one of its own tables,
  so it fails with a request to retry once the build is dropped, even where it asks only for
  metadata, which all builds keep in one table.
- **The number of a build is random** (63 bits), so no other build ever has it, not even after the
  schema was dropped and made anew or a backup was restored. A call that still reads the old one
  then fails with a request to retry; it can never read another build under the same number.
- **A copy numbers its records anew**, from 1 without gaps, or after the highest id if they are taken
  back into a build that has others. So an id is never higher than the number of records that its
  build was given, and an index with higher ones is put right by the next refresh. Keeping the
  distances between the old ids would not be enough: a record that replaces one of another source
  keeps its place, so the ids of one source can lie as far apart as the whole build.
- **The writer** (`PostgresIndexStore`) uses one connection that holds an advisory lock.
  It ignores the time limits that the role or the database sets, which are meant for readers.
- **An interrupted refresh is not continued** (owner's decision, 2026-12-28). Sources that it had
  finished are indexed again. Continuing one meant to work out what a run with other settings had
  left, and each review round found another case where that went wrong.
- **What may be published.** In a published build, each source is complete at the revision that
  its marker names, or it is exactly as in the live build, marker included, because this refresh
  did not complete it, or it is absent, with everything that describes it, because policy or
  pruning removed it or it never was complete. No source or revision that policy excludes is
  there. One function (`_settle_sources`) makes this true for every source, just before
  publishing, and logs a warning for each one that it takes back or leaves out.
- **A source without records.** A repo that was indexed without an error and has nothing to index
  is complete and empty. Each refresh indexes it again, as with the embedded storage. An error shows
  a failure, never a count, so the ingesters report each file that they cannot read and each
  directory that they cannot list, and each entry of one that they cannot look at. Docs without a page are an error of the crawler: an error page
  that is sent with status 200 looks like that.
- **An excluded tag** is compared with the commit that it names in the local clone. If the clone
  or the tag is not there, that cannot be decided, and the repo is left out with a warning that
  names it. The next refresh that can fetch it decides again.
- **A `--reset-index` build** has nothing to take back from. It is published without the sources
  that failed, never with half of one, and the exit code is the usual one. A later plain `refresh`
  fetches them (owner's decision, 2026-12-28).
- **An empty build** goes live like every other. Readers treat it as no index, with the same
  message and exit code, and the next refresh starts from it. There are two exceptions, decided
  right after the sources are settled (`_keep_live_index`). In both, the live index stays, and the
  empty build is dropped:
  - The live build has another format, for whatever reason the new one is empty, and also without
    `--reset-index`. Nothing can be taken back from it, and servers of its version still read it.
  - The live build has records of a source that is still wanted and that this refresh failed to
    complete. This happens only with `--reset-index`, because otherwise such a source is taken
    back from the live build. A source that never was in the index, or that is excluded or pruned
    by now, keeps nothing alive.
- **The reader** (`PostgresServingIndex`) looks up the live build once for each tool call and
  stays on it, for the deprecation map too. It needs neither the refresh lock nor reopening. A
  one-shot command and an export stay on one build for all their reads.
- **Slow searches** cannot block other calls. A read stops after 8 seconds unless Postgres sets
  another limit, a search starts no query after 15 seconds, also when it waited for a
  connection until then, and searches together use at most six
  of the eight connections.
- **A connection lost during the last commit** can mean that the new index is live, or not. The
  error says so, and that `status` shows which.
- **pgvector can be in any schema**, and other users may be able to write to that one. So the first
  statement of each session sets the search path to `pg_catalog` (and `pg_temp`, last), and the
  hub looks up the schema and writes it before each name of pgvector's.
- **The owners of pgvector must be trusted**, that of the extension and that of its schema: the hub's
  own user, a superuser, the owner of the database, or for a reader the owner of `pipecat_hub`. The
  one can move the extension and the other can rename the schema, and then something else can stand
  under the name that the hub writes. Someone who may only create objects in the schema cannot do
  that. The statement that finds the schema checks both, for the writer and in each call of a
  reader. An installation checks the schema first, because the extension's script runs in it, and
  again in the same transaction.
- **`refresh` writes only to its own schema.** Before its first write it checks that the schema and
  the shared tables belong to its user or to a superuser, and that they are tables. The owner could
  otherwise put a trigger there that runs with the rights of the hub's user. It checks again after
  it created what was missing. Readers may be another user than the writer, so they trust the owner.
- **Searches do not use parallel query.** Parallel hash joins of a few long queries used up the
  shared memory of a container, and searches of other clients failed.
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
  same step. Several databases can share a data directory. They share the clones too, so an unchanged
  Pipecat is checked out again before the file and the version are taken from its clone.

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
| `refresh --force` killed after 40 s | The live index was unchanged |
| Parallel query on and off, 62,990 records, one search at a time (Postgres 18.7 on a Mac) | Keyword median 25 ms with both; vector median 21 ms on, 25 ms off; same results |
| The same with three clients that send queries of 1,000 characters, 28,000 made-up records | On: all 295 long queries and 4 of 60 short ones of another client failed for lack of shared memory. Off: the 12 long ones ran into the time limit, and all short ones were answered |
| Database stopped and started under a running `serve` | A tool error after 10 s, then answers again without a restart |

Measured again on 2026-12-29 on the final code, with Postgres 18.7 and pgvector 1.0.0 in a container
on a Mac with 16 cores, pipecat 1.19.0 (28,421 records) and the reranker on:

| Check | Result |
|---|---|
| Full `refresh` into each storage at the same time | Same 28,421 records, text and metadata; 478 s, and 475 s into Chroma and SQLite |
| Vector search, 48 queries with each of 6 filters, against an exact calculation in numpy | The nearest 50 in all 288 |
| Keyword search, same queries | Same records, order and scores as SQLite in all 288 |
| Median and slowest vector search | 11 ms and 20 ms (Chroma: 21 ms and 37 ms) |
| 60 comments past character 1,100 of a chunk, right result first / in the top 5 | 44 / 56 with either storage; 4 / 20 if the reranker reads only the first 1,000 characters |
| 2,813 calls to `serve --transport http` during a `refresh --force` | No errors; slowest 1.2 s |
| Storage tests on Postgres 18.7 from Homebrew, on macOS | 306 passed |

## Known limits

- `refresh` has to run on each machine that serves, because of the deprecation map file. After a
  refresh elsewhere moved to another Pipecat commit, `check_deprecation` reports that its data is
  missing until the machine has refreshed too.
- Old deprecation map files (about 0.6 MB each) are not deleted, because another database may
  use them.
- An older version of the hub that shares the data directory deletes all of it with
  `refresh --reset-index`, the deprecation map files too. No lock of this version can prevent
  that: it can happen at any time.
- A search that is still running after two more refreshes were published fails, and asks for a
  retry.
- After an interrupted refresh, the next one does all of its work again.
- A repo with an excluded tag is missing while its clone does not have that tag, for example after
  the tag was deleted upstream. Naming the commit instead avoids this.
- If a `refresh --reset-index` indexes nothing, and a source that is in the live index failed, the
  live index stays, with the repos that are excluded by now. The next plain `refresh` removes them.
  It also stays if the only new commit of a repo is excluded and the indexed one is not, because a
  plain `refresh` keeps that version too (owner's decision, 2026-12-29).
- The lock for the repo clones is a file beside the data directory. Two containers that share only
  the volume of the data directory do not share that file, so their refreshes can work in the same
  clones at once, and one could index files of another revision. This is the same for the embedded
  storage and older than this plan; the docs say not to do it (owner's decision, 2026-12-29).
- The `metadata.db` read contract covers only the embedded index.
- Keyword searches are slower than SQLite's (see Results).
- `get_hub_status` shows the database's host name to every client. A hub open to others may want
  to hide it.

## Acceptance Criteria

- [x] The same tests pass on both kinds of storage, on Postgres 18 with pgvector.
- [x] CI runs them against a Postgres service.
- [x] A real `refresh`, `status`, search and `serve` work with the index in Postgres.
- [x] `serve` answers every call during a `refresh`.

## Promoted Decisions

- `docs/decisions/20261231-postgres-build-per-refresh.md`: Each Postgres refresh writes a separate build and publishes it at once
- `docs/decisions/20261231-postgres-exact-search.md`: Postgres compares every vector and repeats FTS5's keyword ranking
- `docs/decisions/20261231-postgres-is-optional.md`: Postgres is an optional storage that gives the same answers
