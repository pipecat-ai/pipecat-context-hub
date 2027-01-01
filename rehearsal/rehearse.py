"""Run several hubs behind HAProxy on one machine.

up      start the hubs and HAProxy, restart a hub that exits, stop all on Ctrl-C
        or when the terminal closes
check   test the running setup: routing, versions, and losing a hub under load

See README.md in this directory.
"""

from __future__ import annotations

import argparse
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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

HERE = Path(__file__).resolve().parent
FRONT = "http://127.0.0.1:8080"
STATS = "http://127.0.0.1:8404"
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
PROXY_PORTS = (8080, 8404)
# A class that Pipecat 1.19 added.
NEW_IN_1_19 = "S3RecordingStorage"
START_SECS = 120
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


def indexed_release(client: httpx.Client, url: str) -> tuple[str, bool]:
    """The Pipecat release that the hub at *url* answers from, and whether it is past it."""
    status = call(client, url, "get_hub_status", {})
    release = str(status["indexed_framework_version"]).removeprefix("v")
    return release, bool(status["indexed_framework_commits_ahead"])


def published_releases(run_dir: Path) -> dict[str, str]:
    """The Pipecat release of each version in the database, ``latest`` included."""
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
        name: str(entry["pipecat_version"])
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
        control.connect(str(run_dir / "haproxy.sock"))
        control.sendall(f"set server {hub} state {state}\n".encode())
        if answer := control.recv(1000).strip():
            raise RuntimeError(answer.decode())


def wait_until(condition: Callable[[], bool], what: str, secs: float = START_SECS) -> None:
    deadline = time.monotonic() + secs
    while True:
        try:
            if condition():
                return
        except httpx.HTTPError:
            pass  # not listening yet
        if time.monotonic() > deadline:
            raise SystemExit(f"Gave up after {secs:.0f} s waiting for {what}.")
        time.sleep(0.2)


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


def start_hub(name: str, version: str, port: int, run_dir: Path) -> subprocess.Popen[bytes]:
    file_name = name.replace("/", "_")
    with (run_dir / f"{file_name}.log").open("ab") as log:
        process = subprocess.Popen(
            [HUB, "serve", "--transport", "http", "--port", str(port)],
            cwd=run_dir,  # no .env here
            env=hub_environment(run_dir, version),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,  # Ctrl-C reaches it through stop_all only
        )
    (run_dir / f"{file_name}.pid").write_text(str(process.pid))
    return process


def stop_all(processes: list[subprocess.Popen[bytes]]) -> None:
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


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


def stop_on_signals() -> None:
    """Raise KeyboardInterrupt for Ctrl-C, SIGTERM and a closed terminal, but only once.

    A closing terminal can send more than one signal. A second one must not interrupt
    `stop_all`, because the hubs are in sessions of their own and would stay.
    """
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def stop(_sig: int, _frame: object) -> None:
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        raise KeyboardInterrupt

    for sig in signals:
        if signal.getsignal(sig) != signal.SIG_IGN:  # nohup ignores SIGHUP on purpose
            signal.signal(sig, stop)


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

    stop_on_signals()
    hubs: dict[str, subprocess.Popen[bytes]] = {}
    proxy: subprocess.Popen[bytes] | None = None
    try:
        for name, version, port in HUBS:
            hubs[name] = start_hub(name, version, port, run_dir)
        with httpx.Client(timeout=30) as client:
            for name, version, port in HUBS:

                def answers(name: str = name, port: int = port) -> bool:
                    if hubs[name].poll() is not None:
                        raise SystemExit(f"{name} exited. See the logs in {run_dir}.")
                    return bool(indexed_release(client, f"http://127.0.0.1:{port}/mcp"))

                wait_until(answers, name)
                print(f"{name}: answers for {version} on port {port}")
            # The map's path in haproxy.cfg is relative to the working directory.
            proxy = subprocess.Popen(
                [haproxy, "-db", "-f", "haproxy.cfg"],
                cwd=HERE,
                env={**os.environ, "REHEARSAL_RUN_DIR": str(run_dir)},
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            wait_until(
                lambda: {row["status"] for row in servers(client).values()} == {"UP"},
                "HAProxy to see every hub",
            )
        print(f"Ready: {', '.join(FRONT + route for route in ROUTES)}", flush=True)
        while proxy.poll() is None:
            for name, version, port in HUBS:
                if hubs[name].poll() is not None:
                    print(f"{name} exited ({hubs[name].returncode}); starting it again", flush=True)
                    hubs[name] = start_hub(name, version, port, run_dir)
            time.sleep(1)
        raise SystemExit(f"HAProxy exited ({proxy.returncode}).")
    except KeyboardInterrupt:
        print("Stopping.")
    finally:
        # The proxy goes first, so that it reports no hub as failed.
        stop_all([proxy] if proxy is not None else [])
        stop_all(list(hubs.values()))


# -- check ---------------------------------------------------------------------


def check_routes(client: httpx.Client, releases: dict[str, str]) -> None:
    for route, version in ROUTES.items():
        release, ahead = indexed_release(client, FRONT + route)
        expected = (releases[version], version == "head")
        assert (release, ahead) == expected, f"{route}: {(release, ahead)}, not {expected}"
        if version not in ("latest", "head"):
            assert release.split(".")[:2] == version.split("."), f"{route}: Pipecat {release}"
        hits = call(client, FRONT + route, "search_api", {"query": NEW_IN_1_19})["hits"]
        found = any(NEW_IN_1_19 in json.dumps(hit) for hit in hits)
        assert found == (version != "1.18"), f"{route}: {NEW_IN_1_19} found: {found}"
        past = ", and newer code" if ahead else ""
        print(f"ok  {route} is Pipecat {release}{past}; finds {NEW_IN_1_19}: {found}")
    for path in ("/1.17/mcp", "/mcp", "/", "/1.19/mcp/x"):
        status = client.post(FRONT + path, json={}).status_code
        assert status == 404, f"{path} gave {status}"
    print("ok  an address that does not exist gets 404")


def check_losing_a_hub(client: httpx.Client, run_dir: Path, *, planned: bool) -> None:
    """Stop one of the two hubs of /latest while four clients search through the proxy.

    *planned*: as it should be done, which takes the hub out of service first. A hub that
    just gets SIGTERM can still be sent a request on an open connection while it closes.
    """
    hub = "hub_latest/a"

    def pid() -> int:
        return int((run_dir / "hub_latest_a.pid").read_text())

    def is_up() -> bool:
        return servers(client)[hub]["status"] == "UP"

    results: Counter[str] = Counter()
    stop = threading.Event()

    def search() -> None:
        with httpx.Client(timeout=90) as own:
            while not stop.is_set():
                try:
                    call(own, f"{FRONT}/latest/mcp", "search_api", {"query": "voice activity"})
                    results["answered"] += 1
                except (httpx.HTTPError, RuntimeError) as exc:
                    results[str(exc).splitlines()[0]] += 1

    clients = [threading.Thread(target=search) for _ in range(4)]
    for thread in clients:
        thread.start()
    try:
        wait_until(lambda: results["answered"] >= 8, "searches to run")
        stopped = pid()
        if planned:
            set_state(run_dir, hub, "drain")
            wait_until(lambda: servers(client)[hub]["scur"] == "0", "its searches to end", 30)
        os.kill(stopped, signal.SIGTERM if planned else signal.SIGKILL)
        wait_until(lambda: servers(client)[hub]["status"].startswith("DOWN"), "it to go down", 30)
        during = results["answered"]
        wait_until(lambda: results["answered"] >= during + 8, "the other hub to answer")
        wait_until(lambda: pid() != stopped, "the hub to start again")
        if planned:
            set_state(run_dir, hub, "ready")
        wait_until(is_up, "the hub to come back")
        back = results["answered"]
        wait_until(lambda: results["answered"] >= back + 8, "searches with both hubs")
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
    releases = published_releases(run_dir)
    with httpx.Client(timeout=90) as client:
        try:
            check_routes(client, releases)
            check_losing_a_hub(client, run_dir, planned=True)
            check_losing_a_hub(client, run_dir, planned=False)
            metrics = client.get(f"{STATS}/metrics").text
            assert "haproxy_server_status" in metrics, "no metrics"
            print("ok  HAProxy serves metrics for Prometheus")
        except (AssertionError, RuntimeError, httpx.HTTPError) as exc:
            raise SystemExit(f"FAILED  {exc}") from exc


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
