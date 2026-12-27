"""Stateless Streamable HTTP transport for the MCP server.

Importing this module loads no models and opens no index.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import ipaddress
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from types import FrameType
from typing import TYPE_CHECKING, Any

import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings

from pipecat_context_hub.server.transport import _run_atexit_bounded
from pipecat_context_hub.shared.terminal import echo

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

    from pipecat_context_hub.server.search_limit import SearchLimit
    from pipecat_context_hub.services.index.reopening import ReopeningIndexStore

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"

_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")

_BRACKETED_HOST = re.compile(r"\[(?P<address>[0-9a-f:.]+)\](?::(?P<port>[0-9]{1,5}))?")
_NAMED_HOST = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.?(?::(?P<port>[0-9]{1,5}))?")

# close(0) also fails when another thread holds the lock only briefly.
_MIN_CLOSE_WAIT_SECS = 0.25
# Closing Chroma itself can hang, past the wait close() was given.
_CLOSE_HANG_SECS = 1.0
_ATEXIT_TIMEOUT_SECS = 1.0

# One stop request can arrive twice: `uv run` forwards a signal that a supervisor
# also sent to the whole process group (up to 0.2 s apart when measured).
_REPEAT_SIGNAL_SECS = 1.0

# Longer than clients (often 5 s) and proxies (often 60 s) keep an idle
# connection. With uvicorn's 5 s, a client can send a request on a connection
# just as the server closes it.
_KEEP_ALIVE_SECS = 75

# The port a client leaves out of Host and Origin, by scheme.
_DEFAULT_PORT_SCHEMES = {"80": "http", "443": "https"}

# Loggers of the MCP SDK and uvicorn that log a request's exception. Its text
# can hold the query.
_REQUEST_LOGGERS = (
    "mcp.server._streamable_http_modern",
    "mcp.server.runner",
    "mcp.server.streamable_http",
    "mcp.server.streamable_http_manager",
    "mcp.shared.direct_dispatcher",
    "mcp.shared.jsonrpc_dispatcher",
    "uvicorn.error",
)


# -- bind and header rules -----------------------------------------------------


def parse_allowed_host(value: str) -> str:
    """Return *value* (``HOST[:PORT]``) lower-cased, or raise ``ValueError``.

    An IPv6 address needs brackets. A scheme, a path, ``*`` and an empty value
    are invalid.
    """
    text = value.lower()
    match = _BRACKETED_HOST.fullmatch(text) or _NAMED_HOST.fullmatch(text)
    valid = match is not None
    if match is not None:
        if "address" in match.re.groupindex:
            try:
                ipaddress.IPv6Address(match["address"])
            except ValueError:
                valid = False
        if match["port"] is not None and not 0 < int(match["port"]) <= 65535:
            valid = False
    if not valid:
        raise ValueError(
            f"Invalid --allowed-host {value!r}: use HOST or HOST:PORT, with brackets "
            "around an IPv6 address, and no scheme, path or '*'."
        )
    return text


def is_loopback(host: str) -> bool:
    """Whether *host* is ``localhost``, in ``127.0.0.0/8``, or ``::1``."""
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return address.is_loopback
    return address == ipaddress.IPv6Address("::1")


def bind_error(host: str, allowed_hosts: Sequence[str]) -> str | None:
    """Why ``serve`` must not bind *host*, or ``None`` if it may."""
    if is_loopback(host) or allowed_hosts:
        return None
    return (
        f"Refusing to listen on {host!r}: it is not a loopback address, so name the "
        "host clients will use with --allowed-host HOST[:PORT], or bind 127.0.0.1."
    )


def build_transport_security(host: str, allowed_hosts: Sequence[str]) -> TransportSecuritySettings:
    """The Host and Origin lists for a server bound to *host*."""
    hosts: list[str] = []
    origins: list[str] = []

    def allow(entry: str, schemes: tuple[str, ...], *, any_port: bool) -> None:
        for name in (entry, f"{entry}:*") if any_port else (entry,):
            hosts.append(name)
            origins.extend(f"{scheme}://{name}" for scheme in schemes)

    if is_loopback(host):
        bound = host.lower()
        if ":" in bound:
            bound = f"[{bound}]"
        for name in dict.fromkeys((*_LOOPBACK_NAMES, bound)):
            allow(name, ("http",), any_port=True)
    for value in allowed_hosts:
        entry = parse_allowed_host(value)
        has_port = not entry.endswith("]") and ":" in entry.rpartition("]")[2]
        allow(entry, ("http", "https"), any_port=not has_port)
        name, _, port = entry.rpartition(":")
        if has_port and port in _DEFAULT_PORT_SCHEMES:
            allow(name, (_DEFAULT_PORT_SCHEMES[port],), any_port=False)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(hosts)),
        allowed_origins=list(dict.fromkeys(origins)),
    )


def fold_host_case(app: ASGIApp) -> ASGIApp:
    """*app*, given ``Host`` and ``Origin`` in lower case.

    Host names ignore case, but the SDK compares these headers exactly with the
    lower-case lists of :func:`build_transport_security`, and some clients (curl
    among them) send the name as the user typed it.
    """

    async def folded(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = [
                (name, value.lower() if name in (b"host", b"origin") else value)
                for name, value in scope["headers"]
            ]
            scope = {**scope, "headers": headers}
        await app(scope, receive, send)

    return folded


def bind_sockets(host: str, port: int) -> list[socket.socket]:
    """Bind (without listening) every address *host* resolves to.

    The same addresses and options as ``asyncio``'s ``create_server``, so that
    a port in use is reported before the models load. Raises ``OSError``.
    Linux lets two processes bind a port that neither listens on yet; the
    second then fails when it starts to listen.
    """
    try:
        infos = socket.getaddrinfo(
            host or None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
    except UnicodeError as exc:
        raise OSError(f"invalid host name {host!r}") from exc

    sockets: list[socket.socket] = []
    unavailable: OSError | None = None
    try:
        for family, kind, proto, _name, address in dict.fromkeys(infos):
            try:
                sock = socket.socket(family, kind, proto)
            except OSError as exc:
                unavailable = exc
                continue
            sockets.append(sock)
            if os.name == "posix" and sys.platform != "cygwin":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6 and hasattr(socket, "IPPROTO_IPV6"):
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            try:
                sock.bind(address)
            except OSError as exc:
                if exc.errno != errno.EADDRNOTAVAIL:
                    raise
                # The address family is not enabled on this machine.
                unavailable = exc
                sockets.pop()
                sock.close()
        if not sockets:
            raise unavailable or OSError(f"no address to listen on for {host!r}")
    except BaseException:
        for sock in sockets:
            sock.close()
        raise
    return sockets


def default_pool_size(max_searches: int) -> int:
    """Threads for the loop's default executor.

    A five-concept search can use 10 at once (five embeddings, then ten index
    reads); the other 8 are for ``get_doc`` and ``get_example``.
    """
    return 10 * max_searches + 8


# -- shutdown ------------------------------------------------------------------


def _exit_now(code: int) -> None:
    """End the process without joining worker threads."""
    _run_atexit_bounded(_ATEXIT_TIMEOUT_SECS)
    os._exit(code)


class ShutdownSignals:
    """SIGTERM and SIGINT for the whole life of an HTTP server.

    The first signal is recorded and passed on to the server; a later one exits
    at once, unless it comes so soon that it is the same request twice. These handlers stay in place while uvicorn serves, so nothing is
    captured and raised again afterwards.
    """

    def __init__(self) -> None:
        self._received_at: float | None = None
        self._exiting = False
        self._server: uvicorn.Server | None = None
        self._previous: dict[int, Any] = {}

    def install(self) -> None:
        """Put the handlers in place. Main thread only."""
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(sig, self._handle)
            self._previous.setdefault(sig, previous)

    def uninstall(self) -> None:
        """Put back the handlers :meth:`install` replaced."""
        while self._previous:
            sig, previous = self._previous.popitem()
            signal.signal(sig, previous if previous is not None else signal.SIG_DFL)

    @property
    def requested(self) -> bool:
        """Whether a shutdown signal has arrived."""
        return self._received_at is not None

    @property
    def received_at(self) -> float | None:
        """``time.monotonic()`` of the first signal."""
        return self._received_at

    def attach(self, server: uvicorn.Server) -> None:
        """Pass signals on to *server*, including one that already arrived."""
        self._server = server
        if self.requested:
            server.handle_exit(signal.SIGTERM, None)

    def _handle(self, sig: int, frame: FrameType | None) -> None:
        if self._received_at is None:
            self._received_at = time.monotonic()
            if self._server is not None:
                self._server.handle_exit(sig, frame)
            return
        if time.monotonic() - self._received_at < _REPEAT_SIGNAL_SECS:
            return
        if self._exiting:
            os._exit(0)
        self._exiting = True
        # Not through logging: this handler may have interrupted a log call, or a
        # write to stderr, which then raises rather than nests.
        with contextlib.suppress(Exception):
            echo("pipecat-context-hub: second signal, exiting without waiting.", err=True)
        _exit_now(0)


class _HubServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, on_exit: Callable[[], None]) -> None:
        super().__init__(config)
        self._on_exit = on_exit

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # ShutdownSignals keeps the handlers: uvicorn's own raise each captured
        # signal again after serving, which would look like a second one.
        yield

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._on_exit()
        # sse-starlette patches the base method to end open event streams.
        super().handle_exit(sig, frame)


class _WithoutExceptionText(logging.Filter):
    """Keep an exception's type and frames, drop its message."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[0] is not None:
            kind, _value, trace = record.exc_info
            frames = "".join(traceback.format_tb(trace)).rstrip()
            record.msg = f"{record.getMessage()} [{kind.__name__}]\n{frames}"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
        return True


_WITHOUT_EXCEPTION_TEXT = _WithoutExceptionText()


async def _close_index(index_store: ReopeningIndexStore, wait_secs: float) -> bool:
    """``index_store.close(wait_secs)`` in its own thread, so signals are seen.

    Not the default executor, whose threads may all be busy.
    """
    loop = asyncio.get_running_loop()
    result: asyncio.Future[bool] = loop.create_future()

    def settle(closed: bool) -> None:
        if not result.done():
            result.set_result(closed)

    def close() -> None:
        closed = False
        try:
            closed = index_store.close(wait_secs)
        except Exception as exc:
            logger.warning("Closing the index failed: %s", type(exc).__name__)
        with contextlib.suppress(RuntimeError):  # the loop has already gone
            loop.call_soon_threadsafe(settle, closed)

    threading.Thread(target=close, name="hub-index-close", daemon=True).start()
    done, _ = await asyncio.wait({result}, timeout=wait_secs + _CLOSE_HANG_SECS)
    return bool(done) and result.result()


async def _serve(
    server: Server,
    *,
    sockets: list[socket.socket],
    security: TransportSecuritySettings,
    search_limit: SearchLimit,
    index_store: ReopeningIndexStore,
    signals: ShutdownSignals,
    shutdown_wait_secs: float,
) -> None:
    loop = asyncio.get_running_loop()
    loop.set_default_executor(
        ThreadPoolExecutor(max_workers=default_pool_size(search_limit.max_running))
    )
    failed = False
    if not signals.requested:
        app = server.streamable_http_app(
            streamable_http_path=MCP_PATH,
            stateless_http=True,
            json_response=True,
            transport_security=security,
        )
        config = uvicorn.Config(
            fold_host_case(app),
            # No log config: keep the hub's terminal-safe handlers.
            log_config=None,
            access_log=False,
            ws="none",
            lifespan="on",
            timeout_keep_alive=_KEEP_ALIVE_SECS,
            # Typed as int; a fraction works.
            timeout_graceful_shutdown=shutdown_wait_secs,  # type: ignore[arg-type]
        )
        stop = asyncio.Event()

        def on_exit() -> None:
            search_limit.stop()
            loop.call_soon_threadsafe(stop.set)

        http = _HubServer(config, on_exit)
        signals.attach(http)
        serving = asyncio.create_task(http.serve(sockets=sockets), name="hub-http-serve")
        stopping = asyncio.create_task(stop.wait(), name="hub-http-stop")
        listening = asyncio.create_task(_log_when_listening(http, sockets))
        await asyncio.wait({serving, stopping}, return_when=asyncio.FIRST_COMPLETED)
        listening.cancel()
        received_at = signals.received_at
        if not serving.done() and received_at is not None:
            # uvicorn waits for closing connections without a timeout.
            remaining = received_at + shutdown_wait_secs - time.monotonic()
            await asyncio.wait({serving}, timeout=max(remaining, 0.0))
        error = serving.exception() if serving.done() else None
        if isinstance(error, OSError) and error.errno == errno.EADDRINUSE:
            logger.error("Another server took the port while this one was starting.")
        elif error is not None:
            logger.error("The HTTP server failed: %s: %s", type(error).__name__, error)
        failed = error is not None or not signals.requested
        if failed and error is None:
            logger.error("The HTTP server stopped before any shutdown signal.")

    received_at = signals.received_at
    deadline = (time.monotonic() if received_at is None else received_at) + shutdown_wait_secs

    def remaining_secs() -> float:
        return max(deadline - time.monotonic(), 0.0)

    closed = False
    # A search between two index reads holds no index handle, so close only
    # once every search has ended.
    if await search_limit.drain(remaining_secs()):
        closed = await _close_index(index_store, max(remaining_secs(), _MIN_CLOSE_WAIT_SECS))
    if closed:
        logger.info("Shutdown: index closed.")
    else:
        logger.warning("Shutdown: index left open, a call was still running.")

    for sock in sockets:
        sock.close()
    for handler in logging.getLogger().handlers:
        with contextlib.suppress(Exception):
            handler.flush()
    _exit_now(1 if failed else 0)


async def _log_when_listening(http: uvicorn.Server, sockets: list[socket.socket]) -> None:
    while not http.started:
        await asyncio.sleep(0.05)
    for sock in sockets:
        host, port = sock.getsockname()[:2]
        if ":" in host:
            host = f"[{host}]"
        logger.info("Listening on http://%s:%d%s", host, port, MCP_PATH)


def serve_http(
    server: Server,
    *,
    sockets: list[socket.socket],
    security: TransportSecuritySettings,
    search_limit: SearchLimit,
    index_store: ReopeningIndexStore,
    signals: ShutdownSignals,
    shutdown_wait_secs: float,
) -> None:
    """Serve *server* over stateless HTTP until a signal, then end the process.

    One deadline, *shutdown_wait_secs* after the first signal, covers the open
    requests, the running searches and the index close. The process then exits
    with ``os._exit`` (0, or 1 if the HTTP server failed), because worker threads
    can be stuck for minutes and returning would join them.
    """
    for name in _REQUEST_LOGGERS:
        logging.getLogger(name).addFilter(_WITHOUT_EXCEPTION_TEXT)
    # Its only INFO message is "Terminating session: None", once per request.
    noisy = logging.getLogger("mcp.server.streamable_http")
    if noisy.getEffectiveLevel() == logging.INFO:
        noisy.setLevel(logging.WARNING)
    asyncio.run(
        _serve(
            server,
            sockets=sockets,
            security=security,
            search_limit=search_limit,
            index_store=index_store,
            signals=signals,
            shutdown_wait_secs=shutdown_wait_secs,
        )
    )
