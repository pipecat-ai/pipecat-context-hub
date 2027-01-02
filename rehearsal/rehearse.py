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
import math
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
from collections.abc import Callable, Generator, Iterator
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
# How long `check` can keep a stopped hub out of service.
HOLD_SECS = 90
# `check` asks for a stop in the first file: how, which hub, and an id. `up` answers in the
# second: that id, and OUT or what went wrong.
REQUEST, ANSWER = Path("stop.request"), Path("stop.answer")
OUT = "out of service"
# Where a hub looks for a .env, a config file and a data dir. None is here, and only root
# can change that.
ROOT = Path("/")
HUB = str(Path(sys.executable).with_name("pipecat-context-hub"))


# -- calling a hub -------------------------------------------------------------


def http_client(timeout: float) -> httpx.Client:
    """A client for this machine only, so it ignores HTTP_PROXY and the like."""
    return httpx.Client(timeout=timeout, trust_env=False)


def describe(exc: BaseException) -> str:
    return str(exc).partition("\n")[0] or repr(exc)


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
    """Raise unless the hub at *url* answers from the release that *version* is in the database."""
    status = call(client, url, "get_hub_status", {})
    release = str(status["indexed_framework_version"]).removeprefix("v")
    found = (release, status["indexed_framework_commits_ahead"])
    if found != releases[version]:
        raise RuntimeError(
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
    # Not the client's timeout, which is for searches. Waits look here again and again.
    figures = client.get(f"{STATS}/;csv", timeout=2).text
    rows = csv.DictReader(io.StringIO(figures.removeprefix("# ")))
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
def try_lock(name: str) -> Iterator[bool]:
    """Hold the lock *name*, and say whether we got it: no other `up`, or `check`, has it.

    The system releases it when this process ends. The processes that we start don't get it.
    """
    with open(name, "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except BlockingIOError:
            held = False
        yield held


def write(path: Path, text: str) -> None:
    """Replace *path*, so that nobody reads half of it."""
    new = Path(f"{path}.new")
    new.write_text(text)
    new.replace(path)


def requested() -> str:
    """The request of a `check` that still runs, or an empty string."""
    try:
        request = REQUEST.read_text()
    except FileNotFoundError:
        return ""
    with try_lock("check.lock") as ended:
        if ended:
            REQUEST.unlink(missing_ok=True)
            return ""
    return request


# -- waiting and signals -------------------------------------------------------


class Stopped(SystemExit):
    """A signal asked this script to stop."""


def stop_on_signals() -> Callable[[float], None]:
    r"""Record Ctrl-C, Ctrl-\, SIGTERM and a closed terminal from now on, and do nothing else.

    Returns a sleep that raises `Stopped` once a signal came. So a signal can end a wait,
    but never the start of a process, before it is known, or the cleanup.
    """
    # Not an Event: its lock would hang a handler that interrupts another one.
    received: list[int] = []

    def record(sig: int, _frame: object) -> None:
        received.append(sig)

    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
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
        error = ""
        try:
            if condition():
                pause(0)  # a signal counts, whatever the condition says
                return
        except httpx.HTTPError as exc:  # perhaps it is not listening yet
            error = f" The last error: {describe(exc)}"
        if time.monotonic() > deadline:
            raise RuntimeError(f"Gave up after {secs:.0f} s waiting for {what}.{error}")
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
    with open(f"{name.replace('/', '_')}.log", "ab") as log:
        processes[name] = subprocess.Popen(
            [HUB, "serve", "--transport", "http", "--port", str(port)],
            cwd=ROOT,
            env=hub_environment(version),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,  # Ctrl-C reaches it through stop_all only
        )


def stop_hub(processes: Processes, client: httpx.Client, request: str) -> Iterator[None]:
    """Do what *request* asks. Each `yield` lets `supervise` go on with the other hubs.

    From here on, `check` can end at any time: only we put the hub back in service.
    """
    how, hub, request_id = request.split()
    planned = how == "stop"
    process = processes[hub]

    def figure(name: str) -> str:
        return servers(client)[hub][name]

    def gone() -> bool:
        return process.poll() is not None

    def replaced() -> bool:
        new = processes[hub]
        return new is not process and new.poll() is None and figure("status") in ("DRAIN", "UP")

    def until(condition: Callable[[], bool], secs: float) -> Generator[None, None, bool]:
        deadline = time.monotonic() + secs
        while True:
            with contextlib.suppress(httpx.HTTPError):
                if condition():
                    return True
            if time.monotonic() > deadline:
                return False
            yield

    def answer(text: str) -> None:
        write(ANSWER, f"{request_id} {text}")

    if planned:
        set_state(hub, "drain")
        yield  # until HAProxy counts a search that it was just sending
        if not (yield from until(lambda: gone() or figure("scur") == "0", 30)):
            set_state(hub, "ready")
            answer("its searches did not end, so it was not stopped")
            return
    ran = not gone()
    if ran:
        process.send_signal(signal.SIGTERM if planned else signal.SIGKILL)
        while not (yield from until(gone, 15)):
            process.kill()
    # Another exit code shows a crash just before our signal. A hub that gets SIGTERM exits
    # with 0, or with -15 while it loads.
    expected = (0, -signal.SIGTERM) if planned else (-signal.SIGKILL,)
    if not ran or process.returncode not in expected:
        answer(f"it was not stopped as requested, but exited with {process.returncode}")
    elif not (yield from until(lambda: figure("status").startswith("DOWN"), 15)):
        answer("HAProxy did not see that it was gone")
    else:
        set_state(hub, "drain")  # after a kill too: its replacement must not answer yet
        answer(OUT)
        if not (yield from until(lambda: requested() != request, HOLD_SECS)):
            answer(f"back in service after {HOLD_SECS} s, so `check` missed the outage")
    yield from until(replaced, math.inf)
    set_state(hub, "ready")


def do_requests(processes: Processes, client: httpx.Client) -> Iterator[None]:
    """Each `next` is one step of what `check` requests: one stop at a time, each once."""
    request = ""
    while True:
        new = requested()
        if new and new != request:
            request = new
            yield from stop_hub(processes, client, request)
        yield


def supervise(processes: Processes, client: httpx.Client, pause: Callable[[float], None]) -> None:
    """Until HAProxy exits, do what `check` requests, and start each hub that exits again."""
    restart_at: dict[str, float] = {}
    requests = do_requests(processes, client)
    while processes["haproxy"].poll() is None:
        next(requests)
        for name, version, port in HUBS:
            process = processes[name]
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
    with try_lock("up.lock") as held:
        if not held:
            raise SystemExit(f"Another `up` runs with {run_dir}. Stop that one first.")
        refuse_ports_in_use()
        for path in (REQUEST, ANSWER):  # of a `check` that was killed
            path.unlink(missing_ok=True)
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
        # A signal waits for a running call, so the timeout is short.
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
            supervise(processes, client, pause)
    except Stopped:
        print("Stopping.")
    except RuntimeError as exc:
        raise SystemExit(describe(exc)) from exc
    finally:
        # The proxy goes first, so that it reports no hub as failed.
        if "haproxy" in processes:
            stop_all([processes.pop("haproxy")])
        stop_all(list(processes.values()))


# -- check ---------------------------------------------------------------------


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
def hub_out(hub: str, how: str, pause: Callable[[float], None]) -> Iterator[Callable[[], bool]]:
    """Have `up` ``stop`` or ``kill`` *hub*, and keep it out of service during this block.

    Yields a function that raises if it did not stay out until now.
    """
    request_id = os.urandom(4).hex()

    def still_out() -> bool:
        try:
            answered, _, text = ANSWER.read_text().partition(" ")
        except FileNotFoundError:
            return False
        if answered != request_id:
            return False
        require(text == OUT, f"{hub}: {text}")
        return True

    pause(0)
    try:
        write(REQUEST, f"{how} {hub} {request_id}")
        wait_until(still_out, f"`up` to {how} {hub}", pause)
        yield still_out
    finally:
        REQUEST.unlink(missing_ok=True)
        ANSWER.unlink(missing_ok=True)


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
        with hub_out(hub, "stop" if planned else "kill", pause) as still_out:
            before, during = served(client), results["answered"]
            wait_until(
                lambda: (
                    served(client)[other] >= before[other] + 8 and results["answered"] >= during + 8
                ),
                f"{other} to answer",
                pause,
                HOLD_SECS * 2 / 3,  # so that this ends first
            )
            hubs = reached(client, before)
            # If not, some of these searches can be from after the outage.
            require(still_out(), f"{hub}: no answer from `up`")
            require(hubs == {other}, f"with {hub} out, searches went to {sorted(hubs)}")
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
    with try_lock("up.lock") as held:
        if held:
            raise SystemExit(f"No `up` runs with {run_dir}. Start it first.")
    releases = published_releases()
    with try_lock("check.lock") as alone, http_client(timeout=90) as client:
        if not alone:
            raise SystemExit(f"Another `check` runs with {run_dir}. Wait until it ends.")
        REQUEST.unlink(missing_ok=True)  # of a `check` that was killed
        try:
            check_routes(client, releases)
            pause = stop_on_signals()  # from here on, they must withdraw a request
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
