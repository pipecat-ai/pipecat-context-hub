# Task: Store each example README once

**Status**: Completed
**Component**: services/index
**Plan format**: 2
**Assigned to**: vr000m
**Priority**: Medium
**Branch**: refactor/readme-stored-once
**Created**: 2026-12-30
**Completed**: 2026-12-31

## Objective

Keep one copy of each example README in the index instead of one in every chunk, in SQLite and
in Postgres, without changing what `get_example` answers. Do it before 0.11.0, so that no
release uses the old Postgres format.

## Context

The GitHub ingester puts the README of an example, cut to 65,536 characters, into
`readme_content` in the metadata of every chunk of that example. Only `get_example` returns it,
from the one chunk that it was asked for. Every keyword hit loads it too and discards it.

**This plan builds on PR #180**, merged on 2026-12-31 (`da94635`). It added
`IndexQuery.without_readme`, so that reading a whole file skips the copies. `fts.py` reads the
file row by row and drops each README in Python; `postgres.py` leaves them out with a
`regexp_replace`. The plan was checked against the merged code on that day. When it was written,
`fts.py` still used `json_remove`; #180 replaced that before the merge, because an SQLite can
lack the JSON functions.

**0.11.0 has to wait for this plan.** Once #180 is merged, `main` can be released with format 3
at any time. Check before the start and before the merge that 0.11.0 is not tagged. If it is,
choose again between A and C.

### Measurements

Taken on 2026-12-30 with throwaway prototypes on copies: a real SQLite index (62,990 chunks,
367 MB, more repos than the defaults), and the same records in a throwaway Postgres 18 with
made-up vectors. Times are medians on an Apple M4 Max.

| What the copies take | All repos of that index | Default repos only |
|---|---|---|
| Chunks | 62,990 | 27,184 |
| Chunks with a README | 18,846 (62% of `code` chunks) | 4,243 |
| Copies | 191.6 MB, 52% of the file | 33.2 MB, 46% of text and metadata |
| Different texts | 99, together 0.67 MB | 32, together 0.15 MB |

- 2,464 files have a README. Three texts occur in more than one repo.
- The longest README has 49,936 characters; none reaches the cut at 65,536. The most expensive
  one has 19,398 characters in 2,336 chunks: 46 MB.
- The number of example folders is not known. The index does not store the folder.
- Chroma does not hold the README (`_record_to_metadata` in `vector.py`).

The column "Now (#180)" for SQLite is from the draft of #180 with `json_remove`. Phase 4 measures
the merged code.

| SQLite | Now (#180) | A: table | B: one per file | C: searches skip it |
|---|---|---|---|---|
| File, rebuilt | 367 MB | 180 MB | 205 MB | 367 MB |
| Keyword search, limit 20 | 3.3 ms | 2.9 ms | 3.1 ms | 3.1 ms |
| Peak memory of one search | 1.33 MB | 0.25 MB | 0.38 MB | 0.25 MB |
| Same, limit 50 | 3.07 MB | 0.58 MB | 0.92 MB | 0.57 MB |
| Reads of one `get_example` | 30 ms | 21 ms | 22 ms | 30 ms |
| Largest file by README bytes (368 chunks) | 35 ms, 2.1 MB | 22 ms, 2.1 MB | 23 ms, 2.2 MB | 35 ms, 2.1 MB |
| Same, without the workaround of #180 | 41 ms, 22.6 MB | not needed | not needed | needed |

| Postgres | Now (#180) | A: table |
|---|---|---|
| Chunk table of one build | 215 MB | 110 MB |
| Whole build | 858 MB | about 754 MB |
| Keyword search, limit 20 | 20 ms | 21 ms |
| Vector search | 20 ms | 19 ms |
| The same largest file | 73 ms | 18 ms |
| Copying the live build, at the start of a refresh | 8.1 s | 7.8 s |

**What this means.** The gain in storage is large for the keyword half. In the whole data
directory it is small: 190 MB of about 3.2 GB, most of which is Chroma and clones. The gain in
time is real but nobody will notice it: a search takes seconds with the reranker. Postgres holds
two or three builds, so it saves 210 to 315 MB there.

## Options

| | A. README table | B. On one chunk | C. Leave it, searches skip it |
|---|---|---|---|
| Copies left | None | One per file: 27.3 MB | All: 191.6 MB |
| `get_example` | One more row, by its key | Has to find the chunk that has it | As now |
| If that chunk is lost or replaced alone | Nothing happens | The file loses its README | Nothing happens |
| Workarounds of #180 | Removed | Removed | Used for searches too |
| Old SQLite indexes | Converted by the next refresh | The same | Nothing to do |
| Postgres `_FORMAT` | 4 | 4: the contents change | Stays 3 |
| New code | Table, sweep, conversion, copy and restore of a build | A rule for which chunk, conversion | Least |

B cannot keep one per example, only one per file, because a record does not name its example
folder.

**Recommendation: A.** The reasons are storage and simpler reads, not speed. It removes the
SQL that cuts a value out of the text of a JSON document, and it is the only option
whose size does not grow with the number of chunks. Before 0.11.0, changing the Postgres format
costs one full refresh and a restart for each database that was filled from an unreleased
checkout; after it, the same for every Postgres user. If saving 190 MB (33 MB with the default
repos) is not worth a new table and a conversion, C is the right choice, not B: phase 1 of this
plan.

## Requirements

1. `get_example` answers exactly as after #180: same README text, `readme_truncated`,
   50,000-character limit, `include_readme` and `line_start`, in both storages.
2. **Key.** A README is stored under the SHA-256 of its stored form. Not under repo, commit and
   folder: the folder is not in a record, the commit would make a new key at every refresh, and
   the same text in several folders or repos would be stored again. With the hash, a changed text
   has a new key, so a chunk that this version wrote never points to a newer or older text than
   its own.
3. **Stored form.** The text is stored as `json.dumps` writes it. The metadata holds it like
   that today, and it is the only form that keeps NUL and lone surrogates in both databases.
   Only a text that is not empty is moved; `None` and `""` stay in the metadata.
4. **Reference.** It is a nullable column `readme_id` of the chunk table. It must not be in
   `metadata_json`, because the filter for `capability_tags` searches that text.
5. **Together.** A chunk and its README are written in one transaction, README first. At no
   commit does a chunk refer to a README that is missing.
6. **No orphans.** After every write to SQLite, and in every published Postgres build, each
   README has a chunk that refers to it. A README that another repo uses too survives the
   deletion of the first.
7. **Who reads it.** The lookup of one chunk by `chunk_id` returns `readme_content` in the
   metadata. No other read of the index does, whatever form the row has.
8. **Old SQLite indexes** (v0.10.2 and older) work without a refresh: a README in the metadata
   of a row counts before `readme_id`. The next `refresh`, forced or not, converts all rows,
   also those of repos that it skips.
9. **Postgres** gets `_FORMAT = 4`, and does not read format 3.
10. `docs_crawler.py`, `source_ingest.py`, `github_ingest.py` and `taxonomy.py` do not change.

### A change in search results

The owner accepted this on 2026-12-30. `search_examples(tags=...)` finds less. The keyword half
compares a tag with the whole text of the metadata (`metadata_json LIKE '%tag%'`), so today it
also matches the README. The vector half compares only the tags. On the measured index, `code`
chunks that match:

| Tag | Now | Without README |
|---|---|---|
| `rag` | 12,197 | 10 |
| `webrtc` | 11,599 | 293 |
| `interruption` | 4,297 | 43 |
| `tts` | 8,645 | 7,521 |
| `openai` | 8,093 | 7,478 |
| `daily`, `twilio`, `function-calling` | no difference | |

Most of what is lost is noise, not all. Of the 12,187 lost for `rag`, the README has the word in
158, and the chunk or its path in 3; the rest are words like `storage`. For `webrtc` and
`interruption` the README does have the word, so the example may be about it, but only 209 and 139
of the lost chunks have it themselves. Neither is a tag of the hub, so today's match is an
accident that can help. A search for the word itself, without `tags`, finds the same as before.

Without any tag filter, 40 of 40 searches gave the same hits and scores. The filter still
matches part of a word (`storage` for `rag`); correcting that is not part of this plan.

## Migration

### SQLite

`refresh` works on the index in this order. It has the refresh lock from before step 1, so
servers answer "retry" from then on.

1. Open the keyword half. **First transaction:** add the table, the column and the index. If
   that fails, `refresh` stops before it has written anything, as for any failed open.
2. `IndexStore` checks both halves as today, and refuses a lost or damaged one.
3. **Second transaction:** `IndexStore` calls the conversion. It moves every README out of the
   metadata and sweeps. If the process stops here, all old rows are as they were.
4. Fetch, delete and write repos as today.

- If step 3 fails for a reason of the moment (disk full, locked), `refresh` logs a warning and
  goes on. Old rows stay readable, and new ones can be written because step 1 is committed. A
  damaged database is handled as today: exit code 2 and the advice to reset.
- Both transactions start with an explicit `BEGIN IMMEDIATE`. Python's `sqlite3` starts none
  before `CREATE TABLE`, so `with conn:` alone would not undo it.
- The prototype took 3.9 s for 18,846 rows. File and log together grew from 367 to 485 MB at
  most, far below the 5 GB that `refresh` asks for. It logs a line before it starts.
- It finds old rows by looking for them, not by a marker. So it also repairs an index that an
  older hub has written to since. The scan takes 0.14 s, and 0.04 s once converted.
- The metadata is rewritten with `json.dumps`, never with SQLite's `json_remove`: that writes
  `"language":"python"` without the space, and the filters look for `"language": "python"`.
- **The file does not shrink.** The pages become free and later writes use them. `VACUUM` would
  return them, but SQLite does not promise to keep the row numbers of a table without an
  `INTEGER PRIMARY KEY`, and the keyword index refers to `chunks` by row number.
  `refresh --force --reset-index` makes a small file.
- **An older hub on a converted index** (checked with v0.10.2 and #180) opens and searches it.
  `get_example` has `readme_content: null` for a converted row, without an error. To go back to
  an older hub for good, run its `refresh --force`: a normal one skips unchanged repos, and they
  stay without a README. What it writes has the README in the metadata again, and it leaves
  orphans; the next `refresh` of a new hub corrects both. One case stays: if an older hub
  replaced a row in place, the old `readme_id` would survive. Its `refresh` never does that,
  because it deletes a repo before it writes it.

### Postgres

Checked with #180's code and two values of `_FORMAT` against one database:

| | Server with format 3 | Server with format 4 |
|---|---|---|
| Before the refresh | Answers | "holds no index yet", says to run `refresh` |
| During the refresh | Answers from its build | "holds no index yet" |
| After it | "holds no index yet" | Answers |

- The refresh starts from an empty build without markers, so it indexes **every** repo and the
  docs again. It copies nothing from format 3. A conversion would be code for a format that no
  release has.
- **There is nothing to fall back on.** A source that cannot be fetched in that refresh is
  missing until the next one, where otherwise its live records are kept. If every source fails,
  today's code would publish an empty build over the working one: `_keep_live_index` asks
  the live build, and format 3 looks like none. New rule: an empty build never replaces a live
  build of another format.
- **Order of an upgrade:** stop the scheduled refreshes of the old version on every machine; run
  `refresh` of the new version while the old servers run; restart them with the new version. The
  gap is from the publication to the restart. An old `refresh` afterwards would publish format 3
  again, and the new servers would have no index.
- **Going back** needs a full refresh of the old version. That leaves one `readme_<build>` table
  behind, because the old code does not know it. This is accepted: no release has format 3.

### The workarounds of #180

`without_readme`, its part of the validator, and the regular expression are removed. In
`fts.py`, reading a file row by row and dropping `readme_content` in Python stay, because an old
SQLite index has the copies until its first refresh. So its reads cost as much as now, not more.

## Implementation Checklist

The database tests are skipped without `PIPECAT_HUB_TEST_DATABASE_URL`, so phases 1 to 3 check
that it is set.

### Phase 1: Only the lookup by id returns a README
**Impl files:** `src/pipecat_context_hub/shared/interfaces.py, src/pipecat_context_hub/shared/types.py, src/pipecat_context_hub/services/index/fts.py, src/pipecat_context_hub/services/index/postgres.py, src/pipecat_context_hub/services/retrieval/hybrid.py`
**Test files:** `tests/unit/_readme_cases.py, tests/unit/test_readmes.py, tests/unit/test_index_store.py, tests/unit/test_postgres_index.py, tests/unit/test_shared_types.py`
**Test command:** `uv run pytest tests/unit/test_readmes.py tests/unit/test_index_store.py tests/unit/test_postgres_index.py tests/unit/test_example_file.py tests/unit/test_shared_types.py -q`
**Validation cmd:** `test -n "$PIPECAT_HUB_TEST_DATABASE_URL"`
**Goal:** One rule for all reads instead of a flag that a caller has to set.

- First freeze the answers of `get_example` in `_readme_cases.py`: records, requests, and the
  expected README, `readme_truncated` and size as fixed values. `test_readmes.py` runs them on
  SQLite, `test_postgres_index.py` on Postgres. They stay unchanged in all later phases.
- Say in the docstring of `IndexReader.keyword_search` that only a lookup by `chunk_id` returns
  `readme_content`. Every other read drops it in Python, where the record is built.
- Remove `IndexQuery.without_readme`. In Postgres, the SQL that it chose now serves every
  `filter_only` read. No new SQL here: phase 3 deletes it. The validator keeps its rule for
  `source_url`.

### Phase 2: SQLite
**Impl files:** `src/pipecat_context_hub/services/index/readmes.py, src/pipecat_context_hub/services/index/fts.py, src/pipecat_context_hub/services/index/store.py`
**Test files:** `tests/unit/_readme_cases.py, tests/unit/test_readmes.py, tests/unit/test_index_store.py, tests/unit/test_cli.py`
**Test command:** `uv run pytest tests/unit/test_readmes.py tests/unit/test_index_store.py tests/unit/test_postgres_index.py tests/unit/test_example_file.py tests/unit/test_shared_types.py tests/unit/test_cli.py -q`
**Validation cmd:** `test -n "$PIPECAT_HUB_TEST_DATABASE_URL"`
**Goal:** At every commit, each `readme_id` has its README and each README has a chunk.

- `readmes.py`: split a record's metadata into its JSON, the key and the stored form, and put a
  README back. Both storages use only these two functions.
- `fts.py`: one step adds table, column and partial index, for new and old files alike. Not in
  `_SCHEMA_OBJECTS`: a reader refuses an index that lacks one of those.
- Write README and chunk in `upsert`, and set `readme_id` in its `ON CONFLICT` branch too. Sweep
  in the transaction of `upsert` and of each delete; `clear` empties the table. The sweep took
  0.1 ms.
- The lookup by id does three reads in one explicit read transaction: is the table there, the
  row, its README. A server can have the file open while a refresh converts it.
- `store.py`: call the conversion after the checks of `IndexStore`, only when it opens for
  writing. Correct its docstring, which says what an open may write.
- The tests that need a whole `refresh` on SQLite go into `test_cli.py`.

### Phase 3: Postgres
**Impl files:** `src/pipecat_context_hub/services/index/postgres.py, src/pipecat_context_hub/cli.py`
**Test files:** `tests/unit/_readme_cases.py, tests/unit/test_postgres_index.py`
**Test command:** `uv run pytest tests/unit/test_readmes.py tests/unit/test_index_store.py tests/unit/test_postgres_index.py tests/unit/test_example_file.py tests/unit/test_shared_types.py -q`
**Validation cmd:** `test -n "$PIPECAT_HUB_TEST_DATABASE_URL"`
**Goal:** A build has everything that it refers to, so that it needs no other build.

- Table `readme_<build>` and column `readme_id`; `_FORMAT = 4`. Remove the regular expression.
- `_create`, `_drop` and the `VACUUM` in `publish` include the new table. `_delete_ids` does
  not: it deletes by chunk number.
- `_copy` copies the READMEs that the copied chunks refer to before the chunks, and skips those
  that are there. Both of its callers need that: a new build, and `restore` of one source.
- `publish` sweeps before its `VACUUM`. A build is invisible until then, so deletes need no
  sweep of their own.
- The lookup by id joins the README, so one statement reads both.
- `cli.py`: `_keep_live_index` gets the rule for a live build of another format.

### Phase 4: Documents and check on real data
**Impl files:** `AGENTS.md, CHANGELOG.md, docs/CONTRIBUTING.md, docs/configuration.md, docs/smoke-test.md, docs/dev_plans/README.md`
**Test files:** `tests/unit/test_readmes.py`
**Test command:** `uv run pytest tests/ -q`
**Goal:** The numbers above hold for the finished code.

- Say in the changelog: what an older hub shows and how to go back, the change for `tags`, the
  order of an upgrade with Postgres, and that the file shrinks only when it is rebuilt.
- Repeat the measurements on a copy, never on a live index.

## Technical Specifications

### Files to Modify

- `src/pipecat_context_hub/services/index/fts.py`: table, writes, sweep, lookup, conversion
- `src/pipecat_context_hub/services/index/store.py`: calls the conversion
- `src/pipecat_context_hub/services/index/postgres.py`: the same for builds, format 4
- `src/pipecat_context_hub/cli.py`: an empty build never replaces a live one of another format
- `src/pipecat_context_hub/shared/interfaces.py`: which read returns a README
- `src/pipecat_context_hub/services/retrieval/hybrid.py`: stop passing `without_readme`
- `src/pipecat_context_hub/shared/types.py`: remove `without_readme`
- The tests and documents named in the phases

### New Files to Create

- `src/pipecat_context_hub/services/index/readmes.py`
- `tests/unit/test_readmes.py`
- `tests/unit/_readme_cases.py`

### Architecture Decisions

- **The storage does it, not the ingesters.** They keep putting the README into the metadata, so
  nothing outside `services/index` knows the table.
- **No foreign key.** SQLite enforces them only for connections that ask for it, and older hubs
  do not. The order of writes and the sweep give the same guarantee, and tests check it.
- **`docs/index-contract.md` does not change.** It covers only `index_metadata`.

### Dependencies

None new.

### Integration Seams

| Seam | Written by | Read by | Contract |
|---|---|---|---|
| `readme_content` in `ChunkedRecord.metadata` | `github_ingest.py` | `readmes.py` | Unchanged: a string, `None` or absent |
| `readme_content` of a lookup by `chunk_id` | both storages | `HybridRetriever._example_answer` | The text as it was ingested |
| `readme_id` and the README table | each storage, its own | the same storage | Key and stored form come from `readmes.py` |

## Testing Notes

Every test runs without live data: a scratch data directory, and for Postgres a throwaway
container on a port of its own, never 5432, 55476 or 55991.

- **Both storages, same cases:** the frozen `get_example` answers; the odd READMEs that
  `test_index_store.py` has already (NUL, lone surrogates, quotes, look-alikes, `""`, `None`);
  one text in two folders and in two repos; an example whose README was changed or removed;
  searches and reads of a whole file never have `readme_content`.
- **Invariant:** one helper checks requirements 5 and 6. In a random series of writes,
  replacements and deletions, it checks both after every step on SQLite; on Postgres it checks 5
  after every step, and 6 once the build is published. It also runs after `refresh` with `--prune`, a failed
  ingest and an excluded repo: on SQLite, and on each published Postgres build.
- **Old SQLite index:** made with the schema of v0.10.2 as fixed SQL text in the test, not with
  today's code. Before a refresh `get_example` answers as frozen. After a refresh that skips
  every repo there are no copies, and the answers, the searches without `tags` and the keyword
  index (`integrity-check` against the content) are the same.
- **Tags, both storages:** a chunk whose README names a tag that the chunk lacks is not found by
  that tag; one that has the tag is. On an old SQLite index the first is found until the refresh.
- **Conversion:** stopped half way, all old rows are as they were. After one that failed with a
  full disk, the same `refresh` replaces a changed repo, and `get_example` returns its new
  README. A damaged file gives exit code 2. A second conversion changes nothing. Rows that an
  older hub inserted are converted. All metadata filters except `capability_tags` find the same
  rows as before.
- **Overlap:** a second connection commits the conversion after each statement of a lookup; the
  answer has the README every time.
- **Postgres:** a new build after a copy, and after `restore` of a source whose README the new
  build lacks, has every README it refers to; a call that began before `publish` still gets the
  README of its build; the three rows of the table under Migration. With a live format 3 build:
  one source fails (published without it), and all fail (the live build stays).
- **Mutation check:** without the sweep, without the README in `_copy`, with `json_remove` in the
  conversion, and with the check for the table outside the transaction, a test fails each time.

## Review Focus

- Can any path commit a chunk whose README is missing, or leave one that nothing uses?
- `restore` and `_copy` in `postgres.py`: they work by chunk number, which a README does not have.
- Reading a SQLite file while another process converts it.
- A refresh that fails between the two SQLite transactions, or on its first run with format 4.
- Is the conversion worth its code, compared with leaving old rows until their repo changes?

## Acceptance Criteria

- The frozen answers of `get_example` pass unchanged in every phase and in both storages.
- On a copy of the measured index, the conversion leaves no row with a README that is not empty,
  and takes under 15 s on the measuring machine.
- The same records written into a new index: the SQLite file has at most 185 MB; the chunk and
  README tables of a Postgres build together at most 115 MB.
- The eight searches of the measurements, limit 50, peak under 1 MB each (`tracemalloc`). The
  query list goes into Findings.
- `without_readme` and the regular expression are gone from `src/`, and `json_remove` is not used.
- `ruff`, `mypy` and the full suite pass, with the Postgres tests.

<!-- reviewed: 2026-12-31 @ f4ec03edd82df4dd957d5d11049207d515aafe8d -->

<!-- Everything below the marker line is the workspace. -->

## Progress

- [x] Phase 1: Only the lookup by id returns a README
- [x] Phase 2: SQLite
- [x] Phase 3: Postgres
- [x] Phase 4: Documents and check on real data

## Findings

Measured on 2026-12-31 on a copy of the same index (62,990 chunks), with the merged code of #180
("before") and this branch ("after"), in turns, three rounds each. Times are the best round, because
the computer was busy with other work. The vectors in Postgres are made up. Searches: "pipeline task",
"push_frame", "turn detection", "openai realtime", "daily transport", "websocket server", "function
calling", "voice bot".

| SQLite | Before | After |
|---|---|---|
| File, rebuilt | 355.7 MB | 163.9 MB |
| Keyword search, limit 20: median, highest peak memory | 1.6 ms, 0.40 MB | 1.4 ms, 0.11 MB |
| Same, limit 50 | 2.0 ms, 0.76 MB | 1.9 ms, 0.30 MB |
| Reads of one `get_example`, median of 40 files | 28.4 ms | 22.0 ms |
| Largest file by README bytes (368 chunks) | 39 ms, 2.0 MB | 24 ms, 1.9 MB |

| Postgres | Before | After |
|---|---|---|
| Chunk and README tables of one build | 214.0 MB | 112.6 MB |
| Whole build | 857 MB | 756 MB |
| Keyword search, limit 20 | 23.5 ms | 24.0 ms |
| Vector search | 25.5 ms | 24.7 ms |
| The same largest file | 78 ms | 24 ms |
| Copying the live build, at the start of a refresh | 8.4 s | 8.1 s |

- Conversion of the copy: 18,846 rows in 2.6 s, file and log together at most 485 MB, no README left
  in a chunk, 99 READMEs. A second run finds nothing to do in 0.05 s.
- Before this change, the memory of a search was already lower than in the table above: the merged #180
  reads the rows one by one.

## Issues & Solutions

- An empty Postgres build never replaces a live one of another format, also if it is empty because its
  sources are excluded by now. Servers of the old version then still answer from those sources. The
  new version cannot read them. `refresh` says so in a warning.
- Phase 2 says that every `upsert` sweeps. It now does so only if a row lost the README that it
  referred to, because a sweep reads every README, and an `upsert` that only adds rows cannot leave
  one that nothing uses. One that an older hub left stays until the next delete or conversion.
- Phase 2 names two functions in `readmes.py`. There is a third, `different_readmes`, for the write
  of a Postgres batch: it holds neither the READMEs nor the metadata of all its records, and makes
  the stored form of a README that many chunks share only once more than their rows need.
- The conversion takes the trigger `chunks_au` away and puts it back in its transaction, because it
  changes no text. On the measured copy that is 1.1 s instead of 2.4 s, and file and log together at
  most 437 MB instead of 485 MB. The numbers under "Findings" are from before that.
- Not tested: a conversion that fails because the database is locked. It takes the same path as a
  full disk, which is tested.

## Final Results

All four phases are done, and every size and memory limit under "Acceptance Criteria" holds.

## Promoted Decisions

- `docs/decisions/20261231-readme-stored-once.md`: The storage keeps each example README once, apart from the chunks
