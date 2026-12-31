# get_example rebuilds the file from its chunks and proves it

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/shared/code_chunks.py, src/pipecat_context_hub/services/ingest/github_ingest.py, src/pipecat_context_hub/services/retrieval/hybrid.py, src/pipecat_context_hub/services/retrieval/example_file.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261230-fix-get-example-full-file.md

## Decision

The index holds chunks only. `get_example` joins the chunks of a file, cuts the result again, and returns it as the whole file only if that gives exactly the stored chunks. Otherwise it returns the one chunk and says so. `files[0].scope` names what an answer holds: `full_file`, `excerpt` or `chunk`.

## Why

- The data is there and exact: 3,942 of 3,942 files that could be compared were equal to the git blob.
- It works on existing indexes, without a re-index and without a new `_FORMAT`.
- An agent must never take a part of a file for the whole.

## Alternatives rejected

- **Storing the whole file.** It gives the same text for about 34.5 MB more, a new table in both storages, and a time without an index for Postgres users until they refresh.
- **Reading the clone.** A server that uses Postgres may have no clones, and about a fifth of the measured ones had moved past the indexed commit.
- **Correcting only the description of the tool.** The agent would still get a fragment, with no tool for the rest.
- **`truncated: bool` instead of `scope`.** "Cut for size" and "could not be rebuilt" need different next steps.

## Consequences

- `chunk_code` and `join_chunks` in `shared/code_chunks.py` are inverse to each other and change together. After a change to the cut, files of older indexes come back as a chunk until a `refresh --force`.
- Line numbers are computed from the rebuilt text. The stored ones are wrong for most chunks of files with several chunks.
- The check does not notice an index that lacks the last chunk of a file. So every write method of `FTSIndex` commits or rolls back.
