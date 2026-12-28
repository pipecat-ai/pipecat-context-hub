# Task: Versioned builds and release rollover

**Status**: Planned (in review; storage design pending; nothing is built)
**Component**: ingest, index, new `builds` package
**Plan format**: 2
**Assigned to**: vr000m
**Priority**: High
**Branch**: feature/versioned-builds (to be created)
**Created**: 2026-12-28
**Completed**:
**Review Gates**: full

## Objective

Create tested, repeatable index builds for `/head`, `/1.19` and `/latest`, and make 1.19 stop following its sources as soon as Pipecat 1.20 is released. One command does the whole scheduled step, and the rollover is tested before 1.20 decides the matter for us.

This is plan 2 of the global hub. Hosted mode (plan 3), the setup page (plan 6) and the CLI (plan 7) rely on the formats defined here.

## Context

`refresh` keeps one mutable index and always follows the newest state of every source except Pipecat itself, which it can pin to a tag. A hosted version needs the opposite: an index that is finished, checked, never changed again, and can be made again from a list of commits.

Checked on 2026-12-28 against the public repos:

- **Releases come about every 13 days** (1.0.0 on 2026-04-14 to 1.19.0 on 2026-12-18, UTC; 19 intervals). The last five gaps were 5, 14, 10, 13 and 13 days. 1.20 may well ship before the hosted hub does.
- **Two releases can be a day apart.** 1.9.0 and 1.10.0 were. Patches so far (1.2.1, 1.8.1) came within a day of their release, but nothing guarantees that.
- **The docs can be pinned.** `pipecat-ai/docs` commits `llms-full.txt`, the file the hub indexes. The crawler's page splitter read 658 pages from today's copy, and the file the website served on 2026-12-12 was byte-identical to a committed one.
- **The live docs are the docs repo's `production` branch.** Its release process says to publish Pipecat first and the docs second, so when 1.20 is tagged, `production` still holds 1.19 docs.
- **Docs for unreleased Pipecat code wait on the `next/pipecat` branch**, and only since 2026-12-23. That branch already says "Deprecated since 1.20.0"; `production` doesn't. Before that date, docs for the next release were merged into `main` early: the first "Deprecated since 1.19.0" appeared there around 2026-12-09, nine days before 1.19.
- **The examples follow a release within hours.** `pipecat-examples` moved to 1.19 patterns about ten hours after the 1.19.0 tag. A 1.18 index that kept refreshing would have picked them up that day.

## Requirements

Builds:

- A build is made in a new, empty directory from a **lock**: one commit for the docs and for every repo. It is never modified after it is published.
- Any ingest error fails the build. `refresh` tolerates partial failures and exits 0; a public build must not.
- The repo list comes from a file in this package, never from `PIPECAT_HUB_*` settings, `.env` or `config.toml`. A developer's private repos must not be able to enter a public build.
- The same lock and hub version give the same set of records. Files need not be byte-identical, because records carry an index time and the vector graph isn't deterministic.
- `refresh`, `serve` and local indexes behave exactly as they do now.

Rollover:

- A version is **active** while no higher final minor or major release exists. Pre-releases don't count.
- When a run finds a higher release, it **freezes** the older version before it builds anything. A frozen version never follows a branch again.
- Freezing makes no new build. The build that is live stays live, byte for byte.
- `/latest` moves only when the new version's first build has passed its checks and been published.
- If the new version's build fails, the old version stays frozen, `/latest` keeps serving it, the run exits non-zero, and the next run tries again.
- Freezing is recorded and permanent. Deleting the 1.20 tag doesn't thaw 1.19; only an explicit operator command does.
- If the list of releases can't be read, the run changes nothing.
- A patch for a frozen version gives one new build: the frozen lock with only the Pipecat commit changed. The version stays frozen, and `/latest` doesn't move.

Out of scope: serving several versions, S3, the schedule itself, alerts, and deciding how far back to backfill.

## Review Focus

- **The rule that prevents mixed versions** is "check releases, then resolve commits, then check releases again". A release published between the two checks discards the lock. Any path that resolves a branch without both checks is a bug.
- **Order of writes.** The freeze is written before the build starts, and `/latest` moves in the same write that adds the new build.
- `SourceConfig.effective_repos` reads the environment. The builder must not call it, directly or through an ingester default (`GitHubRepoIngester.ingest(repos=None)` does).
- `GitHubRepoIngester` and `SourceIngester` each derive `data_dir / "repos"` on their own. The clone cache moves out of the build directory, so both must take it from one setting.
- SQLite stays in WAL mode after `refresh`. A read-only server can't reliably open a WAL database, so a build must be switched out of WAL before it is published.
- Version comparison uses `parse_release_version`, never strings: 1.10 is newer than 1.9.
- Text in a version list or manifest that comes from GitHub (tags, slugs) reaches paths. Build ids and version names must match a strict pattern before they are joined to a path.

## Shared formats

These are the parts other plans depend on. A change here is recorded in the architecture page first.

### Addresses

| Address | Serves |
|---|---|
| `/1.19/mcp` | The live build of 1.19, whose newest patch it contains |
| `/latest/mcp` | The version named by `latest` in the version list |
| `/head/mcp` | The live build of Pipecat's `main` branch |

A version name is `MAJOR.MINOR` or `head`. `latest` is never a build, only a pointer. A server answers a version that isn't in the list with an error that names the ones that are (plan 3).

### Store layout

```
<store>/
├── versions.json                  the only file that ever changes
└── builds/
    └── 1.19.0-20261228T064500Z-3f9a1c2e/
        ├── lock.json              what it was built from
        ├── manifest.json          what it contains; written last
        └── index/
            ├── metadata.db        no -wal or -shm beside it
            ├── chroma/
            └── deprecation_map.json
```

- The build id is `<pipecat version or head>-<UTC time>-<first 8 characters of the lock digest>`.
- `index/` has the layout that `StorageConfig(data_dir=…)` already reads, so `serve` can open a build unchanged.
- A directory without `manifest.json` isn't a build. Plan 5 copies the same tree to S3 with the manifest last.
- The clone cache lives outside the store.

### `lock.json`

```json
{
  "schema": 1,
  "version": "1.19",
  "pipecat_version": "1.19.0",
  "sources": {
    "docs": {"repo": "pipecat-ai/docs", "ref": "production", "path": "llms-full.txt", "commit": "f45983dc…"},
    "repos": {
      "pipecat-ai/pipecat": {"ref": "v1.19.0", "commit": "…"},
      "pipecat-ai/pipecat-examples": {"ref": "main", "commit": "d1d860f…"}
    }
  }
}
```

Commits are full 40-character SHAs. The digest is the SHA-256 of `version`, `pipecat_version` and `sources` in canonical JSON, so an unchanged digest means there is nothing to build.

### `manifest.json`

The lock digest, build time, hub version, index format version, embedding model and revision, record counts by type and by repo, the results of the checks, and the size and SHA-256 of every file.

### `versions.json`

Public, and served as is. Plan 3 reads it to choose builds, plan 6 publishes it, and plan 7 matches a project's version against it.

```json
{
  "schema": 1,
  "updated_at": "2027-01-02T06:00:00Z",
  "latest": "1.20",
  "versions": {
    "head": {"state": "active", "pipecat_version": "1.20.0", "commits_ahead": 84,
             "build": "head-…", "previous_build": "head-…", "built_at": "…", "repos": ["pipecat-ai/pipecat", "…"]},
    "1.20": {"state": "active", "pipecat_version": "1.20.0",
             "build": "1.20.0-…", "previous_build": null, "built_at": "…", "repos": ["…"]},
    "1.19": {"state": "frozen", "frozen_at": "…", "superseded_by": "1.20.0", "pipecat_version": "1.19.0",
             "build": "1.19.0-…", "previous_build": "1.19.0-…", "built_at": "…", "repos": ["…"]}
  }
}
```

- `state` is `active` or `frozen`. An optional `"hold": true` stops automatic builds after a rollback.
- `build` is `null` for a version that is known but has no good build yet. Clients must treat it as unavailable.
- Readers ignore unknown keys. A breaking change raises `schema`.
- It is replaced in one atomic write and holds no paths, hostnames or error text.

## How the rollover works

| Moment | 1.19 | 1.20 | `/latest` |
|---|---|---|---|
| Before 1.20 | Active, refreshed every 12 hours | Not in the list; its code is in `/head` | 1.19 |
| First run after the v1.20.0 tag | Frozen, in a write of its own | Building | 1.19 |
| The 1.20 build passes | Frozen | Active and live | 1.20, in the same write |
| The 1.20 build fails | Frozen | No build; retried on the next run | 1.19 |
| A later run | Skipped, whatever changed upstream | Refreshed every 12 hours | 1.20 |
| 1.19.1 ships after 1.20 | One rebuild, still frozen | Unaffected | 1.20 |

**Why freeze on the release, not on a good 1.20 build.** Docs and examples for 1.20 appear within hours of the tag. If 1.19 kept following them while a 1.20 build was failing, it would describe code that 1.19 doesn't have.

**Why the last live build is the final one.** It was resolved before the tag, so it can't contain anything later, and it needs no work at the moment when most can go wrong. The cost is that it can miss changes from the last 12 hours before the release.

**What each plan owns:**

| Part | Plan |
|---|---|
| Deciding what to freeze, build or skip; making, checking and publishing builds in a directory; the version list; rollback; the rollover tests | 2 (this one) |
| Reading the version list, switching builds without downtime, resolving `/latest`, answering for unknown versions, replacing the "run refresh" age notice, which would otherwise appear in every answer from a frozen version after 7 days | 3 |
| Running the refresh container locally | 4 |
| The six-hourly schedule, S3, one run at a time across machines, an alert when a run fails or a new release has no build after two runs | 5 |

### Source branches

| Build | Pipecat | Docs | Other repos |
|---|---|---|---|
| Active version | Its newest patch tag | `production` | Default branch |
| `head` | `main` | `next/pipecat` | Default branch |
| Frozen version | Recorded commit, or a new patch tag | Recorded commit | Recorded commits |

`next/pipecat` gets `main` merged into it on every push, so it holds the published docs plus those for unreleased code. If the branch disappears, the `head` build fails visibly rather than falling back.

For up to 12 hours after a release, a new version may carry the previous version's docs, because the docs are released after the code. The next refresh picks them up.

## Implementation Checklist

### Phase 1: Build one version from a lock

**Impl files:** `src/pipecat_context_hub/builds/{__init__,lock,builder,store,checks}.py, src/pipecat_context_hub/data/hosted_sources.toml, src/pipecat_context_hub/cli_builds.py, src/pipecat_context_hub/cli.py, src/pipecat_context_hub/shared/config.py, src/pipecat_context_hub/services/ingest/github_ingest.py, src/pipecat_context_hub/services/ingest/source_ingest.py, src/pipecat_context_hub/services/index/fts.py`
**Test files:** `tests/unit/test_builds_lock.py, tests/unit/test_builds_store.py, tests/unit/test_builds_checks.py, tests/integration/test_builds_create.py, tests/integration/_release_world.py`
**Test command:** `uv run pytest tests/unit/test_builds_lock.py tests/unit/test_builds_store.py tests/unit/test_builds_checks.py tests/integration/test_builds_create.py -v`
**Validation cmd:** `uv run pipecat-context-hub builds create --store /tmp/store --version 1.19`
**Goal:** `builds create` makes a checked, immutable build of 1.19 or head from a lock, and the same lock makes the same records again.

- Add `hosted_sources.toml`: the docs repo with its two branches, and the repos from the architecture page (8 defaults, 4 more from `pipecat-ai`, 4 third-party), each with `may_be_empty` where few or no records are expected.
- Add an optional clone cache path to `StorageConfig`, defaulting to `data_dir / "repos"`, and use it in both ingesters.
- Add a method that fetches a repo and checks out a given commit, fetching that commit directly when the branch no longer contains it.
- Resolve a lock from branches and tags. With `--as-of TIME`, ignore later tags and take each branch's last first-parent commit before that time. With `--lock FILE`, use the file.
- Read the docs with `git show <commit>:llms-full.txt`, apply the crawler's size limit, and pass the text to `DocsCrawler.ingest(prefetched_text=…)`.
- Write a builder that composes the existing ingesters over an empty index. Don't call `refresh`: most of its code handles changes to an existing index. Move the metadata it stamps for the framework version into a helper that both use, so the two can't drift.
- Finish a build by checkpointing SQLite, setting `journal_mode=DELETE`, closing both databases, and checking that no `-wal` or `-shm` file remains.
- Run the checks below, then write the manifest and rename the directory into place.
- Record build time, build size and clone cache size under Findings.

### Phase 2: Decide and publish

**Impl files:** `src/pipecat_context_hub/builds/{plan,versions,update}.py, src/pipecat_context_hub/cli_builds.py`
**Test files:** `tests/unit/test_builds_plan.py, tests/unit/test_builds_versions.py, tests/integration/test_builds_rollover.py`
**Test command:** `uv run pytest tests/unit/test_builds_plan.py tests/unit/test_builds_versions.py tests/integration/test_builds_rollover.py -v`
**Validation cmd:** `uv run pipecat-context-hub builds update --store /tmp/store --dry-run`
**Goal:** One command, safe to run on a schedule and to interrupt, keeps every version in its right state.

- Write the decision as a pure function: release tags, the current version list, the hosted sources and the time go in; an ordered list of actions with reasons comes out. It does no I/O, so every release pattern is a table row in a test.
- `builds update` takes a lock on the store, lists the tags, writes any freezes, builds a new version if there is one, then refreshes the active version and `head` when they are due and their lock has changed. One failed build doesn't stop the others; the exit code reports it.
- Recheck the tags after resolving a lock. If they changed, start the decision again, once.
- When two releases appeared since the last run, build the skipped one as of the next one's tag time and freeze it, so that no version is missing.
- On an empty store, build only the newest version and `head`. Others are added with `builds create`.
- `builds rollback VERSION` returns to the previous build and sets `hold`. For a version with only one build, it clears the build, and `/latest` returns to the newest version that has one. `builds resume VERSION` clears the hold. `builds thaw VERSION` is the only way back from frozen.
- `builds show` prints each version's state, build, age and reason for its last decision.
- Remove builds that are neither live nor previous and are over 24 hours old, so a server that is still downloading one isn't cut off.
- Hide the `builds` group from the top-level help, because it's for operators.

### Phase 3: Prove the rollover on real releases

**Impl files:** `scripts/replay_release.py, justfile, docs/hosted-builds.md, docs/index-contract.md, docs/cli.md, docs/smoke-test.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/unit/test_replay_release.py`
**Test command:** `uv run pytest tests/ -q`
**Validation cmd:** `just replay-release 1.18 1.19`
**Goal:** The real 1.18 to 1.19 release has been replayed end to end, and an operator can follow a runbook.

- Add `just replay-release OLD NEW`, described below. Run it and record the results under Findings.
- Build 1.19 and `head` as they are today.
- Write the operator page: the schedule contract, what each exit code means, rollback, thaw, a bad release, and rebuilding frozen versions after an index format change.
- If 1.20 ships while this work is open, use it as a live rehearsal and record it.

## Testing the rollover

Three levels, from fast and complete to slow and real. The first two don't wait for 1.20.

### 1. A simulated release, in CI

`_release_world.py` makes small local git repos for Pipecat, the docs and two other sources. Git's `insteadOf` setting, passed through the environment, sends the hub's GitHub addresses to them, so the real clone, tag and commit code runs with no network. A fake embedding model keeps it fast.

The main test: release 1.19.0 and run `update`; then tag 1.20.0, add a commit with a marker word to **every** source, and run `update` three more times with new commits in between.

| Check | Expected |
|---|---|
| 1.19's build id, and the SHA-256 of all its files | Unchanged after every run |
| Searching 1.19 for the marker word | No result |
| Searching 1.20 for the marker word | Found |
| Lock resolutions for 1.19 after the freeze | None |
| `/latest` | 1.19 until the 1.20 build is published, then 1.20 |

Each of these is a test of its own:

| Situation | Expected |
|---|---|
| The 1.20 build fails, then succeeds on the next run | 1.19 frozen throughout; `/latest` moves only on success |
| GitHub is unreachable when tags are listed | Non-zero exit; the store is unchanged |
| 1.20.0 is tagged between the two release checks | The 1.19 lock is discarded; 1.19 is frozen without it |
| The process is killed after the freeze, during the build, or before the version list is replaced | The next run completes the rollover; no partial build is visible |
| 1.20.0rc1 is tagged | Nothing changes |
| 1.19.1 ships before 1.20 | 1.19 stays active and moves to 1.19.1 |
| 1.19.1 ships after 1.20 | One rebuild with only Pipecat changed; still frozen; `/latest` stays |
| 1.20.0 and 1.21.0 ship between two runs | Both exist; 1.20 is frozen without 1.21 content |
| The 1.20.0 tag is deleted later | 1.19 stays frozen |
| 1.9 to 1.10, and 1.x to 2.0 | Ordered as versions |
| 1.19 is on hold when 1.20 ships | It freezes on the build it was rolled back to |

To show that these tests can fail, one more test removes the freeze step and expects the marker word to appear in 1.19.

### 2. A replay of 1.18 to 1.19

`replay-release` runs the same code against the real repos with the clock set twice: just before the v1.19.0 tag (2026-12-18 04:05 UTC), then a day after.

- 1.18 is built, then frozen when 1.19 appears, and its files don't change.
- `S3RecordingStorage`, new in 1.19, is in the 1.19 source records and not in the 1.18 ones.
- `pipecat-examples` is at `5cb8e38` in 1.18 and at a later commit in 1.19.
- `/latest` moves from 1.18 to 1.19.

**The 1.18 docs commit is `238861c` (2026-12-07).** The branch history doesn't show when `production` moved, and in December 1.19 docs were merged into `main` before the release, so the tag time alone would pick the wrong commit. The replay therefore takes `--docs-commit` for 1.18. This commit comes from Dr Varun's local index, last refreshed on 2026-12-12 with Pipecat 1.18.0: the hash it stored for the live docs matches that commit's `llms-full.txt` byte for byte, and its docs records don't mention 1.19.0. Releases from 1.20 on don't have this problem.

The result is also a real, frozen 1.18 build, so `/1.18` can be served at little extra cost if it's wanted.

### 3. The real 1.20

Whether it ships during this plan or later, the first run after the tag is watched, and the table under "How the rollover works" is checked line by line. Plan 5 repeats level 1 on its staging setup before going live.

## Checks before a build is published

- No ingest errors, and every commit in the index matches the lock.
- `indexed_framework_version` is the lock's version, exactly for a release. The deprecation map comes from the same commit.
- Every repo has records, except those marked `may_be_empty`. Docs, code and source records are all present.
- The total is at least 80% of that version's previous build, or of the nearest other version for a first build. `--accept-shrink` overrides this for one run.
- The build opens through `open_ready_index_store`, the path `serve` uses.
- A short list of fixed searches, kept in the package, each finds an expected page or symbol.

## Technical Specifications

### Architecture Decisions

- **A new builder beside `refresh`, not an option on it.** `refresh` is about 950 lines of `cli.py`, mostly for updating an index in place. A build always starts empty, so it needs none of that and avoids risk to local users.
- **Full builds every time.** A full refresh took about 6 minutes on the test laptop. Copying the previous build and updating it would be faster, but would bring back the partial states this design removes.
- **The state is a file, not derived on each run.** Deriving it from tags alone would thaw 1.19 if a tag were deleted or a tag listing came back incomplete.
- **A Git tag is the release signal.** It's what the builder checks out. The 1.19.0 tag and its PyPI upload were 90 seconds apart.
- **Pin the docs through Git, not by saving the website's file.** A commit can be fetched again years later and compared.
- **Frozen doesn't mean never rebuilt.** A new index format or embedding model requires rebuilding every version, and the lock makes that possible without changing content.

### Growth

Every release adds a version, about 28 a year at today's pace. The architecture page estimates 0.2 GB of memory and 1.6 GB of disk for each, so a year adds roughly 5.6 GB of memory and 45 GB of disk per server if nothing is retired. These are estimates. This plan doesn't retire versions; a limit should be chosen before that becomes the largest cost, and removing a version from the list is all it takes.

### Dependencies

- Plan 1 (PR #174), merged.
- Read access to the public repos on GitHub. No new Python packages.
- Linux or macOS. Windows can't open the persisted index and isn't a build host.

### Integration Seams

| Seam | Writer | Reader | Contract |
|---|---|---|---|
| `versions.json` | `builds update`, `create`, `rollback` | Plans 3, 6 and 7 | Schema 1 above; replaced atomically; a listed build always exists |
| Build directory | Phase 1 builder | Plan 3 | Immutable once it has a manifest; opens read-only |
| `builds update` | Phase 2 | Plans 4 and 5 | Safe to repeat or kill. Exit 0: all good or nothing to do. 1: a build or lookup failed, and what was live still is. 75: another run holds the store |
| Clone cache path | Phase 1, `StorageConfig` | Both ingesters | Defaults to today's location |
| Repo list | `hosted_sources.toml` | Builder only | Never merged with user settings |

## Architecture & Call Flow

```mermaid
graph TD
    U[builds update] --> T{List release tags}
    T -->|failed| X[Exit 1, change nothing]
    T --> D[Decide actions]
    D --> F[Write freezes to versions.json]
    F --> R[Resolve lock]
    R --> C{Tags unchanged?}
    C -->|no, once| D
    C -->|yes| L{Lock changed?}
    L -->|no| S[Skip]
    L -->|yes| B[Build in a new directory]
    B --> K{Checks pass?}
    K -->|no| E[Keep the live build, exit 1 at the end]
    K -->|yes| P[Publish: new build, and latest if newest]
```

## Acceptance Criteria

- `builds create` makes 1.19 and `head` from recorded commits, and building the same lock twice gives the same record ids and content.
- Every row of the simulated rollover tests passes in CI, and the test without the freeze step fails as expected.
- The 1.18 to 1.19 replay passes on the real repos.
- After a freeze, no run changes the frozen version's files or resolves its sources.
- A build made with private repos in the environment and in `config.toml` contains none of them.
- `serve` opens a build directory unchanged, and all existing `refresh` tests pass unmodified.
- `ruff`, `mypy` and the full test suite pass, and the live smoke checks have been run.

## Review decisions

From Dr Varun, 2026-12-28:

1. `/head` uses the docs written for unreleased code, and every other repo at its newest commit.
2. A release freezes everything in the older version together: Pipecat, the docs and all the other repos, as they were at that time. Docs corrections don't thaw it.
3. The hubs will share one external database instead of each holding files. The design is being worked out separately. Until it is settled, "Store layout", the publish and cleanup steps, and Phase 1's writers are provisional. The lock, the freeze rules and the rollover scenarios stay.

Still open: whether to publish 1.18 at launch, given that the replay produces it anyway. This plan leaves it out until someone asks.

## Progress

- [ ] Phase 1: Build one version from a lock
- [ ] Phase 2: Decide and publish
- [ ] Phase 3: Prove the rollover on real releases

## Findings

- 2026-12-28: a developer's local index can't be published as a hosted build. The one checked is 1.18.0 but holds many repos outside the hosted list, some indexed weeks apart. Its recorded commits are still useful as evidence. Hosted builds, 1.19 included, are made from Git, which still has everything after 1.20 ships.

## Issues & Solutions

## Final Results
