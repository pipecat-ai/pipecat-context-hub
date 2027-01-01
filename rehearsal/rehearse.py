"""Run the global hub's first hop on one machine: HAProxy in front of several hubs.

up      start the hubs and HAProxy, restart a hub that exits, stop all on Ctrl-C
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
    ("hub_1_18/a", "1.18", 8118),
    ("hub_1_19/a", "1.19", 8119),
    ("hub_1_19/b", "1.19", 8129),
)
ROUTES = {"/1.18/mcp": "1.18", "/1.19/mcp": "1.19", "/latest/mcp": "1.19"}
# A class that Pipecat 1.19 added.
NEW_IN_1_19 = "S3RecordingStorage"
START_SECS = 120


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


def indexed_version(client: httpx.Client, url: str) -> str:
    """The Pipecat release that the hub at *url* has indexed, such as ``1.19.0``."""
    status = call(client, url, "get_hub_status", {})
    return str(status["indexed_framework_version"]).removeprefix("v")


def is_release_of(version: str, release: str) -> bool:
    return release.split(".")[:2] == version.split(".")


def server_states(client: httpx.Client) -> dict[str, str]:
    """What HAProxy thinks of each hub, such as ``{"hub_1_19/a": "UP"}``."""
    rows = csv.DictReader(io.StringIO(client.get(f"{STATS}/;csv").text.removeprefix("# ")))
    return {
        f"{row['pxname']}/{row['svname']}": row["status"]
        for row in rows
        if row["svname"] not in ("FRONTEND", "BACKEND")
    }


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


def hub_environment(index: Path, run_dir: Path) -> dict[str, str]:
    """This environment, without any hub setting of the user's, for a hub on *index*."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PIPECAT_HUB_")}
    env["PIPECAT_HUB_DATA_DIR"] = str(index)
    env["PIPECAT_HUB_CONFIG_FILE"] = str(run_dir / "no-config.toml")
    return env


def start_hub(name: str, port: int, index: Path, run_dir: Path) -> subprocess.Popen[bytes]:
    file_name = name.replace("/", "_")
    with (run_dir / f"{file_name}.log").open("ab") as log:
        process = subprocess.Popen(
            [
                str(Path(sys.executable).with_name("pipecat-context-hub")),
                *("serve", "--transport", "http", "--port", str(port)),
            ],
            cwd=run_dir,  # no .env here
            env=hub_environment(index, run_dir),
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


def up(indexes: dict[str, Path], run_dir: Path) -> None:
    missing = {version for _, version, _ in HUBS} - indexes.keys()
    if missing:
        raise SystemExit(f"Pass --index VERSION=DIR for: {', '.join(sorted(missing))}")
    for version, index in indexes.items():
        if not index.is_dir():
            raise SystemExit(f"The {version} index {index} is not a directory.")
    haproxy = shutil.which("haproxy")
    if haproxy is None:
        raise SystemExit("haproxy is not installed (macOS: brew install haproxy).")
    run_dir.mkdir(parents=True, exist_ok=True)

    def stop(_sig: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    hubs: dict[str, subprocess.Popen[bytes]] = {}
    proxy: subprocess.Popen[bytes] | None = None
    try:
        for name, version, port in HUBS:
            hubs[name] = start_hub(name, port, indexes[version], run_dir)
        with httpx.Client(timeout=30) as client:
            for name, version, port in HUBS:

                def answers(name: str = name, port: int = port) -> bool:
                    if hubs[name].poll() is not None:
                        raise SystemExit(f"{name} exited. See the logs in {run_dir}.")
                    return bool(indexed_version(client, f"http://127.0.0.1:{port}/mcp"))

                wait_until(answers, name)
                release = indexed_version(client, f"http://127.0.0.1:{port}/mcp")
                if not is_release_of(version, release):
                    raise SystemExit(f"The {version} index holds Pipecat {release}.")
                print(f"{name}: Pipecat {release} on port {port}")
            # The map's path in haproxy.cfg is relative to the working directory.
            proxy = subprocess.Popen(
                [haproxy, "-db", "-f", "haproxy.cfg"],
                cwd=HERE,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            wait_until(
                lambda: set(server_states(client).values()) == {"UP"}, "HAProxy to see every hub"
            )
        print(f"Ready: {', '.join(FRONT + route for route in ROUTES)}", flush=True)
        while proxy.poll() is None:
            for name, version, port in HUBS:
                if hubs[name].poll() is not None:
                    print(f"{name} exited ({hubs[name].returncode}); starting it again", flush=True)
                    hubs[name] = start_hub(name, port, indexes[version], run_dir)
            time.sleep(1)
        raise SystemExit(f"HAProxy exited ({proxy.returncode}).")
    except KeyboardInterrupt:
        print("Stopping.")
    finally:
        # The proxy goes first, so that it reports no hub as failed.
        stop_all([proxy] if proxy is not None else [])
        stop_all(list(hubs.values()))


# -- check ---------------------------------------------------------------------


def check_routes(client: httpx.Client) -> None:
    for route, version in ROUTES.items():
        release = indexed_version(client, FRONT + route)
        assert is_release_of(version, release), f"{route} answered from Pipecat {release}"
        hits = call(client, FRONT + route, "search_api", {"query": NEW_IN_1_19})["hits"]
        found = any(NEW_IN_1_19 in json.dumps(hit) for hit in hits)
        assert found == (version == "1.19"), f"{route}: {NEW_IN_1_19} found: {found}"
        print(f"ok  {route} is Pipecat {release}; finds {NEW_IN_1_19}: {found}")
    for path in ("/1.17/mcp", "/mcp", "/", "/1.19/mcp/x"):
        status = client.post(FRONT + path, json={}).status_code
        assert status == 404, f"{path} gave {status}"
    print("ok  an address that does not exist gets 404")


def check_losing_a_hub(client: httpx.Client, run_dir: Path, sig: signal.Signals) -> None:
    """Stop one of the two 1.19 hubs while four clients search through the proxy."""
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
        os.kill(int((run_dir / "hub_1_19_a.pid").read_text()), sig)
        wait_until(lambda: server_states(client)["hub_1_19/a"] != "UP", "the hub to go down", 30)
        during = results["answered"]
        wait_until(lambda: results["answered"] >= during + 8, "the other hub to answer")
        wait_until(lambda: server_states(client)["hub_1_19/a"] == "UP", "the hub to come back")
        back = results["answered"]
        wait_until(lambda: results["answered"] >= back + 8, "searches with both hubs")
    finally:
        stop.set()
        for thread in clients:
            thread.join()
    failed = {text: count for text, count in results.items() if text != "answered"}
    # A killed hub loses the searches it was running: at most one for each client.
    allowed = 0 if sig == signal.SIGTERM else len(clients)
    assert sum(failed.values()) <= allowed, f"{sig.name}: failed searches: {failed}"
    print(f"ok  {sig.name} to a hub under load: {results['answered']} answered, failed: {failed}")


def check(run_dir: Path) -> None:
    with httpx.Client(timeout=90) as client:
        try:
            check_routes(client)
            check_losing_a_hub(client, run_dir, signal.SIGTERM)
            check_losing_a_hub(client, run_dir, signal.SIGKILL)
            metrics = client.get(f"{STATS}/metrics").text
            assert "haproxy_server_status" in metrics, "no metrics"
            print("ok  HAProxy serves metrics for Prometheus")
        except (AssertionError, RuntimeError, httpx.HTTPError) as exc:
            raise SystemExit(f"FAILED  {exc}") from exc


def index_argument(text: str) -> tuple[str, Path]:
    version, separator, path = text.partition("=")
    if not separator or not path:
        raise argparse.ArgumentTypeError("use VERSION=DIR")
    return version, Path(path).expanduser().resolve()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("command", choices=("up", "check"))
    parser.add_argument("--index", action="append", type=index_argument, default=[])
    parser.add_argument("--run-dir", type=Path, default=HERE / ".run", help="logs and pid files")
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    if args.command == "up":
        up(dict(args.index), run_dir)
    else:
        check(run_dir)


if __name__ == "__main__":
    main()
