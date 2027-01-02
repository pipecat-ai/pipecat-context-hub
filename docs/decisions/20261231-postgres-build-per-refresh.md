# Each Postgres refresh writes a separate build and publishes it at once

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/services/index/postgres.py, src/pipecat_context_hub/services/ingest/*, src/pipecat_context_hub/cli.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261228-feature-postgres-storage.md

## Decision

A `refresh` copies the live build into tables of its own, changes the copy, and makes it live by updating one row in one transaction. In a published build each source is complete at the revision that its marker names, or as it was in the live build, or absent. An interrupted refresh is dropped and never continued.

## Why

- Searches go on during a refresh and never see half of one. 2,813 calls during a `refresh --force` gave no error.
- A refresh that fails or is killed leaves the live index as it was.
- To continue an interrupted refresh, the next one had to work out what a run with other settings had left. Each review round found another case where that went wrong.

## Alternatives rejected

- **Changing the live tables.** Readers would see a mix, and a failure would leave one.
- **Partitions of shared tables.** With separate tables, dropping a build is a plain `DROP TABLE` that never locks the live one.
- **Continuing an interrupted refresh.** See above. The cost is that the next refresh does all of the work again.
- **Consecutive build numbers.** A database that is made anew would use them again, and a running server would keep old results. The numbers are random.

## Consequences

- One function, `_settle_sources` in `cli.py`, makes the rule true for every source just before `publish()`. No other code decides what a `refresh` makes live. The versions of `builds create` are not made by a refresh: see `20270101-versioned-builds.md`.
- An error says that an ingest failed, never a count. So an ingester must report every file that it cannot read and every directory that it cannot list.
- An error handler around an index write must let `FatalIndexError` through.
- The build before the live one is kept for searches that still run, so the database holds up to three builds during a refresh.
- A call that is still running after two more refreshes fails with a message to retry.
