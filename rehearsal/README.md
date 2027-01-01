# Rehearse the global hub on one machine

HAProxy plays the load balancer in front of several hubs that share one Postgres
database, without Docker. Use it to test routing, health checks and losing a hub before
anything is hosted. macOS or Linux.

```
                             ┌─ /latest/mcp ─┬► hub :8121 ─┐
                             │               └► hub :8122 ─┤
MCP client ─► HAProxy :8080 ─┼─ /head/mcp ───► hub :8120 ──┼─► Postgres
                             ├─ /1.19/mcp ───► hub :8119 ──┤
                             └─ /1.18/mcp ───► hub :8118 ──┘   (1.18 is frozen)
```

Each hub answers for one version and needs up to 1 GB of memory.

## Prepare

Install HAProxy and Postgres 18 with pgvector, then make a database of its own for this.
On macOS:

```bash
brew install haproxy postgresql@18 pgvector
W=~/.pipecat-context-hub-rehearsal && mkdir -p $W
PG=$(brew --prefix postgresql@18)/bin
export LC_ALL=en_US.UTF-8   # Postgres doesn't start on macOS without a locale
$PG/initdb -D $W/pg -U hub --auth=trust
$PG/pg_ctl -D $W/pg -l $W/pg.log -o "-p 5418 -c listen_addresses=127.0.0.1" start
$PG/createdb -h 127.0.0.1 -p 5418 -U hub hub
```

It has no password, so every user of this machine can open it. Keep only public data there.

Then build the versions, one after the other. Each takes 10 to 20 minutes. The docs commit
is the one that 1.18 was released with.

```bash
export PIPECAT_HUB_DATABASE_URL=postgresql://hub@127.0.0.1:5418/hub
export PIPECAT_HUB_DATA_DIR=$W/clones
uv sync --extra postgres
uv run --extra postgres pipecat-context-hub builds create --version 1.19
uv run --extra postgres pipecat-context-hub builds create --version 1.18 --docs-commit 238861c6356aa26f90afc36f733edf6a191278a9
uv run --extra postgres pipecat-context-hub builds create --version head
```

## Run it

```bash
uv run --extra postgres rehearsal/rehearse.py up      # Ctrl-C stops everything except Postgres
uv run --extra postgres rehearsal/rehearse.py check   # in a second terminal
claude mcp add --transport http hub-rehearsal http://127.0.0.1:8080/latest/mcp
```

`up` uses `PIPECAT_HUB_DATABASE_URL` and ignores your other `PIPECAT_HUB_*` settings. It
restarts a hub that exits, as Kubernetes would. Logs are in `rehearsal/.run/`. `check`
compares each address with the version list in the database, then stops one of the two
`/latest` hubs under load: first as a deployment should, then by force. Don't run it
while someone uses the setup.

HAProxy's view of each hub is at <http://127.0.0.1:8404/>, and its Prometheus metrics at
`/metrics` there.

## What changes later

| Step | Change here |
|---|---|
| Finding releases (plan 2, phase 2) | A schedule runs `builds update`, which refreshes the newest version and `/head`, never a frozen one. `/latest` then moves to 1.20 by itself |
| Hosted mode (plan 3) | Each hub answers for every version. `versions.map`, the 404 rule, the path rewrite and the separate backends go; one backend holds all hubs |
| Docker, then Kubernetes | The hubs and the schedule move into containers; the load balancer does what `haproxy.cfg` does |

**Take a hub out of the load balancer before stopping it.** A hub that only gets SIGTERM
finishes its running searches, but the proxy can still send one on an open connection while
the hub closes, and that search fails. In Kubernetes this means a `preStop` wait that is
longer than the load balancer needs to stop using the pod.

Unlike an ALB, HAProxy tries another hub when it can't connect to the first. It never
resends a request that a hub has received.
