"""`serve --transport http` with real processes and sockets."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from huggingface_hub.constants import HF_HUB_CACHE

from pipecat_context_hub.server.search_limit import BUSY_MESSAGE, STOPPING_MESSAGE
from pipecat_context_hub.shared.index_lock import (
    REFRESH_IN_PROGRESS_MESSAGE,
    REFRESH_LOCK,
    IndexLock,
)
from tests.integration.test_mcp_v2_compat import EXPECTED_TOOL_SCHEMAS, seeded_home

__all__ = ["seeded_home"]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and index")

LAUNCHER = Path(__file__).with_name("_http_launcher.py")
LEGACY = "2025-11-25"
MODERN = "2026-07-28"
ERAS = (LEGACY, MODERN)
STARTUP_SECS = 90
REQUEST_SECS = 45


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until(condition: Callable[[], bool], what: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.02)


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: str

    def json(self) -> dict[str, Any]:
        return json.loads(self.body)

    @property
    def text(self) -> str:
        """The text of a tool result."""
        return str(self.json()["result"]["content"][0]["text"])

    @property
    def is_error(self) -> bool:
        return bool(self.json()["result"].get("isError"))


def _message(era: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    params = dict(params or {})
    if era == MODERN:
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        }
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def _headers(era: str, method: str, name: str | None = None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": era,
    }
    if era == MODERN:
        headers["Mcp-Method"] = method
        if name is not None:
            headers["Mcp-Name"] = name
    return headers


class Pending:
    """A tool call sent on its own thread, whose reply is collected later."""

    def __init__(self, send: Callable[[], Reply]) -> None:
        self._reply: Reply | None = None
        self._error: BaseException | None = None

        def run() -> None:
            try:
                self._reply = send()
            except BaseException as exc:  # reported by result()
                self._error = exc

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def done(self) -> bool:
        return not self._thread.is_alive()

    def result(self, timeout: float = 30) -> Reply:
        self._thread.join(timeout)
        assert not self._thread.is_alive(), "no reply in time"
        if self._error is not None:
            raise self._error
        assert self._reply is not None
        return self._reply


class Hub:
    """One `serve --transport http` child process."""

    def __init__(
        self,
        home: Path,
        control: Path,
        *args: str,
        port: int | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.control = control
        self.port = port if port is not None else _free_port()
        self.log_path = control / "output.log"
        child_env = {k: v for k, v in os.environ.items() if not k.startswith("PIPECAT_HUB_")}
        child_env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                # HOME moves, the downloaded models do not.
                "HF_HUB_CACHE": str(HF_HUB_CACHE),
                "PIPECAT_HUB_CONFIG_FILE": str(control / "no-config.toml"),
                "PIPECAT_HUB_RERANKER_ENABLED": "0",
                "PIPECAT_HUB_WARMUP": "0",
                "HUB_TEST_CONTROL": str(control),
            }
        )
        child_env.update(env or {})
        with self.log_path.open("wb") as log:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    str(LAUNCHER),
                    "serve",
                    "--transport",
                    "http",
                    "--port",
                    str(self.port),
                    *args,
                ],
                cwd=control,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=child_env,
            )

    def log(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def fail(self, why: str) -> None:
        raise AssertionError(f"{why}\n--- server output ---\n{self.log()[-8000:]}")

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)

    def marker(self, name: str) -> bool:
        return (self.control / name).exists()

    def closes(self) -> list[str]:
        path = self.control / "closes"
        return path.read_text(encoding="utf-8").split() if path.exists() else []

    def wait_marker(self, name: str, timeout: float = STARTUP_SECS) -> None:
        def ready() -> bool:
            if self.marker(name):
                return True
            if self.process.poll() is not None:
                self.fail(f"server exited with {self.process.returncode} before {name!r}")
            return False

        try:
            _wait_until(ready, name, timeout)
        except AssertionError as exc:
            self.fail(str(exc))

    def release(self, name: str) -> None:
        (self.control / f"release-{name}").touch()

    def wait_ready(self) -> Hub:
        deadline = time.monotonic() + STARTUP_SECS
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.fail(f"server exited with {self.process.returncode} during startup")
            try:
                if self.request(LEGACY, "tools/list", timeout=5).status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.1)
        self.fail("server did not answer in time")
        return self

    def wait_exit(self, timeout: float) -> int:
        try:
            return self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"server still running after {timeout}s")
            raise

    def exits_cleanly(self, timeout: float) -> None:
        code = self.wait_exit(timeout)
        if code != 0:
            self.fail(f"expected exit 0, got {code}")

    # -- HTTP ---------------------------------------------------------------

    def send(
        self,
        method: str,
        body: bytes | None,
        headers: dict[str, str],
        timeout: float = REQUEST_SECS,
    ) -> Reply:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, "/mcp", body=body, headers=headers)
            response = connection.getresponse()
            return Reply(
                response.status,
                {key.lower(): value for key, value in response.getheaders()},
                response.read().decode("utf-8"),
            )
        finally:
            connection.close()

    def request(
        self,
        era: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: float = REQUEST_SECS,
    ) -> Reply:
        name = (params or {}).get("name")
        headers = _headers(era, method, name) | (extra_headers or {})
        body = json.dumps(_message(era, method, params)).encode()
        return self.send("POST", body, headers, timeout)

    def call(self, tool: str, arguments: dict[str, Any], era: str = LEGACY) -> Reply:
        reply = self.request(era, "tools/call", {"name": tool, "arguments": arguments})
        if reply.status != 200:
            self.fail(f"{tool} answered {reply.status}: {reply.body}")
        return reply

    def search(self, query: str = "seed record", era: str = LEGACY) -> Reply:
        return self.call("search_docs", {"query": query}, era)

    def open_request(self, raw: bytes) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall(raw)
        return sock

    def raw_post(self, payload: dict[str, Any], era: str = LEGACY) -> socket.socket:
        """Send a request and leave the reply unread, so the client can vanish."""
        body = json.dumps(payload).encode()
        name = payload["params"].get("name")
        headers = _headers(era, payload["method"], name)
        head = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
        return self.open_request(
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n{head}"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

    def held_search_socket(self, name: str, era: str = LEGACY) -> socket.socket:
        arguments = {"query": f"seed HOLD-{name}"}
        sock = self.raw_post(
            _message(era, "tools/call", {"name": "search_docs", "arguments": arguments}), era
        )
        self.wait_marker(f"started-{name}", timeout=30)
        return sock

    def held_search(self, name: str) -> Pending:
        pending = Pending(lambda: self.search(f"seed HOLD-{name}"))
        self.wait_marker(f"started-{name}", timeout=30)
        return pending


HubFactory = Callable[..., Hub]


@pytest.fixture
def start_hub(seeded_home: Path, tmp_path: Path) -> Iterator[HubFactory]:
    """Start servers for one test; kill whatever is left afterwards."""
    hubs: list[Hub] = []

    def start(*args: str, port: int | None = None, env: dict[str, str] | None = None) -> Hub:
        control = tmp_path / f"hub{len(hubs)}"
        control.mkdir()
        hubs.append(Hub(seeded_home, control, *args, port=port, env=env))
        return hubs[-1]

    yield start
    for hub in hubs:
        hub.kill()


@pytest.fixture(scope="module")
def shared_hub(seeded_home: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Hub]:
    """One loopback server with two public hosts, for tests that leave it running."""
    hub = Hub(
        seeded_home,
        tmp_path_factory.mktemp("shared_hub"),
        "--allowed-host",
        "hub.example.com",
        "--allowed-host",
        "other.example.com:8443",
    )
    try:
        yield hub.wait_ready()
    finally:
        hub.kill()


# -- Protocol ----------------------------------------------------------------


@pytest.mark.parametrize("era", ERAS)
def test_search_without_a_handshake_and_without_a_session(shared_hub: Hub, era: str) -> None:
    reply = shared_hub.search(era=era)

    assert not reply.is_error, reply.body
    assert "docs.pipecat.ai/seed" in reply.text
    assert reply.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in reply.headers


@pytest.mark.parametrize("mode", ["legacy", MODERN])
async def test_sdk_client_completes_a_search(shared_hub: Hub, mode: str) -> None:
    from mcp import Client

    async with Client(f"http://127.0.0.1:{shared_hub.port}/mcp", mode=mode) as client:
        listed = await client.list_tools()
        result = await client.call_tool("search_docs", {"query": "seed record"})

    assert {tool.name for tool in listed.tools} == set(EXPECTED_TOOL_SCHEMAS)
    assert not result.is_error
    assert "docs.pipecat.ai/seed" in getattr(result.content[0], "text", "")


def test_a_client_initialised_on_one_process_can_call_another(
    shared_hub: Hub, start_hub: HubFactory
) -> None:
    second = start_hub().wait_ready()
    initialized = shared_hub.request(
        LEGACY,
        "initialize",
        {
            "protocolVersion": LEGACY,
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    )
    assert initialized.status == 200
    assert initialized.json()["result"]["serverInfo"]["name"] == "pipecat-context-hub"
    assert "mcp-session-id" not in initialized.headers

    assert "docs.pipecat.ai/seed" in second.search().text


@pytest.mark.parametrize("era", ERAS)
def test_notification_is_accepted(shared_hub: Hub, era: str) -> None:
    payload = {"jsonrpc": "2.0", "method": "notifications/initialized"}

    reply = shared_hub.send(
        "POST", json.dumps(payload).encode(), _headers(era, "notifications/initialized")
    )

    assert reply.status == 202, reply.body


def test_get_is_refused_for_the_new_protocol(shared_hub: Hub) -> None:
    headers = {"Accept": "text/event-stream", "MCP-Protocol-Version": MODERN}

    assert shared_hub.send("GET", None, headers).status == 405


def test_idle_connection_outlives_a_clients_own_idle_limit(shared_hub: Hub) -> None:
    """The load benchmark lost a request on a connection closed after 5 s idle."""
    connection = http.client.HTTPConnection("127.0.0.1", shared_hub.port, timeout=10)
    connection.connect()
    # Otherwise http.client reconnects silently after an answer that closes the
    # connection, and this test would pass without any idle connection.
    connection.auto_open = 0
    try:
        for pause in (6.5, 0):
            body = json.dumps(_message(MODERN, "tools/list"))
            connection.request("POST", "/mcp", body, _headers(MODERN, "tools/list"))
            response = connection.getresponse()
            assert response.status == 200
            response.read()
            time.sleep(pause)
    finally:
        connection.close()


def test_get_opens_an_event_stream_for_the_old_protocol(shared_hub: Hub) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", shared_hub.port, timeout=10)
    try:
        connection.request(
            "GET",
            "/mcp",
            headers={"Accept": "text/event-stream", "MCP-Protocol-Version": LEGACY},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("content-type", "").startswith("text/event-stream")
    finally:
        connection.close()


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "evil.example.com"}, 421),
        ({"Host": "other.example.com"}, 421),
        ({"Host": "other.example.com:9"}, 421),
        ({"Origin": "http://evil.example.com"}, 403),
        ({"Host": "hub.example.com"}, 200),
        ({"Host": "hub.example.com:8123"}, 200),
        ({"Host": "other.example.com:8443"}, 200),
        ({"Host": "localhost"}, 200),
        # Host names ignore case.
        ({"Host": "Hub.Example.COM", "Origin": "https://Hub.Example.COM"}, 200),
        ({"Host": "Evil.Example.com"}, 421),
        # A proxy that keeps the public Host and the browser's Origin.
        ({"Host": "hub.example.com", "Origin": "https://hub.example.com"}, 200),
        ({"Host": "other.example.com:8443", "Origin": "https://other.example.com:8443"}, 200),
    ],
)
def test_host_and_origin_status_codes(
    shared_hub: Hub, era: str, headers: dict[str, str], status: int
) -> None:
    reply = shared_hub.request(era, "tools/list", extra_headers=headers)

    assert reply.status == status, reply.body


@pytest.mark.parametrize("era", ERAS)
def test_oversized_body_is_refused(shared_hub: Hub, era: str) -> None:
    head = "".join(f"{k}: {v}\r\n" for k, v in _headers(era, "tools/list").items())
    # Only the declared length is sent: the answer must not wait for the body.
    sock = shared_hub.open_request(
        f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}"
        f"Content-Length: {5 * 1024 * 1024}\r\n\r\n".encode()
    )
    with sock:
        status_line = sock.recv(64).split(b"\r\n")[0]

    assert b" 413 " in status_line


@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/other"])
@pytest.mark.parametrize(
    ("repeated", "status"),
    [
        ("Host: 127.0.0.1\r\nHost: evil.example.com\r\n", b" 400 "),
        ("Host: evil.example.com\r\nHost: 127.0.0.1\r\n", b" 400 "),
        (
            "Host: 127.0.0.1\r\nOrigin: http://127.0.0.1\r\nOrigin: http://evil.example.com\r\n",
            b" 403 ",
        ),
        (
            "Host: 127.0.0.1\r\nOrigin: http://evil.example.com\r\nOrigin: http://127.0.0.1\r\n",
            b" 403 ",
        ),
    ],
)
def test_repeated_host_or_origin_is_refused(
    shared_hub: Hub, path: str, repeated: str, status: bytes
) -> None:
    body = json.dumps(_message(LEGACY, "tools/list")).encode()
    head = "".join(f"{k}: {v}\r\n" for k, v in _headers(LEGACY, "tools/list").items())
    with shared_hub.open_request(
        f"POST {path} HTTP/1.1\r\n{repeated}{head}Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    ) as sock:
        assert status in sock.recv(64).split(b"\r\n")[0]


@pytest.mark.parametrize("era", ERAS)
def test_a_body_just_under_the_limit_is_read(shared_hub: Hub, era: str) -> None:
    """The header limit must not apply to the body."""
    padding = "x" * (4 * 1024 * 1024 - 2048)

    reply = shared_hub.request(era, "tools/list", {"padding": padding})

    assert reply.status == 200, reply.body[:500]


@pytest.mark.parametrize("era", ERAS)
def test_pipelined_requests_are_all_answered(shared_hub: Hub, era: str) -> None:
    head = "".join(f"{k}: {v}\r\n" for k, v in _headers(era, "tools/list").items())
    raw = b""
    for number in range(20):
        body = json.dumps(_message(era, "tools/list") | {"id": f"request-{number}"}).encode()
        raw += (
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
    received = b""
    with shared_hub.open_request(raw) as sock:
        while received.count(b'"id":"request-') < 20:
            chunk = sock.recv(65536)
            assert chunk, "the connection closed early"
            received += chunk

    order = [received.index(f'"id":"request-{number}"'.encode()) for number in range(20)]
    assert order == sorted(order)
    assert received.count(b"HTTP/1.1 200 ") == 20


def test_query_text_is_not_logged(shared_hub: Hub) -> None:
    marker = "zebrafinch7319"
    for era in ERAS:
        shared_hub.search(f"{marker} pipeline", era=era)
        headers = _headers(era, "tools/call", "search_docs")
        # Malformed requests are where libraries tend to log the body.
        shared_hub.send("POST", f'{{"query": "{marker}'.encode(), headers)
        shared_hub.send("POST", json.dumps([{"query": marker}]).encode(), headers)
        shared_hub.send("POST", json.dumps({"id": 1, "query": marker}).encode(), headers)
        shared_hub.request(
            era, "tools/call", {"name": "search_docs", "arguments": {"limit": marker}}
        )
        shared_hub.raw_post(
            _message(era, "tools/call", {"name": "search_docs", "arguments": {"query": marker}}),
            era,
        ).close()
    time.sleep(1.0)

    output = shared_hub.log()
    assert marker not in output
    assert "POST /mcp" not in output, "uvicorn's access log should be off"


def test_a_running_refresh_gets_the_retry_message(shared_hub: Hub, seeded_home: Path) -> None:
    lock = IndexLock(seeded_home / ".pipecat-context-hub", REFRESH_LOCK, exclusive=True)
    lock.acquire(attempts=50)
    try:
        reply = shared_hub.search()
        assert reply.is_error
        assert reply.text == REFRESH_IN_PROGRESS_MESSAGE
    finally:
        lock.release()

    assert not shared_hub.search().is_error


def test_non_loopback_bind_allows_only_listed_hosts_and_warns(start_hub: HubFactory) -> None:
    hub = start_hub("--host", "0.0.0.0", "--allowed-host", "hub.example.com")
    hub.wait_marker("listening")

    def status(host: str) -> int:
        try:
            return hub.request(LEGACY, "tools/list", extra_headers={"Host": host}).status
        except OSError:
            return 0

    _wait_until(lambda: status("hub.example.com") == 200, "the listed host", STARTUP_SECS)
    assert status(f"127.0.0.1:{hub.port}") == 421
    assert "authentication" in hub.log().lower()


def test_port_in_use_is_refused_before_models_load(start_hub: HubFactory) -> None:
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        hub = start_hub(port=port, env={"PIPECAT_HUB_WARMUP": "1"})

        assert hub.wait_exit(STARTUP_SECS) == 1, hub.log()

    assert str(port) in hub.log()
    assert "Traceback" not in hub.log()
    assert not hub.marker("warmup-started")


# -- Search slots ------------------------------------------------------------


@pytest.mark.parametrize("era", ERAS)
def test_a_client_that_leaves_the_queue(start_hub: HubFactory, era: str) -> None:
    """A disconnect cancels a request of the new protocol, but not of the old one."""
    hub = start_hub(
        env={
            "PIPECAT_HUB_MAX_CONCURRENT_SEARCHES": "1",
            "PIPECAT_HUB_SEARCH_WAIT_SECS": "60",
        }
    ).wait_ready()
    running = hub.held_search("running")
    arguments = {"query": "seed HOLD-queued"}
    queued = hub.raw_post(
        _message(era, "tools/call", {"name": "search_docs", "arguments": arguments}), era
    )
    time.sleep(0.5)
    queued.close()
    time.sleep(0.5)

    hub.release("running")
    assert not running.result().is_error
    if era == LEGACY:
        hub.wait_marker("started-queued", timeout=30)
        hub.release("queued")

    assert not hub.search().is_error
    assert hub.marker("started-queued") == (era == LEGACY)
    assert "Traceback" not in hub.log()


@pytest.mark.parametrize("era", ERAS)
def test_disconnected_clients_give_their_slots_back(start_hub: HubFactory, era: str) -> None:
    hub = start_hub(
        env={
            "PIPECAT_HUB_MAX_CONCURRENT_SEARCHES": "1",
            "PIPECAT_HUB_SEARCH_WAIT_SECS": "3",
        }
    ).wait_ready()
    running = hub.held_search_socket("running", era)
    waiting = hub.raw_post(
        _message(era, "tools/call", {"name": "search_docs", "arguments": {"query": "seed"}}), era
    )
    time.sleep(0.5)
    waiting.close()
    running.close()

    # The abandoned search still runs, so it still holds the only slot.
    busy = hub.search()
    assert busy.is_error
    assert busy.text == BUSY_MESSAGE
    # Calls that do not search stay responsive meanwhile.
    started = time.monotonic()
    assert hub.request(LEGACY, "tools/list").status == 200
    assert not hub.call("get_hub_status", {}).is_error
    assert time.monotonic() - started < 3

    hub.release("running")
    for _ in range(3):
        reply = hub.search()
        assert not reply.is_error, reply.text
    assert "Traceback" not in hub.log()


# -- Shutdown ----------------------------------------------------------------


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_lets_the_running_search_finish(start_hub: HubFactory, sig: signal.Signals) -> None:
    hub = start_hub(
        env={
            "PIPECAT_HUB_MAX_CONCURRENT_SEARCHES": "1",
            "PIPECAT_HUB_SEARCH_WAIT_SECS": "60",
            "PIPECAT_HUB_SHUTDOWN_WAIT_SECS": "30",
        }
    ).wait_ready()
    running = hub.held_search("running")
    queued = Pending(hub.search)
    time.sleep(1.0)
    assert not queued.done()

    hub.process.send_signal(sig)

    # Turned away when the signal arrives, not after the running search ends.
    turned_away = queued.result(timeout=10)
    assert turned_away.is_error
    assert turned_away.text == STOPPING_MESSAGE
    assert hub.process.poll() is None

    hub.release("running")
    reply = running.result()
    assert not reply.is_error, reply.text
    assert "docs.pipecat.ai/seed" in reply.text
    hub.exits_cleanly(15)
    assert "True" in hub.closes(), hub.log()


def test_search_that_outlasts_the_wait_does_not_hold_the_process(
    start_hub: HubFactory,
) -> None:
    hub = start_hub(env={"PIPECAT_HUB_SHUTDOWN_WAIT_SECS": "2"}).wait_ready()
    hub.held_search_socket("stuck")

    started = time.monotonic()
    hub.process.send_signal(signal.SIGTERM)

    hub.exits_cleanly(15)
    assert time.monotonic() - started >= 1.5, "the running search got no time to finish"
    assert "True" not in hub.closes(), "the index was closed under a running search"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (signal.SIGINT, signal.SIGINT),
        (signal.SIGTERM, signal.SIGINT),
        (signal.SIGTERM, signal.SIGTERM),
        (signal.SIGINT, signal.SIGTERM),
    ],
)
@pytest.mark.parametrize("client_gone", [False, True], ids=["client-waiting", "client-gone"])
def test_second_signal_exits_at_once(
    start_hub: HubFactory, first: signal.Signals, second: signal.Signals, client_gone: bool
) -> None:
    """With the client waiting, uvicorn is still shutting down; without it, the drain is."""
    hub = start_hub(env={"PIPECAT_HUB_SHUTDOWN_WAIT_SECS": "60"}).wait_ready()
    sock = hub.held_search_socket("stuck")
    if client_gone:
        sock.close()

    hub.process.send_signal(first)
    time.sleep(1.5)
    assert hub.process.poll() is None, hub.log()
    hub.process.send_signal(second)

    hub.exits_cleanly(10)
    assert "True" not in hub.closes()
    sock.close()


@pytest.mark.parametrize("gap_secs", [0.0, 0.2])
def test_one_stop_request_delivered_twice_is_not_a_second_signal(
    start_hub: HubFactory, gap_secs: float
) -> None:
    """`uv run` forwards a signal the process group already got."""
    hub = start_hub(env={"PIPECAT_HUB_SHUTDOWN_WAIT_SECS": "30"}).wait_ready()
    running = hub.held_search("running")

    hub.process.send_signal(signal.SIGTERM)
    time.sleep(gap_secs)
    hub.process.send_signal(signal.SIGTERM)

    time.sleep(1.0)
    assert hub.process.poll() is None, hub.log()
    hub.release("running")
    assert not running.result().is_error
    hub.exits_cleanly(15)
    assert "True" in hub.closes(), hub.log()


def test_client_that_never_finishes_its_body_cannot_hold_shutdown(
    start_hub: HubFactory,
) -> None:
    hub = start_hub(env={"PIPECAT_HUB_SHUTDOWN_WAIT_SECS": "2"}).wait_ready()
    head = "".join(f"{k}: {v}\r\n" for k, v in _headers(LEGACY, "tools/list").items())
    with hub.open_request(
        f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}Content-Length: 1000\r\n\r\n{{".encode()
    ):
        time.sleep(0.5)
        hub.process.send_signal(signal.SIGTERM)
        hub.exits_cleanly(15)


def test_client_that_never_reads_cannot_hold_shutdown(start_hub: HubFactory) -> None:
    hub = start_hub(env={"PIPECAT_HUB_SHUTDOWN_WAIT_SECS": "2"}).wait_ready()
    body = json.dumps(_message(LEGACY, "tools/list")).encode()
    head = "".join(f"{k}: {v}\r\n" for k, v in _headers(LEGACY, "tools/list").items())
    one = (
        f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    with socket.socket() as sock:
        # A tiny receive window, so that the replies back up into the server.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.settimeout(2)
        sock.connect(("127.0.0.1", hub.port))
        with contextlib.suppress(TimeoutError):
            sock.sendall(one * 1000)
        time.sleep(1.0)

        hub.process.send_signal(signal.SIGTERM)
        hub.exits_cleanly(15)


def test_open_event_stream_does_not_delay_shutdown(start_hub: HubFactory) -> None:
    hub = start_hub(env={"PIPECAT_HUB_SHUTDOWN_WAIT_SECS": "30"}).wait_ready()
    with hub.open_request(
        b"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n"
        b"MCP-Protocol-Version: 2025-11-25\r\n\r\n"
    ) as sock:
        assert b" 200 " in sock.recv(64)

        hub.process.send_signal(signal.SIGTERM)
        hub.exits_cleanly(10)

    assert "True" in hub.closes(), hub.log()


def _loading_hub(start_hub: HubFactory, **env: str) -> Hub:
    hub = start_hub(env={"PIPECAT_HUB_WARMUP": "1", "HUB_TEST_HOLD_WARMUP": "1", **env})
    hub.wait_marker("warmup-started")
    return hub


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_while_models_load_exits_without_listening(
    start_hub: HubFactory, sig: signal.Signals
) -> None:
    hub = _loading_hub(start_hub)

    hub.process.send_signal(sig)
    time.sleep(0.5)
    assert hub.process.poll() is None, "the loading step should be allowed to finish"
    hub.release("warmup")

    hub.exits_cleanly(30)
    assert not hub.marker("listening"), hub.log()
    assert "True" in hub.closes(), hub.log()


def test_loading_that_outlasts_the_wait_does_not_hold_the_process(start_hub: HubFactory) -> None:
    hub = _loading_hub(start_hub, PIPECAT_HUB_SHUTDOWN_WAIT_SECS="2")

    started = time.monotonic()
    hub.process.send_signal(signal.SIGTERM)

    hub.exits_cleanly(10)
    assert 1.5 < time.monotonic() - started < 5
    assert not hub.marker("listening"), hub.log()


def test_second_signal_while_models_load_exits_at_once(start_hub: HubFactory) -> None:
    hub = _loading_hub(start_hub)

    hub.process.send_signal(signal.SIGTERM)
    time.sleep(1.5)
    hub.process.send_signal(signal.SIGINT)

    hub.exits_cleanly(10)
    assert not hub.marker("listening")
