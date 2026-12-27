"""HTTP transport rules that need no index and no model (they also run on Windows)."""

from __future__ import annotations

import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import pytest
from mcp.server.transport_security import (
    TransportSecurityMiddleware,
    TransportSecuritySettings,
)
from starlette.requests import Request

from pipecat_context_hub.server.http_transport import (
    ShutdownSignals,
    bind_error,
    bind_sockets,
    build_transport_security,
    default_pool_size,
    fold_host_case,
    is_loopback,
    parse_allowed_host,
)


def test_import_loads_no_models_and_no_index() -> None:
    code = (
        "import sys, pipecat_context_hub.server.http_transport\n"
        "bad = [m for m in ('onnxruntime', 'chromadb', 'pipecat_context_hub.services.embedding',"
        " 'pipecat_context_hub.services.index.store') if m in sys.modules]\n"
        "sys.exit(', '.join(bad) or 0)\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("value", "normalised"),
    [
        ("hub.example.com", "hub.example.com"),
        ("Hub.Example.COM", "hub.example.com"),
        ("hub.example.com:8443", "hub.example.com:8443"),
        ("192.168.1.20", "192.168.1.20"),
        ("[2001:DB8::1]", "[2001:db8::1]"),
        ("[::1]:8443", "[::1]:8443"),
    ],
)
def test_parse_allowed_host_accepts(value: str, normalised: str) -> None:
    assert parse_allowed_host(value) == normalised


@pytest.mark.parametrize(
    "value",
    [
        "",
        "*",
        "*.example.com",
        "hub.example.com:*",
        "http://hub.example.com",
        "hub.example.com/mcp",
        "hub.example.com/",
        "::1",
        "2001:db8::1",
        "hub.example.com:abc",
    ],
)
def test_parse_allowed_host_rejects(value: str) -> None:
    with pytest.raises(ValueError):
        parse_allowed_host(value)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.5.6.7", "::1"])
def test_loopback_binds_need_no_allowed_host(host: str) -> None:
    assert is_loopback(host)
    assert bind_error(host, []) is None


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.168.1.20", "example.com", "127.0.0.1.example.com"]
)
def test_other_binds_need_an_allowed_host(host: str) -> None:
    assert not is_loopback(host)
    message = bind_error(host, [])
    assert message is not None
    assert "--allowed-host" in message
    assert bind_error(host, ["hub.example.com"]) is None


async def _status(settings: TransportSecuritySettings, host: str, origin: str | None = None) -> int:
    """The status the SDK gives a POST with these headers (200: let through)."""
    headers = [(b"content-type", b"application/json"), (b"host", host.encode())]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    request = Request({"type": "http", "method": "POST", "headers": headers})
    response = await TransportSecurityMiddleware(settings).validate_request(request, is_post=True)
    return 200 if response is None else response.status_code


async def _assert_table(
    settings: TransportSecuritySettings,
    *,
    hosts: list[str],
    bad_hosts: list[str],
    origins: list[str],
    bad_origins: list[str],
) -> None:
    assert settings.enable_dns_rebinding_protection
    for host in hosts:
        assert await _status(settings, host) == 200, host
    for host in bad_hosts:
        assert await _status(settings, host) == 421, host
    for origin in origins:
        assert await _status(settings, hosts[0], origin) == 200, origin
    for origin in bad_origins:
        assert await _status(settings, hosts[0], origin) == 403, origin


_LOOPBACK_HOSTS = [
    "127.0.0.1",
    "127.0.0.1:8000",
    "localhost",
    "localhost:1234",
    "[::1]",
    "[::1]:8000",
]
_LOOPBACK_ORIGINS = [f"http://{host}" for host in _LOOPBACK_HOSTS]


@pytest.mark.parametrize("bind", ["127.0.0.1", "localhost", "::1"])
async def test_loopback_bind_rules(bind: str) -> None:
    await _assert_table(
        build_transport_security(bind, []),
        hosts=_LOOPBACK_HOSTS,
        bad_hosts=["evil.example.com", "localhost.evil.example.com", "127.0.0.2:8000"],
        origins=_LOOPBACK_ORIGINS,
        bad_origins=["http://evil.example.com", "http://localhost.evil.example.com", "null"],
    )


async def test_the_loopback_bind_address_is_allowed_too() -> None:
    await _assert_table(
        build_transport_security("127.0.0.5", []),
        hosts=["127.0.0.5", "127.0.0.5:8000", "localhost:8000"],
        bad_hosts=["127.0.0.6:8000"],
        origins=["http://127.0.0.5", "http://127.0.0.5:8000"],
        bad_origins=["http://127.0.0.6"],
    )


async def test_bare_allowed_host_takes_any_port_and_both_schemes() -> None:
    await _assert_table(
        build_transport_security("0.0.0.0", ["hub.example.com"]),
        hosts=["hub.example.com", "hub.example.com:443", "hub.example.com:8000"],
        bad_hosts=["127.0.0.1", "localhost:8000", "0.0.0.0:8000", "other.example.com"],
        origins=[
            "http://hub.example.com",
            "https://hub.example.com",
            "http://hub.example.com:8000",
            "https://hub.example.com:443",
        ],
        bad_origins=["http://localhost", "https://other.example.com"],
    )


@pytest.mark.parametrize("listed", ["hub.example.com:8443", "[2001:db8::1]:8443"])
async def test_allowed_host_with_a_port_takes_that_port_only(listed: str) -> None:
    name = listed.rsplit(":", 1)[0]

    await _assert_table(
        build_transport_security("0.0.0.0", [listed]),
        hosts=[listed],
        bad_hosts=[name, f"{name}:9"],
        origins=[f"http://{listed}", f"https://{listed}"],
        bad_origins=[f"https://{name}", f"https://{name}:9"],
    )


@pytest.mark.parametrize(
    ("port", "scheme", "other"), [("443", "https", "http"), ("80", "http", "https")]
)
async def test_a_default_port_may_be_left_out(port: str, scheme: str, other: str) -> None:
    await _assert_table(
        build_transport_security("0.0.0.0", [f"hub.example.com:{port}"]),
        hosts=[f"hub.example.com:{port}", "hub.example.com"],
        bad_hosts=["hub.example.com:9"],
        origins=[f"{scheme}://hub.example.com", f"{scheme}://hub.example.com:{port}"],
        bad_origins=[f"{other}://hub.example.com", f"{scheme}://hub.example.com:9"],
    )


async def test_allowed_host_adds_to_the_loopback_entries() -> None:
    await _assert_table(
        build_transport_security("127.0.0.1", ["hub.example.com"]),
        hosts=["hub.example.com", "127.0.0.1:8000", "localhost"],
        bad_hosts=["other.example.com"],
        origins=["https://hub.example.com", "http://localhost:8000"],
        bad_origins=["https://localhost"],
    )


async def test_host_and_origin_are_compared_without_case() -> None:
    """`--allowed-host MyMac.local` refused `curl http://MyMac.local:8000/mcp`."""
    settings = build_transport_security("127.0.0.1", ["MyMac.local"])
    seen: list[dict[str, Any]] = []

    async def app(scope: Any, _receive: Any, _send: Any) -> None:
        seen.append(scope)

    headers = [
        (b"host", b"MyMac.local:8000"),
        (b"origin", b"http://MyMac.local:8000"),
        (b"content-type", b"application/json"),
        (b"mcp-name", b"Keep-Case"),
    ]
    scope = {"type": "http", "method": "POST", "headers": headers}
    await fold_host_case(app)(scope, None, None)  # type: ignore[arg-type]
    await fold_host_case(app)({"type": "lifespan"}, None, None)  # type: ignore[arg-type]

    middleware = TransportSecurityMiddleware(settings)
    assert await middleware.validate_request(Request(seen[0]), is_post=True) is None
    assert (b"mcp-name", b"Keep-Case") in seen[0]["headers"]
    assert scope["headers"] is headers and headers[0] == (b"host", b"MyMac.local:8000")
    assert seen[1] == {"type": "lifespan"}


def _holder(family: int, address: str) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((address, 0))
        sock.listen()
    except OSError:
        sock.close()
        raise
    return sock


def test_bind_sockets_refuses_a_port_in_use() -> None:
    with _holder(socket.AF_INET, "127.0.0.1") as holder:
        with pytest.raises(OSError):
            bind_sockets("127.0.0.1", holder.getsockname()[1])


def test_bind_sockets_binds_the_port() -> None:
    with _holder(socket.AF_INET, "127.0.0.1") as holder:
        port = holder.getsockname()[1]
    sockets = bind_sockets("127.0.0.1", port)
    try:
        assert [sock.getsockname()[:2] for sock in sockets] == [("127.0.0.1", port)]
    finally:
        for sock in sockets:
            sock.close()


def test_bind_sockets_takes_every_address_of_localhost_or_none() -> None:
    families = {info[0] for info in socket.getaddrinfo("localhost", 0, type=socket.SOCK_STREAM)}
    if not {socket.AF_INET, socket.AF_INET6} <= families:
        pytest.skip("localhost has one address family here")
    try:
        holder = _holder(socket.AF_INET6, "::1")
    except OSError:
        pytest.skip("no IPv6 loopback")
    with holder:
        port = holder.getsockname()[1]
        with pytest.raises(OSError):
            bind_sockets("localhost", port)

    sockets = bind_sockets("localhost", port)
    try:
        assert {sock.family for sock in sockets} == families
    finally:
        for sock in sockets:
            sock.close()


@pytest.fixture
def restore_signal_handlers() -> Iterator[None]:
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_shutdown_signals_record_the_first_signal(
    restore_signal_handlers: None, sig: signal.Signals
) -> None:
    signals = ShutdownSignals()
    signals.install()
    assert not signals.requested

    signal.raise_signal(sig)

    assert signals.requested


@pytest.mark.parametrize(("searches", "threads"), [(1, 18), (8, 88), (20, 208)])
def test_default_pool_holds_every_thread_of_five_concept_searches(
    searches: int, threads: int
) -> None:
    assert default_pool_size(searches) == threads


# Runs `serve_http` around a server whose list_tools raises with request-like text
# in the message, and an index that only records its close.
_CHILD = """
import logging, signal, sys, threading, time, urllib.request
logging.basicConfig(level=logging.INFO, stream=sys.stderr)
from mcp.server.lowlevel import Server
from pipecat_context_hub.server import http_transport as t
from pipecat_context_hub.server.search_limit import SearchLimit

async def list_tools(ctx, params):
    raise RuntimeError("MARKER-IN-MESSAGE")

class Store:
    def close(self, wait_secs=None):
        print("CLOSE", file=sys.stderr, flush=True)
        return True

port = int(sys.argv[1])
store, signals, limit = Store(), t.ShutdownSignals(), SearchLimit(3, 1.0)
signals.install()

def run(shutdown_wait_secs=5.0):
    t.serve_http(
        Server("test", on_list_tools=list_tools),
        sockets=t.bind_sockets("127.0.0.1", port),
        security=t.build_transport_security("127.0.0.1", []),
        search_limit=limit, index_store=store, signals=signals,
        shutdown_wait_secs=shutdown_wait_secs,
    )
"""


def _run_child(script: str) -> tuple[int, str, float]:
    with _holder(socket.AF_INET, "127.0.0.1") as holder:
        port = holder.getsockname()[1]
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", _CHILD + script, str(port)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode, result.stderr, time.monotonic() - started


def test_a_server_that_cannot_start_closes_the_index_and_exits_1() -> None:
    code, log, _ = _run_child(
        """
async def startup(self, sockets=None):
    raise OSError("no listening today")
t.uvicorn.Server.startup = startup
run()
"""
    )

    assert code == 1, log
    assert log.count("CLOSE") == 1, log
    assert "The HTTP server failed: OSError" in log


def test_a_port_taken_during_startup_is_named_as_the_cause() -> None:
    code, log, _ = _run_child(
        """
import errno
async def startup(self, sockets=None):
    raise OSError(errno.EADDRINUSE, "in use")
t.uvicorn.Server.startup = startup
run()
"""
    )

    assert code == 1, log
    assert "Another server took the port" in log


def test_an_index_close_that_hangs_does_not_hold_the_process() -> None:
    code, log, took = _run_child(
        """
Store.close = lambda self, wait_secs=None: time.sleep(45)
signal.raise_signal(signal.SIGINT)
run(shutdown_wait_secs=0.0)
"""
    )

    assert code == 0, log
    assert "index left open" in log
    assert took < 30


def test_a_uvicorn_shutdown_that_hangs_does_not_hold_the_process() -> None:
    """uvicorn's last step waits for closing connections without a timeout."""
    code, log, took = _run_child(
        """
import asyncio
async def shutdown(self, sockets=None):
    print("HANGING", file=sys.stderr, flush=True)
    await asyncio.sleep(45)
t.uvicorn.Server.shutdown = shutdown
def stop():
    while signals._server is None or not signals._server.started:
        time.sleep(0.01)
    signal.raise_signal(signal.SIGINT)
threading.Thread(target=stop, daemon=True).start()
run(shutdown_wait_secs=0.5)
"""
    )

    assert code == 0, log
    assert "HANGING" in log
    assert "index closed" in log
    assert took < 30


@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
def test_request_exceptions_are_logged_without_their_message(era: str) -> None:
    code, log, _ = _run_child(
        f"""
import json
era = {era!r}
def post():
    for _ in range(200):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{{port}}/", timeout=5)
        except urllib.error.HTTPError:
            break
        except OSError:
            time.sleep(0.05)
    params = {{}}
    if era == "2026-07-28":
        params = {{"_meta": {{
            "io.modelcontextprotocol/protocolVersion": era,
            "io.modelcontextprotocol/clientInfo": {{"name": "t", "version": "0"}},
            "io.modelcontextprotocol/clientCapabilities": {{}},
        }}}}
    request = urllib.request.Request(
        f"http://127.0.0.1:{{port}}/mcp", method="POST",
        data=json.dumps({{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params}}).encode(),
        headers={{"content-type": "application/json", "mcp-protocol-version": era,
                 "mcp-method": "tools/list", "accept": "application/json, text/event-stream"}},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as reply:
            reply.read()
    except urllib.error.HTTPError:
        pass
    signal.raise_signal(signal.SIGINT)
threading.Thread(target=post, daemon=True).start()
run()
"""
    )

    assert code == 0, log
    assert "RuntimeError" in log, log
    assert "in list_tools" in log, log
    assert "MARKER-IN-MESSAGE" not in log, log
    assert "Terminating session" not in log, log


def test_the_default_pool_is_sized_from_the_search_limit() -> None:
    code, log, _ = _run_child(
        """
import asyncio
original = asyncio.BaseEventLoop.set_default_executor
def record(self, executor):
    print("POOL", executor._max_workers, file=sys.stderr, flush=True)
    original(self, executor)
asyncio.BaseEventLoop.set_default_executor = record
signal.raise_signal(signal.SIGINT)
run()
"""
    )

    assert code == 0, log
    assert "POOL 38" in log
