# Configuration

Part of the [Pipecat Context Hub README](README.md). This file owns the `PIPECAT_HUB_*` variable table, the three-layer config precedence, and how to add repos to the index.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PIPECAT_HUB_DATA_DIR` | `~/.pipecat-context-hub` | Location of the index, its metadata and the repo clones. With `PIPECAT_HUB_DATABASE_URL`, only of the clones and the list of deprecated APIs. Consumers of the metadata contract must honour it |
| `PIPECAT_HUB_DATABASE_URL` | *(unset)* | Keep the index in this Postgres database instead of in Chroma and SQLite files. See [Keeping the index in Postgres](#keeping-the-index-in-postgres) |
| `PIPECAT_HUB_INDEX_VERSION` | `local` | Which index of that database to read: a version that `builds create` made (`1.19`, `head`, or `latest` for the newest release), or `local`, the one that `refresh` writes. Another value than `local` needs `PIPECAT_HUB_DATABASE_URL`: without it, `serve` and the query commands stop with exit code 2. `refresh` refuses to run with another value. See [Versioned builds](cli.md#versioned-builds) |
| `PIPECAT_HUB_EXTRA_REPOS` | *(empty)* | Comma-separated repo slugs to ingest alongside defaults (case-insensitive: a case variant of a slug already listed is ignored, the first spelling wins) |
| `PIPECAT_HUB_FRAMEWORK_VERSION` | `latest` | Pin the framework repo to a specific git tag (e.g. `v0.0.96`), `latest` for its newest release tag, or `head` (or `main`) for its default branch |
| `PIPECAT_HUB_TAINTED_REPOS` | *(empty)* | Comma-separated repo slugs to skip entirely (matched case-insensitively) |
| `PIPECAT_HUB_TAINTED_REFS` | *(empty)* | Comma-separated `org/repo@ref` entries to skip (matched exactly; `builds create` ignores the case of the repo) |
| `PIPECAT_HUB_STALE_AFTER_DAYS` | `7` | Index age (days) after which tool responses carry an `index_staleness` field. Its hint names `refresh` for the local index and `builds create` for a version, whose age counts from when it was last compared with its sources. `0` disables |
| `PIPECAT_HUB_RERANKER_ENABLED` | `1` | Set to `0` to disable cross-encoder reranking |
| `PIPECAT_HUB_RERANKER_MODEL` | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Swap reranker model. Allowed: `cross-encoder/ms-marco-MiniLM-L-6-v2` (~91 MB), `cross-encoder/ms-marco-MiniLM-L-12-v2` (~134 MB), `cross-encoder/ms-marco-TinyBERT-L-2-v2` (~18 MB) |
| `PIPECAT_HUB_IDLE_TIMEOUT_SECS` | `1800` | stdio only. Idle backstop: exit `serve` if no MCP request arrives for this many seconds. **Auto-disabled** when `serve` has reliable client-death detection (direct-parent launch, or `uv run` with a resolvable grandparent) — it would otherwise reap a warm hub mid-session. Stays armed when detection is unavailable (Windows, parent-watch disabled, unresolved grandparent). Set an explicit value (incl. `0`) to override the auto-decision. |
| `PIPECAT_HUB_PARENT_WATCH_INTERVAL` | `2.0` | stdio only. Hidden tuning knob (primarily for tests): poll interval (seconds) for the parent-death watchdog. Floored at `0.1s` when non-zero. Set to `0` to disable the watchdog. |
| `PIPECAT_HUB_WARMUP` | `1` | Pre-warm embedding + cross-encoder at `serve` boot so the first MCP query doesn't pay the cold-start cost on supported POSIX hosts. Set to `0` to skip (faster boot, slower first query). |
| `PIPECAT_HUB_MAX_CONCURRENT_SEARCHES` | `8` | `serve --transport http` only: search and `get_example` calls running at once, and reranks running at once. At least `1` |
| `PIPECAT_HUB_SEARCH_WAIT_SECS` | `5` | `serve --transport http` only: seconds a search or `get_example` call waits for a free slot before the client is asked to retry. `0` does not wait |
| `PIPECAT_HUB_SHUTDOWN_WAIT_SECS` | `8` | `serve --transport http` only: seconds from SIGTERM or Ctrl-C to exit, at most, for running calls to finish and the index to close; about one more second can follow for cleanup. `0` exits at once and may leave the index open |

The HTTP transport, address and port are set only by `serve` options (`--transport`,
`--host`, `--port`, `--allowed-host`), so a config file cannot turn an agent's stdio
server into an HTTP one. An invalid value of the three variables above is ignored
with a warning.

See [`.env.example`](../.env.example) for curated repo bundles (by topic and by
vendor: NVIDIA, Google, AWS, other providers) you can copy into your `.env`, and [`config.toml.example`](../config.toml.example) for the
machine-global equivalent described in
[Config precedence](#config-precedence-env-vars-env-and-configtoml). Reranker model choices:
[Cross-Encoder Reranking](reranking.md).

Settings resolve from real environment variables, then a project `.env`, then
`~/.config/pipecat-context-hub/config.toml` (first writer wins). Details and examples:
[Config precedence](#config-precedence-env-vars-env-and-configtoml).

## Keeping the index in Postgres

By default the index is a set of Chroma and SQLite files in the data directory, and
nothing needs setting up. To keep it in Postgres instead, set
`PIPECAT_HUB_DATABASE_URL`. You need Postgres with the
[pgvector](https://github.com/pgvector/pgvector) extension; the hub is tested on
Postgres 18 with pgvector 0.8 and 1.0.

```bash
# 1. A local database, if you don't have one
docker run -d --name pipecat-hub-db -p 127.0.0.1:5432:5432 \
  -e POSTGRES_PASSWORD=hub -e POSTGRES_DB=pipecat_hub \
  -v pipecat-hub-db:/var/lib/postgresql pgvector/pgvector:pg18

# 2. The hub with the Postgres driver
uv tool install "pipecat-ai-context-hub[postgres]"

# 3. Build the index there, and use it
export PIPECAT_HUB_DATABASE_URL=postgresql://postgres:hub@127.0.0.1:5432/pipecat_hub
pipecat-context-hub refresh
pipecat-context-hub serve
```

Every command then uses the database, so set the variable for your MCP client too (in
its `env` block, or in `config.toml`). A project's `.env` cannot set it (see
[Config precedence](#config-precedence-env-vars-env-and-configtoml)). Unset it to go back to the files, which
are left as they were. The two are separate: a `refresh` updates only the one in use.

- **The address can hold a password.** The hub shows only the host, port and database
  name (or the name of the libpq service), in its messages and in `get_hub_status`. Percent-encode special characters everywhere in
  the address (`@` as `%40`, `/` as `%2F`); an address where they are not is refused. So is one
  with an unusual host or database name: use letters, digits, spaces and `. _ - $`. When
  the database refuses a connection, its own words go to the hub's log, and can name the user and
  the server's IP address. MCP clients get only a general reason.
- **Ask for encryption when the database is on another machine.** The Postgres driver's default,
  `sslmode=prefer`, uses an unencrypted connection if the server offers no encryption, and does not
  check whose server it is. Add `?sslmode=verify-full&sslrootcert=system` to the address (or the
  path of your provider's certificate instead of `system`). `?sslmode=require` encrypts, but does
  not check the server.
- **Connect directly, not through a pooler in transaction mode** (PgBouncer, or the "pooled"
  address that some hosts offer). A `refresh` holds a session lock so that no other one
  writes at the same time, and such a pooler does not keep it with the session.
- **The database has to hold any character**, so its encoding must be `UTF8` (or `SQL_ASCII`).
  `refresh` stops with exit code 2 if it is another one, such as `LATIN1`. To make one that fits:
  `CREATE DATABASE <name> ENCODING 'UTF8' LOCALE 'C' TEMPLATE template0`.
- **The first `refresh` creates what it needs**: the `vector` extension, if it is
  missing (an administrator may have to run `CREATE EXTENSION vector`), and a schema
  named `pipecat_hub`. A user that may not create schemas needs that one made for it:
  `CREATE SCHEMA pipecat_hub AUTHORIZATION <user>`.
- **pgvector has to be in trusted hands.** Whoever owns the extension, or the schema that it is in,
  could put something else in its place that runs with the rights of the hub's user. So `refresh`,
  `serve` and the query commands use it only if each of the two belongs to their own user, to a
  superuser or to the owner of the database. Readers also accept the owner of the schema
  `pipecat_hub`. Other users may have the right to create objects in that schema. `refresh` installs
  pgvector in the first schema of its user's search path, under the same rule. If the hub refuses,
  its log names the owner. An administrator can then move the extension
  (`ALTER EXTENSION vector SET SCHEMA public`), or make a trusted user the owner of its schema
  (`ALTER SCHEMA <schema> OWNER TO <user>`). The owner of an extension cannot be changed: it has to
  be dropped and created again as a trusted user. `DROP EXTENSION vector CASCADE` also deletes
  every column of vectors in the database, those of other programs too, so run
  `refresh --reset-index` afterwards, and `builds create --version <version> --force` for each
  [version](cli.md#versioned-builds).
- **`refresh` writes only to a schema of its own user.** The owner of the schema `pipecat_hub`, or
  of the tables `build`, `metadata` and `live` in it, could make a write run their code with the
  rights of the hub's user. So `refresh` stops with exit code 2, before it writes to them, unless
  each of them belongs to its user or to a superuser. This happens when you change the user that
  runs `refresh`, or when another user of a shared database made the schema first. Run `refresh`
  as the owner, or drop the schema (`DROP SCHEMA pipecat_hub CASCADE`) and build the index anew.
  Dropping it also deletes every [version](cli.md#versioned-builds), with its lock, and each has to
  be built again. So if they are yours, save the locks first (`builds show <version> --lock`), for
  `builds create --lock`.
- **Readers trust the owner of the index.** `serve` and the query commands may run as another user
  than `refresh`, so they do not check who made the schema. Whoever owns it decides what they
  answer, and can make a read run code with the rights of the reading user. If others can create
  schemas in the database, let readers use it only after your own first `refresh`, and give them a
  user that can do nothing but read.
- **A separate user for reading** needs no rights to write, but each `refresh` creates new
  tables, so it needs default privileges too. Run this once, after the
  first `refresh` and as the user that runs it:

  ```sql
  GRANT USAGE ON SCHEMA pipecat_hub TO reader;
  GRANT SELECT ON ALL TABLES IN SCHEMA pipecat_hub TO reader;
  ALTER DEFAULT PRIVILEGES IN SCHEMA pipecat_hub GRANT SELECT ON TABLES TO reader;
  ```

  Grant no more than that. `GRANT ALL` includes `TRIGGER`, with which the other user can make a
  `refresh` run their code with the rights of the hub's user.

  If pgvector is in a schema other than `public`, each user also needs `USAGE` on that one:
  `GRANT USAGE ON SCHEMA <schema> TO reader`. The hub finds it there by itself.

- **A `refresh` never disturbs searches.** It fills a separate copy and switches to it at
  the end, in one step. If it is interrupted, the index in use is unchanged. The next `refresh`
  deletes what the interrupted one left and starts again, so it also indexes again what that one
  had finished. The previous copy is kept until the next refresh, so allow for three
  copies during a refresh, at about 300 MB each for the default repos.
- **A source is replaced whole or not at all.** If the docs or a repo cannot be fetched, or fail
  while they are indexed, the new copy keeps what the index in use has of them, and the next
  `refresh` tries again. A repo that you exclude or prune is removed, and so are the records of
  one that has nothing to index any more. If nothing is left,
  searches say that there is no index, until a `refresh` finds something again.
- **An excluded tag needs the clone.** `PIPECAT_HUB_TAINTED_REFS` can name a tag, and only the
  clone in the data directory knows its commit. If the clone or the tag is not there, `refresh`
  leaves the repo out and says so in a warning. Name the commit instead to avoid that.
- **`refresh --reset-index` can publish a partial index.** It also builds a new copy, but from
  nothing, so a source that fails is missing afterwards, whole. The summary at the end marks it
  `error`, and a later plain `refresh` fetches it. If nothing could be indexed, and a source
  that is in the index in use failed, that index stays, excluded repos included, until the next
  `refresh`. It also stays if only the newest commit of a repo is excluded and the indexed one is
  not, because a plain `refresh` keeps that one too. A reset does not touch the files in the data
  directory.
- **An index in the data directory stays available** while a `refresh` writes to Postgres. Two
  refreshes that share a data directory still run one at a time, because they share the clones.
- **Containers that share a data directory need care.** The lock that keeps two refreshes apart is
  a file beside the data directory, not in it. Two containers that share only the volume of the
  data directory do not share that lock, with either kind of storage. Do not run their refreshes at
  the same time, or give each container its own data directory.
- **A read stops after 8 seconds**, and a search that makes several of them starts no more after
  15 seconds. `serve` runs at most six reads of searches and `get_example` at once, so that they
  never block status and lookup calls. The 15 seconds include the wait for a turn, and they hold
  for the file that `get_example` reads, too: if its turn comes later, it is not read. To choose another limit for one read, set `statement_timeout` for the user or
  the database in Postgres. A `refresh` ignores the time limits that are set there.
- **Results** are the same as with the files for keyword search. For meaning-based search,
  Postgres compares every record and Chroma uses an approximation, so Postgres can find a
  close match that Chroma misses.
- **The data directory is still used**, for the clones of the repos and, with the `local` index,
  for the list of deprecated APIs. (A version has that list in its build. A machine that serves
  one runs `builds fetch-models`, not `refresh`.) So run `refresh` on each machine that runs
  `serve` for the `local` index: another machine's `serve` finds the index, but `check_deprecation` reports that its data is missing until
  that machine has run `refresh` for the same Pipecat commit. There is one such file for each
  indexed Pipecat commit, `deprecation_map_pg_<commit>.json`, of about 0.6 MB. Old ones are not deleted, because
  another database may use them; you can delete them yourself.
- **Do not share the data directory with an older version of the hub.** Its
  `refresh --reset-index` deletes the whole directory, the list of deprecated APIs too, even
  while a newer version is refreshing. Another `refresh` brings the list back.
- **Upgrading.** These steps are only for an index in Postgres that an unreleased version filled
  before READMEs were stored once. The old and the new version cannot read each other's index, so
  every configured source is indexed again. (An index in files needs no steps: the next `refresh`
  converts it.)

  1. **Stop the scheduled refreshes of the old version**, on every machine. One that runs later
     would replace the new index with an old one. Leave the old servers running.
  2. **Run `refresh` with the new version.** At its end it publishes the new index. A source that
     failed is missing from it until a later `refresh`, because the old index cannot fill in for it,
     so read the summary. A repo that is in the old index but not configured in this run is missing
     too, and the summary does not list it. So run `refresh` with the settings that name every repo
     you want to keep.
  3. **Check with `pipecat-context-hub status`**, with the new version and the same settings.
     - Exit code 0: the new index is there. Go on with step 4.
     - Exit code 2 and "holds no index yet": nothing was published. Correct what failed and repeat
       step 2. If nothing could be indexed, `refresh` itself ends with exit code 0 and warns
       "The new index has no records, so the live one was not replaced".
  4. **Restart the servers with the new version**, soon after step 2: until then, searches fail.

  | | A server of the old version | A server of the new version |
  |---|---|---|
  | Until step 2 has published | Answers from the old index | Says that there is no index yet |
  | After that | Says that there is no index yet | Answers from the new index |

  While nothing is published, the old servers also still answer from repos that you exclude by now.
- **The [index metadata contract](index-contract.md) covers only the files.** Tools that read
  `metadata.db` directly do not see an index in Postgres.

## Config precedence: env vars, `.env`, and `config.toml`

Every entry point (the CLI, the `pipecat context-hub` Typer bridge, `serve`,
and the dashboard scripts) resolves `PIPECAT_HUB_*` settings from three
layers, first-writer-wins, in this order:

1. **Real environment variables** — highest precedence, e.g. exported from
   your shell profile or set in an MCP client's `env` block.
2. **`.env` in the current working directory** — project-local, loaded on
   every invocation from `Path.cwd()`.
3. **`~/.config/pipecat-context-hub/config.toml`** — machine-global, read
   only if present, for settings that should apply everywhere without being
   re-exported per shell or duplicated into every project's `.env`. Uses the
   same `PIPECAT_HUB_*` keys as flat TOML values (a homogeneous array of
   scalars, e.g. `PIPECAT_HUB_EXTRA_REPOS = ["org/repo-a", "org/repo-b"]`, is
   accepted and coerced to the same comma-separated form as the env-var
   form). See [`config.toml.example`](../config.toml.example).
   On Windows, the names of the keys can be in any case, like those of environment
   variables, and `repos add` and `repos remove` keep your spelling. If the file has
   one key in two spellings, the first counts, and a warning names the other.
   Keep it private — `chmod 600 ~/.config/pipecat-context-hub/config.toml`.
   Its values go straight into the process environment, so on POSIX systems a
   world-writable file, or one owned by another user, is ignored with a
   warning; a group-writable one is still loaded, but warned about.

Anything not set in any layer falls back to `HubConfig`'s field defaults
(the table above).

One setting is different: `PIPECAT_HUB_DATABASE_URL` is ignored in a project
`.env`, with a warning, and also in a config file that a `.env` names with
`PIPECAT_HUB_CONFIG_FILE`. A hub command that such a hub starts ignores that config file's
address too. A repo you cloned could otherwise send the hub, and the Postgres password stored on your machine (`~/.pgpass`, `PGPASSWORD`), to a
server of its choice. Set it in the environment or in your own `config.toml`.

For every other setting, a project `.env` outranks `config.toml` — that's true for every
invocation, not just a normal project-local CLI run. In particular, if an
MCP client happens to launch `serve` with its working directory set to a
project checkout that has its own `.env`, that `.env` shadows `config.toml`
for that session, the same as it would for a direct CLI invocation from that
directory. Whether a given MCP client passes a project `cwd` at all, or a
fixed/empty one, is client-specific and not something this project controls;
`serve` logs `cwd=... env_keys=...` at startup (`INFO` level) so you can
confirm which directory — and therefore which `.env`, if any — was in effect
for a given session. The path is home-redacted to `~/…`, and only key *names*
are logged, never values, so the line is safe to paste into a bug report.

Windows: the lookup path is `%USERPROFILE%\.config\pipecat-context-hub\config.toml`
in the common case, but that's a description of where `Path.home()` usually
resolves, not a separate rule — `Path.home()` reads `USERPROFILE`, falls back
to `HOMEDRIVE`+`HOMEPATH` if that's unset, and roaming or domain-managed
profiles can relocate the home directory entirely. This deliberately diverges
from this project's usual Windows convention for the index/repo cache
(`%LOCALAPPDATA%`) — `config.toml`'s location follows `Path.home() / ".config"`
on every platform, matching its POSIX/macOS path structure rather than
Windows convention, so the same relative path (`.config/pipecat-context-hub/config.toml`)
works everywhere `Path.home()` resolves.

## Data Sources

The default index includes:

- **Pipecat documentation** — `docs.pipecat.ai` (200+ pages)
- **Pipecat framework** — `pipecat-ai/pipecat` (Python AST-indexed: classes, methods, imports, call graphs; includes Pipecat Flows as `pipecat.flows` plus its `examples/flows/`)
- **Pipecat examples** — `pipecat-ai/pipecat-examples` (project-level code examples)
- **Daily Python SDK** — `daily-co/daily-python` (`.pyi` stubs + RST type definitions)
- **TypeScript SDKs** — `pipecat-client-web`, `pipecat-client-web-transports`, `pipecat-client-react-native-transports`, `pipecat-ui`, `pipecat-prebuilt` (tree-sitter-indexed)

To add repos or pin the framework version, see [Adding repos](#adding-repos). Only Python, TypeScript, and RST are parsed.

The `repos` command edits `PIPECAT_HUB_EXTRA_REPOS` in `config.toml` for you
(rules in [Managing repos from the CLI](#managing-repos-from-the-cli));
run `refresh` afterwards to index the change:

```bash
pipecat-context-hub repos list [--groups]            # effective repos (default / catalog / unlisted)
pipecat-context-hub repos add <owner/repo>           # also --group NAME, --unlisted, --config-only
pipecat-context-hub repos remove <owner/repo>        # same options as add
```

## Adding repos

CLI usage (`pipecat init`, `pipecat cloud deploy`) is covered by the indexed `docs.pipecat.ai` pages (`/api-reference/cli/*`); the `pipecat-ai/pipecat-cli` repo is archived (the CLI now ships inside `pipecat-ai/pipecat`, which is indexed). Add more repos via `PIPECAT_HUB_EXTRA_REPOS` (full `org/repo` slugs, e.g. `pipecat-ai/pipecat-mcp-server`, `pipecat-ai/pipecat-flows-editor`), by hand or with `pipecat-context-hub repos add` ([Managing repos from the CLI](#managing-repos-from-the-cli); the curated list is the [Repo catalog](#repo-catalog)). Only Python, TypeScript, and RST are parsed — Swift/Kotlin/C++ client SDKs (iOS, Android, cxx, esp32) clone but yield zero source/API chunks (only a few README/config fallback chunks), so they don't surface in `search_api` / `get_code_snippet`.

## Managing repos from the CLI

`pipecat-context-hub repos` (also `pipecat context-hub repos`) edits only the
`PIPECAT_HUB_EXTRA_REPOS` key of `~/.config/pipecat-context-hub/config.toml`
(or the file `PIPECAT_HUB_CONFIG_FILE` points at, which `repos add|remove|list`
all honour), preserving comments (including those on and between array entries), other keys
and CRLF line endings; a removed entry's own trailing comment goes with it, and
a comma-separated string value is rewritten as an array. It works offline; run
`pipecat-context-hub refresh` afterwards to index (or `refresh --prune` to drop
data after a remove). Under a shadowing layer (rule 3, with `--config-only`) the
reminder says the change is not in effect there, and warns against
`refresh --prune` with that layer in force: it would delete the indexed data of
every repo `config.toml` lists that the layer hides.

```bash
pipecat-context-hub repos list                       # effective repos, tagged default / catalog / unlisted
pipecat-context-hub repos list --groups              # ...plus the catalog group names for --group
pipecat-context-hub repos add pipecat-ai/tail        # a catalog repo
pipecat-context-hub repos add --group nvidia         # every parseable, non-tainted repo of a catalog group (remove also takes parseable = false)
pipecat-context-hub repos add owner/repo --unlisted  # a well-formed repo that is not in the catalog
pipecat-context-hub repos remove pipecat-ai/tail     # also --group NAME, --unlisted
```

Rules, applied in this order to a positional slug (the first that applies decides; exit code 1 on refusal):

1. A default repo, or one in `PIPECAT_HUB_TAINTED_REPOS`, is refused.
2. A malformed slug is refused (`owner/repo`, each part starting with a letter or digit, then letters, digits, `.`, `_`, `-`: the grammar `refresh` clones); a slug outside the catalog needs `--unlisted`; a catalog slug with `--unlisted` is refused (the catalog spelling is used).
3. If `PIPECAT_HUB_EXTRA_REPOS` is set by a real environment variable or the cwd `.env`, that layer outranks `config.toml`, so the change would have no effect and is refused, naming the layer. `--config-only` edits `config.toml` anyway (it is then in the file but not in the effective list, and `repos list` names the shadowing layer).
4. Adding a slug already in `config.toml`, or removing one that is not, exits 0 (`Already in config.toml` / `Not in config.toml`). Slugs compare case-insensitively.
5. Otherwise the file is written atomically (`Added <slug>` / `Removed <slug>`).

A repo added with `--unlisted` is not vetted by the catalog: once refreshed, its text reaches your coding agent verbatim in tool responses, so `add --unlisted` prints a stderr note naming the owner. Add only repos whose owner you trust.

`--group` (mutually exclusive with a slug and `--unlisted`): `add` skips tainted and `parseable = false` members and reports them (the corpus hint's `add_command` relies on that), `remove` skips only tainted ones, so a `parseable = false` repo added by slug can be removed by group; a positional `add` of a `parseable = false` repo still adds it but prints a stderr warning that it can never produce `search_api` results. Rules 3 to 5 apply to the members left (a group with nothing left to act on does not read `config.toml`). Its output is one line per member: `Added <slug>` or `Already in config.toml: <slug>` (`add`), `Removed <slug>` (`remove`, members not in the file are not listed), then `Nothing to add` / `Nothing to remove` when no member changed (with the shadowing layer named if one overrides the key), then `Skipped (tainted): <slug>` / `Skipped (parseable = false): <slug>` for each skipped member. It exits 0 whenever nothing is refused, including a group whose every member is skipped. An unknown group lists the valid ones. If the catalog fails to load, `add`/`remove` refuse and change nothing; `repos list` still works and tags every non-default repo `unlisted`. An untrusted, invalid or non-array `config.toml` makes `add`/`remove` exit 1 with the file untouched, and so does a filesystem error while writing it; `repos list` prints the effective list, names the ignored file and exits 0. `add` never creates a new `config.toml` the loader would then ignore or never open (for example through a symlink planted by another account, in a world-writable directory, through a `..` after a missing component, also inside a symlink's target, or through a dangling symlink whose target ends in `/`), and it re-checks where the path lands just before the atomic rename, refusing with the file untouched if a symlink moved in between. `repos list` also prints the cwd whose `.env` was consulted, since a `serve` launched from another directory reads a different one. No configured string reaches the terminal raw: all `repos` and `refresh` output, refusals (click's own error messages included), log lines (load-time warnings and tracebacks included) and an uncaught traceback escape any non-printable character (a terminal escape sequence, a line separator, a bidi control) other than the message's own newlines and tabs, on stdout and stderr alike, and a configured entry or a `config.toml` / `.env` / data-dir path that holds one is also flagged as its `repr()` tagged `[invalid]` where it is named. The query commands' JSON on stdout stays valid JSON with the same value: a non-printable character in it is written as a JSON `\uXXXX` escape.

## Private repos

`refresh` clones with the GitHub account in its environment, using whatever credentials git is configured with (usually its credential helper or `GIT_ASKPASS`; with the `gh` CLI, run `gh auth login` and `gh auth setup-git`), so a private repo is indexed only if that account can read it. When a refresh cannot fetch a repo, it keeps that repo's already indexed records (except with `refresh --reset-index`, which builds the index from nothing), so losing access does not remove them: they stay searchable until a later refresh fetches the repo, or you remove it from your config and run `refresh --prune`. GitHub reports a private repo you cannot see exactly like one that does not exist (`Repository not found`). When a failed clone or fetch looks like GitHub refusing access, the error adds a hint naming both causes. Only git's own error output counts, read without the local clone directory it repeats. The hint fires when git reports the repo not found (`Repository not found`, or `repository '<url>' not found`), `Authentication failed`, `could not read Username` or `Password` (no credential helper supplied one), `terminal prompts disabled`, ssh's `Permission denied (publickey)` (or any method list containing `publickey`), `Too many authentication failures`, GitHub's SSH key audit (`We're doing an SSH key audit`), `Permission to <repo> denied to <user>`, an org's SAML SSO refusal, or `returned error: 401`, `returned error: 403` or `returned error: 404`. An invalid configured slug never gets the hint. A network failure or a local disk error gets none either, except in the rare case where a file name or path in git's own message contains one of these phrases (accepted; see `AGENTS.md`). To fix it, check that the account git actually used can open the repo in a browser. `gh auth status` names `gh`'s account, which may not be the one git used: git sends whatever credentials it is configured with. If your git config rewrites the HTTPS URL to SSH (an `insteadOf` rule), check the SSH key instead. Ask git for the URL it used, with the rewrite applied. A first clone uses `https://github.com/<owner>/<repo>.git` and leaves no checkout when it fails: `git ls-remote --get-url https://github.com/<owner>/<repo>.git` shows what that URL becomes. A refresh of an existing clone fetches that clone's own `origin`, which the clone's config can also rewrite: `git -C <clone dir> remote get-url origin` shows it (the clone is under `repos/` in the hub's data directory). Then test with the same user, host and port that URL names: `ssh -T -p <port> <user>@<host>` (leave out `-p` if it names no port). The host is not always `github.com`: a host alias with its own key, or GitHub Enterprise. The test uses the `~/.ssh/config` entry for that host; if git sets its own ssh command (`core.sshCommand` or `GIT_SSH_COMMAND`), git may have used a different key. If the repo is public, check the spelling of the slug. The hub never takes a token itself: git supplies whatever credentials it is configured with. With `gh` as git's credential helper, that is the token `gh` itself uses: `GH_TOKEN` (or `GITHUB_TOKEN`) if set, otherwise the one `gh auth login` stored. For a token, prefer a fine-grained token with read-only *Contents* access to just that repo; the hub only reads. A classic token's `repo` scope also works, but it grants the account's full access to every private repo it can reach, including write where the account has write. An org can block classic tokens; GitHub then returns 403 even when the account can open the repo in a browser. Authorise the token for the org if the org uses SSO. A fine-grained token may not see an org repo where you are only an outside collaborator. Indexed private-repo content reaches your coding agent like any other repo's. This is about the hub's own clone; Pipecat Cloud's GitHub integration (`pipecat cloud github connect`) is a separate GitHub App with its own repository access.

## Repo catalog

Curated public repos you can add beyond the defaults, via `PIPECAT_HUB_EXTRA_REPOS`. This section is generated from `src/pipecat_context_hub/data/repo_catalog.toml` (run `just catalog-regen`); a test fails if it drifts from the catalog or from `.env.example`.

Two maintainer recipes keep it current, both network-only and never run in PR CI: `just catalog-health` flags private, missing, archived or renamed entries (the weekly `catalog-health.yml` workflow runs it and files an issue), and `just catalog-curate` prints a report-only review of per-repo stats and code-search vendor candidates (public repositories only: hits in private repositories are counted, never named). `catalog-curate` needs a GitHub token (`GITHUB_TOKEN`, else `gh auth token`); neither edits the catalog. Exit codes are listed in `AGENTS.md`.

A renamed entry is always reported as `renamed`, but its new name only sometimes: GitHub answers with a redirect to `/repositories/{id}`, and the check follows it with one more lookup. When that lookup fails (rate limit, network error, an unexpected answer) or finds a private repository, the entry is still `renamed` but has no new name; find it on GitHub. The second lookup has been checked by hand against one real renamed repo (`joyent/node`), not yet on a weekly run against a catalog entry.

<!-- BEGIN GENERATED: repo catalog (edit data/repo_catalog.toml, run `just catalog-regen`) -->
Last audited 2026-10-16. Public repos only. A repo marked *no source chunks* clones but yields nothing to search (Swift/Kotlin/C++ are not parsed).

| Group | Kind | Description | Repos |
|-------|------|-------------|-------|
| `client-sdks` | topic | Client SDKs and transports for web, mobile and native | `pipecat-ai/pipecat-client-ios` *(no source chunks)*<br>`pipecat-ai/pipecat-client-ios-daily` *(no source chunks)*<br>`pipecat-ai/pipecat-client-ios-small-webrtc` *(no source chunks)*<br>`pipecat-ai/pipecat-client-android` *(no source chunks)*<br>`pipecat-ai/pipecat-client-android-transports` *(no source chunks)*<br>`pipecat-ai/pipecat-client-cxx` *(no source chunks)*<br>`pipecat-ai/pipecat-esp32` *(no source chunks)*<br>`pipecat-ai/pipecat-client-ios-gemini-live-websocket-demo` *(no source chunks)*<br>`pipecat-ai/pipecat-client-ios-openai-realtime-webrtc-demo` *(no source chunks)* |
| `voice-ui-kit` | topic | Legacy Voice UI Kit (npm package, superseded by the default pipecat-ai/pipecat-ui) | `pipecat-ai/voice-ui-kit` |
| `flows` | topic | Conversation flows and structured dialogues | `pipecat-ai/pipecat-flows-editor` |
| `dev-tools` | topic | Cloud, CLI and developer tools | `pipecat-ai/tail`<br>`pipecat-ai/whisker`<br>`pipecat-ai/skills` |
| `audio-and-benchmarks` | topic | Audio, turn detection and benchmarks | `pipecat-ai/smart-turn`<br>`pipecat-ai/stt-benchmark`<br>`pipecat-ai/gb-benchmarks` |
| `example-apps` | topic | Example apps and demos | `pipecat-ai/peekaboo`<br>`pipecat-ai/pipecat-mcp-server`<br>`pipecat-ai/pipecat-music-player`<br>`pipecat-ai/yc-voice-agents-hackathon`<br>`pipecat-ai/pipecat-deepgram-webinar-demo` |
| `gradient-bang` | topic | Gradient Bang ecosystem | `pipecat-ai/gradient-bang`<br>`pipecat-ai/gb-context-viewer` |
| `nvidia` | vendor | NVIDIA Nemotron speech and voice agents | `NVIDIA-AI-Blueprints/nemotron-voice-agent`<br>`pipecat-ai/nemotron-january-2026`<br>`pipecat-ai/nemo3-battleships` |
| `google` | vendor | Google Gemini Live | `pipecat-ai/gemini-live-web-starter`<br>`askjohngeorge/askjg-demo-gemini-pcc`<br>`daily-co/pcc-gemini-screen-voice-ui-kit` |
| `aws` | vendor | AWS Bedrock, SageMaker and Nova Sonic | `aws-samples/build-intelligent-ai-voice-agents-with-pipecat-and-amazon-bedrock`<br>`pipecat-ai/aws-workshops`<br>`pipecat-ai/aws-deepgram-workshop`<br>`deepgram/rxconnect-deepgram-pipecat-sagemaker-demo`<br>`chadbailey59/aws-telephony-bot`<br>`aws-solutions-library-samples/guidance-for-voice-agents-on-aws`<br>`aws-samples/sample-voice-agent-on-aws` |
| `tavus` | vendor | Tavus avatars | `aws-samples/sample-voice-ai-tavus-avatar-demo` |
| `murf` | vendor | Murf text-to-speech | `murf-ai/pipecat-murf-tts` |
| `supermemory` | vendor | Supermemory long-term memory | `supermemoryai/pipecat-memory` |
| `lip-sync-characters` | topic | Visemes and multi-character pipelines (personal projects, may be rewritten or archived without notice) | `jptaylor/pipecat-visemes`<br>`jptaylor/pipecat-one-pipeline-two-characters` |
| `community-projects` | topic | Community voice-bot projects (personal projects, may be rewritten or archived without notice) | `chadbailey59/caracal`<br>`chadbailey59/agent-voice-bot`<br>`finchvox/finchvox`<br>`aaronsu11/Dum-E` |
<!-- END GENERATED: repo catalog -->
