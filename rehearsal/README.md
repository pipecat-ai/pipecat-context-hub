# Rehearse several hubs on one machine

HAProxy plays the load balancer in front of several hubs that share one Postgres
database, without Docker. Use it to test routing, health checks and losing a hub.
macOS or Linux.

```
                             ┌─ /latest/mcp ─┬► hub :8121 ─┐
                             │               └► hub :8122 ─┤
MCP client ─► HAProxy :8080 ─┼─ /head/mcp ───► hub :8120 ──┼─► Postgres
                             ├─ /1.19/mcp ───► hub :8119 ──┤
                             └─ /1.18/mcp ───► hub :8118 ──┘   (1.18 is frozen)
```

Each hub answers for one version and needs up to 1 GB of memory.

## Prepare

Install HAProxy and Postgres 18 with pgvector. On macOS:

```bash
brew install haproxy postgresql@18 pgvector
PG=$(brew --prefix postgresql@18)/bin
export LC_ALL=en_US.UTF-8
```

Postgres doesn't start on macOS without a locale, hence `LC_ALL`.

On Debian or Ubuntu, run these two lines instead. If your release doesn't have the packages,
add the [PostgreSQL repository](https://www.postgresql.org/download/linux/) first. On another
Linux, install the same three things, and set `PG` to the directory that holds `initdb`.

```bash
sudo apt install haproxy postgresql-18 postgresql-18-pgvector
PG=/usr/lib/postgresql/18/bin
```

The rest is the same on both, but we have run it on macOS only. In the same terminal, make a
database of its own for this:

```bash
W=~/.pipecat-context-hub-rehearsal && mkdir -p $W
[ -s $W/password ] || (umask 077 && openssl rand -hex 24 > $W/password)
$PG/initdb -D $W/pg -U hub --auth=scram-sha-256 --pwfile=$W/password
$PG/pg_ctl -D $W/pg -l $W/pg.log -o "-p 5418 -c listen_addresses=127.0.0.1 -c unix_socket_directories=" start
PGPASSWORD=$(cat $W/password) $PG/createdb -h 127.0.0.1 -p 5418 -U hub hub
```

The password matters: `hub` is the superuser of this Postgres, and a superuser can run
commands as you. Only you can read the password file.

You can run this block again: it keeps the password and the data, and prints an error for
what exists already. To start over, run
`$PG/pg_ctl -D $W/pg stop`, then delete `$W/pg`, then run the block.

Then build the versions, one after the other. Each takes 10 to 20 minutes. The docs commit
is the one that 1.18 was released with.

```bash
export PIPECAT_HUB_DATABASE_URL="postgresql://hub:$(cat ~/.pipecat-context-hub-rehearsal/password)@127.0.0.1:5418/hub"
export PIPECAT_HUB_DATA_DIR=$W/clones
uv sync --extra postgres
uv run --extra postgres pipecat-context-hub builds create --version 1.19
uv run --extra postgres pipecat-context-hub builds create --version 1.18 --docs-commit 238861c6356aa26f90afc36f733edf6a191278a9
uv run --extra postgres pipecat-context-hub builds create --version head
```

There is no build for `latest`: it is the newest release that has one, here 1.19.

## Run it

Start the setup. Ctrl-C stops everything except Postgres.

```bash
uv run --extra postgres rehearsal/rehearse.py up
```

Then use it from a second terminal. `check` needs `PIPECAT_HUB_DATABASE_URL` too, so run
that `export` line there first.

```bash
uv run --extra postgres rehearsal/rehearse.py check
claude mcp add --transport http hub-rehearsal http://127.0.0.1:8080/latest/mcp
```

`up` uses `PIPECAT_HUB_DATABASE_URL` and ignores your other `PIPECAT_HUB_*` settings, the
data dir too. It restarts a hub 5 seconds after it exits, and doesn't start if one of its
ports is in use. Closing its terminal stops everything, as Ctrl-C and Ctrl-\ do. Only
`kill -9` leaves the hubs running. The next `up` then refuses to start, and shows a command
that lists them.

HAProxy logs to the terminal of `up`. The logs of the hubs are in `rehearsal/.run/`. To put
them elsewhere, give the same `--run-dir DIR` to both commands, because `check` asks `up`
through this directory to stop a hub. The directory must be yours, and nobody else may be
able to write to it. `up` makes it if it doesn't exist.

`check` compares each hub and each address with the version list in the database, then stops
one of the two `/latest` hubs under load: first as described below, then by force. Don't run
it while someone uses the setup.

HAProxy's view of each hub is at <http://127.0.0.1:8404/>, and its Prometheus metrics at
`/metrics` there.

## Stopping a hub

**Take a hub out of the load balancer before stopping it.** A hub that only gets SIGTERM
exits within 8 seconds (`PIPECAT_HUB_SHUTDOWN_WAIT_SECS`), and a search that needs longer is
cut off. The proxy can also still send it a search on an open connection while it closes, and
that search fails. When `check` asks for a planned stop, `up` shows the order that loses
none: drain, wait for its searches to end, stop, and send it searches again only once its
replacement is healthy.

HAProxy tries another hub when it can't connect to the first. It never resends a request
that a hub has received.
