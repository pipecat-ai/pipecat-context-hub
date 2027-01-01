# Rehearse the global hub on one machine

HAProxy plays the load balancer in front of several hubs, without Docker. Use it to
test routing, health checks and losing a hub before anything is hosted. macOS or Linux.

```
                              ┌─ /1.18/mcp ───────────────► hub :8118   1.18 index, never refreshed
MCP client ─► HAProxy :8080 ──┤
                              └─ /1.19/mcp, /latest/mcp ─┬► hub :8119 ┐
                                                         └► hub :8129 ┴ 1.19 index
```

## Run it

Install HAProxy (`brew install haproxy`, or your Linux package manager), then prepare
one index for each version. **Never point this at an index you can't replace**: Chroma
writes to its database whenever it is opened, so use a copy.

```bash
W=~/.pipecat-context-hub-rehearsal && mkdir -p $W

# 1.18 from a backup. -c makes an instant copy on macOS; on Linux use `cp -R`.
cp -cR ~/.pipecat-context-hub-1.18 $W/1.18
# ...or build one, which takes the docs and other repos as they are today:
# the same command as below with 1.18 and v1.18.0.

# 1.19. The config file does not exist, so your own extra repos stay out.
PIPECAT_HUB_DATA_DIR=$W/1.19 PIPECAT_HUB_CONFIG_FILE=$W/none.toml PIPECAT_HUB_EXTRA_REPOS= \
  uv run pipecat-context-hub refresh --framework-version v1.19.0
```

```bash
uv run rehearsal/rehearse.py up --index 1.18=$W/1.18 --index 1.19=$W/1.19   # Ctrl-C stops everything
uv run rehearsal/rehearse.py check                                          # in a second terminal
claude mcp add --transport http hub-rehearsal http://127.0.0.1:8080/latest/mcp
```

`up` ignores your own `PIPECAT_HUB_*` settings, refuses an index of another version than
its address says, and restarts a hub that exits, as Kubernetes would. Logs are in
`rehearsal/.run/`. `check` stops one 1.19 hub under load, first cleanly and then by force,
so don't run it while someone uses the setup.

HAProxy's view of each hub is at <http://127.0.0.1:8404/>, and its Prometheus metrics at
`/metrics` there.

## What changes later

| Step | Change here |
|---|---|
| Versioned builds in Postgres (plan 2) | The hubs read one database. A scheduled `builds update` refreshes 1.19 and `/head`, never 1.18. Today, a `refresh` of the 1.19 files makes its hubs answer "retry" until it is done |
| Hosted mode (plan 3) | Each hub answers for every version. `versions.map`, the 404 rule, the path rewrite and the separate backends go; one backend holds all hubs |
| Docker, then Kubernetes | The hubs and the schedule move into containers; the load balancer does what `haproxy.cfg` does |

Unlike an ALB, HAProxy tries another hub when it can't connect to the first. It never
resends a request that a hub has received.
