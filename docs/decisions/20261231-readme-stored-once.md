# The storage keeps each example README once, apart from the chunks

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/services/index/*, src/pipecat_context_hub/services/ingest/github_ingest.py, src/pipecat_context_hub/services/retrieval/hybrid.py, src/pipecat_context_hub/shared/interfaces.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261230-refactor-readme-stored-once.md

## Decision

Both storages keep the README of an example once, in a table of its own, under the SHA-256 of its stored form. Chunks refer to it with `readme_id`. The storage does this, not the ingesters: they still put the README into the metadata of every chunk. Only a lookup by `chunk_id` returns it.

## Why

- A copy in every chunk was 52% of a measured keyword database: 191.6 MB for 99 different texts.
- Nothing outside `services/index` has to know the table.
- With the hash as key, a changed README gets a new key, so a chunk never shows a newer or older text than its own.

## Alternatives rejected

- **The README on one chunk of each file.** 27.3 MB of copies stay, and a file loses its README if that chunk is lost.
- **Leaving the copies and skipping them in searches.** The size stays.
- **Repo, commit and folder as the key.** A record does not name its folder, and every new commit would make a new key.
- **A foreign key.** SQLite enforces it only for connections that ask for it, and older hubs do not.

## Consequences

- A write stores the README before the chunk, in one transaction. A new delete in `fts.py` sweeps unused READMEs in its transaction. Postgres sweeps before it publishes a build.
- `readme_id` stays out of `metadata_json`, because the filter for tags searches that text.
- `readmes.py` alone decides the key and the stored form. A change to either needs a new `_FORMAT` and a conversion for SQLite.
- A search result or the read of a whole file never has `readme_content`. Code that needs it looks up one chunk by its id.
