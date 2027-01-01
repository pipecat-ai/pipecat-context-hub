"""HTTP transport rules that need no index and no model (they also run on Windows)."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import h11
import pytest
import uvicorn
from h11._state import MIGHT_SWITCH_PROTOCOL
from mcp.server import streamable_http_manager
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import (
    TransportSecurityMiddleware,
    TransportSecuritySettings,
)
from starlette.requests import Request
from uvicorn.server import ServerState

from pipecat_context_hub.server import http_transport
from pipecat_context_hub.server.http_transport import (
    BindError,
    ShutdownSignals,
    _disconnect_cancels,
    bind_error,
    bind_sockets,
    build_transport_security,
    cancel_on_disconnect,
    check_host_headers,
    default_pool_size,
    is_loopback,
    non_loopback_addresses,
    parse_allowed_host,
)
from pipecat_context_hub.services.retrieval.decompose import MAX_CONCEPTS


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
        # What clients send: a plain port and the short form of an IPv6 address.
        ("hub.example.com:08443", "hub.example.com:8443"),
        ("[2001:0db8:0:0:0:0:0:1]:08000", "[2001:db8::1]:8000"),
        ("[2001:db8:0:0:1:0:0:1]", "[2001:db8::1:0:0:1]"),
        ("[::ffff:192.0.2.1]", "[::ffff:c000:201]"),
        ("[0:0:0:0:0:ffff:c000:0201]:443", "[::ffff:c000:201]:443"),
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
        "hub.example.com:0",
        "hub.example.com:65536",
        "[2001:db8::1::2]",
        "[192.0.2.1]",
    ],
)
def test_parse_allowed_host_rejects(value: str) -> None:
    with pytest.raises(ValueError):
        parse_allowed_host(value)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.5.6.7", "::1"])
def test_loopback_binds_need_no_allowed_host(host: str) -> None:
    assert is_loopback(host)
    assert bind_error(host, [], []) is None


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.168.1.20", "example.com", "127.0.0.1.example.com"]
)
def test_other_binds_need_an_allowed_host(host: str) -> None:
    assert not is_loopback(host)
    message = bind_error(host, [], [])
    assert message is not None
    assert "--allowed-host" in message
    assert bind_error(host, ["hub.example.com"], []) is None


class _Bound:
    def __init__(self, address: str) -> None:
        self._address = address
        self.closed = False

    def getsockname(self) -> tuple[str, int]:
        return self._address, 8000

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("addresses", "exposed"),
    [
        (["127.0.0.1", "::1"], []),
        (["192.168.1.20"], ["192.168.1.20"]),
        (["127.0.0.1", "2001:db8::1"], ["2001:db8::1"]),
    ],
)
def test_a_loopback_name_is_judged_by_the_addresses_it_bound(
    addresses: list[str], exposed: list[str]
) -> None:
    bound = non_loopback_addresses([_Bound(address) for address in addresses])  # type: ignore[misc]
    assert bound == exposed

    message = bind_error("localhost", [], bound)

    assert (message is None) == (not exposed)
    if message is not None:
        assert exposed[0] in message and "--allowed-host" in message
    assert bind_error("localhost", ["hub.example.com"], bound) is None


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
        build_transport_security(bind, [], []),
        hosts=_LOOPBACK_HOSTS,
        bad_hosts=["evil.example.com", "localhost.evil.example.com", "127.0.0.2:8000"],
        origins=_LOOPBACK_ORIGINS,
        bad_origins=["http://evil.example.com", "http://localhost.evil.example.com", "null"],
    )


async def test_the_loopback_bind_address_is_allowed_too() -> None:
    await _assert_table(
        build_transport_security("127.0.0.5", [], []),
        hosts=["127.0.0.5", "127.0.0.5:8000", "localhost:8000"],
        bad_hosts=["127.0.0.6:8000"],
        origins=["http://127.0.0.5", "http://127.0.0.5:8000"],
        bad_origins=["http://127.0.0.6"],
    )


@pytest.mark.parametrize("allowed", [[], ["hub.example.com"]])
@pytest.mark.parametrize(
    ("bind", "addresses", "loopback"),
    [
        ("localhost", ["127.0.0.1", "::1"], True),
        ("127.0.0.1", ["127.0.0.1"], True),
        ("localhost", ["192.168.1.20"], False),
        ("localhost", ["127.0.0.1", "192.168.1.20"], False),
        ("0.0.0.0", ["0.0.0.0"], False),
        ("mybox", ["127.0.0.1"], False),
    ],
)
async def test_one_rule_decides_the_bind_and_the_loopback_headers(
    monkeypatch: pytest.MonkeyPatch,
    bind: str,
    addresses: list[str],
    loopback: bool,
    allowed: list[str],
) -> None:
    """A `localhost` that resolved to a LAN address needed `--allowed-host`, but
    then accepted `Host: localhost` from the network all the same."""
    bound: list[Any] = [_Bound(address) for address in addresses]
    monkeypatch.setattr(http_transport, "bind_sockets", lambda _host, _port: bound)

    if not loopback and not allowed:
        with pytest.raises(BindError, match="--allowed-host"):
            http_transport.bind(bind, 8000, allowed)
        assert all(sock.closed for sock in bound)
        return
    binding = http_transport.bind(bind, 8000, allowed)

    assert binding.sockets == tuple(bound) and not any(sock.closed for sock in bound)
    network = [address for address in addresses if address not in ("127.0.0.1", "::1")]
    assert list(binding.exposed) == network
    settings = binding.security
    for host in ("localhost:8000", "127.0.0.1", "[::1]:8000"):
        assert await _status(settings, host) == (200 if loopback else 421), host
    if allowed:
        assert await _status(settings, "hub.example.com:8000") == 200
        origin = await _status(settings, "hub.example.com", "http://localhost:8000")
        assert origin == (200 if loopback else 403)


async def test_bare_allowed_host_takes_any_port_and_both_schemes() -> None:
    await _assert_table(
        build_transport_security("0.0.0.0", ["hub.example.com"], ["0.0.0.0"]),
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
        build_transport_security("0.0.0.0", [listed], ["0.0.0.0"]),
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
        build_transport_security("0.0.0.0", [f"hub.example.com:{port}"], ["0.0.0.0"]),
        hosts=[f"hub.example.com:{port}", "hub.example.com"],
        bad_hosts=["hub.example.com:9"],
        origins=[f"{scheme}://hub.example.com", f"{scheme}://hub.example.com:{port}"],
        bad_origins=[f"{other}://hub.example.com", f"{scheme}://hub.example.com:9"],
    )


async def test_allowed_host_adds_to_the_loopback_entries() -> None:
    await _assert_table(
        build_transport_security("127.0.0.1", ["hub.example.com"], []),
        hosts=["hub.example.com", "127.0.0.1:8000", "localhost"],
        bad_hosts=["other.example.com"],
        origins=["https://hub.example.com", "http://localhost:8000"],
        bad_origins=["https://localhost"],
    )


async def test_host_and_origin_are_compared_without_case() -> None:
    """`--allowed-host MyMac.local` refused `curl http://MyMac.local:8000/mcp`."""
    settings = build_transport_security("127.0.0.1", ["MyMac.local"], [])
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
    await check_host_headers(app)(scope, None, None)  # type: ignore[arg-type]
    await check_host_headers(app)({"type": "lifespan"}, None, None)  # type: ignore[arg-type]

    middleware = TransportSecurityMiddleware(settings)
    assert await middleware.validate_request(Request(seen[0]), is_post=True) is None
    assert (b"mcp-name", b"Keep-Case") in seen[0]["headers"]
    assert scope["headers"] is headers and headers[0] == (b"host", b"MyMac.local:8000")
    assert seen[1] == {"type": "lifespan"}


async def _checked_status(settings: TransportSecuritySettings, host: bytes, origin: bytes) -> int:
    """:func:`_status` for header bytes that pass through ``check_host_headers`` first."""
    statuses: list[int] = []

    async def send(message: Any) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])
        else:
            assert message["body"] in (b"Invalid Host header", b"Invalid Origin header")

    async def app(scope: Any, _receive: Any, _send: Any) -> None:
        response = await TransportSecurityMiddleware(settings).validate_request(Request(scope))
        statuses.append(200 if response is None else response.status_code)

    headers = [(b"host", host)] + ([(b"origin", origin)] if origin else [])
    await check_host_headers(app)({"type": "http", "headers": headers}, None, send)  # type: ignore[arg-type]
    (status,) = statuses
    return status


@pytest.mark.parametrize("listed", ["[::1]:8000", "[0:0:0:0:0:0:0:1]:08000"])
@pytest.mark.parametrize(
    ("host", "accepted"),
    [
        (b"[::1]:8000", True),
        (b"[0:0:0:0:0:0:0:1]:8000", True),
        (b"[0000:0000::0001]:8000", True),
        (b"[::0.0.0.1]:08000", True),
        (b"[::1]", False),
        (b"[::1]:8001", False),
        (b"[::2]:8000", False),
        # Not hosts: refused as they are, and never an exception.
        (b"", False),
        (b"::1:8000", False),
        (b"[::1]:8000 ", False),
        (b"[::1]:8000/", False),
        (b"[::1]:99999", False),
        (b"[::1%25lo0]:8000", False),
        (b"[1::1::1]:8000", False),
        (b"[::1", False),
        (b"http://[::1]:8000", False),
        (b"\xff\xc0[::1]:8000", False),
    ],
)
async def test_every_spelling_of_an_ipv6_host_is_compared_as_one(
    listed: str, host: bytes, accepted: bool
) -> None:
    settings = build_transport_security("::", [listed], ["::"])

    assert await _checked_status(settings, host, b"") == (200 if accepted else 421)
    if host and b"://" not in host:
        for scheme in (b"http://", b"HTTPS://"):
            status = await _checked_status(settings, b"[::1]:8000", scheme + host)
            assert status == (200 if accepted else 403), scheme


async def test_headers_that_are_no_origin_or_host_are_refused() -> None:
    settings = build_transport_security("127.0.0.1", [], [])
    for origin in (b"null", b"://", b"http://", b"://localhost", b"http://a://localhost", b"\xff"):
        assert await _checked_status(settings, b"localhost", origin) == 403, origin


_SUFFIXES = {
    "": True,
    ":8000": True,
    ":08000": True,
    ":65535": True,
    ":": False,
    ":0": False,
    ":65536": False,
    ":123456": False,
    ":abc": False,
    ":80x": False,
    ":-1": False,
    ":8000:9000": False,
    ":8000/": False,
    ":8000/path": False,
    ":8000@evil.example.com": False,
    ":@evil.example.com": False,
    ":8000 evil.example.com": False,
    ":x://localhost": False,
    ":*": False,
    ":\xb2": False,
}


@pytest.mark.parametrize("name", ["localhost", "127.0.0.1", "[::1]", "hub.example.com"])
@pytest.mark.parametrize(("suffix", "valid"), _SUFFIXES.items())
async def test_an_any_port_entry_takes_only_a_port(
    caplog: pytest.LogCaptureFixture, name: str, suffix: str, valid: bool
) -> None:
    """The SDK compares `localhost:*` by prefix, so `localhost:abc` passed."""
    settings = build_transport_security("127.0.0.1", ["hub.example.com"], [])
    value = f"{name}{suffix}".encode("latin-1")

    assert await _checked_status(settings, value, b"") == (200 if valid else 421)
    assert await _checked_status(settings, b"localhost", b"http://" + value) == (
        200 if valid else 403
    )

    logged = [record.getMessage() for record in caplog.records]
    text = value.decode("latin-1")
    assert logged == (
        [] if valid else [f"Invalid Host header: {text}", f"Invalid Origin header: http://{text}"]
    )


async def test_an_absent_or_empty_origin_is_accepted_and_an_empty_host_is_not() -> None:
    settings = build_transport_security("127.0.0.1", [], [])
    assert await _checked_status(settings, b"localhost", b"") == 200
    assert await _checked_status(settings, b"", b"") == 421
    # Both wrong: the Host answer, as from the SDK.
    assert await _checked_status(settings, b"localhost:x", b"null") == 421
    # A valid Host is compared with the list only after both are parsed.
    assert await _checked_status(settings, b"evil.example.com", b"null") == 403

    passed: list[Any] = []

    async def app(scope: Any, _receive: Any, _send: Any) -> None:
        passed.append(scope["headers"])

    headers = [(b"host", b"localhost"), (b"origin", b"")]
    await check_host_headers(app)({"type": "http", "headers": headers}, None, None)  # type: ignore[arg-type]
    assert passed == [headers]
    assert await _status(settings, "localhost", "") == 200


_HOSTS: dict[str, tuple[list[str], tuple[int, bytes] | None]] = {
    "absent": ([], None),  # the SDK refuses this and the next itself
    "empty": ([""], None),
    "valid": (["localhost"], None),
    "invalid": (["localhost:x"], (421, b"Invalid Host header")),
    "repeated": (["localhost", "evil.example.com"], (400, b"Repeated Host header")),
    "repeated the other way": (["evil.example.com", "localhost"], (400, b"Repeated Host header")),
    "the same twice": (["localhost", "localhost"], (400, b"Repeated Host header")),
}
_BAD_ORIGIN = (403, b"Invalid Origin header")
_ORIGINS: dict[str, tuple[list[str], tuple[int, bytes] | None]] = {
    "absent": ([], None),
    "empty": ([""], None),
    "valid": (["http://localhost"], None),
    "invalid": (["null"], _BAD_ORIGIN),
    "repeated": (["http://localhost", "http://evil.example.com"], _BAD_ORIGIN),
    "repeated the other way": (["http://evil.example.com", "http://localhost"], _BAD_ORIGIN),
    "the same twice": (["http://localhost", "http://localhost"], _BAD_ORIGIN),
    "empty twice": (["", ""], _BAD_ORIGIN),
    "empty, then a value": (["", "http://evil.example.com"], _BAD_ORIGIN),
}


@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/other"])
@pytest.mark.parametrize("host", _HOSTS)
@pytest.mark.parametrize("origin", _ORIGINS)
async def test_every_host_and_origin_gets_one_answer(path: str, host: str, origin: str) -> None:
    """MCP asks for 403 for any invalid `Origin`; a repeated one used to get 400."""
    hosts, bad_host = _HOSTS[host]
    origins, bad_origin = _ORIGINS[origin]
    passed: list[Any] = []
    sent: list[Any] = []

    async def app(scope: Any, _receive: Any, _send: Any) -> None:
        passed.append(scope["headers"])

    async def send(message: Any) -> None:
        sent.append(message)

    headers = [(b"host", value.encode()) for value in hosts]
    headers += [(b"origin", value.encode()) for value in origins]
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers}

    await check_host_headers(app)(scope, None, send)  # type: ignore[arg-type]

    refusal = bad_host or bad_origin
    if refusal is None:
        assert (passed, sent) == ([headers], [])
    else:
        assert passed == []
        assert (sent[0]["status"], sent[1]["body"]) == refusal


class _Client:
    """The server's side of one request, whose client sends a body and may leave."""

    def __init__(self, version: str | None, body_parts: int) -> None:
        headers = [] if version is None else [(b"mcp-protocol-version", version.encode())]
        self.scope: Any = {"type": "http", "method": "POST", "headers": headers}
        self.sent: list[str] = []
        self.left = asyncio.Event()
        self._parts = body_parts
        self._part = 0

    async def receive(self) -> Any:
        if self._part < self._parts:
            self._part += 1
            return {"type": "http.request", "body": b"x", "more_body": self._part < 2}
        await self.left.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: Any) -> None:
        self.sent.append(message["type"])


_NOT_CANCELLED = [None, "2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"]
_CANCELLED = ["2026-07-28", "2099-01-01"]


class _App:
    """Reads the body, works until told, then answers."""

    def __init__(self) -> None:
        self.working = asyncio.Event()
        self.finish = asyncio.Event()
        self.answered = asyncio.Event()
        self.end = asyncio.Event()
        self.outcome = "running"

    async def __call__(self, _scope: Any, receive: Any, send: Any) -> None:
        try:
            while (message := await receive()).get("more_body"):
                pass
            if message["type"] == "http.disconnect":
                raise RuntimeError("client left during the body")
            self.working.set()
            await self.finish.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"x"})
            self.answered.set()
            await self.end.wait()
            self.outcome = "finished"
        except asyncio.CancelledError:
            self.outcome = "cancelled"
            raise


@pytest.mark.parametrize("leaves", ["never", "during the body", "while working", "once answered"])
@pytest.mark.parametrize("version", [*_NOT_CANCELLED, *_CANCELLED])
async def test_a_disconnect_cancels_only_what_the_new_protocol_says(
    version: str | None, leaves: str
) -> None:
    cancels = version in _CANCELLED
    client = _Client(version, body_parts=1 if leaves == "during the body" else 2)
    app = _App()
    before = asyncio.all_tasks()
    request = asyncio.ensure_future(
        cancel_on_disconnect(app)(client.scope, client.receive, client.send)
    )

    async def settle() -> None:
        for _ in range(20):
            await asyncio.sleep(0)

    if leaves == "during the body":
        client.left.set()
        if cancels:
            await asyncio.wait_for(request, 5)
        else:
            with pytest.raises(RuntimeError, match="during the body"):
                await asyncio.wait_for(request, 5)
        assert client.sent == []
        assert asyncio.all_tasks() == before
        return

    await asyncio.wait_for(app.working.wait(), 5)
    if leaves == "while working":
        client.left.set()
        await settle()
    app.finish.set()
    if leaves == "while working" and cancels:
        await asyncio.wait_for(request, 5)
        assert app.outcome == "cancelled"
        assert client.sent == []
    else:
        await asyncio.wait_for(app.answered.wait(), 5)
        if leaves == "once answered":
            client.left.set()
            await settle()
        app.end.set()
        await asyncio.wait_for(request, 5)
        assert app.outcome == "finished"
        assert client.sent == ["http.response.start", "http.response.body"]
    assert asyncio.all_tasks() == before


_HEADER = b"mcp-protocol-version"


@pytest.mark.parametrize("body_version", ["2025-11-25", "2026-07-28"])
@pytest.mark.parametrize(
    "headers",
    [
        *([] if version is None else [(_HEADER, version.encode())] for version in _NOT_CANCELLED),
        *([(_HEADER, version.encode())] for version in _CANCELLED),
        [(_HEADER, b"")],
        [(_HEADER, b" 2025-11-25")],
        [(_HEADER, b"not a version")],
        [(_HEADER, b"\xff")],
        [(_HEADER, b"2025-11-25"), (_HEADER, b"2026-07-28")],
        [(_HEADER, b"2026-07-28"), (_HEADER, b"2025-11-25")],
    ],
    ids=repr,
)
async def test_the_sdk_picks_the_protocol_by_the_rule_copied_here(
    monkeypatch: pytest.MonkeyPatch, headers: list[tuple[bytes, bytes]], body_version: str
) -> None:
    """If this fails after an SDK upgrade, ``_disconnect_cancels`` must follow the SDK."""
    served_as_new: list[bool] = []

    async def modern(*_args: Any) -> None:
        served_as_new.append(True)

    async def legacy(*_args: Any) -> None:
        served_as_new.append(False)

    manager = StreamableHTTPSessionManager(Server("t"), json_response=True, stateless=True)
    monkeypatch.setattr(streamable_http_manager, "handle_modern_request", modern)
    monkeypatch.setattr(manager, "_handle_stateless_request", legacy)
    meta = {"io.modelcontextprotocol/protocolVersion": body_version}
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}}
    ).encode()
    scope: Any = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"content-type", b"application/json"), *headers],
    }

    async def receive() -> Any:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(_message: Any) -> None:
        pass

    async with manager.run():
        await manager.handle_request(scope, receive, send)

    assert served_as_new == [_disconnect_cancels(scope)]


@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
async def test_the_disconnect_watch_passes_on_errors_and_cancellation(version: str) -> None:
    async def failing(_scope: Any, receive: Any, _send: Any) -> None:
        await receive()
        raise RuntimeError("as raised")

    client = _Client(version, body_parts=2)
    with pytest.raises(RuntimeError, match="^as raised$"):
        await cancel_on_disconnect(failing)(client.scope, client.receive, client.send)

    app, client = _App(), _Client(version, body_parts=2)
    request = asyncio.ensure_future(
        cancel_on_disconnect(app)(client.scope, client.receive, client.send)
    )
    await asyncio.wait_for(app.working.wait(), 5)
    request.cancel()  # as uvicorn does when its shutdown wait runs out
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, 5)
    assert app.outcome == "cancelled"


def _raise_with_marker() -> None:
    # Joined here, because a logged frame shows its source line.
    raise RuntimeError("-".join(["MARKER", "TEXT"]))


@pytest.mark.parametrize("handler_added", ["before", "after"])
@pytest.mark.parametrize(
    ("name", "redacted"),
    [
        ("mcp.server.runner", True),
        ("mcp.shared.dispatcher", True),
        ("mcp.a_module_a_later_sdk_adds", True),
        ("uvicorn.error", True),
        ("uvicorn", True),
        ("mcpx", False),
        ("pipecat_context_hub.server.main", False),
    ],
)
def test_library_loggers_never_log_an_exception_message(
    name: str, redacted: bool, handler_added: str
) -> None:
    lines: list[str] = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    log, handler = logging.getLogger(name), Handler()
    if handler_added == "before":
        log.addHandler(handler)
    http_transport._drop_exception_messages()
    if handler_added == "after":
        log.addHandler(handler)
    try:
        try:
            _raise_with_marker()
        except RuntimeError:
            log.exception("handler for %r raised", "tools/call")
    finally:
        log.removeHandler(handler)

    (line,) = lines
    assert "handler for 'tools/call' raised" in line
    assert "RuntimeError" in line and "in _raise_with_marker" in line
    assert ("MARKER-TEXT" not in line) == redacted


async def test_asyncio_reports_carry_no_exception_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its own report holds the message twice: in the traceback and in the task's repr."""
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(http_transport._log_loop_error)
    try:

        async def fail() -> None:
            _raise_with_marker()

        asyncio.ensure_future(fail())  # never read, so asyncio reports it
        await asyncio.sleep(0)
        loop.call_soon(_raise_with_marker)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(None)

    assert len(caplog.records) == 2
    assert "RuntimeError" in caplog.text
    assert "in _raise_with_marker" in caplog.text
    assert "MARKER-TEXT" not in caplog.text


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
    before = signal.getsignal(sig)
    signals = ShutdownSignals(60)
    signals.install()
    try:
        assert not signals.requested
        assert signals.remaining() == 60

        signal.raise_signal(sig)

        deadline = time.monotonic() + 5
        # The clock moves in steps of about 16 ms on Windows. Until the first step,
        # rounding can make the remaining time slightly more than 60.
        while signals.remaining() >= 60 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert signals.requested
        assert 50 < signals.remaining() < 60
    finally:
        signals.uninstall()
    assert signal.getsignal(sig) is before


@pytest.mark.parametrize(
    ("wait_secs", "for_calls"),
    [(0.0, 0.0), (0.05, 0.025), (0.2, 0.1), (0.25, 0.125), (0.5, 0.25), (5.0, 4.75)],
)
def test_calls_get_a_share_of_every_wait(
    monkeypatch: pytest.MonkeyPatch, wait_secs: float, for_calls: float
) -> None:
    """A fixed 0.25 s for the index close left calls nothing of a shorter wait."""
    clock = MagicMock()
    monkeypatch.setattr(http_transport, "time", clock)
    signals = ShutdownSignals(wait_secs)
    assert signals.remaining_for_calls() == pytest.approx(for_calls)

    signals._deadline = 100.0 + wait_secs
    clock.monotonic.return_value = 100.0
    assert signals.remaining_for_calls() == pytest.approx(for_calls)
    clock.monotonic.return_value = 100.0 + for_calls
    assert signals.remaining_for_calls() == pytest.approx(0.0)
    assert signals.remaining() == pytest.approx(wait_secs - for_calls)


def test_a_short_shutdown_wait_reaches_the_calls() -> None:
    code, log, _ = _run_child(
        """
import types
t.time = types.SimpleNamespace(monotonic=lambda: 0.0)
serve_config, drain = t.uvicorn.Config, limit.drain
def config(*args, **kwargs):
    print("CALLS", kwargs["timeout_graceful_shutdown"], file=sys.stderr, flush=True)
    return serve_config(*args, **kwargs)
async def recorded(wait_secs):
    print("CALLS", wait_secs, file=sys.stderr, flush=True)
    return await drain(wait_secs)
t.uvicorn.Config, limit.drain = config, recorded
install(0.2)
stop_when_listening()
run()
"""
    )

    assert code == 0, log
    assert log.count("CALLS 0.1\n") == 2, log


@pytest.mark.parametrize("value", ["", "4", "many"])
def test_web_concurrency_is_not_read(value: str) -> None:
    """uvicorn takes it for the number of workers, and an empty one stopped the start."""
    code, log, _ = _run_child(
        f"""
import os
os.environ["WEB_CONCURRENCY"] = {value!r}
serve_config = t.uvicorn.Config
def config(*args, **kwargs):
    made = serve_config(*args, **kwargs)
    print("WORKERS", made.workers, file=sys.stderr, flush=True)
    return made
t.uvicorn.Config = config
install()
stop_when_listening()
run()
"""
    )

    assert code == 0, log
    assert "WORKERS 1\n" in log, log


@pytest.mark.parametrize("searches", [1, 8, 20])
def test_default_pool_holds_every_thread_of_the_widest_searches(searches: int) -> None:
    assert default_pool_size(searches) == searches * MAX_CONCEPTS * 2 + 8


# Runs `serve_http` around a server whose list_tools raises with request-like text
# in the message, and an index that only records its close.
_CHILD = """
import hashlib, logging, signal, sys, threading, time, urllib.request
logging.basicConfig(level=logging.INFO, stream=sys.stderr)
from mcp.server.lowlevel import Server
from pipecat_context_hub.server import http_transport as t
from pipecat_context_hub.server.search_limit import SearchLimit

async def list_tools(ctx, params):
    # Joined, because Python 3.13+ shows this source line in the traceback.
    raise RuntimeError("-".join(["MARKER", "IN", "MESSAGE"]))

class Store:
    def close(self, wait_secs=None):
        print("CLOSE", file=sys.stderr, flush=True)
        return True

port = int(sys.argv[1])
store, limit = Store(), SearchLimit(3, 1.0)

def install(wait_secs=5.0):
    global signals
    signals = t.ShutdownSignals(wait_secs)
    signals.install()

def stop():
    print(f"STOPPED-AT={time.time()}", file=sys.stderr, flush=True)
    signal.raise_signal(signal.SIGTERM)

def stop_when_listening():
    def wait():
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5)
            except urllib.error.HTTPError:
                break
            except OSError:
                time.sleep(0.05)
        stop()
    threading.Thread(target=wait, daemon=True).start()

def native_call():
    # No Python signal handler runs until it returns, as in a model load.
    hashlib.pbkdf2_hmac("sha256", b"x", b"x", 400_000_000)

def run():
    t.serve_http(
        Server("test", on_list_tools=list_tools),
        binding=t.bind("127.0.0.1", port, []),
        search_limit=limit, index_store=store, signals=signals,
    )
"""


def _run_child(script: str) -> tuple[int, str, float]:
    """Its exit code, its log, and the seconds from its STOPPED-AT line to its end."""
    with _holder(socket.AF_INET, "127.0.0.1") as holder:
        port = holder.getsockname()[1]
    result = subprocess.run(
        [sys.executable, "-c", _CHILD + script, str(port)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    _, found, rest = result.stderr.partition("STOPPED-AT=")
    took = time.time() - float(rest.split("\n", 1)[0]) if found else 0.0
    return result.returncode, result.stderr, took


def test_a_server_that_cannot_start_closes_the_index_and_exits_1() -> None:
    code, log, _ = _run_child(
        """
async def startup(self, sockets=None):
    raise OSError("no listening today")
t.uvicorn.Server.startup = startup
install()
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
install()
run()
"""
    )

    assert code == 1, log
    assert "Another server took the port" in log


# How early a correct wait can end: the clock moves in steps of about 16 ms on
# Windows, the deadline can start from a reading one step old, and asyncio fires a
# timer up to one step early.
_CLOCK_SECS = 0.05

# What may follow the deadline: the exit hooks, and time for a busy machine to end
# the process. The states below would each last 45 seconds.
_EXIT_SECS = http_transport._ATEXIT_TIMEOUT_SECS + 4.0

# The server's states when the stop signal comes, each stuck there for good.
_STUCK = {
    "in a native call before serving": """
threading.Timer(0.3, stop).start()
native_call()
""",
    "starting to listen": """
import asyncio
async def startup(self, sockets=None):
    stop()
    await asyncio.sleep(45)
t.uvicorn.Server.startup = startup
run()
""",
    "blocking the event loop": """
import asyncio
async def startup(self, sockets=None):
    threading.Timer(0.3, stop).start()
    native_call()
t.uvicorn.Server.startup = startup
run()
""",
    "in a search": """
import asyncio
stop_when_listening()
drain = limit.drain
async def drain_with_a_search(wait_secs):
    limit._tasks.add(asyncio.ensure_future(asyncio.sleep(45)))
    return await drain(wait_secs)
limit.drain = drain_with_a_search
run()
""",
    "closing the index": """
Store.close = lambda self, wait_secs=None: time.sleep(45)
stop_when_listening()
run()
""",
    "closing the index in a native call": """
Store.close = lambda self, wait_secs=None: native_call()
stop_when_listening()
run()
""",
    "in an exit hook": """
import atexit
atexit.register(time.sleep, 45)
stop_when_listening()
run()
""",
}


@pytest.mark.parametrize("wait_secs", [0.0, 1.5])
@pytest.mark.parametrize("state", _STUCK)
def test_the_process_ends_by_the_deadline_in_every_state(state: str, wait_secs: float) -> None:
    code, log, took = _run_child(f"install({wait_secs})\n" + _STUCK[state])

    assert code == 0, log
    assert "STOPPED-AT" in log
    assert took < wait_secs + _EXIT_SECS, log
    if state != "in an exit hook":
        assert took >= wait_secs - http_transport._CLOSE_SECS - _CLOCK_SECS, (
            "running calls did not get the whole wait"
        )
        reported = "index left open" in log
        assert reported or (state == "starting to listen" and "index closed" in log), log


@pytest.mark.parametrize("before_serving", [False, True])
def test_the_index_is_closed_when_there_is_time(before_serving: bool) -> None:
    code, log, took = _run_child(
        "install(20.0)\n" + ("stop()" if before_serving else "stop_when_listening()") + "\nrun()\n"
    )

    assert code == 0, log
    assert log.count("CLOSE") == 1, log
    assert "index closed" in log
    assert took < 10


def test_a_failed_server_exits_1_by_the_deadline_too() -> None:
    code, log, took = _run_child(
        """
async def startup(self, sockets=None):
    print(f"STOPPED-AT={time.time()}", file=sys.stderr, flush=True)
    raise OSError("no listening today")
t.uvicorn.Server.startup = startup
Store.close = lambda self, wait_secs=None: time.sleep(45)
install(1.0)
run()
"""
    )

    assert code == 1, log
    assert "index left open" in log
    assert took < 1.0 + _EXIT_SECS


def test_a_second_signal_ends_a_native_call() -> None:
    code, log, took = _run_child(
        """
install(40.0)
threading.Timer(0.1, signal.raise_signal, [signal.SIGTERM]).start()
threading.Timer(1.5, stop).start()
native_call()
"""
    )

    assert code == 0, log
    assert "second signal" in log
    assert took < _EXIT_SECS


def test_a_uvicorn_shutdown_that_hangs_still_leaves_time_to_close_the_index() -> None:
    """uvicorn's own timeout does not cover all of its shutdown."""
    code, log, took = _run_child(
        """
import asyncio
async def shutdown(self, sockets=None):
    print("HANGING", file=sys.stderr, flush=True)
    await asyncio.sleep(45)
t.uvicorn.Server.shutdown = shutdown
close = Store.close
def slow_close(self, wait_secs=None):
    time.sleep(0.1)
    return close(self, wait_secs)
Store.close = slow_close
install(2.0)
stop_when_listening()
run()
"""
    )

    assert code == 0, log
    assert "HANGING" in log
    assert "index closed" in log
    assert took < 2.0 + _EXIT_SECS


# Sends *chunk* until 8 MiB or until the server closes the connection.
_FLOOD = """
import socket
def flood():
    while True:
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=20)
            break
        except OSError:
            time.sleep(0.05)
    sent, reply = 0, b""
    try:
        sock.sendall(b"POST /mcp HTTP/1.1\\r\\nHost: localhost\\r\\n" + first)
        while sent < 8 * 2**20:
            sock.sendall(chunk)
            sent += len(chunk)
    except OSError:
        pass
    print(f"SENT={sent}", file=sys.stderr, flush=True)
    signal.raise_signal(signal.SIGTERM)
threading.Thread(target=flood, daemon=True).start()
install(0.5)
run()
"""


@pytest.mark.parametrize(
    ("first", "chunk"),
    [(b"", b"a: b\r\n" * 2000), (b"X: ", b"A" * 16384)],
    ids=["many headers", "one long header"],
)
def test_headers_that_never_end_are_cut_off(first: bytes, chunk: bytes) -> None:
    """One such connection took 12.5 GB of the server's memory in 5 seconds."""
    code, log, _ = _run_child(f"first, chunk = {first!r}, {chunk!r}\n" + _FLOOD)

    assert code == 0, log
    sent = int(log.partition("SENT=")[2].split("\n", 1)[0])
    # What the kernel's socket buffers take is sent too.
    assert sent < 8 * 2**20, "the server read every header"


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
install()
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
install()
signal.raise_signal(signal.SIGINT)
run()
"""
    )

    assert code == 0, log
    assert "POOL 38" in log


_LIMIT = http_transport._MAX_HEADER_BYTES


_OVER = _LIMIT + 1
_CLOSE = "Connection: close\r\n"
_UPGRADE = "Connection: Upgrade\r\nUpgrade: h2c\r\n"


@pytest.mark.parametrize(
    ("version", "header", "sent", "state", "outcome"),
    [
        ("1.1", "", [b"{}"], h11.DONE, "reading"),
        ("1.1", "", [b"{}\r\n"], h11.DONE, "reading"),
        ("1.1", "", [b"{}" + b"x" * _LIMIT], h11.DONE, "reading"),
        ("1.1", "", [b"{}" + b"x" * _OVER], h11.DONE, "closed"),
        ("1.1", "", [b"{}", b"x" * _LIMIT], h11.DONE, "reading"),
        ("1.1", "", [b"{}", b"x" * _LIMIT, b"x"], h11.DONE, "closed"),
        # h11 parses nothing after this request, so uvicorn does not stop reading,
        # and answers 400 if anything arrives in a later read.
        ("1.1", _CLOSE, [b"{}"], h11.MUST_CLOSE, "reading"),
        ("1.1", _CLOSE, [b"{}" + b"x" * _LIMIT], h11.MUST_CLOSE, "reading"),
        ("1.1", _CLOSE, [b"{}" + b"x" * _OVER], h11.MUST_CLOSE, "closed"),
        ("1.1", _CLOSE, [b"{}", b"x"], h11.ERROR, "closed with 400"),
        ("1.0", "", [b"{}" + b"x" * _LIMIT], h11.MUST_CLOSE, "reading"),
        ("1.0", "", [b"{}" + b"x" * _OVER], h11.MUST_CLOSE, "closed"),
        ("1.0", "", [b"{}", b"x"], h11.ERROR, "closed with 400"),
        ("1.1", _UPGRADE, [b"{}"], MIGHT_SWITCH_PROTOCOL, "reading"),
        ("1.1", _UPGRADE, [b"{}" + b"x" * _LIMIT], MIGHT_SWITCH_PROTOCOL, "reading"),
        ("1.1", _UPGRADE, [b"{}" + b"x" * _OVER], MIGHT_SWITCH_PROTOCOL, "closed"),
        ("1.1", _UPGRADE, [b"{}", b"x" * _LIMIT, b"x"], MIGHT_SWITCH_PROTOCOL, "closed"),
        # The body itself: uvicorn stops at 64 KiB that the app has not read.
        ("1.1", "", [b"x" * _LIMIT], h11.SEND_BODY, "reading"),
        ("1.1", "", [b"x" * _OVER], h11.SEND_BODY, "paused"),
        ("1.1", _CLOSE, [b"x" * _OVER], h11.SEND_BODY, "paused"),
        ("1.1", _UPGRADE, [b"x" * _OVER], h11.SEND_BODY, "paused"),
    ],
)
async def test_what_a_connection_holds_while_a_request_is_answered(
    version: str, header: str, sent: list[bytes], state: Any, outcome: str
) -> None:
    protocol, transport, server_state = _connection(_never_answers)
    length = 2 if sent[0].startswith(b"{}") else 2**20
    protocol.data_received(
        f"POST / HTTP/{version}\r\nHost: a\r\n{header}Content-Length: {length}\r\n\r\n".encode()
    )
    for data in sent:
        protocol.data_received(data)

    try:
        assert protocol.conn.their_state is state
        assert transport.close.called == outcome.startswith("closed")
        written = b"".join(call.args[0] for call in transport.write.call_args_list)
        assert written.startswith(b"HTTP/1.1 400") == (outcome == "closed with 400")
        if not transport.close.called:
            assert protocol.flow.read_paused == (outcome == "paused")
    finally:
        await _cancel_all(server_state)


@pytest.mark.parametrize(("extra", "outcome"), [(0, "reading"), (_OVER, "closed")])
async def test_a_pipelined_request_is_read_and_limited_like_the_first(
    extra: int, outcome: str
) -> None:
    """Its events are handled when the answer before it ends, not when data arrives."""
    answers = [asyncio.Event(), asyncio.Event()]
    waiting = iter(answers)

    async def app(_scope: Any, _receive: Any, send: Any) -> None:
        await next(waiting).wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    protocol, transport, server_state = _connection(app)
    request = b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 2\r\n\r\n{}"
    try:
        protocol.data_received(request)
        first = protocol.cycle
        # Held back until the first answer: under the limit so far, or `extra` over.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(http_transport, "_MAX_HEADER_BYTES", 2**20)
            protocol.data_received(request + b"\r\n" + b"x" * extra)
        assert not transport.close.called
        answers[0].set()
        while protocol.cycle is first:
            await asyncio.sleep(0)

        assert transport.close.called == (outcome == "closed")
        if outcome == "reading":
            assert not protocol.flow.read_paused
    finally:
        await _cancel_all(server_state)


async def _never_answers(_scope: Any, _receive: Any, _send: Any) -> None:
    await asyncio.sleep(60)


def _connection(app: Any) -> tuple[Any, MagicMock, ServerState]:
    config = uvicorn.Config(app, log_config=None, lifespan="off", ws="none")
    config.load()
    state = ServerState()
    protocol = http_transport._HubProtocol(config=config, server_state=state, app_state={})
    transport = MagicMock()
    transport.get_extra_info.return_value = None
    transport.is_closing.side_effect = lambda: transport.close.called
    protocol.connection_made(transport)
    return protocol, transport, state


async def _cancel_all(state: ServerState) -> None:
    for task in state.tasks:
        task.cancel()
    await asyncio.gather(*state.tasks, return_exceptions=True)


# Every client of `leave` goes while its call still runs.
_LEAVE_EARLY = r"""
import asyncio, json, socket
from mcp import types
async def slow(ctx, params):
    outcome = "finished"
    try:
        await asyncio.sleep(3)
        return types.ListToolsResult(tools=[])
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        print(f"CALL {params.cursor} {outcome}", file=sys.stderr, flush=True)

def request(name, era, header=""):
    params = {"cursor": name}
    if era == "2026-07-28":
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": era,
            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params})
    return (
        "POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
        "Accept: application/json, text/event-stream\r\nMcp-Method: tools/list\r\n"
        f"MCP-Protocol-Version: {era}\r\n{header}Content-Length: {len(body)}\r\n\r\n{body}"
    ).encode()

def leave(name, era, header, extra):
    with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
        sock.sendall(request(name, era, header))
        time.sleep(0.5)
        try:
            for part, times in extra:
                sock.sendall(part * times)
                time.sleep(0.05)
        except OSError as exc:
            print(f"CUT {name} {type(exc).__name__}", file=sys.stderr, flush=True)

def pipeline():
    # The second request comes while the first is answered; both get answers.
    reply = b""
    with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
        for name in ("first", "second"):
            sock.sendall(request(f"pipelined/{name}", "2026-07-28"))
            time.sleep(0.2)
        while reply.count(b"HTTP/1.1 200") < 2 and (data := sock.recv(65536)):
            reply += data
    print("PIPELINED", reply.count(b"HTTP/1.1 200"), file=sys.stderr, flush=True)

def clients():
    while True:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5)
        except urllib.error.HTTPError:
            break
        except OSError:
            time.sleep(0.05)
    threads = [threading.Thread(target=leave, args=case) for case in cases]
    threads.append(threading.Thread(target=pipeline))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    time.sleep(3.5)
    signal.raise_signal(signal.SIGTERM)

Server_ = Server
def Server(name, on_list_tools):
    return Server_(name, on_list_tools=slow)
threading.Thread(target=clients, daemon=True).start()
install()
run()
"""

_NEXT_REQUEST = b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n{}"
# Extra headers, then the writes that follow the request: bytes, and how many times.
_BYTES_AFTER_A_REQUEST: dict[str, tuple[str, list[tuple[bytes, int]]]] = {
    "nothing": ("", []),
    "an-empty-line": ("", [(b"\r\n", 1)]),
    "a-second-request": ("", [(_NEXT_REQUEST, 1)]),
    "many-writes": ("", [(b"x", 1)] * 10),
    "nothing-but-an-upgrade-header": ("Connection: Upgrade\r\nUpgrade: h2c\r\n", []),
    "bytes-after-connection-close": ("Connection: close\r\n", [(b"\r\n", 1)]),
    "a-flood": ("", [(b"x", 2**20)] * 8),
}


def test_a_disconnect_is_noticed_whatever_follows_the_request() -> None:
    """One CRLF after the request made uvicorn stop reading, and so miss the close."""
    cases = [
        (f"{era}/{name}", era, *sent)
        for era in ("2025-11-25", "2026-07-28")
        for name, sent in _BYTES_AFTER_A_REQUEST.items()
    ]
    code, log, _ = _run_child(f"cases = {cases!r}\n" + _LEAVE_EARLY)

    assert code == 0, log
    calls = dict(line.split()[1:] for line in log.splitlines() if line.startswith("CALL "))
    assert calls == {
        name: "cancelled" if era == "2026-07-28" else "finished" for name, era, *_ in cases
    } | {"pipelined/first": "finished", "pipelined/second": "finished"}, log
    assert "PIPELINED 2" in log, log
    # The bytes held for one connection are limited, or this client would block.
    cut = dict(line.split()[1:] for line in log.splitlines() if line.startswith("CUT "))
    for era in ("2025-11-25", "2026-07-28"):
        assert cut.get(f"{era}/a-flood", "TimeoutError") != "TimeoutError", log
