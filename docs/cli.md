# Command-Line Guide

Every MCP tool is also a one-shot CLI command. Queries use the same handlers as
MCP, print JSON to stdout and send logs and warnings to stderr.

## Query commands

| MCP tool | CLI command |
|---|---|
| `search_docs` | `search-docs` |
| `get_doc` | `get-doc` |
| `search_examples` | `search-examples` |
| `get_example` | `get-example` |
| `search_api` | `search-api` |
| `get_code_snippet` | `get-code-snippet` |
| `check_deprecation` | `check-deprecation` |
| `get_hub_status` | `status` |

```bash
uvx pipecat-ai-context-hub status
uvx pipecat-ai-context-hub search-api "DailyTransport" --limit 3
uvx pipecat-ai-context-hub search-docs "TTS + STT"
uvx pipecat-ai-context-hub get-doc --path /api-reference/server/frames/system-frames.md
uvx pipecat-ai-context-hub check-deprecation PipelineTask --at-version 2.0.0
```

Use `<command> --help` for its options. See [MCP tools](tools.md) for filters,
multi-concept queries and response fields, and [version-aware queries](version-aware-queries.md)
for compatibility scoring. `status` and `check-deprecation` do not load models;
semantic queries do.

`refresh` reads Pipecat's machine-readable `scripts/deprecations/deprecations.json`
(and, when present, `scripts/deprecations/removals.json`) from the indexed
framework checkout. Deprecation checks do not require GitHub CLI authentication.

`check-deprecation` bare-name rule: A name that matches no registry symbol exactly but names deprecated members returns no verdict and lists them; query one of the listed symbols.
Example: `check-deprecation trigger_user_turn_stopped` prints `deprecated: false`, `status: null`, a `note` and one entry in `candidates` (`BaseUserTurnStopStrategy.trigger_user_turn_stopped`, replacement `report_user_turn_stopped`). `status: null` with `candidates` is that hint; `status: null` with only a `note` means the deprecation map could not be loaded. Every response carries `candidates` and `candidates_total` (`null` when absent); at most 10 candidates are listed and `candidates_total` is the full count. An exact bare key such as `InputParams` keeps its verdict (`deprecated: true`) and attaches the other same-named members as candidates. A dotted name that matches neither an exact key nor under one (a lower-case owner such as `foo.bar`, or a name with more than 10 owners such as `model`) stays `current`, as does a dotted miss (not under a registry key, which keeps its verdict) with any segment that is not a plain identifier (an empty segment from a leading, trailing or doubled dot, surrounding whitespace, `()`, a hyphen, a Python keyword) and an empty name. Only a class-like owner (uppercase initial, optionally after leading underscores) whose member name has 1 to 10 owners is hinted. A dotted hint's `note` names the other owner(s) and says the queried symbol is deprecated only if its class inherits the member.

## Serving over HTTP

`serve` (alias `start`) speaks MCP over stdio unless you ask for HTTP, where one
process serves many clients:

```bash
pipecat-context-hub serve --transport http    # http://127.0.0.1:8000/mcp
```

The endpoint has no authentication and no TLS: anyone who can reach it can use
every tool. See the [threat model](security/threat-model.md).

| Option | Default | Meaning |
|---|---|---|
| `--transport stdio\|http` | `stdio` | How clients connect |
| `--host HOST` | `127.0.0.1` | Address to listen on |
| `--port PORT` | `8000` | Port to listen on |
| `--allowed-host HOST[:PORT]` | none | `Host` header to accept; repeatable |

The last three apply to HTTP only: giving one without `--transport http` exits 1.

`localhost`, `127.0.0.0/8` and `::1` are loopback addresses. Any other `--host`,
including `0.0.0.0` and `::`, needs at least one `--allowed-host`, or `serve`
exits 1; it also logs a warning that there is no authentication. The rule follows
the addresses the name resolves to, so a `localhost` that the machine maps to a
network address is treated like any other network address.

`Host` and `Origin` headers are always checked, against DNS rebinding. This does
not limit who can connect, because a client outside a browser can send any
header.

- On a loopback address, `127.0.0.1`, `localhost`, `[::1]` and the bound address
  are accepted with or without a port. `--allowed-host` adds to them.
- On any other address, only the `--allowed-host` values are accepted.
- `--allowed-host HOST` accepts that host with any port. `HOST:PORT` accepts that
  port only; with `:443` or `:80` it also accepts the host without a port.
  In the option and in the request's headers, upper and lower case are the same,
  `:08000` means `:8000`, and an IPv6 address can be written in any form.
- An IPv6 address needs brackets. A scheme, a path, `*` or an empty value exits 1.
- An unlisted `Host` gets 421 and an unlisted `Origin` gets 403. So does one that
  is not a valid host or origin, such as `localhost:abc`. A request with
  no `Origin`, or an empty one, is accepted. A repeated `Origin` gets 403 and a
  repeated `Host` gets 400. These two faults, and values that are not valid, are
  answered before an unlisted value is.

The server keeps no sessions and serves both MCP 2026-07-28 and older,
handshake-based clients. A request is a POST answered with JSON. GET gets 405
from a 2026-07-28 client and an idle event stream from an older one. A request
body over 4 MiB gets 413. A connection gets 400 and is closed once it has sent
more than 64 KiB of headers that have not ended; somewhat longer headers can still
pass when their end arrives in the read that crosses that limit. A connection that
sends more than 64 KiB after a request, while the request is being answered, is
closed without the answer. After a request with `Connection: close`, anything that
arrives later closes the connection, with a 400 if the answer has not started.

If a 2026-07-28 client disconnects before its answer, the call is cancelled, as
that protocol asks: a call still waiting for a slot never starts, and a running
one keeps its slot until its current work ends. For an older client a disconnect
cancels nothing.

The four search tools (`search_docs`, `search_examples`, `search_api`,
`get_code_snippet`) and `get_example`, which reads a whole file, share a limited
number of slots. A call that finds none free waits, then returns a tool error asking the agent to retry. While a
`refresh` runs, every new tool call returns the refresh retry message, unless the index is
in Postgres: then calls are answered from the index in use. With the default storage, a call that is
still reading the index when a `refresh` starts also asks to retry, so that no
answer mixes the old index with the new one. A search that has finished reading
returns its results, all from the old index. (The server cannot notice a `refresh`
that warned it is `continuing without a lock`.) The limit and the waits are [settings](configuration.md).

SIGTERM or Ctrl-C stops new connections, turns away calls still waiting for a
slot, lets running calls finish, closes the index and exits 0. All of this fits in
the shutdown wait, counted from the signal: when it runs out, the process exits 0
at most about a second later, whatever it is doing, even still loading models, and
leaves the index open if it could not close it. A second signal more than a second
after the first exits at once; one that comes sooner is ignored, because launchers
such as `uv run` can deliver one stop request twice. Before the port is bound, while a
`--host` name is looked up, there is nothing to close: SIGTERM ends the process at
once, Ctrl-C ends it when the lookup returns, and the exit status is not 0.

`serve` exits 1 if it cannot listen on the address or the HTTP server fails, and
2 if the index is missing or unusable. Unlike the stdio server, it does not watch
a parent process or stop when idle: it runs until you stop it.

### Connecting a client

Point the client at the URL:

```bash
claude mcp add --transport http -s user pipecat-context-hub http://127.0.0.1:8000/mcp
codex mcp add pipecat-context-hub --url http://127.0.0.1:8000/mcp
```

If Claude Code already has a `pipecat-context-hub` entry, remove it first
(`claude mcp remove pipecat-context-hub -s <scope>`).

`pipecat-context-hub install` registers stdio only, and it **replaces** an entry
named `pipecat-context-hub` that is not stdio. Do not run it for a client you
have connected over HTTP, unless you want to switch that client back.

## Audit commands (session feedback)

`audit` reviews how coding agents used Context Hub in real sessions. It reads local transcripts
(Claude Code, Codex, pi; other formats are only text-scanned), works offline, and **sends nothing
unless you run `gist --yes`**.

```bash
pipecat-context-hub audit extract -i ~/.claude/projects/<project> --out ./hub-audit --since 2026-11-18   # --anonymize: participant-N labels
# read ./hub-audit/share/report.md (what would be shared), then choose one:
pipecat-context-hub audit gist ./hub-audit --yes      # secret gist: unlisted, NOT private (refuses a bundle with nothing to share unless --allow-empty)
#   ...or send ./hub-audit/share.tar.gz yourself (email, chat), or:
pipecat-context-hub audit discard ./hub-audit --yes   # deletes only files `extract` wrote
pipecat-context-hub audit repack ./hub-audit          # after editing share/ by hand: re-validates rows, re-counts, regenerates report.md, re-checks for leaks
pipecat-context-hub audit ingest a.tar.gz b.tar.gz --out ./merged   # organizers
```

Participant labels: with one sub-directory per person under an input (`collected/<person>/...`),
each sub-directory is a participant, and a file directly under the input (a flat root) gets the
input's own name. Two layouts are one participant: a Claude Code project's
`<session-id>/subagents/` files (labelled with the input's name), and Codex's `YYYY/MM/DD/` date
directories, whether `-i` is `~/.codex/sessions` or a year, month or day under it (labelled with
the name of the input's first ancestor that is not a date component, `sessions`).

The `share/` bundle carries tool names, queries, result shapes (hit counts, confidence), flags and
latency, with opaque ids; transcript text, shell commands and paths are dropped or replaced. A shell
call is shared only as the hub command it ran, rebuilt from its parsed argv and re-quoted (inert data:
organizers rebuild a call from it by hand and never execute it); a line using a construct the parser
does not model (`$'...'`, `${...}`, `$((...))`, a pipe or here-string into a shell, ...) is still
counted but shares no command text. A Codex JS batch call counts only in code (not in a string,
comment or regex; a comment holding a line break is a line break) and shares only its literal
arguments, and only when it surely runs: at the top level of the batch, outside parentheses,
brackets and braces, not in a control construct's body (`if`, a loop, `switch`, `try`, a function,
`?`, `&&`, `||`, `??`), not in a labelled statement, and not after an earlier top-level `throw`,
`return`, `break`, `continue` or `process.exit`; the elements of `Promise.all([...])` /
`Promise.allSettled([...])` count. A field whose name contains a credential word (`api_key`,
`password1`, `OPENAI_API_KEY_2`...) is replaced whole, and so is the `value` of a name/value pair
(`{"name": "API_KEY", "value": ...}`, a Kubernetes `env` entry), and a labelled value in free text
(`password: ...`, `API key = ...`, `--api-key ...`, `Authorization: Basic ...`, URL userinfo, an
escaped `\"token\": \"...\"`); a quoted value goes whole, an unquoted value with no space goes
whole whatever punctuation it holds (`&` ends it only in a URL query, `,` `;` `)` `]` `}` only
inside brackets opened before the label), and there is no minimum length. Plural labels count
(`API_TOKENS`, `SSH_KEYS`); `max_tokens`, `token_count`, `password_hint`, `password_file` do not. A
placeholder is kept only in a fixed shape (`$TOKEN`, `${API_KEY}`, `<token>`, `YOUR_API_KEY`,
`...`, `xxx`) that holds no token shape, so `${AKIA...}` is redacted; a `YOUR_` / `your-`
placeholder's words must name a credential (`your-api-key` is kept, `your-dog-rex` is a value). A
number of 32+ digits is replaced too.

The label grammar, one form per row of `egress.LABEL_FORMS` (the tests are generated from it): a
separator (`password: v`, `password = v`, `password => v`, `api_key → v`, `password⇒v`); a two-word
label (`API key: v`); a quoted value, single, double, triple or escaped (`"password": "v"`,
`password = """v"""`, `\"token\": \"v\"`); a credential flag (`--api-key v`, `--password=v`,
`--token "v"`); a markdown label (`**password**: v`, `` `password`: v ``, `[password]: v`);
subscript or attribute assignment (`os.environ["DAILY_API_KEY"] = "v"`, `config.password = v`);
unicode spellings (curly quotes, NBSP, zero-width characters, which are dropped before label
detection, and fullwidth `：` `＝`, read as `:` `=`); a value on the next line (`password:` then an
indented `v`, or a YAML `|` / `>` block: every following line indented deeper than the label's line
goes too, up to a dedent); a URL query (`?a=b&password=v`, the value running to the next `&`); an
`Authorization` scheme (`Basic v`, `Bearer v`, any run of blanks after the scheme word); a `Cookie`
/ `Set-Cookie` header (the whole value, blank runs included); netrc (`machine h login bob password
v`); a user flag (`curl -u alice:v`, `--user alice:v`); a glued MySQL password (`mysql -pv`); URL
userinfo (`postgres://admin:v@db`: the whole `scheme://user:password@` span, up to the last `@`
before a blank or quote, is replaced by `<redacted>`, so the scheme and user are not kept); a
name/value pair (`{"name": "API_KEY", "value": "v"}`, `- name: API_KEY` then `value: v`, `<add
key="ApiKey" value="v"/>`); an XML element (`<password>v</password>`); SQL (`IDENTIFIED BY 'v'`,
`IDENTIFIED BY v`, `PASSWORD 'v'`); prose `password is v`; `set password v`, `export PGPASSWORD v`,
`setenv TOKEN v`; and `sshpass -p v`. A segment counts as a credential label when it names one
(`secret`, `token`, `apikey`, `password`, `passwd`, `pwd`, `credential`, `cookie`, ... and the whole
words `pass`, `pw`, `auth`, so `SMTP_PASS` and `DB_AUTH` count), also run together with other
words (`tokenizerkey`); a whole non-credential word (`tokenizer`, `secretary`, `bypass`, `author`)
does not.

The cost is over-redaction, accepted on purpose: `password reset` alone on a line reads as netrc,
a 1-5 digit URL password followed by `/` reads as a port and is kept, `auth: yes` and `pass: 3` are
replaced, a cookie header loses its pair names too, an `Authorization` or cookie value runs past two
blanks to the end of its line, `token is invalid` loses `invalid`, `set token mode` loses `mode`,
every deeper-indented line under a label with an empty value goes, and a `{"key": ..., "value":
...}` object loses both values (`key` alone is a credential label).

**Limit.** Redaction is best-effort over free text: forms outside the grammar above are not
detected (an unlabelled secret, a label in another language, a value split across fields, a
credential passed to a call (`set_password("v")`), prose without `is` (`the token v`), Terraform's
`variable "password" { default = "v" }`, `IDENTIFIED WITH plugin BY 'v'`, an HTML-escaped tag), and
a `\uXXXX`-escaped JSON string nested inside another string is not decoded. Queries are your own
words, so read `report.md` before sharing.

Before anything is kept or posted, `extract`, `repack` and `gist` run a leak check over the
finished files: JSON is checked decoded (every string, key and repeated key, so a `\u0073k-...`
escape cannot hide a token), and a hit refuses the whole bundle, naming the file and rule but never
the matched text; `report.md` is checked one table cell (or other line) at a time, so no match joins
two rendered values, and `SCHEMA.md` is checked whole (`report.md` joins call/count pairs with ` ↦ `,
because `→` is a label separator). "Nothing to share" means no call rows, no session that used Context Hub and no
session that did Pipecat work without it; `gist` refuses such a bundle unless `--allow-empty`, and
leaves out a `calls.jsonl` or `sessions.jsonl` with no rows (a file holding only whitespace counts
as empty; a gist cannot hold an empty file). `gist`, `repack` and `ingest` read a share/ directory
the same way (no symlinked directory or file, size limits) and `extract`, `repack`, `gist` and
`ingest` validate a bundle with the same rules, including the shape of `manifest.json`'s `analysis`
and each call's `latency_s` and `input`, so a bundle `repack` accepts is one `ingest` accepts; after
a hand edit, run `repack` before `gist` (`gist` refuses a `report.md` the rows no longer render).
`extract` refuses an `--out` that is, contains or sits inside an input directory, or that holds
files it did not write. A refused `extract` or `repack` writes nothing: no file is
kept or rewritten until the whole bundle has passed, and no output is ever written through a
symlink. `gist` posts the bytes it checked, and refuses a `gh` found in the current directory or
reached through a relative `PATH` entry (`node_modules/.bin`).

`ingest` treats bundles as untrusted: tarballs are read in memory as a stream with fixed limits
(archive size, member count, member size, total bytes), only the five known filenames are accepted
once each, and rows are validated. Merged rows are namespaced by their source bundle, so one bundle
cannot shadow another's; the same bundle given twice merges once, and two bundles carrying the same
ref or session are both kept and reported in `ingest.json`. The `context-hub-session-audit` skill
(`.claude/skills/`) adds the organizer's judgment rubric.

## Versioned builds

For operators of a shared hub. They need an index in Postgres (`PIPECAT_HUB_DATABASE_URL`).
`refresh` keeps one index that follows its sources. `builds create` makes one index for each
Pipecat version, all in the same database, and a build never changes once it is published.

```bash
pipecat-context-hub builds create --version 1.19     # or head
pipecat-context-hub builds show                      # the versions and their state
pipecat-context-hub builds fetch-models              # on each machine that only serves
PIPECAT_HUB_INDEX_VERSION=1.19 pipecat-context-hub serve   # answer from that version
```

- **What is in a build.** The docs and a fixed list of public repos
  (`data/hosted_sources.toml`), each at one commit. Your own settings, such as
  `PIPECAT_HUB_EXTRA_REPOS`, add nothing to it. A release gets the published docs, and `head` the
  docs for unreleased code.
- **A version that a newer release has ended is frozen.** If it has no build yet, its sources are
  taken as they were when the first later version came out. If it has one, that one stays. For
  versions that ended before 2026-12-23, add `--docs-commit SHA`, because the history of the docs does not
  show what was live then.
  A frozen version is never looked up in today's sources. If it has to be looked up, for a first
  build or with `--as-of` or `--docs-commit`, GitHub must still list the release that froze it, or
  the command refuses. `--lock` still works then.
- **A machine that only serves versions needs the models.** `serve` and the queries download
  nothing, and `refresh` refuses to run where `PIPECAT_HUB_INDEX_VERSION` names a version.
  `builds fetch-models` downloads the two models if they are missing. It needs no database.
  `install` does the same there, instead of a `refresh`.
- **A build that fails is not published**, and the one that was live stays live. Any file that
  cannot be read fails it, and so does a check: a repo without records (unless
  `data/hosted_sources.toml` marks it `may_be_empty`), a search that finds nothing, or less than
  80% of the records from before (`--accept-shrink` allows that).
- **Each build has a lock**, which lists its commits. `builds show 1.19 --lock` prints it, and
  `builds create --lock FILE` makes the same index again. Every lock, a stored one too, may name
  only the sources in that fixed list, and the commit of Pipecat has to be the one of its release tag. A commit of
  another repo that is on no branch or tag gives a warning, because it can come from a fork.
  `--report` shows the results of the checks, and `--json` the list of versions for publishing.
- **`--as-of TIME`** builds what the version was at that time, such as `2026-12-18T04:05Z` (UTC
  unless it names another zone). Releases, tags and commits made later are ignored.
- **`--force`** builds again even if nothing has changed, for example after an upgrade of the hub.
- **`--dry-run`** prints the lock and stops. It fetches the sources, but writes nothing to the
  database.
- **A source that you exclude stops the build.** If `PIPECAT_HUB_TAINTED_REPOS` or
  `PIPECAT_HUB_TAINTED_REFS` names the docs, a repo or a commit of it, the command says which and
  builds nothing. Here the case of a repo's name does not matter.
- **A build in the format of another hub version is made again** by the next `builds create`, also
  if its commits are the same. `builds show` says when this hub cannot read one.
  `--json` marks it with `"unreadable": true`, also if only its lock or report is unreadable.
- **An old version is not stale.** A frozen one never says that it is out of date. An active one
  does when nobody has compared it with its sources in 7 days (`PIPECAT_HUB_STALE_AFTER_DAYS`).
  A plain `builds create --version` does that. A run with `--lock`, `--as-of` or `--docs-commit`
  does not, so a version that was only built that way counts from when its build went live.
  `status` shows both in `index_version` and `index_version_checked_at`.
- **Nothing is scheduled yet.** A version freezes when `builds create` is run for it after the
  next release, also if that run then fails or finds a build
  of another machine running. A run that is refused because of one in the same data directory freezes nothing.
- **Exit codes:** 0 published or up to date, 1 a lock that may not be built or a failed build, 2
  the database cannot be used, 75 another build or `refresh` is running. If the connection is lost
  while a build is published, the code is 2 too, and the build may be live: look with `builds show`
  before you run it again. As everywhere in this CLI, a command line that is wrong also gives 2,
  for example `--version 1.19.0`; its message starts with `Usage:`.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Invalid input |
| `2` | Index missing, empty, unreadable or incompatible |
| `75` | A refresh is rewriting the index; retry in 60–120 seconds (not with the index in Postgres, which stays readable) |

These are query exit codes. See [troubleshooting](troubleshooting.md) for refresh
failures, index recovery and lock contention.

## Inside the Pipecat CLI

Installing this package alongside `pipecat-ai[cli]` mounts it as `pipecat context-hub`,
with `pipecat ch` as a shorter alias (hidden from `pipecat --help`, but equivalent).
Discovery is dynamic, so this works with a Pipecat CLI that is already
installed — no upgrade needed on that side.

```bash
pipecat context-hub --help                          # same Context Hub commands
pipecat context-hub refresh
pipecat context-hub check-deprecation PipelineTask
```

`pipecat context-hub <command>` and `pipecat-context-hub <command>` are equivalent —
same parsing, same JSON, same exit codes. Point MCP clients at this package
directly rather than at `pipecat context-hub serve`, though, so starting the server does
not load the Pipecat CLI first. `pipecat context-hub install` works out the right command
for your setup — note that a `--with` co-install exposes only the Pipecat CLI's
own scripts, so `pipecat-context-hub` is importable but not on `PATH`.
