# Task: Versioned builds and release rollover

**Status**: Phase 1 (approved by Dr Varun on 2027-01-01) in review in PR #187; phases 2 and 3 not started
**Component**: ingest, index, new `builds` package
**Plan format**: 2
**Assigned to**: vr000m
**Priority**: High
**Branch**: claude/project-thread-9qm2dx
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

- A build is made in new, empty Postgres tables from a **lock**: one commit for the docs and for every repo. It is never modified after it is published.
- Any ingest error fails the build. `refresh` tolerates partial failures and exits 0; a public build must not.
- The repo list comes from a file in this package, never from `PIPECAT_HUB_*` settings, `.env` or `config.toml`. A developer's private repos must not be able to enter a public build.
- A failed or empty build is never published. `refresh` can publish either: it keeps the old records of a source that failed, and lets an empty index go live.
- The same lock and hub version give the same set of records. Only their index times and internal row numbers may differ.
- `refresh`, `serve` and local indexes behave as they do now, with either kind of storage. Versioned builds need Postgres; without `PIPECAT_HUB_DATABASE_URL`, the `builds` commands say so and exit 1.
- The database address never appears in a log, an error, a lock or the version list.

Rollover:

- A version is **active** while no higher final minor or major release exists. Pre-releases don't count.
- When a run finds a higher release, it **freezes** the older version before it builds anything. A frozen version never follows a branch again.
- Freezing makes no new build. The build that is live stays live, and none of its rows change.
- `/latest` moves only when the new version's first build has passed its checks and been published.
- If the new version's build fails, the old version stays frozen, `/latest` keeps serving it, the run exits non-zero, and the next run tries again.
- Freezing is recorded and permanent. Deleting the 1.20 tag doesn't thaw 1.19; only an explicit operator command does.
- **The release check comes before all other work**, as the first step of every run, and also on its own about every hour. Nothing else is scheduled ahead of it.
- **A freeze stops the old version at once.** No new build of it starts. A running one stops at its next source, and its unpublished build is dropped. It can't go live even if it has just finished.
- If the list of releases can't be read, the run changes nothing.
- A patch for a frozen version gives one new build: the frozen lock with only the Pipecat commit changed. The version stays frozen, and `/latest` doesn't move.

Out of scope: serving several versions, hosting the database, backups, the schedule itself, alerts, and deciding how far back to backfill.

## Review Focus

- **The rule that prevents mixed versions** is "check releases, then resolve commits, then check releases again". A release published between the two checks discards the lock. Any path that resolves a branch without both checks is a bug. A third check just before publishing (Phase 2) is there to stop the old version at once: a build resolved before the release holds nothing newer.
- **A freeze must not wait for a running build.** It takes no run lock. It is one short transaction on the version's row, and publishing locks the same row and refuses if the state changed since the run began. So the two can come in any order.
- **Order of writes.** The freeze is committed before the build starts, and `/latest` moves in the same transaction that publishes the new build.
- **A run that lost its lock must not write.** Postgres releases an advisory lock when its session ends, for example after a network failure. The publish and `/latest` writes therefore use the session that holds the lock, so they fail with it. A freeze is safe without one.
- **A versioned build starts empty.** A Postgres `refresh` starts from a copy of the live build and takes back sources that failed (`_settle_sources` in `cli.py`). The builder must use neither, or records from outside the lock could get in.
- **A connection lost during the publishing commit leaves the outcome unknown.** The run exits 2, as for any database that cannot be used, and reports that. The next run reads what is live before it decides anything.
- **Cleanup touches only version addresses.** The same database can hold a `local` index whose `refresh` is running, and its unpublished build must survive. Released cleanup already works on one address at a time.
- `SourceConfig.effective_repos` reads the environment. The builder must not call it, directly or through an ingester default (`GitHubRepoIngester.ingest(repos=None)` does).
- Version comparison uses `parse_release_version`, never strings: 1.10 is newer than 1.9.
- Tags and slugs from GitHub reach clone paths and the public version list. Version names and slugs must match a strict pattern first. Table names are made only from the build's number.

## Shared formats

These are the parts other plans depend on. A change here is recorded in the architecture page first.

### Addresses

| Address | Serves |
|---|---|
| `/1.19/mcp` | The live build of 1.19, whose newest patch it contains |
| `/latest/mcp` | The version named by `latest` in the version list |
| `/head/mcp` | The live build of Pipecat's `main` branch |

A version name is `MAJOR.MINOR` or `head`. `latest` is never a build, only a pointer. A server answers a version that isn't in the list with an error that names the ones that are (plan 3).

### Tables

Everything is in the `pipecat_hub` schema that hub 0.11.0 creates, in table format 4. This plan adds the parts marked *new*.

| Table | Holds |
|---|---|
| `chunk_N`, `vec_N`, `post_N`, `readme_N` | The text, vectors, keywords and example READMEs of build number N, which is random. Written once, never changed after publishing, and dropped with the build |
| `build` | One row for each build: address, format and times |
| `locked_build` (*new*) | One row for each versioned build: its name, lock, lock digest, list of deprecated APIs, and a report with the check results and a digest of its records |
| `metadata` | What `refresh` records about an index, for each build |
| `live` | One row for each address: its live build and the one before |
| `version` (*new*) | One row for each version: Pipecat version, `active` or `frozen`, when and by which release it was frozen, `hold`, and when a run last compared it with its sources |
| `latest` (*new*) | One row: the version that `/latest` serves |

- **The address of a build is its version name**: `1.19`, `1.20` or `head`. A local hub's address stays `local`, so both can share a database.
- **So what is frozen?** The version's row says `frozen`, and nothing moves its `live` row to a newer refresh again. The four tables it points to hold Pipecat, the docs and all the other repos together, so they freeze as one.
- A version can have a row here and none in `live`: it is known but has no good build yet.
- **"Up to date" is not the age of the build.** If no source changed, a run makes no new build. So a run that took the newest commit of every branch records the time at which it confirmed a version, and monitoring uses that time to notice a schedule that has stopped.
- A build is named `<pipecat version or head>-<UTC time>-<first 8 characters of the lock digest>`, for people and for the version list.
- The deprecation map of a versioned build is stored with it, about 0.6 MB, so a machine that serves versions never needs to run `refresh`. It gets the models with `builds fetch-models`. The `local` index keeps its file, as in 0.11.0: changing it would help nobody who uses it.
- The clone cache stays on the disk of the machine that builds. A build takes `clones.lock`, as `refresh` does, because both work in the same clones.

### The lock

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

It is stored with the build, and `builds show VERSION --lock` prints it. **The locks are the one thing that can't be made again:** with them, every index can be rebuilt from Git. Plan 5 saves a copy of each outside the database.

### The build report

Hub version, build time, embedding model and revision, record counts by type and by repo, the result of each check, and the record digest. That digest is a SHA-256 over every record's id, text, README and metadata in id order, without index times. The same lock must give the same digest, and a published build's digest must never change.

### The version list, `versions.json`

The public view of the tables above, made from one consistent read of them. It isn't stored. `builds show --json` prints it, plan 3 uses the same function, plan 6 publishes it, and plan 7 matches a project's version against it.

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
- An optional `"unreadable": true` says that the hub that made the list cannot read the live build, its lock or its report, because a hub of another release wrote them. `built_at` is then `null` and `repos` is empty if they are not known. The other versions are listed as usual.
- Readers ignore unknown keys. A breaking change raises `schema`.
- It holds no paths, hostnames, database addresses or error text.

## How the rollover works

| Moment | 1.19 | 1.20 | `/latest` |
|---|---|---|---|
| Before 1.20 | Active, refreshed every 12 hours | Not in the list; its code is in `/head` | 1.19 |
| First check after the v1.20.0 tag, hourly or in a run | Frozen, in a transaction of its own; a running refresh stops and is dropped | Not started, or building in a run | 1.19 |
| The run that follows | Frozen | Building | 1.19 |
| The 1.20 build passes | Frozen | Active and live | 1.20, in the same transaction |
| The 1.20 build fails | Frozen | No build; retried on the next run | 1.19 |
| A later run | Skipped, whatever changed upstream | Refreshed every 12 hours | 1.20 |
| 1.19.1 ships after 1.20 | One rebuild, still frozen | Unaffected | 1.20 |

**Why freeze on the release, not on a good 1.20 build.** Docs and examples for 1.20 appear within hours of the tag. If 1.19 kept following them while a 1.20 build was failing, it would describe code that 1.19 doesn't have.

**Why the last live build is the final one.** It was resolved before the tag, so it can't contain anything later, and it needs no work at the moment when most can go wrong. The cost is that it can miss changes from the last 12 hours before the release.

**What each plan owns:**

| Part | Plan |
|---|---|
| Deciding what to freeze, build or skip; making, checking and publishing builds in Postgres; the version list; rollback; the rollover tests | 2 (this one) |
| Serving many addresses from one hub, resolving `/latest`, hiding the database host that `get_hub_status` shows today, answering for unknown versions | 3 |
| The rehearsal without Docker: HAProxy, two hubs, one Postgres, and a scheduled `builds update` | Local rehearsal, before plan 4 |
| The same parts as containers | 4 |
| The schedule on AWS, the hosted database with its backups and read-only role, copies of the locks, an alert when a run fails or a new release has no build after two runs | 5 |

**The local rehearsal follows each phase of this plan.** Before Phase 1, HAProxy can route `/1.18` and `/1.19` to two hubs with an index each. After Phase 1, both versions come from one database. After Phase 2, a scheduler runs `builds update`, and a simulated 1.20 release shows the handover. Until plan 3, a hub still answers for one version. The schedule calls one command and decides nothing itself, so the same command later runs as a Kubernetes job.

**How a run notices 1.20.** It looks at Pipecat's release tags, not at what `/latest` points to. `/latest` is the result of a run, so it can't announce a release.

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

**Impl files:** `src/pipecat_context_hub/builds/{__init__,lock,sources,resolve,choose,builder,checks,versions}.py, src/pipecat_context_hub/data/hosted_sources.toml, src/pipecat_context_hub/cli_builds.py, src/pipecat_context_hub/cli.py, src/pipecat_context_hub/cli_install.py, src/pipecat_context_hub/shared/{config,index_metadata}.py, src/pipecat_context_hub/services/ingest/github_ingest.py, src/pipecat_context_hub/services/index/{postgres,postgres_versions,reopening}.py`
**Test files:** `tests/unit/test_builds_lock.py, tests/unit/test_builds_choose.py, tests/integration/test_builds_create.py, tests/integration/_release_world.py`
**Test command:** `uv run pytest tests/unit/test_builds_lock.py tests/unit/test_builds_choose.py tests/integration/test_builds_create.py -v`
**Validation cmd:** `uv run pipecat-context-hub builds create --version 1.19`
**Goal:** `builds create` makes a checked, immutable build of 1.19 or head from a lock, and the same lock makes the same records again.

- Add `hosted_sources.toml`: the docs repo with its two branches, and the repos from the architecture page (8 defaults, 4 more from `pipecat-ai`, 4 third-party), with `may_be_empty` for the third-party ones, which we don't control.
- Give `PostgresIndexStore` and `PostgresServingIndex` an address, `local` by default, and the writer a mode that always starts empty and drops an unfinished build. Its `reset` option already does both.
- Add the new tables. The released ones don't change, because changing them would block searches for a moment. Add the tables to the ownership check that runs before each write (`_UNSAFE_OBJECTS`). An existing 0.11.0 database gets them without a new index, and a 0.11.0 hub can still read its `local` index there.
- Store the deprecation map with each versioned build, and read the one that belongs to the build that a tool call uses. `PIPECAT_HUB_INDEX_VERSION` chooses the version that a hub answers from until plan 3.
- Let `publish()` take further writes into its transaction, for `/latest` and the version's row. All versions share one advisory lock, held by the session that writes. The checks refuse an empty build.
- Fetch a given commit directly when the clone doesn't have it. `checkout_commit` already checks out one that it has.
- Resolve a lock from branches and tags. `builds create` for a version that already has a successor resolves it as of the successor's tag and stores it as frozen, so 1.18 is never refreshed. The successor is the lowest later version, but the sources stop at the first later release that came out: 2.0.0 can be older than 1.20.0. `--docs-commit` overrides the docs commit. With `--as-of TIME`, ignore later tags and take each branch's last first-parent commit before that time. With `--lock FILE`, use the file, which may name only the hosted sources, and a release only with the tag and commit that GitHub lists for it. That is checked before the version gets a row.
- Read the docs with `git show <commit>:llms-full.txt`, apply the crawler's size limit, and pass the text to `DocsCrawler.ingest(prefetched_text=…)`. It reports text without any page as an error, which fails the build.
- Write a builder that composes the existing ingesters over an empty index. Don't call `refresh`: most of its code handles changes to an existing index. Move two things into helpers that both use, so they can't drift: deciding which Pipecat release the checkout is, which now labels every source record, and the metadata stamped for it.
- An answer from a version never advises `refresh`, which doesn't change one. A frozen version gets no age notice. An active one gets it when the last comparison with its sources, not the build, is too old. One that was never compared, because its lock came from a file or from `--as-of`, counts from its build.
- One place, `builds/choose.py`, decides which lock a run builds and refuses one that names sources that are not hosted or are excluded here. A frozen version that has to be looked up is refused if GitHub no longer lists the release that froze it. An ended version is frozen even if its stored lock is refused.
- Dropped: a clone cache path of its own in `StorageConfig`. The clones of a build stay in `data_dir / "repos"`, as for `refresh`, and nothing needs them elsewhere.
- `refresh` and a build of a version hold different locks, so a short common one covers the creation of the schema and the shared tables. A build of any version drops the unfinished builds of all versions, because one that was frozen meanwhile is never built again.
- Where a version is chosen, `install` downloads the models instead of running `refresh`, which refuses to run there.
- Run the checks below on the unpublished build, store the report, then publish.
- Record build time, database size of a build and clone cache size under Findings.

### Phase 2: Decide and publish

**Impl files:** `src/pipecat_context_hub/builds/{plan,versions,update}.py, src/pipecat_context_hub/cli_builds.py`
**Test files:** `tests/unit/test_builds_plan.py, tests/unit/test_builds_versions.py, tests/integration/test_builds_rollover.py`
**Test command:** `uv run pytest tests/unit/test_builds_plan.py tests/unit/test_builds_versions.py tests/integration/test_builds_rollover.py -v`
**Validation cmd:** `uv run pipecat-context-hub builds update --dry-run`
**Goal:** One command, safe to run on a schedule and to interrupt, keeps every version in its right state.

- Write the decision as a pure function: release tags, the current version list, the hosted sources and the time go in; an ordered list of actions with reasons comes out. It does no I/O, so every release pattern is a table row in a test.
- `builds check` lists the release tags and freezes what has a successor. It builds nothing, takes no run lock, and finishes in seconds, so it can run every hour. `builds update` starts with the same function.
- A build looks at its version's state before each source and stops if it was frozen. Just before publishing, it lists the tags once more.
- `/head` isn't paused by a release. If 1.20 and `/head` are both due, 1.20 is built first.
- `builds update` checks the releases first and freezes what it must, even while another run is busy. Then it takes one advisory lock for all versions, drops unfinished builds of version addresses (since phase 1 every build of a version does), and decides. It builds a new version if there is one, then it refreshes the active version and `head` when they are due and their lock has changed. If a release stops a refresh of 1.19, the same run goes on to build 1.20. One failed build doesn't stop the others; the exit code reports it. `create`, `rollback`, `resume` and `thaw` take the same lock.
- Recheck the tags after resolving a lock. If they changed, start the decision again, once.
- When two releases appeared since the last run, build the skipped one as of the next one's tag time and freeze it, so that no version is missing.
- On an empty database, build only the newest version and `head`. Others are added with `builds create`.
- `builds rollback VERSION` returns to the previous build and sets `hold`. For a version with only one build, it clears the build, and `/latest` returns to the newest version that has one. `builds resume VERSION` clears the hold. `builds thaw VERSION` is the only way back from frozen.
- `builds show` prints each version's state, build, age and reason for its last decision.
- Keep each version's live and previous build. `publish()` already drops older ones, and only for the address it publishes, so a new 1.20 build can't remove a 1.19 one. Pin that with a test.
- Drop the previous build of a version that has been frozen for 30 days. By then a rollback isn't likely, and it halves what a frozen version costs.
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

`_release_world.py` makes small local git repos for Pipecat, the docs and two other sources. Git's `insteadOf` setting, passed through the environment, sends the hub's GitHub addresses to them, so the real clone, tag and commit code runs with no network. A fake embedding model keeps it fast. The builds go into the Postgres 18 service that CI already has. Tests run in parallel, so each gets a database of its own, as the storage tests do.

The main test: release 1.19.0 and run `update`; then tag 1.20.0, add a commit with a marker word to **every** source, and run `update` three more times with new commits in between.

| Check | Expected |
|---|---|
| 1.19's build, and a hash of every row in its four tables | Unchanged after every run |
| Searching 1.19 for the marker word | No result |
| Searching 1.20 for the marker word | Found |
| Lock resolutions for 1.19 after the freeze | None |
| `/latest` | 1.19 until the 1.20 build is published, then 1.20 |

Each of these is a test of its own:

| Situation | Expected |
|---|---|
| The 1.20 build fails, then succeeds on the next run | 1.19 frozen throughout; `/latest` moves only on success |
| GitHub is unreachable when tags are listed | Non-zero exit; the database is unchanged |
| 1.20.0 is tagged while 1.19 is being refreshed, and `builds check` runs | 1.19 is frozen at once; the refresh stops and publishes nothing; its tables are gone after the next run |
| The same, without a `builds check` in between | The check before publishing finds the release, freezes 1.19 and drops the build |
| GitHub is unreachable at the check before publishing | Nothing is published; 1.19 keeps its live build and stays active |
| 1.20.0 is tagged between the two release checks | The 1.19 lock is discarded; 1.19 is frozen without it |
| The process is killed after the freeze, during the build, or just before publishing | The next run completes the rollover from an empty build; no partial build is visible |
| The lock's session is cut during a build, and a second run starts | Only the second run publishes |
| Searches of 1.19 and `/latest` run throughout the rollover | None fails, and none mixes two builds |
| A `local` refresh is unfinished in the same database | It is still there after `update` |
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

- 1.18 is built, then frozen when 1.19 appears, and its rows don't change.
- `S3RecordingStorage`, new in 1.19, is in the 1.19 source records and not in the 1.18 ones.
- `pipecat-examples` is at `5cb8e38` in 1.18 and at a later commit in 1.19.
- `/latest` moves from 1.18 to 1.19.

**The 1.18 docs commit is `238861c` (2026-12-07).** The branch history doesn't show when `production` moved, and in December 1.19 docs were merged into `main` before the release, so the tag time alone would pick the wrong commit. The replay therefore takes `--docs-commit` for 1.18. This commit comes from Dr Varun's local index, last refreshed on 2026-12-12 with Pipecat 1.18.0: the hash it stored for the live docs matches that commit's `llms-full.txt` byte for byte, and its docs records don't mention 1.19.0. Releases from 1.20 on don't have this problem.

The result is also a real, frozen 1.18 build. The rehearsal serves it next to 1.19.

### 3. The real 1.20

Whether it ships during this plan or later, the first run after the tag is watched, and the table under "How the rollover works" is checked line by line. Plan 5 repeats level 1 on its staging setup before going live.

## Checks before a build is published

- No ingest errors, and every commit in the index matches the lock.
- `indexed_framework_version` is the lock's version, with no commits past it for a release. The deprecation map comes from the same commit.
- Every repo has records, except those marked `may_be_empty`. Docs, code and source records are all present.
- The total is at least 80% of that version's previous build, or of the nearest other version for a first build. `--accept-shrink` overrides this for one run.
- A short list of fixed searches, kept in the package, each finds an expected page or symbol. They use the same search code as `serve`, reading the unpublished build.

## Technical Specifications

### Architecture Decisions

- **A new builder beside `refresh`, not an option on it.** `refresh` is about 1,000 lines of `cli.py`, mostly for updating an existing index. A build always starts empty, so it needs none of that and avoids risk to local users.
- **Full builds every time.** A full refresh took about 6 minutes on the test laptop. Copying the previous build and updating it would be faster, but would bring back the partial states this design removes.
- **Postgres is the only place for versioned builds.** The hosted hubs share one database, so a second, file-based way to publish would be code that nobody runs. A developer can run the whole flow against a Postgres container.
- **The state is stored, not derived on each run.** Deriving it from tags alone would thaw 1.19 if a tag were deleted or a tag listing came back incomplete.
- **A Git tag is the release signal.** It's what the builder checks out. The 1.19.0 tag and its PyPI upload were 90 seconds apart.
- **Pin the docs through Git, not by saving the website's file.** A commit can be fetched again years later and compared. See `docs/decisions/20270101-versioned-builds.md`, also for what makes a version live.
- **Frozen doesn't mean never rebuilt.** A new index format or embedding model requires rebuilding every version, and the lock makes that possible without changing content.

### Growth

Every release adds a version, about 28 a year at today's pace. A build of the hosted list takes about 450 MB (1.19.0), so frozen versions add roughly 13 GB a year to the one database. Hubs hold no index files, and an idle version used almost no database memory in that test. This plan doesn't retire versions. When that is wanted, it means deleting the version's rows and dropping four tables.

A change to the table format needs care: a hub reads only builds of its own format, and it changed three times before 0.11.0. Fill a second database from the saved locks, then point the hubs at it. In the same database, `builds create` also replaces a build that it can't read, but hubs of the older release then have none.

### Dependencies

- Plan 1 (PR #174), merged.
- Optional Postgres storage (PR #176) with each README stored once (PR #184). Both are in release 0.11.0, which Phase 1 starts from.
- Read access to the public repos on GitHub. No Python packages beyond the `postgres` extra.
- Postgres 18 with pgvector, reached directly. A pooler in transaction mode loses the lock.
- Linux or macOS. Windows isn't a build host.

### Integration Seams

| Seam | Writer | Reader | Contract |
|---|---|---|---|
| `version`, `latest` and `live` | `builds` commands | Plan 3 | Changed only under the lock, except for a freeze; a build named in `live` always exists |
| `versions.json` | One function over those tables | Plans 3, 6 and 7 | Schema 1 above |
| `chunk_N`, `vec_N`, `post_N`, `readme_N` | Phase 1 builder | Plan 3 | Never changed once published; readable with a read-only role |
| Address | `PostgresIndexStore` | `PostgresServingIndex`, plan 3 | A version name or `local` |
| `builds check` | Phase 2 | The rehearsal, plans 4 and 5 | Hourly. Never waits for a build. Exit 0: checked, with or without a freeze. 1: the tags couldn't be read |
| `builds update` | Phase 2 | The rehearsal, plans 4 and 5 | Safe to repeat or kill. Exit 0: all good or nothing to do. 1: a build or lookup failed, and what was live still is. 75: another run holds the lock |
| Repo list | `hosted_sources.toml` | Builder only | Never merged with user settings |

## Architecture & Call Flow

```mermaid
graph TD
    U[builds update] --> T{List release tags}
    T -->|failed| X[Exit 1, change nothing]
    T --> D[Decide actions]
    D --> F[Commit freezes]
    F --> W{Something to build?}
    W -->|no| Z[Exit 0]
    W -->|yes| R[Resolve lock]
    R --> C{Tags unchanged?}
    C -->|no, once| D
    C -->|yes| L{Lock changed?}
    L -->|no| S[Skip]
    L -->|yes| B[Build in new tables]
    B --> K{Checks pass?}
    K -->|no| E[Keep the live build, exit 1 at the end]
    K -->|yes| G{Same releases, and not frozen meanwhile?}
    G -->|no| H[Drop the build]
    G -->|yes| P[Publish in one transaction: new build, and latest if newest]
```

## Acceptance Criteria

- `builds create` makes 1.19 and `head` from recorded commits, and building the same lock twice gives the same record digest.
- Every row of the simulated rollover tests passes in CI, and the test without the freeze step fails as expected.
- The 1.18 to 1.19 replay passes on the real repos.
- After a freeze, no run changes the frozen version's rows or resolves its sources.
- A build made with private repos in the environment and in `config.toml` contains none of them.
- A hub whose database role can only read answers from a published build.
- `refresh` and `serve` work as before on both kinds of storage, and their existing tests pass unmodified.
- `ruff`, `mypy` and the full test suite pass, and the live smoke checks have been run.

## Review decisions

From Dr Varun, 2026-12-28:

1. `/head` uses the docs written for unreleased code, and every other repo at its newest commit.
2. A release freezes everything in the older version together: Pipecat, the docs and all the other repos, as they were at that time. Docs corrections don't thaw it.
3. The hubs share one external database instead of each holding files. Postgres with pgvector came first, as an option chosen by an environment variable. It was released in 0.11.0 on 2026-12-31, and this plan builds on it.

From Dr Varun, 2027-01-01:

4. A rehearsal without Docker comes before plan 4. It serves 1.18 and 1.19 at the same time and refreshes only 1.19 and `/head`.
5. The 1.18 in the shared database is built from Git. Dr Varun's backup of a local 1.18 index is used only to test routing and compare results, because it holds other repos and predates 0.11.0.

6. The release check runs ahead of all other scheduled work, and a new release stops the old version's refreshes at once. Running the check every hour is Claude's proposal.

Still open: whether the public launch includes 1.18.

## Progress

- [ ] Phase 1: Build one version from a lock
- [ ] Phase 2: Decide and publish
- [ ] Phase 3: Prove the rollover on real releases

## Findings

- 2026-12-28: a developer's local index can't be published as a hosted build. The one checked is 1.18.0 but holds many repos outside the hosted list, some indexed weeks apart. Its recorded commits are still useful as evidence. Hosted builds, 1.19 included, are made from Git, which still has everything after 1.20 ships.

- 2027-01-01: the plan was compared with the code of 0.11.0. What changed in it: four tables for each build instead of three; `refresh` no longer continues an interrupted build, so the plan needs no exception for that; `refresh` can publish an empty build or keep old records of a failed source, so the builder must not share those steps; the ownership check has to cover the new tables.
- 2027-01-01: with 0.11.0, the docs crawler reads 661 pages from `production`, 664 from `next/pipecat` and 618 from `238861c`, without errors. Two runs on the same commit gave identical records apart from their index times.
- 2027-01-01: 1.20 isn't tagged yet, 14 days after 1.19.0.
- 2027-01-01: first real builds, on 4 CPU cores. 1.19.0 has 39,347 records, took 18 minutes and uses 450 MB in the database. 1.18.0 has 38,100 records and was stored as frozen by 1.19.0. `head` has 39,796 records and took 19 minutes. All checks passed for all three, and every repo had records, so only third-party repos may be empty. The clones of all sources use 870 MB.
- 2027-01-01: the docs of 1.18 have the same content hash as a local 1.18 index that was refreshed on 2026-12-12, and its commits are those of an independent lookup of the last first-parent commits before the 1.19.0 tag. `S3RecordingStorage`, new in 1.19, is found in 1.19 and not in 1.18.
- 2027-01-01: 1.18 was built a second time from its stored lock. The record digest was the same. With two builds of 1.18 and one each of 1.19 and `head`, the database has about 1.8 GB.
- 2027-01-01: hub 0.11.0 and this code took turns on one database: each could write `local` after the other, and the version stayed as it was.

## Issues & Solutions

## Final Results
