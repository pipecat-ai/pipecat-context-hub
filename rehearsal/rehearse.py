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
# Empty files in the run directory. `up` holds the first one as long as it runs.
UP_LOCK, PIDS_LOCK = "up.lock", "pids.lock"
# A suspended process can hold PIDS_LOCK forever. So nobody waits longer than this.
LOCK_SECS = 5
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


def published_releases(run_dir: Path) -> dict[str, tuple[str, int]]:
    """Each version in the database, ``latest`` included: its release, and the commits past it."""
    result = subprocess.run(
        [HUB, "builds", "show", "--json"],
        cwd=run_dir,
        env=hub_environment(run_dir),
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


def set_state(run_dir: Path, hub: str, state: str) -> None:
    """Tell HAProxy to send *hub* no new requests (``drain``), or to use it (``ready``)."""
    with socket.socket(socket.AF_UNIX) as control:
        control.settimeout(5)
        control.connect(str(run_dir / "haproxy.sock"))
        control.sendall(f"set server {hub} state {state}\n".encode())
        if answer := control.recv(1000).strip():
            raise RuntimeError(answer.decode())


# -- the run directory ---------------------------------------------------------


def refuse_unsafe(run_dir: Path) -> None:
    """Exit if another user could choose what we run with, or which process we signal."""
    found = run_dir.stat()
    if found.st_uid != os.getuid() or found.st_mode & 0o022:
        raise SystemExit(
            f"{run_dir} must belong to you, and nobody else may write to it. Give another "
            f"--run-dir, or, if you trust what is in this one, run: chmod go-w '{run_dir}'"
        )


@contextlib.contextmanager
def locked(file: Path, secs: float = 0) -> Iterator[bool]:
    """Hold the lock on *file*, and say whether we got it within *secs*.

    The system releases it when this process ends. The processes that we start don't get it.
    """
    deadline = time.monotonic() + secs
    try:
        lock = file.open("ab")
    except FileNotFoundError:  # somebody deleted the directory: nothing is left to guard
        yield True
        return
    with lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                held = False
            if held or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        yield held


def pid_file(run_dir: Path, name: str) -> Path:
    return run_dir / f"{name.replace('/', '_')}.pid"


def running_pid(run_dir: Path, hub: str) -> int | None:
    """The process that is *hub*.

    The system can give the id of a hub to a new process once `up` has noticed the exit. `up`
    does that, and deletes the file, under PIDS_LOCK. So hold it from here to a signal.
    """
    try:
        pid = int(pid_file(run_dir, hub).read_text())
    except FileNotFoundError:
        return None
    if pid < 2:
        raise RuntimeError(f"{pid_file(run_dir, hub)} holds {pid}, which is not a hub")
    return pid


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


def hub_environment(run_dir: Path, version: str | None = None) -> dict[str, str]:
    """This environment, with no hub setting of the user's except the database."""
    url = os.environ.get(DATABASE_URL_ENV)
    if not url:
        raise SystemExit(f"Set {DATABASE_URL_ENV} to the database that `builds create` filled.")
    env = plain_environment()
    env[DATABASE_URL_ENV] = url
    env["PIPECAT_HUB_DATA_DIR"] = str(run_dir / "data")
    env["PIPECAT_HUB_CONFIG_FILE"] = str(run_dir / "no-config.toml")
    if version is not None:
        env["PIPECAT_HUB_INDEX_VERSION"] = version
    return env


Processes = dict[str, subprocess.Popen[bytes]]


def start_hub(processes: Processes, name: str, version: str, port: int, run_dir: Path) -> None:
    file = pid_file(run_dir, name)
    with file.with_suffix(".log").open("ab") as log:
        processes[name] = subprocess.Popen(
            [HUB, "serve", "--transport", "http", "--port", str(port)],
            cwd=run_dir,  # no .env here
            env=hub_environment(run_dir, version),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,  # Ctrl-C reaches it through stop_all only
        )
    # `check` can read the file at any moment.
    unfinished = file.with_suffix(".tmp")
    unfinished.write_text(str(processes[name].pid))
    os.replace(unfinished, file)


def exited(processes: Processes, run_dir: Path) -> set[str]:
    """Who has exited. If `check` is about to signal a hub, nobody: ask again later."""
    with locked(run_dir / PIDS_LOCK) as held:
        names = {name for name, process in processes.items() if held and process.poll() is not None}
        for name in names:
            pid_file(run_dir, name).unlink(missing_ok=True)
    return names


def supervise(processes: Processes, run_dir: Path, pause: Callable[[float], None]) -> None:
    """Start each hub that exits again, after RESTART_SECS, until HAProxy exits."""
    restart_at: dict[str, float] = {}
    while "haproxy" not in (gone := exited(processes, run_dir)):
        for name, version, port in HUBS:
            if name not in gone:
                continue
            if name not in restart_at:
                restart_at[name] = time.monotonic() + RESTART_SECS
                code = processes[name].returncode
                print(f"{name} exited ({code}); starting it again in {RESTART_SECS} s", flush=True)
            elif time.monotonic() >= restart_at[name]:
                del restart_at[name]
                start_hub(processes, name, version, port, run_dir)
        pause(0.5)
    raise SystemExit(f"HAProxy exited ({processes['haproxy'].returncode}).")


def stop_all(processes: Processes, run_dir: Path) -> None:
    for process in processes.values():
        with contextlib.suppress(OSError):
            process.terminate()
    deadline = time.monotonic() + 15
    for name, process in processes.items():
        with contextlib.suppress(OSError):
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            pid_file(run_dir, name).unlink(missing_ok=True)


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


def refuse_ports_in_use(run_dir: Path) -> None:
    """Exit if something has a port that a hub or HAProxy needs.

    A hub left from an earlier run would answer for the new one, which cannot start, and
    HAProxy shares its port with another HAProxy without an error.
    """
    used = [str(port) for port in (*PROXY_PORTS, *(port for _, _, port in HUBS)) if in_use(port)]
    if used:
        raise SystemExit(
            f"Already in use: port {', '.join(used)}. If an earlier run left its hubs "
            f"behind, their process ids are in {run_dir}/*.pid."
        )


def up(run_dir: Path) -> None:
    haproxy = shutil.which("haproxy")
    if haproxy is None:
        raise SystemExit("haproxy is not installed (macOS: brew install haproxy).")
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    refuse_unsafe(run_dir)
    with locked(run_dir / UP_LOCK) as held:
        if not held:
            raise SystemExit(f"Another `up` runs with {run_dir}. Stop that one first.")
        refuse_ports_in_use(run_dir)
        for left in run_dir.glob("*.pid"):  # by an `up` that was killed; its hubs are gone
            left.unlink()
        run(haproxy, run_dir)


def run(haproxy: str, run_dir: Path) -> None:
    """Start everything, supervise it, and stop it. The caller holds UP_LOCK."""
    releases = published_releases(run_dir)
    missing = {version for _, version, _ in HUBS} - releases.keys()
    if missing:
        raise SystemExit(f"Not in the database yet: {', '.join(sorted(missing))}")

    pause = stop_on_signals()
    processes: Processes = {}

    def all_run() -> bool:
        if gone := exited(processes, run_dir):
            raise SystemExit(
                f"{', '.join(sorted(gone))} exited. See above, or the logs in {run_dir}."
            )
        return True

    try:
        for name, version, port in HUBS:
            start_hub(processes, name, version, port, run_dir)
        # A stop request waits for a running call, so the timeout is short.
        with http_client(timeout=5) as client:
            for name, version, port in HUBS:

                def answers(version: str = version, port: int = port) -> bool:
                    all_run()
                    check_version(client, f"http://127.0.0.1:{port}/mcp", version, releases)
                    return True

                wait_until(answers, name, pause)
                print(f"{name}: answers for {version} on port {port}")
            # The map's path in haproxy.cfg is relative to the working directory.
            processes["haproxy"] = subprocess.Popen(
                [haproxy, "-db", "-f", "haproxy.cfg"],
                cwd=HERE,
                env={**plain_environment(), "REHEARSAL_RUN_DIR": str(run_dir)},
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            wait_until(
                lambda: all_run() and {row["status"] for row in servers(client).values()} == {"UP"},
                "HAProxy to see every hub",
                pause,
            )
        print(f"Ready: {', '.join(FRONT + route for route in ROUTES)}", flush=True)
        supervise(processes, run_dir, pause)
    except Stopped:
        print("Stopping.")
    finally:
        with locked(run_dir / PIDS_LOCK, LOCK_SECS):
            # The proxy goes first, so that it reports no hub as failed.
            proxy = processes.pop("haproxy", None)
            stop_all({"haproxy": proxy} if proxy is not None else {}, run_dir)
            stop_all(processes, run_dir)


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
        reached = {name for name, count in served(client).items() if count != before[name]}
        own = {name for name, of, _ in HUBS if of == version}
        require(bool(reached) and reached <= own, f"{route} reached {sorted(reached)}")
        past = f" and {ahead} commits" if ahead else ""
        print(f"ok  {route} is Pipecat {release}{past}; finds {NEW_IN_1_19}: {found}")
    for path in ("/1.17/mcp", "/mcp", "/", "/1.19/mcp/x"):
        status = client.post(FRONT + path, json={}).status_code
        require(status == 404, f"{path} gave {status}")
    print("ok  an address that does not exist gets 404")


@contextlib.contextmanager
def drained(run_dir: Path, hub: str) -> Iterator[None]:
    """Keep new requests from *hub*, and always let it have them again afterwards."""
    try:
        set_state(run_dir, hub, "drain")
        yield
    except BaseException:
        try:
            set_state(run_dir, hub, "ready")
        except (OSError, RuntimeError) as exc:
            print(f"{hub} may still be out of service in HAProxy: {describe(exc)}")
        raise
    set_state(run_dir, hub, "ready")


def signal_hub(run_dir: Path, hub: str, sig: signal.Signals, pause: Callable[[float], None]) -> int:
    """Send *sig* to the process of *hub*, and return its id."""
    with (
        contextlib.suppress(ProcessLookupError),
        locked(run_dir / PIDS_LOCK, LOCK_SECS) as held,
        locked(run_dir / UP_LOCK) as no_up,  # an `up` that was killed leaves its pid files
    ):
        pid = running_pid(run_dir, hub)
        if held and not no_up and pid is not None:
            pause(0)
            os.kill(pid, sig)
            return pid
    raise RuntimeError(f"{hub} is not running under `up` with {run_dir}")


def check_losing_a_hub(
    client: httpx.Client, run_dir: Path, pause: Callable[[float], None], *, planned: bool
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
                service.enter_context(drained(run_dir, hub))
                wait_until(
                    lambda: servers(client)[hub]["scur"] == "0", "its searches to end", pause, 30
                )

            if planned:
                take_out()
            stopped = signal_hub(run_dir, hub, signal.SIGTERM if planned else signal.SIGKILL, pause)
            wait_until(
                lambda: servers(client)[hub]["status"].startswith("DOWN"),
                "it to go down",
                pause,
                30,
            )
            if not planned:
                take_out()  # so that its replacement cannot answer for the other hub
            before, during = served(client)[hub], results["answered"]
            wait_until(lambda: results["answered"] >= during + 8, f"{other} to answer", pause)
            require(served(client)[hub] == before, f"{hub} got searches while it was out")
            wait_until(
                lambda: running_pid(run_dir, hub) not in (None, stopped),
                "the hub to start again",
                pause,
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
    refuse_unsafe(run_dir)
    releases = published_releases(run_dir)
    with http_client(timeout=90) as client:
        try:
            check_routes(client, releases)
            pause = stop_on_signals()  # from here on, a hub can be out of service
            check_losing_a_hub(client, run_dir, pause, planned=True)
            check_losing_a_hub(client, run_dir, pause, planned=False)
            metrics = client.get(f"{STATS}/metrics").text
            require("haproxy_server_status" in metrics, "no metrics")
            print("ok  HAProxy serves metrics for Prometheus")
        except Exception as exc:
            raise SystemExit(f"FAILED  {describe(exc)}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("command", choices=("up", "check"))
    parser.add_argument("--run-dir", type=Path, default=HERE / ".run", help="logs and pid files")
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    if args.command == "up":
        up(run_dir)
    else:
        check(run_dir)


if __name__ == "__main__":
    main()
