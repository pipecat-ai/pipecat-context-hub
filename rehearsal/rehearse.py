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
HUB = str(Path(sys.executable).with_name("pipecat-context-hub"))


# -- calling a hub -------------------------------------------------------------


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


def pid_file(run_dir: Path, name: str) -> Path:
    return run_dir / f"{name.replace('/', '_')}.pid"


def running_pid(run_dir: Path, hub: str) -> int | None:
    """The process that is *hub* at this moment. `up` deletes the file when a hub exits."""
    try:
        return int(pid_file(run_dir, hub).read_text())
    except FileNotFoundError:
        return None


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
                return
        except httpx.HTTPError:
            pass  # not listening yet
        if time.monotonic() > deadline:
            raise SystemExit(f"Gave up after {secs:.0f} s waiting for {what}.")
        pause(0.2)


# -- up ------------------------------------------------------------------------


def hub_environment(run_dir: Path, version: str | None = None) -> dict[str, str]:
    """This environment, with no hub setting of the user's except the database."""
    url = os.environ.get(DATABASE_URL_ENV)
    if not url:
        raise SystemExit(f"Set {DATABASE_URL_ENV} to the database that `builds create` filled.")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PIPECAT_HUB_")}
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


def supervise(processes: Processes, run_dir: Path, pause: Callable[[float], None]) -> None:
    """Start each hub that exits again, after RESTART_SECS, until HAProxy exits."""
    restart_at: dict[str, float] = {}
    while processes["haproxy"].poll() is None:
        for name, version, port in HUBS:
            if processes[name].poll() is None:
                continue
            if name not in restart_at:
                pid_file(run_dir, name).unlink(missing_ok=True)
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


def refuse_ports_in_use(run_dir: Path) -> None:
    """Exit if something listens where a hub or HAProxy should.

    A hub left from an earlier run would answer for the new one, which cannot start, and
    HAProxy shares its port with another HAProxy without an error.
    """
    used = []
    for port in (*PROXY_PORTS, *(port for _, _, port in HUBS)):
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                used.append(str(port))
    if used:
        raise SystemExit(
            f"Already in use: port {', '.join(used)}. If an earlier run left its hubs "
            f"behind, their process ids are in {run_dir}/*.pid."
        )


def up(run_dir: Path) -> None:
    haproxy = shutil.which("haproxy")
    if haproxy is None:
        raise SystemExit("haproxy is not installed (macOS: brew install haproxy).")
    refuse_ports_in_use(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    releases = published_releases(run_dir)
    missing = {version for _, version, _ in HUBS} - releases.keys()
    if missing:
        raise SystemExit(f"Not in the database yet: {', '.join(sorted(missing))}")

    pause = stop_on_signals()
    processes: Processes = {}

    def all_run() -> bool:
        exited = [name for name, process in processes.items() if process.poll() is not None]
        if exited:
            raise SystemExit(f"{', '.join(exited)} exited. See above, or the logs in {run_dir}.")
        return True

    try:
        for name, version, port in HUBS:
            start_hub(processes, name, version, port, run_dir)
        # A stop request waits for a running call, so the timeout is short.
        with httpx.Client(timeout=5) as client:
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
                env={**os.environ, "REHEARSAL_RUN_DIR": str(run_dir)},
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
        # The proxy goes first, so that it reports no hub as failed.
        proxy = processes.pop("haproxy", None)
        stop_all({"haproxy": proxy} if proxy is not None else {}, run_dir)
        stop_all(processes, run_dir)


# -- check ---------------------------------------------------------------------


def describe(exc: BaseException) -> str:
    return str(exc).partition("\n")[0] or repr(exc)


def check_routes(client: httpx.Client, releases: dict[str, tuple[str, int]]) -> None:
    # An address of two hubs shows the version of only one of them.
    for _, version, port in HUBS:
        check_version(client, f"http://127.0.0.1:{port}/mcp", version, releases)
    for route, version in ROUTES.items():
        check_version(client, FRONT + route, version, releases)
        release, ahead = releases[version]
        if version not in ("latest", "head"):
            assert release.split(".")[:2] == version.split("."), f"{route}: Pipecat {release}"
        hits = call(client, FRONT + route, "search_api", {"query": NEW_IN_1_19})["hits"]
        found = any(NEW_IN_1_19 in json.dumps(hit) for hit in hits)
        assert found == (version != "1.18"), f"{route}: {NEW_IN_1_19} found: {found}"
        past = f" and {ahead} commits" if ahead else ""
        print(f"ok  {route} is Pipecat {release}{past}; finds {NEW_IN_1_19}: {found}")
    for path in ("/1.17/mcp", "/mcp", "/", "/1.19/mcp/x"):
        status = client.post(FRONT + path, json={}).status_code
        assert status == 404, f"{path} gave {status}"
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


def signal_hub(run_dir: Path, hub: str, sig: signal.Signals) -> int:
    """Send *sig* to the process of *hub*, and return its id."""
    pid = running_pid(run_dir, hub)
    try:
        if pid is not None:
            os.kill(pid, sig)
            return pid
    except ProcessLookupError:
        pass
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
        with httpx.Client(timeout=90) as own:
            while not stop.is_set():
                try:
                    call(own, f"{FRONT}/latest/mcp", "search_api", {"query": "voice activity"})
                    results["answered"] += 1
                except Exception as exc:  # anything else than an answer is a failed search
                    results[describe(exc)] += 1

    def lose_the_hub() -> None:
        stopped = signal_hub(run_dir, hub, signal.SIGTERM if planned else signal.SIGKILL)
        wait_until(
            lambda: servers(client)[hub]["status"].startswith("DOWN"), "it to go down", pause, 30
        )
        during = results["answered"]
        wait_until(lambda: results["answered"] >= during + 8, "the other hub to answer", pause)
        wait_until(
            lambda: running_pid(run_dir, hub) not in (None, stopped),
            "the hub to start again",
            pause,
        )

    def served() -> dict[str, int]:
        """Requests that each hub got from clients. Health checks don't count."""
        figures = servers(client)
        return {name: int(figures[name]["stot"]) for name in (hub, other)}

    clients = [threading.Thread(target=search) for _ in range(4)]
    for thread in clients:
        thread.start()
    try:
        wait_until(lambda: results["answered"] >= 8, "searches to run", pause)
        if planned:
            with drained(run_dir, hub):
                wait_until(
                    lambda: servers(client)[hub]["scur"] == "0", "its searches to end", pause, 30
                )
                lose_the_hub()
        else:
            lose_the_hub()
        wait_until(lambda: servers(client)[hub]["status"] == "UP", "the hub to come back", pause)
        back = served()
        # More than the failures allowed below, so a hub that only fails cannot pass.
        wait_until(
            lambda: all(count >= back[name] + 8 for name, count in served().items()),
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
    assert sum(failed.values()) <= allowed, f"{what}: failed searches: {failed}"
    print(f"ok  {what} under load: {results['answered']} answered, failed: {failed}")


def check(run_dir: Path) -> None:
    if not run_dir.is_dir():
        raise SystemExit(f"{run_dir} does not exist. Run `up` first, with the same --run-dir.")
    releases = published_releases(run_dir)
    with httpx.Client(timeout=90) as client:
        try:
            check_routes(client, releases)
            pause = stop_on_signals()  # from here on, a hub can be out of service
            check_losing_a_hub(client, run_dir, pause, planned=True)
            check_losing_a_hub(client, run_dir, pause, planned=False)
            metrics = client.get(f"{STATS}/metrics").text
            assert "haproxy_server_status" in metrics, "no metrics"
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
