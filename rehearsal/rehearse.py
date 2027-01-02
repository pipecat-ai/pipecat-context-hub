"""Run several hubs behind HAProxy on one machine.

up      start the hubs and HAProxy, restart a hub that exits, stop all on Ctrl-C
        or when the terminal closes
check   test the running setup: routing, versions, and losing a hub under load

See README.md in this directory.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx

if sys.platform != "win32":
    import fcntl

HERE = Path(__file__).resolve().parent
PROXY_PORTS = (8080, 8404)
FRONT, STATS = (f"http://127.0.0.1:{port}" for port in PROXY_PORTS)
# Name in haproxy.cfg, version, port.
HUBS = (
    ("hub_latest/a", "latest", 8121),
    ("hub_latest/b", "latest", 8122),
    ("hub_head/a", "head", 8120),
    ("hub_1_19/a", "1.19", 8119),
    ("hub_1_18/a", "1.18", 8118),
)
ROUTES = {"/latest/mcp": "latest", "/head/mcp": "head", "/1.19/mcp": "1.19", "/1.18/mcp": "1.18"}
DATABASE_URL_ENV = "PIPECAT_HUB_DATABASE_URL"
# A class that Pipecat 1.19 added.
NEW_IN_1_19 = "S3RecordingStorage"
START_SECS = 120
# HAProxy needs up to three checks, one each second, to see that a hub is gone. A hub that
# is back sooner could be stopped and started without HAProxy noticing.
RESTART_SECS = 5
# Where a hub looks for a .env, a config file and a data dir. None is here, and only root
# can change that.
ROOT = Path("/")
HUB = str(Path(sys.executable).with_name("pipecat-context-hub"))


# -- calling a hub -------------------------------------------------------------


def http_client(timeout: float) -> httpx.Client:
    """A client for this machine only, so it ignores HTTP_PROXY and the like."""
    return httpx.Client(timeout=timeout, trust_env=False)


def call(client: httpx.Client, url: str, tool: str, arguments: dict[str, Any]) -> Any:
    """The tool's JSON answer. Raises for an HTTP error or a tool error."""
    reply = client.post(
        url,
        headers={
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    reply.raise_for_status()
    body = reply.json()
    if "result" not in body:
        raise RuntimeError(f"MCP error: {body.get('error')}")
    text = body["result"]["content"][0]["text"]
    if body["result"].get("isError"):
        raise RuntimeError(f"tool error: {text}")
    return json.loads(text)


def check_version(
    client: httpx.Client, url: str, version: str, releases: dict[str, tuple[str, int]]
) -> None:
    """Exit unless the hub at *url* answers from the release that *version* is in the database."""
    status = call(client, url, "get_hub_status", {})
    release = str(status["indexed_framework_version"]).removeprefix("v")
    found = (release, status["indexed_framework_commits_ahead"])
    if found != releases[version]:
        raise SystemExit(
            f"{url} answers from {found}, but {version} is {releases[version]} in the "
            "database (Pipecat release, commits past it)."
        )


def published_releases() -> dict[str, tuple[str, int]]:
    """Each version in the database, ``latest`` included: its release, and the commits past it."""
    result = subprocess.run(
        [HUB, "builds", "show", "--json"],
        cwd=ROOT,
        env=hub_environment(),
        stdout=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise SystemExit("Cannot read the versions in the database.")
    listed = json.loads(result.stdout)
    releases = {
        name: (str(entry["pipecat_version"]), int(entry.get("commits_ahead", 0)))
        for name, entry in listed["versions"].items()
        if entry["build"] is not None
    }
    if listed["latest"] is not None:
        releases["latest"] = releases[listed["latest"]]
    return releases


def servers(client: httpx.Client) -> dict[str, dict[str, str]]:
    """HAProxy's figures for each hub, by its name in haproxy.cfg."""
    rows = csv.DictReader(io.StringIO(client.get(f"{STATS}/;csv").text.removeprefix("# ")))
    return {
        f"{row['pxname']}/{row['svname']}": row
        for row in rows
        if row["svname"] not in ("FRONTEND", "BACKEND")
    }


def set_state(hub: str, state: str) -> None:
    """Tell HAProxy to send *hub* no new requests (``drain``), or to use it (``ready``)."""
    with socket.socket(socket.AF_UNIX) as control:
        control.settimeout(5)
        control.connect("haproxy.sock")
        control.sendall(f"set server {hub} state {state}\n".encode())
        if answer := control.recv(1000).strip():
            raise RuntimeError(answer.decode())


# -- the run directory ---------------------------------------------------------


def enter(run_dir: Path) -> None:
    """Work in *run_dir* from now on. Exit if another user can write to it.

    We name its files relative to it. So they are in the directory that we checked, even if
    another user can put a different one in its place.
    """
    os.chdir(run_dir)
    found = os.stat(".")
    if found.st_uid != os.getuid() or found.st_mode & 0o022:
        raise SystemExit(
            f"{run_dir} must belong to you, and nobody else may write to it. Give another "
            f"--run-dir, or, if you trust what is in this one, run: chmod go-w '{run_dir}'"
        )


@contextlib.contextmanager
def up_lock() -> Iterator[bool]:
    """Hold the lock of `up`, and say whether we got it: no other `up` runs here.

    The system releases it when this process ends. The processes that we start don't get it.
    """
    with open("up.lock", "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except BlockingIOError:
            held = False
        yield held


def hub_file(hub: str, suffix: str) -> Path:
    """The log of *hub*, or a request of `check` to `up`: an empty file, ``stop`` or ``kill``."""
    return Path(f"{hub.replace('/', '_')}.{suffix}")


def taken(request: Path) -> bool:
    """Whether *request* was there. It is gone now, so it counts once."""
    try:
        request.unlink()
    except FileNotFoundError:
        return False
    return True


# -- waiting and signals -------------------------------------------------------


class Stopped(SystemExit):
    """A signal asked this script to stop."""


def stop_on_signals() -> Callable[[float], None]:
    """Record Ctrl-C, SIGTERM and a closed terminal from now on, and do nothing else.

    Returns a sleep that raises `Stopped` once a signal came. So a signal can end a wait,
    but never the start of a process, before it is known, or the cleanup.
    """
    # Not an Event: its lock would hang a handler that interrupts another one.
    received: list[int] = []

    def record(sig: int, _frame: object) -> None:
        received.append(sig)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:  # nohup ignores SIGHUP on purpose
            signal.signal(sig, record)

    def pause(secs: float) -> None:
        if not received:
            time.sleep(secs)
        if received:
            raise Stopped("Stopped by a signal.")

    return pause


def wait_until(
    condition: Callable[[], bool],
    what: str,
    pause: Callable[[float], None],
    secs: float = START_SECS,
) -> None:
    deadline = time.monotonic() + secs
    while True:
        try:
            if condition():
                pause(0)  # a stop request counts, whatever the condition says
                return
        except httpx.HTTPError:
            pass  # not listening yet
        if time.monotonic() > deadline:
            raise SystemExit(f"Gave up after {secs:.0f} s waiting for {what}.")
        pause(0.2)


# -- up ------------------------------------------------------------------------


def plain_environment() -> dict[str, str]:
    """This environment, with no hub setting of the user's."""
    return {key: value for key, value in os.environ.items() if not key.startswith("PIPECAT_HUB_")}


def hub_environment(version: str | None = None) -> dict[str, str]:
    """This environment, with no hub setting of the user's except the database."""
    url = os.environ.get(DATABASE_URL_ENV)
    if not url:
        raise SystemExit(f"Set {DATABASE_URL_ENV} to the database that `builds create` filled.")
    env = plain_environment()
    env[DATABASE_URL_ENV] = url
    env["PIPECAT_HUB_DATA_DIR"] = str(ROOT / "no-data")
    env["PIPECAT_HUB_CONFIG_FILE"] = str(ROOT / "no-config.toml")
    if version is not None:
        env["PIPECAT_HUB_INDEX_VERSION"] = version
    return env


Processes = dict[str, subprocess.Popen[bytes]]


def start_hub(processes: Processes, name: str, version: str, port: int) -> None:
    with hub_file(name, "log").open("ab") as log:
        processes[name] = subprocess.Popen(
            [HUB, "serve", "--transport", "http", "--port", str(port)],
            cwd=ROOT,
            env=hub_environment(version),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,  # Ctrl-C reaches it through stop_all only
        )


def supervise(processes: Processes, pause: Callable[[float], None]) -> None:
    """Until HAProxy exits, do what `check` requests, and start each hub that exits again."""
    restart_at: dict[str, float] = {}
    while processes["haproxy"].poll() is None:
        for name, version, port in HUBS:
            process = processes[name]
            if taken(hub_file(name, "stop")):
                process.terminate()
            if taken(hub_file(name, "kill")):
                process.kill()
            if process.poll() is None:
                continue
            if name not in restart_at:
                restart_at[name] = time.monotonic() + RESTART_SECS
                code = process.returncode
                print(f"{name} exited ({code}); starting it again in {RESTART_SECS} s", flush=True)
            elif time.monotonic() >= restart_at[name]:
                del restart_at[name]
                start_hub(processes, name, version, port)
        pause(0.5)
    raise SystemExit(f"HAProxy exited ({processes['haproxy'].returncode}).")


def stop_all(processes: list[subprocess.Popen[bytes]]) -> None:
    for process in processes:
        with contextlib.suppress(OSError):
            process.terminate()
    deadline = time.monotonic() + 15
    for process in processes:
        with contextlib.suppress(OSError):
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def in_use(port: int) -> bool:
    """Whether a process has *port*, even one that doesn't listen yet: a hub that is loading."""
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return True
    # Connections of a process that ended keep its port for a minute. They must not count,
    # so SO_REUSEADDR. But with it, Linux doesn't count a loading hub either. Such a hub has
    # no connections, so there we set it only if the port has some.
    reuse = True
    if sys.platform == "linux":
        connections = Path("/proc/net/tcp").read_text()
        reuse = re.search(rf"^ *\d+: 0100007F:{port:04X} ", connections, re.M) is not None
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, reuse)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def refuse_ports_in_use() -> None:
    """Exit if something has a port that a hub or HAProxy needs.

    A hub left from an earlier run would answer for the new one, which cannot start, and
    HAProxy shares its port with another HAProxy without an error.
    """
    used = [str(port) for port in (*PROXY_PORTS, *(port for _, _, port in HUBS)) if in_use(port)]
    if used:
        ports = "|".join(str(port) for _, _, port in HUBS)
        raise SystemExit(
            f"Already in use: port {', '.join(used)}. If an earlier `up` was killed, this lists "
            f"what it left running:\n  ps axww | grep -E 'http --port ({ports})|haproxy -db'"
        )


def up(run_dir: Path) -> None:
    haproxy = shutil.which("haproxy")
    if haproxy is None:
        raise SystemExit("haproxy is not installed (macOS: brew install haproxy).")
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    enter(run_dir)
    with up_lock() as held:
        if not held:
            raise SystemExit(f"Another `up` runs with {run_dir}. Stop that one first.")
        refuse_ports_in_use()
        for name, _, _ in HUBS:  # a `check` that was killed can leave a request
            taken(hub_file(name, "stop"))
            taken(hub_file(name, "kill"))
        run(haproxy, run_dir)


def run(haproxy: str, run_dir: Path) -> None:
    """Start everything, supervise it, and stop it. The caller holds the lock."""
    releases = published_releases()
    missing = {version for _, version, _ in HUBS} - releases.keys()
    if missing:
        raise SystemExit(f"Not in the database yet: {', '.join(sorted(missing))}")

    pause = stop_on_signals()
    processes: Processes = {}

    def all_run() -> bool:
        gone = {name for name, process in processes.items() if process.poll() is not None}
        if gone:
            raise SystemExit(
                f"{', '.join(sorted(gone))} exited. See above, or the logs in {run_dir}."
            )
        return True

    try:
        for name, version, port in HUBS:
            start_hub(processes, name, version, port)
        # A stop request waits for a running call, so the timeout is short.
        with http_client(timeout=5) as client:
            for name, version, port in HUBS:

                def answers(version: str = version, port: int = port) -> bool:
                    all_run()
                    check_version(client, f"http://127.0.0.1:{port}/mcp", version, releases)
                    return True

                wait_until(answers, name, pause)
                print(f"{name}: answers for {version} on port {port}")
            processes["haproxy"] = subprocess.Popen(
                [haproxy, "-db", "-f", str(HERE / "haproxy.cfg")],
                env=plain_environment(),
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            wait_until(
                lambda: all_run() and {row["status"] for row in servers(client).values()} == {"UP"},
                "HAProxy to see every hub",
                pause,
            )
        print(f"Ready: {', '.join(FRONT + route for route in ROUTES)}", flush=True)
        supervise(processes, pause)
    except Stopped:
        print("Stopping.")
    finally:
        # The proxy goes first, so that it reports no hub as failed.
        if "haproxy" in processes:
            stop_all([processes.pop("haproxy")])
        stop_all(list(processes.values()))


# -- check ---------------------------------------------------------------------


def describe(exc: BaseException) -> str:
    return str(exc).partition("\n")[0] or repr(exc)


def require(claim: bool, otherwise: str) -> None:
    """Not `assert`, which `python -O` removes."""
    if not claim:
        raise RuntimeError(otherwise)


def served(client: httpx.Client) -> dict[str, int]:
    """Requests that each hub got through HAProxy. Health checks don't count."""
    return {name: int(row["stot"]) for name, row in servers(client).items()}


def reached(client: httpx.Client, before: dict[str, int]) -> set[str]:
    """The hubs that got a request through HAProxy since *before*."""
    return {name for name, count in served(client).items() if count != before[name]}


def check_routes(client: httpx.Client, releases: dict[str, tuple[str, int]]) -> None:
    # An address of two hubs shows the version of only one of them.
    for _, version, port in HUBS:
        check_version(client, f"http://127.0.0.1:{port}/mcp", version, releases)
    for route, version in ROUTES.items():
        before = served(client)
        check_version(client, FRONT + route, version, releases)
        release, ahead = releases[version]
        if version not in ("latest", "head"):
            require(release.split(".")[:2] == version.split("."), f"{route}: Pipecat {release}")
        hits = call(client, FRONT + route, "search_api", {"query": NEW_IN_1_19})["hits"]
        found = any(NEW_IN_1_19 in json.dumps(hit) for hit in hits)
        require(found == (version != "1.18"), f"{route}: {NEW_IN_1_19} found: {found}")
        # Two versions can be the same release today, so the answers don't show a wrong route.
        hubs = reached(client, before)
        own = {name for name, of, _ in HUBS if of == version}
        require(bool(hubs) and hubs <= own, f"{route} reached {sorted(hubs)}")
        past = f" and {ahead} commits" if ahead else ""
        print(f"ok  {route} is Pipecat {release}{past}; finds {NEW_IN_1_19}: {found}")
    for path in ("/1.17/mcp", "/mcp", "/", "/1.19/mcp/x"):
        status = client.post(FRONT + path, json={}).status_code
        require(status == 404, f"{path} gave {status}")
    print("ok  an address that does not exist gets 404")


@contextlib.contextmanager
def drained(hub: str) -> Iterator[None]:
    """Keep new requests from *hub*, and always let it have them again afterwards."""
    try:
        set_state(hub, "drain")
        yield
    except BaseException:
        try:
            set_state(hub, "ready")
        except (OSError, RuntimeError) as exc:
            print(f"{hub} may still be out of service in HAProxy: {describe(exc)}")
        raise
    set_state(hub, "ready")


def bring_down(client: httpx.Client, hub: str, how: str, pause: Callable[[float], None]) -> None:
    """Have `up` ``stop`` or ``kill`` *hub*, and wait until HAProxy has seen it down."""

    def times_down() -> int:
        # Not the status: if we are suspended, the hub can be back before we look.
        return int(servers(client)[hub]["chkdown"])

    before = times_down()
    request = hub_file(hub, how)
    pause(0)
    try:
        request.touch()
        wait_until(lambda: times_down() > before, f"{hub} to go down", pause, 30)
    finally:
        taken(request)  # by us, if `up` did not


def check_losing_a_hub(
    client: httpx.Client, pause: Callable[[float], None], *, planned: bool
) -> None:
    """Stop one of the two hubs of /latest while four clients search through the proxy.

    *planned*: as it should be done, which takes the hub out of service first. A hub that
    just gets SIGTERM can still be sent a request on an open connection while it closes.
    """
    hub, other = "hub_latest/a", "hub_latest/b"
    results: Counter[str] = Counter()
    stop = threading.Event()

    def search() -> None:
        with http_client(timeout=90) as own:
            while not stop.is_set():
                try:
                    call(own, f"{FRONT}/latest/mcp", "search_api", {"query": "voice activity"})
                    results["answered"] += 1
                except Exception as exc:  # anything else than an answer is a failed search
                    results[describe(exc)] += 1

    clients: list[threading.Thread] = []
    try:
        for _ in range(4):
            thread = threading.Thread(target=search)
            thread.start()
            clients.append(thread)
        wait_until(lambda: results["answered"] >= 8, "searches to run", pause)
        with contextlib.ExitStack() as service:

            def take_out() -> None:
                service.enter_context(drained(hub))
                wait_until(
                    lambda: servers(client)[hub]["scur"] == "0", "its searches to end", pause, 30
                )

            if planned:
                take_out()
            bring_down(client, hub, "stop" if planned else "kill", pause)
            if not planned:
                take_out()  # so that its replacement cannot answer for the other hub
            before, during = served(client), results["answered"]
            wait_until(
                lambda: (
                    served(client)[other] >= before[other] + 8 and results["answered"] >= during + 8
                ),
                f"{other} to answer",
                pause,
            )
            hubs = reached(client, before)
            require(hubs == {other}, f"with {hub} out, searches went to {sorted(hubs)}")
            # A drained hub that fails its health checks is DOWN, not DRAIN.
            wait_until(
                lambda: servers(client)[hub]["status"] == "DRAIN", "the hub to start again", pause
            )
        wait_until(lambda: servers(client)[hub]["status"] == "UP", "the hub to come back", pause)
        back = served(client)
        # More than the failures allowed below, so a hub that only fails cannot pass.
        wait_until(
            lambda: all(served(client)[name] >= back[name] + 8 for name in (hub, other)),
            "searches on both hubs",
            pause,
        )
    finally:
        stop.set()
        for thread in clients:
            thread.join()
    failed = {text: count for text, count in results.items() if text != "answered"}
    # A killed hub loses the searches it was running: at most one for each client.
    allowed = 0 if planned else len(clients)
    what = "a planned stop of a hub" if planned else "a hub killed"
    require(sum(failed.values()) <= allowed, f"{what}: failed searches: {failed}")
    print(f"ok  {what} under load: {results['answered']} answered, failed: {failed}")


def check(run_dir: Path) -> None:
    if not run_dir.is_dir():
        raise SystemExit(f"{run_dir} does not exist. Run `up` first, with the same --run-dir.")
    enter(run_dir)
    with up_lock() as held:
        if held:
            raise SystemExit(f"No `up` runs with {run_dir}. Start it first.")
    releases = published_releases()
    with http_client(timeout=90) as client:
        try:
            check_routes(client, releases)
            pause = stop_on_signals()  # from here on, a hub can be out of service
            check_losing_a_hub(client, pause, planned=True)
            check_losing_a_hub(client, pause, planned=False)
            metrics = client.get(f"{STATS}/metrics").text
            require("haproxy_server_status" in metrics, "no metrics")
            print("ok  HAProxy serves metrics for Prometheus")
        except Exception as exc:
            raise SystemExit(f"FAILED  {describe(exc)}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("command", choices=("up", "check"))
    parser.add_argument(
        "--run-dir", type=Path, default=HERE / ".run", help="logs, HAProxy's socket"
    )
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    if args.command == "up":
        up(run_dir)
    else:
        check(run_dir)


if __name__ == "__main__":
    main()
