# Task: `get_example` returns the whole file

**Status**: In Review
**Component**: services/retrieval
**Plan format**: 2
**Assigned to**: vr000m
**Priority**: High
**Branch**: fix/get-example-full-file
**Created**: 2026-12-30
**Completed**: YYYY-MM-DD (fill when done)

## Objective

`get_example` promises "full source files" and returns one chunk. Return the whole file that
the chunk came from, say so when it is not the whole file, and make the descriptions true.

## Context

`HybridRetriever.get_example` looks up one record by `chunk_id` and returns its text as the
file. For the query `function calling` the top hit is
`examples/turn-management/turn-management-detect-user-waiting.py`: `get_example` returns about
ten lines of it, which start in the middle of a comment. The index holds chunks only; it has no
record of a whole file. The storage makes no difference: both take the same path.

### Evidence

Measured on 2026-12-30 on a copy of a real SQLite index (30,329 `code` chunks, 3,996 files,
framework 1.18.0), against the git blobs of the indexed commits. The scripts were one-off and
are not committed; Phase 1 turns the properties into tests.

| Question | Result |
|---|---|
| Records that are only a part of their file | 29,305 of 30,329 (97%); 2,972 files have more than one chunk |
| Do chunks overlap? | Yes. Joining them as they are gives the right file for 10 of the 2,972 |
| Gaps or lost lines? | None. With the overlap removed, 3,942 of the 3,942 files that could be compared equal the blob (decoded as the ingester does). The other 54 belong to one repo whose clone was not found |
| Is the overlap known without storing it? | Yes. Cutting the joined text again gives back the stored chunks for 3,996 of 3,996 files, with one candidate each. The same held for 58,124 random, repetitive texts: no wrong and no ambiguous result |
| Chunks per file | median 3, 99% at most 84, largest 515. `IndexQuery.limit` stops at 500 |
| File size | median 4 KB, 95% at most 26 KB, largest 476 KB (the ingester skips files over 512,000 bytes). All files together: 34.5 MB |
| Stored `line_start` | Wrong for 23,307 of the 29,241 chunks in files with several chunks, by up to 1,340 lines: `_compute_chunk_line_ranges` counts the overlap as new lines, and the error adds up |
| `capability_tags` in the records | Present on 22,154 chunks. `detected_symbols` on none: no ingester writes it |
| Time to read all chunks of a file, one query | SQLite: median 62 ms, at most 88 ms. Postgres 18 (throwaway container, 65,000 rows): median 25 ms, at most 84 ms |
| Same records from both storages | Yes, for 205 files, the five largest included |

The size of an answer matters too. Claude Code moves an MCP result of more than 50,000
characters to a file, and its default maximum is 25,000 tokens
(<https://code.claude.com/docs/en/mcp>, read on 2026-12-30). A server can raise that with
`_meta["anthropic/maxResultSizeChars"]`, up to 500,000. The limits of Codex and Cursor were not
checked. Today the largest possible answer is already about 123,000 characters, because one
chunk can have 99,755 and a README up to 65,536 more.

The read times are from one idle machine with a warm cache. SQLite has no index on `source_url`,
so its time grows with the whole index.

### Can the end of a file be missing?

The check "cut again and compare" cannot notice that the last chunks are absent. Normally no
reader sees that state: SQLite commits all records of a repo at once, and Postgres writes in
batches of 1,000 but `_settle_sources` publishes no incomplete source. There are two ways to it:

- `FTSIndex.upsert` does not roll back. If a record in the middle fails, the refresh goes on and
  the next commit on that connection also stores the records before it. Phase 1 fixes that. An
  index in which this has already happened keeps the fault until its next full refresh; it
  needs a write that failed, which the refresh reported.
- The query limit. Reaching it counts as a failure.

The stored `line_end` is no help: it is also wrong for 11 files that are complete.

## Options

| | A. Rebuild from chunks | B. Store the whole file | C. Read the clone | D. Correct the text only |
|---|---|---|---|---|
| Gives the whole file | Yes, checked on each call | Yes | Only where the clone is | No |
| Works on today's index | Yes | No, needs `refresh --force` | Yes | Yes |
| Index size | Same | About +34.5 MB on a 367 MB `metadata.db`; in Postgres once per kept build | Same | Same |
| `_FORMAT` | Stays 3 | 4: no server reads its Postgres index until a refresh | Stays 3 | Stays 3 |
| New storage code | One filter, one limit | A table, writes, deletes, copies between builds and restore, twice | A git reader | None |
| Both storages the same | Yes: same records, same code | Yes, with parity tests | No: a server on Postgres may have no clones | Yes |
| One build per call | Yes, through `snapshot()` | Yes | No: the clone is outside the build | Yes |
| Risk | A later change of the chunker makes old indexes fall back to the chunk | Migration | In the measured data dir about a fifth of the clones had moved past the indexed commit | An agent gets a fragment and has no tool for the rest |

**Recommendation: A.** The data is complete, exact and already there. It needs no new index and
no `_FORMAT`, and each answer proves itself: the rebuilt text must cut into exactly the stored
chunks, or the answer says that it is only the chunk. B gives the same text for much more code
and an outage for Postgres users until they refresh. C breaks two rules of this project. D is
the smallest change, but `get_code_snippet` with a path cannot replace the missing file: its
line numbers are the wrong ones above, and it returns pieces in order of relevance.

## Requirements

1. For a record with `content_type` `code`, `files[0].content` is the whole file as the
   ingester read it (UTF-8 with replacement characters, `\n` line ends; Postgres holds a space
   for NUL), whenever it fits.
2. An answer never presents part of a file as the whole. `files[0].scope` says what it is:
   `full_file`, `excerpt` (cut for size, or from `line_start`) or `chunk` (the file could not
   be rebuilt, or the record is not example code).
3. `files[0]` has `line_start`, `line_end` and `total_lines`. `citation.line_range` is the range
   of the matched chunk without its overlap, and the citation in `evidence` is the same one. All
   are computed from the rebuilt text with `\n` as the only line end, never taken from the
   stored numbers. They are null for `chunk`.
4. The whole answer has at most 50,000 characters, on every path. A response can be encoded
   again after the tool: `annotate_response` and `attach_corpus_hint` escape all characters that
   are not ASCII, which makes some texts six times as long. So all sizes are counted in the
   escaped form (`json.dumps` with its defaults). File and README get 45,000, less what the
   other fields take beyond 3,000; 2,000 are left for the two notes. `key_files` is cut to its
   first 100 names. When a README is asked for, up to 8,000 are kept for it; the file gets the
   rest, and the README gets what the file leaves. A README that is cut ends at a line end, and
   `readme_truncated` is true; this tool cannot return the rest of it. On the measured index this
   cuts 110 of 3,996 files (89 with `include_readme=false`) and only the README for 45 more.
5. An excerpt consists of whole lines. Without `line_start` it contains the start of the matched
   chunk: a quarter of the space goes to lines before it, the rest to it and what follows; space
   that one side cannot use goes to the other. If the matched line (or `line_start`)
   alone is longer than the space, it is cut and `line_truncated` is true.
6. A new optional input `line_start` (at least 1; CLI `--line-start`) returns the excerpt from
   that line on, so that an agent can read a long file in steps: the next one starts at
   `line_end + 1`. The steps give the whole file, except the rest of a line with
   `line_truncated`. A value past the end means the last line. Above 1, the README is left out,
   so that it is not sent with every step. If the excerpt from line 1 holds everything, the
   scope is `full_file`.
7. "The example" is one file: the one of the hit. `files` stays a list with one entry.
   `key_files` still names others. A record does not say which directory its example is, and in
   the topic layout the files next to it are other examples.
8. The tags of the example are in a new field `capability_tags`, as in `search_examples`.
   `metadata.capabilities` stays empty: it needs a confidence and a source for each tag, and the
   index does not hold them. Its description and that of `detected_symbols` say that they are
   empty here.
9. Both reads of one call go through one `snapshot()`. Chroma with SQLite and Postgres answer
   the same, except for a file with NUL, where Postgres holds spaces. The known limit of
   `snapshot()` stays: a refresh that cannot use its lock file is not noticed on Chroma.
10. Indexes built before this change work without a refresh. If an index was cut with other
    settings or an older chunker, the scope is `chunk`, and `evidence.unknown` says why. It also
    says so when `line_start` was ignored for that reason, or when the chunk itself had to be cut
    to fit; `line_truncated` is true if that cut is inside a line.
11. Additions only: no field or input is removed or renamed.
12. No change to `services/ingest/docs_crawler.py`, `services/ingest/source_ingest.py` or their
    tests; another branch owns them.

### Not in this change

- The wrong `line_start` / `line_end` that the ingester stores. `get_code_snippet` returns them
  for example code and uses them to choose lines. The fix changes what an index holds, so it
  needs a new `_FORMAT` and a re-index. It gets its own issue and plan. A server that rebuilds
  the file could also correct the numbers when it answers, which should be compared there.
- `get_doc` reads at most 200 chunks of a page.
- Other files of the example in one answer.

## Review Focus

- The rebuild must never return wrong text as `full_file`. Is "cut again and compare, one
  candidate only" enough, together with contiguous indexes and the limit check?
- Parity of the two storages, and one build per call (AGENTS.md, "Storage Backends").
- Is it safe to raise the limit of `IndexQuery` and to add a `source_url` filter?
- The size limit, for a client that shows or moves large results.
- Honest descriptions in every place that promises "full source files".

## Implementation Checklist

Before Phase 1: start a throwaway pgvector container on a free port other than 5432 and 55476,
and set `PIPECAT_HUB_TEST_DATABASE_URL`. A phase is done only if its Postgres tests ran; skipped
tests do not count. Stop the container after Phase 3.

### Phase 1: Rebuild a file from its chunks

**Impl files:** `src/pipecat_context_hub/shared/code_chunks.py, src/pipecat_context_hub/services/ingest/github_ingest.py, src/pipecat_context_hub/services/index/fts.py, src/pipecat_context_hub/shared/types.py`
**Test files:** `tests/unit/test_code_chunks.py, tests/unit/test_github_ingest.py, tests/unit/test_index_store.py, tests/unit/test_shared_types.py, tests/unit/test_postgres_index.py, tests/fixtures/get_example/*`
**Test command:** `uv run pytest tests/unit/test_code_chunks.py tests/unit/test_github_ingest.py tests/unit/test_index_store.py tests/unit/test_shared_types.py tests/unit/test_postgres_index.py -q`
**Goal:** `join_chunks` is the inverse of `chunk_code` and lives next to it: it returns the exact source or nothing.

- Move `_chunk_code`, `_chunk_by_boundaries`, `_chunk_by_lines`, `_estimate_tokens` and
  `_BOUNDARY_RE` from `github_ingest.py` to the new leaf `shared/code_chunks.py`: `retrieval` must
  not import from `ingest` (`shared/markdown.py`). `_chunk_code` becomes `chunk_code`; nothing
  else about them changes. The two calls in `github_ingest.py` and the imports in
  `test_github_ingest.py` follow. This is its own commit.
- Roll back in `FTSIndex.upsert` when a record fails. Its own commit, with a test: a failed
  write followed by a good one leaves nothing of the first.
- Add `join_chunks(chunks, *, max_tokens, overlap_tokens, prefer_boundaries) -> list[str] | None`.
  It returns the chunks without their overlap. It removes the overlap in each of the two ways
  that the chunker adds it (the last characters of the previous piece; whole last lines), keeps
  a candidate only if `chunk_code` cuts it into the given chunks, and returns None unless
  exactly one text is left.
- Add the filter `source_url` (equality) to `FTSIndex._build_filter_sql`. Postgres takes its
  clauses from there. The URL holds repo, commit and path, so it names one file at one
  commit; `path` is a prefix filter and `a.ts` would also match `a.tsx`. Only filter-only
  lookups use it: the vector half would ignore it, so `IndexQuery` refuses `source_url` without
  `filter_only`.
- Raise the maximum of `IndexQuery.limit` from 500 to 2,000. Two pieces that follow each other
  hold more than 924 characters, so 512,000 bytes give at most about 1,110 chunks. The inputs of
  the tools keep their own limit of 50.
- Exit check: `join_chunks` on a scratch copy of a real index gives the git blob for every
  file with a known one. If it does not, stop and plan again.

### Phase 2: Use it in `get_example`

**Impl files:** `src/pipecat_context_hub/services/retrieval/example_file.py, src/pipecat_context_hub/services/retrieval/hybrid.py, src/pipecat_context_hub/services/retrieval/evidence.py, src/pipecat_context_hub/shared/types.py, src/pipecat_context_hub/cli_query.py`
**Test files:** `tests/unit/test_example_file.py, tests/unit/test_retrieval.py, tests/unit/test_cli_query.py, tests/unit/test_mcp_tools.py, tests/unit/test_server.py, tests/unit/test_shared_types.py, tests/integration/test_end_to_end.py, tests/integration/test_mcp_v2_compat.py, tests/unit/test_postgres_index.py, tests/benchmarks/test_latency.py`
**Test command:** `uv run pytest tests/unit/test_example_file.py tests/unit/test_retrieval.py tests/unit/test_cli_query.py tests/unit/test_mcp_tools.py tests/unit/test_server.py tests/unit/test_shared_types.py tests/integration/test_end_to_end.py tests/integration/test_mcp_v2_compat.py tests/unit/test_postgres_index.py -q`
**Goal:** The answer says exactly what it holds; no path labels a part of a file as the file.

- `example_file.py` holds the pure part: matched range, excerpt and size limit, from the pieces,
  the index of the matched one, `line_start` and the README.
- `get_example` takes `self._index.snapshot()`, reads the record, then, for `code`, all records
  with its `source_url`. It sorts by `chunk_index` and requires the indexes to be 0 to n-1, the
  matched record among them, and fewer records than the limit. If one of these fails, or
  `join_chunks` returns None, the scope is `chunk`, with a log line and an entry in
  `evidence.unknown`. Errors of a read, `IndexUnavailableError` among them, go to the caller.
- It uses the defaults of `ChunkingConfig`: no setting changes them.
- `scope` has no default, so that no caller can forget it; the three tests that build an
  `ExampleFile` set it.
- `build_single_item_evidence` takes the finished citation and an optional gap.
- Add the other fields and the input of the requirements. Pass `line_start` through the CLI.
- Exit check on the scratch copy: every answer is exact and within the limit, and the time of the
  whole call for the largest file, median and maximum of 20, in both storages.

### Phase 3: Descriptions, docs and live check

**Impl files:** `src/pipecat_context_hub/server/dispatch.py, src/pipecat_context_hub/cli_query.py, docs/tools.md, docs/smoke-test.md, plugins/pipecat-context-hub/skills/explore/SKILL.md, plugins/pipecat-context-hub/CHANGELOG.md, AGENTS.md, CHANGELOG.md, docs/dev_plans/README.md`
**Test files:** `tests/unit/test_server.py, tests/unit/test_cli_query.py`
**Test command:** `uv run pytest tests/unit/test_server.py tests/unit/test_cli_query.py tests/unit/test_chatgpt_plugin_setup.py tests/smoke/ -q`
**Goal:** Every description says one file, and how to notice and read the rest of a long one.

- Change the tool description, the help of `search-examples` and `get-example`, and
  `docs/tools.md` from "full source files" to the source file of the hit, with `scope` and
  `line_start`. A test asserts that the old phrase is gone and the new names are there.
- Say in `docs/tools.md` that more lines of an example come from `get_example` with `line_start`,
  not from `get_code_snippet` with a path, until its line numbers are fixed.
- The explore skill uses `line_start` only when an answer has `scope`, because the installed hub
  can be older. Its entry goes under `[Unreleased]` in the changelog of the plugin; the
  version is left to the release of the plugin.
- AGENTS.md: the two new modules in the project layout, and that `chunk_code` and
  `join_chunks` change together.
- CHANGELOG under `[Unreleased]`. The other branch edits that section too, and also adds items
  to `docs/smoke-test.md`; whoever merges second resolves both and renumbers.
- A numbered smoke item with the query that failed. The row in `docs/dev_plans/README.md` is
  added here, once.
- Run the smoke item with the CLI of the working tree on scratch data in both storages.

## Technical Specifications

### Files to Modify
- `services/ingest/github_ingest.py` - imports the chunker instead of defining it
- `services/index/fts.py` - `source_url` filter; rollback in `upsert`
- `shared/types.py` - `IndexQuery.limit`; `GetExampleInput.line_start`; `ExampleFile.scope`,
  `line_start`, `line_end`, `total_lines`, `line_truncated`; `GetExampleOutput.capability_tags`,
  `readme_truncated`; descriptions of `capabilities` and `detected_symbols`
- `services/retrieval/hybrid.py` - `get_example`
- `services/retrieval/evidence.py` - citation and optional gap in `build_single_item_evidence`
- `cli_query.py`, `server/dispatch.py` - option and descriptions

### New Files to Create
- `shared/code_chunks.py` - `chunk_code` and `join_chunks`
- `services/retrieval/example_file.py` - excerpt, line ranges and size limit
- `tests/unit/test_code_chunks.py`, `tests/unit/test_example_file.py`
- `tests/fixtures/get_example/` - the example file that failed, with its source and license

### Architecture Decisions
- Prove, don't assume: a rebuilt file is returned only if it cuts into the stored chunks. A
  change of the chunker then shows up as scope `chunk`, not as wrong text.
- `source_url` instead of repo and path: exact, tied to the commit, already a column in both.
- The size limit is a constant, not a setting. Add one when someone needs it.
- The answer is not made larger with `maxResultSizeChars`. That works in one client, and the
  largest file would fill about 120,000 tokens. Reading in steps lets the agent choose.
- 50,000 characters are assumed to be fewer than 25,000 tokens (more than two characters for each
  token). Code meets that by a wide margin; a file of hashes or in another script may not. Such an
  answer is moved to a file by the client, as today, and is still complete.
- An enum for the scope instead of `truncated: bool`: "cut for size" and "could not be rebuilt"
  need different next steps.

### Integration Seams

| Seam | Writer | Caller | Contract |
|------|--------|--------|----------|
| Chunker and its inverse | `code_chunks.chunk_code` (ingest) | `code_chunks.join_chunks` (retrieval) | `join_chunks(chunk_code(s))` joins to `s`, or is None; never another text |
| `source_url` filter | `FTSIndex._build_filter_sql` | `get_example`, both storages | Same records, in the order of insertion; the caller sorts by `chunk_index` |
| Reads of one call | `snapshot()` | `get_example` | Both reads from one index state, or `IndexUnavailableError` |
| Size limit | `example_file.py` | `finish_response`, both front doors | Counted in the escaped form, with room for the notes, because the notes are added after the tool |

## Architecture & Call Flow

```mermaid
sequenceDiagram
    participant D as Front door (MCP or CLI)
    participant R as HybridRetriever.get_example
    participant I as Index snapshot (SQLite or Postgres)
    participant C as join_chunks
    participant E as example_file
    D->>D: read_index_notes
    D->>R: example_id, include_readme, line_start
    R->>I: record with this chunk_id
    R->>I: all records with its source_url
    R->>C: chunks in order
    C-->>R: pieces without overlap, or None
    R->>E: pieces, match, line_start, README
    E-->>R: text, lines, scope within the size limit
    R-->>D: GetExampleOutput
    D->>D: finish_response adds the notes
```

## Testing Notes

### Test Approach

- `join_chunks`: the frozen real file; seeded random texts from a small alphabet (repeated
  lines, form feed, U+2028, long lines, no newline at the end, functions and none); an empty
  text; a chunk changed, missing in the middle, or cut with another overlap gives None.
- Limit: a file of 512,000 bytes in the worst shape for each of the two ways stays under 2,000
  chunks.
- Excerpt: file fits; too long with the match at the start, in the middle and at the end; one
  line longer than the space; `line_start` in the middle, past the end and at 1; reading in
  steps gives the file again if no line is too long, and `line_truncated` says so if one is;
  README that is kept, cut, not asked for, or left out for a later step.
- Size: the output of `finish_response`, with a stale index and a corpus hint, has at most 50,000
  characters for the largest inputs, for text full of quotes, backslashes, CJK and emoji, for
  hundreds of `key_files`, and for a fallback chunk of 100,000 characters.
- `get_example` on real stores (SQLite and Postgres, same records): equal answers; the matched
  range is right in the source; a sibling with the same path prefix is not mixed in; a `source`
  or `doc` id gives scope `chunk`, also with `line_start`; an index with a missing middle chunk
  gives scope `chunk` and the reason; so does a read that fills a limit lowered for the test. A
  file with NUL gives the known difference and nothing else.
- One build: a refresh between the two reads gives the old build on Postgres and the retry
  message on Chroma.
- Contract: old fields are unchanged; the input schema in `test_mcp_v2_compat.py` has
  `line_start`; the CLI passes it on.
- Mutation check: with the comparison in `join_chunks` or the limit check removed, a test fails.
- Before the PR: the full suite with the Postgres tests, `ruff`, `mypy`, and both exit checks
  again. Live data, databases and services are not written or refreshed.

### Test Results
- (fill in)

## Acceptance Criteria

- For the hit that failed, `get_example` returns the file as it is at the indexed commit, with
  scope `full_file` and the matched lines in `citation.line_range`.
- On the measured index every `code` file with a known blob is returned exactly, or as an exact
  excerpt of it with the right line numbers.
- No answer has more than 50,000 characters after `finish_response`.
- SQLite and Postgres give equal answers for the same records (NUL aside). `_FORMAT` is still 3, and an
  index built before the change works without a refresh.
- The median time of a whole `get_example` call for the largest file of the measured index is
  under 250 ms in both storages.
- "Full source files" is gone from the tool description, both CLI help texts and
  `docs/tools.md`, and they name `scope` and `line_start`.
- `ruff`, `mypy` and the full suite pass, with the Postgres tests.

<!-- reviewed: 2026-12-30 @ e94a54b3c7064d8308f171e75a60653345a63e91 -->

<!-- Everything below the marker line is the workspace. -->

## Progress

- [x] Phase 1: Rebuild a file from its chunks
- [x] Phase 2: Use it in `get_example`
- [x] Phase 3: Descriptions, docs and live check

## Findings

- Exit check of phase 1, on the scratch copy of the real index: 3,996 of 3,996 files rebuilt; the
  3,942 with a known blob equal it. Slowest join 4 ms.
- Exit check of phase 2, two answers for each file: 7,884 with a known blob, all exact with the
  right line numbers. 110 are excerpts, 89 without a README. All 89 read in steps give the file
  again. The longest answer after `finish_response` had 47,900 characters.
- SQLite and Postgres: 1,230 of 1,230 answers equal (410 files, three values of `line_start`).
- Whole call for the largest file, 20 runs: SQLite median 42 ms, at most 45 ms; Postgres (70,000
  rows) median 43 ms, at most 55 ms.
- The live check with the CLI on scratch data gave the file that failed, equal to git, and a long
  file in two steps, in both storages.
- Full suite with the Postgres tests: 6,918 collected, none failed, 13 skipped (opt-in
  benchmarks and cases that this platform does not have). `ruff` and `mypy` clean.
- Mutation checks: without the comparison in `join_chunks`, the limit check, the check of the
  numbers or `snapshot()`, a test fails.

### Review gauntlet

Seven rounds, 51 findings that were fixed or accepted. It ended as `non-converge`, not as a pass:
the count went 18, 9, 7, 5, 3, 4, 5. The last two rounds found nothing that changes an answer for
real data. The fixes of round 7 passed the full suite, but no reviewer saw them after that.

What the rounds changed in the design:

- Both reads of a call must hold the same record; if not, the call asks to retry.
- The chunks of a file are read without the copies of the README that each holds: cut in the query
  in Postgres, dropped row by row in SQLite.
- In Postgres that read counts against the connections for searches, and over HTTP the call takes
  a search slot. This changed `services/index/postgres.py`, which the phases above do not list.
- The rebuild runs in a worker thread.
- The limit covers every field. Order: path and URL (never cut), 5,000 characters of the file,
  8,000 of the README, 8,000 for each list of names, the rest for the file. Nothing is kept for a
  part that cannot use it.
- An excerpt without `line_start` always shows the start of the chunk of the hit.
- NUL is a space in both storages, replaced before the cut.
- Every write method of `FTSIndex` commits or rolls back.

Accepted and not changed:

- An index that lacks the last chunk of a file, or was cut with another overlap, is not noticed.
- A path of thousands of bytes can push an answer slightly over 50,000 characters, and the lists of
  names can then take space from the code.
- A Postgres index of an unreleased build can give a slightly wrong text as `full_file` if the file
  has a NUL directly after `def`, `class` or `async def`; `refresh --force` repairs it.
- The Postgres README pattern would also empty a nested key `readme_content`. Nothing stores one.
- SQLite parses each README copy: 10 to 21 ms more for 552 chunks with the largest README. Storing
  a README once is a separate change.

On the code after round 7, the checks above again gave 7,884 exact answers, 89 files read in steps
and 1,230 equal answers. Largest file: SQLite median 48 ms, Postgres 60 ms, measured right after a
parallel run. Full suite: 7,133 passed, 13 skipped.

## Issues & Solutions

- `FTSIndex.set_metadata_batch` had the same missing rollback as `upsert`, so it is fixed too.
- A chunk missing at the start of a file cut by lines cannot be seen in the text either. The check
  of the numbers (0 to n-1) covers it, and has a test.
- `scope` is `chunk` for every record that is not example code, and `evidence.unknown` always says
  why, not only when `line_start` was ignored.

## Final Results

- `get_example` returns the whole file, or says what it returns instead. No re-index, `_FORMAT` 3.

## Promoted Decisions

- `docs/decisions/20261231-get-example-answer-limit.md`: A get_example answer has at most 50,000 characters, read in steps
- `docs/decisions/20261231-get-example-rebuilds-the-file.md`: get_example rebuilds the file from its chunks and proves it
