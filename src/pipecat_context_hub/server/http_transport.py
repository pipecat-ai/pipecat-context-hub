"""Stateless Streamable HTTP transport for the MCP server.

Importing this module loads no models and opens no index.
"""

from __future__ import annotations

import asyncio
import atexit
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
from dataclasses import dataclass
from types import FrameType, TracebackType
from typing import TYPE_CHECKING, Any, NoReturn

import anyio
import h11
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.inbound import MCP_PROTOCOL_VERSION_HEADER
from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.responses import PlainTextResponse
from uvicorn.protocols.http.h11_impl import H11Protocol

from pipecat_context_hub.server.transport import _run_atexit_bounded
from pipecat_context_hub.services.retrieval.decompose import MAX_CONCEPTS

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from pipecat_context_hub.server.search_limit import SearchLimit
    from pipecat_context_hub.services.index.reopening import ReopeningIndexStore

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"

_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")

_BRACKETED_HOST = re.compile(r"\[(?P<address>[0-9a-f:.]+)\](?::(?P<port>[0-9]{1,5}))?")
_NAMED_HOST = re.compile(r"(?P<name>[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.?)(?::(?P<port>[0-9]{1,5}))?")

# Kept back from running calls, so that the index can still be closed after them:
# this, or half of a shorter shutdown wait.
_CLOSE_SECS = 0.25
_ATEXIT_TIMEOUT_SECS = 1.0
_INDEX_LEFT_OPEN = "Shutdown: index left open, the shutdown wait ran out."

# One stop request can arrive twice: `uv run` forwards a signal that a supervisor
# also sent to the whole process group (up to 0.2 s apart when measured).
_REPEAT_SIGNAL_SECS = 1.0

# Longer than clients (often 5 s) and proxies (often 60 s) keep an idle
# connection. With uvicorn's 5 s, a client can send a request on a connection
# just as the server closes it.
_KEEP_ALIVE_SECS = 75

# What a connection may hold of headers that have not ended (the Host, Origin and
# body checks all run only after they do), and of bytes that follow a request
# while it is answered. Checked after each read, which can add 256 KiB.
_MAX_HEADER_BYTES = 64 * 1024

# The port a client leaves out of Host and Origin, by scheme.
_DEFAULT_PORT_SCHEMES = {"80": "http", "443": "https"}

# Top-level loggers that log a request's exception. Its text can hold the query.
_REQUEST_LOGGERS = ("mcp", "uvicorn")


# -- bind and header rules -----------------------------------------------------


def _canonical_host(value: str) -> str:
    """*value* (``HOST[:PORT]``) in the one spelling all equal ones share.

    That is in lower case, with the port in plain decimal and an IPv6 address
    (which needs brackets) in its short form. Raises ``ValueError`` for anything
    else, such as a scheme, a path, ``*`` or an empty value.
    """
    text = value.lower()
    if match := _BRACKETED_HOST.fullmatch(text):
        name = f"[{_short_ipv6(match['address'])}]"
    elif match := _NAMED_HOST.fullmatch(text):
        name = match["name"]
    else:
        raise ValueError(f"not a host: {value!r}")
    if match["port"] is None:
        return name
    port = int(match["port"])
    if not 0 < port <= 65535:
        raise ValueError(f"not a port: {port}")
    return f"{name}:{port}"


def parse_allowed_host(value: str) -> str:
    """The canonical form of an ``--allowed-host`` value, or ``ValueError`` with advice."""
    try:
        return _canonical_host(value)
    except ValueError:
        raise ValueError(
            f"Invalid --allowed-host {value!r}: use HOST or HOST:PORT, with brackets "
            "around an IPv6 address, and no scheme, path or '*'."
        ) from None


def _short_ipv6(text: str) -> str:
    address = ipaddress.IPv6Address(text)
    if address.ipv4_mapped is None:
        return str(address)
    # Python 3.13 writes ::ffff:192.0.2.1, but browsers send ::ffff:c000:201.
    high, low = divmod(int(address.ipv4_mapped), 0x10000)
    return f"::ffff:{high:x}:{low:x}"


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


def non_loopback_addresses(sockets: Sequence[socket.socket]) -> list[str]:
    """The addresses *sockets* are bound to that other machines may reach."""
    addresses = [str(sock.getsockname()[0]) for sock in sockets]
    return [address for address in addresses if not is_loopback(address)]


def _only_loopback(host: str, exposed: Sequence[str]) -> bool:
    """Whether *host* means loopback, and bound no other address.

    *exposed* is its :func:`non_loopback_addresses`: even ``localhost`` is
    whatever the machine's name lookup says.
    """
    return is_loopback(host) and not exposed


def bind_error(host: str, allowed_hosts: Sequence[str], exposed: Sequence[str]) -> str | None:
    """Why ``serve`` must not listen on *host*, or ``None`` if it may.

    *exposed*: its :func:`non_loopback_addresses`, or nothing if it is not bound
    yet. :func:`bind` asks again once it is.
    """
    if allowed_hosts or _only_loopback(host, exposed):
        return None
    where = f"{host!r} ({', '.join(exposed)})" if exposed else repr(host)
    return (
        f"Refusing to listen on {where}: it is not a loopback address, so name the "
        "host clients will use with --allowed-host HOST[:PORT], or bind 127.0.0.1."
    )


def build_transport_security(
    host: str, allowed_hosts: Sequence[str], exposed: Sequence[str]
) -> TransportSecuritySettings:
    """The Host and Origin lists for a server bound to *host*.

    *exposed*: its :func:`non_loopback_addresses`. With any, only
    *allowed_hosts* are listed.
    """
    hosts: list[str] = []
    origins: list[str] = []

    def allow(entry: str, schemes: tuple[str, ...], *, any_port: bool) -> None:
        for name in (entry, f"{entry}:*") if any_port else (entry,):
            hosts.append(name)
            origins.extend(f"{scheme}://{name}" for scheme in schemes)

    if _only_loopback(host, exposed):
        bound = _canonical_host(f"[{host}]" if ":" in host else host)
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


def _canonical_origin(value: str) -> str:
    """*value* (``SCHEME://HOST[:PORT]``) in canonical form, or ``ValueError``."""
    scheme, separator, host = value.partition("://")
    if not separator:
        raise ValueError(f"not an origin: {value!r}")
    return f"{scheme.lower()}://{_canonical_host(host)}"


# How each header is parsed, and the SDK's status for one that it refuses.
_CHECKED_HEADERS: dict[bytes, tuple[str, Callable[[str], str], int]] = {
    b"host": ("Host", _canonical_host, 421),
    b"origin": ("Origin", _canonical_origin, 403),
}


def check_host_headers(app: ASGIApp) -> ASGIApp:
    """*app*, given one ``Host`` and at most one ``Origin``, in canonical form.

    A value that does not parse is refused here, as the SDK refuses one that is
    not listed: the SDK compares text, and ``localhost:*`` in its list matches
    anything that starts with ``localhost:``. It also reads only the first of
    repeated headers, so a second could carry a value it would refuse. A repeated
    ``Origin`` is an invalid one (403, as MCP requires); a repeated ``Host`` gets
    HTTP's 400. The SDK compares both with its lists only after this, so a repeated
    ``Origin`` is answered before an unlisted ``Host``.
    """

    async def checked(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def refuse(text: str, status: int) -> None:
            await PlainTextResponse(text, status_code=status)(scope, receive, send)

        canonical: dict[bytes, bytes] = {}
        for name, (label, parse, status) in _CHECKED_HEADERS.items():
            values = [value.decode("latin-1") for n, value in scope["headers"] if n == name]
            if name == b"host" and len(values) > 1:
                await refuse("Repeated Host header", 400)
                return
            if values in ([], [""]):
                continue  # the SDK treats an empty header like an absent one
            try:
                (value,) = values  # fails for a second Origin
                canonical[name] = parse(value).encode("latin-1")
            except ValueError:
                logger.warning("Invalid %s header: %s", label, ", ".join(values))
                await refuse(f"Invalid {label} header", status)
                return
        await app(
            {**scope, "headers": [(n, canonical.get(n, v)) for n, v in scope["headers"]]},
            receive,
            send,
        )

    return checked


def _disconnect_cancels(scope: Scope) -> bool:
    """Whether the SDK serves *scope* with MCP 2026-07-28 or later.

    A copy of the rule in ``StreamableHTTPSessionManager._handle_request``.
    """
    if scope["type"] != "http":
        return False
    header = MCP_PROTOCOL_VERSION_HEADER.encode()
    version = next((value for name, value in scope["headers"] if name == header), None)
    return version is not None and version.decode("latin-1") not in HANDSHAKE_PROTOCOL_VERSIONS


def cancel_on_disconnect(app: ASGIApp) -> ASGIApp:
    """*app*, cancelled when the client of an MCP 2026-07-28 request goes away.

    That protocol makes a disconnect a cancellation; earlier ones say it is not
    one. The SDK notices it only on a response it streams, not on a JSON one.
    """

    async def watched(scope: Scope, receive: Receive, send: Send) -> None:
        if not _disconnect_cancels(scope):
            await app(scope, receive, send)
            return
        body_read = anyio.Event()
        gone = anyio.Event()
        answered = False
        failure: Exception | None = None

        def leave() -> None:
            gone.set()
            if not answered:
                tasks.cancel_scope.cancel()

        async def read() -> Message:
            if body_read.is_set():  # `watch` reads from now on
                await gone.wait()
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.disconnect":
                leave()
            elif not message.get("more_body", False):
                body_read.set()
            return message

        async def write(message: Message) -> None:
            nonlocal answered
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                answered = True
            await send(message)

        async def watch() -> None:
            await body_read.wait()
            while (await receive())["type"] != "http.disconnect":
                pass
            leave()

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(watch)
            try:
                await app(scope, read, write)
            except Exception as exc:  # raised below, not inside an ExceptionGroup
                failure = exc
            tasks.cancel_scope.cancel()
        if failure is not None and (answered or not gone.is_set()):
            raise failure

    return watched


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


class BindError(Exception):
    """``serve`` cannot, or must not, listen. The message is for the operator."""


@dataclass(frozen=True)
class HttpBinding:
    """Bound sockets, with the header rules that follow from their addresses."""

    sockets: tuple[socket.socket, ...]
    security: TransportSecuritySettings
    # The addresses that other machines may reach.
    exposed: tuple[str, ...]

    def close(self) -> None:
        for sock in self.sockets:
            sock.close()


def bind(host: str, port: int, allowed_hosts: Sequence[str]) -> HttpBinding:
    """Bind *host* and settle, from the addresses it got, whom to answer.

    Raises :class:`BindError`, with nothing left open.
    """
    try:
        sockets = bind_sockets(host, port)
    except OSError as exc:
        raise BindError(
            f"Cannot listen on {host!r} port {port}: "
            f"{exc.strerror or exc}. Stop whatever uses the port, or pass another "
            "--host or --port."
        ) from exc
    try:
        exposed = non_loopback_addresses(sockets)
        problem = bind_error(host, allowed_hosts, exposed)
        if problem:
            raise BindError(problem)
        security = build_transport_security(host, allowed_hosts, exposed)
    except BaseException:
        for sock in sockets:
            sock.close()
        raise
    return HttpBinding(tuple(sockets), security, tuple(exposed))


def default_pool_size(max_searches: int) -> int:
    """Threads for the loop's default executor.

    A search reads the index twice for each of its concepts, all at once; the
    other 8 threads are for ``get_doc`` and ``get_example``.
    """
    return 2 * MAX_CONCEPTS * max_searches + 8


# -- shutdown ------------------------------------------------------------------


_exiting = threading.Lock()


def _exit_now(code: int, warning: str | None = None) -> NoReturn:
    """End the process without joining worker threads.

    The first caller decides the exit code; any later one waits here for the end.
    """
    _exiting.acquire()
    if warning is not None:
        # Logged first in the time-limited step, because stderr can block.
        atexit.register(logger.warning, warning)
    _run_atexit_bounded(_ATEXIT_TIMEOUT_SECS)
    os._exit(code)


def _ignore_signal(_sig: int, _frame: FrameType | None) -> None:
    """Without a Python handler, Python does not write the wakeup descriptor."""


class ShutdownSignals:
    """SIGTERM and SIGINT, and the one shutdown deadline of an HTTP server.

    The first signal starts the deadline and asks the server to stop. At the
    deadline, or at a later signal, the process exits, whatever it is doing;
    a signal that comes very soon is the same request twice.

    A thread does all this. The main thread runs signal handlers only between
    Python instructions, so a model load or an index open would hold them up.
    """

    def __init__(self, wait_secs: float) -> None:
        self.wait_secs = min(wait_secs, threading.TIMEOUT_MAX)
        self._deadline: float | None = None
        self._exit_code = 0
        self._on_stop: Callable[[], object] | None = None
        self._previous: dict[int, Any] = {}
        self._previous_fd = -1
        self._sender: socket.socket | None = None

    def install(self) -> None:
        """Take over both signals. Main thread only."""
        receiver, self._sender = socket.socketpair()
        self._sender.setblocking(False)
        threading.Thread(
            target=self._watch, args=(receiver,), name="hub-shutdown", daemon=True
        ).start()
        self._previous_fd = self._claim_wakeup_fd(self._sender)
        for sig in (signal.SIGINT, signal.SIGTERM):
            self._previous[sig] = signal.signal(sig, _ignore_signal)

    def uninstall(self) -> None:
        """Put back what :meth:`install` replaced, and drop the deadline."""
        while self._previous:
            sig, previous = self._previous.popitem()
            signal.signal(sig, previous if previous is not None else signal.SIG_DFL)
        if self._sender is not None:
            signal.set_wakeup_fd(self._previous_fd)
            self._sender.close()
            self._sender = None

    @property
    def requested(self) -> bool:
        """Whether shutdown has begun."""
        return self._deadline is not None

    def remaining(self) -> float:
        """Seconds until the process ends: all of the wait before shutdown begins."""
        if self._deadline is None:
            return self.wait_secs
        return max(self._deadline - time.monotonic(), 0.0)

    def remaining_for_calls(self) -> float:
        """:meth:`remaining`, less the time kept back for closing the index."""
        return max(self.remaining() - min(_CLOSE_SECS, self.wait_secs / 2), 0.0)

    def attach(self, on_stop: Callable[[], object]) -> None:
        """Call *on_stop* from the thread when shutdown begins, or now if it has.

        A signal at this very moment can call it twice. Main thread only, with
        the event loop running.
        """
        self._on_stop = on_stop
        if self._sender is not None:
            self._claim_wakeup_fd(self._sender)  # asyncio took it on Windows
        if self.requested:
            on_stop()

    def fail(self) -> None:
        """Begin shutdown without a signal, and make a forced exit report failure."""
        self._exit_code = 1
        if self._sender is not None and not self.requested:
            self._sender.send(bytes([signal.SIGTERM]))

    @staticmethod
    def _claim_wakeup_fd(sender: socket.socket) -> int:
        return signal.set_wakeup_fd(sender.fileno(), warn_on_full_buffer=False)

    def _watch(self, receiver: socket.socket) -> None:
        began: float | None = None
        warning = _INDEX_LEFT_OPEN
        with receiver:
            while True:
                left = None if began is None else self.remaining()
                if left == 0:
                    break
                receiver.settimeout(left)
                try:
                    received = receiver.recv(1)
                except TimeoutError:
                    continue
                if not received:
                    return
                if received[0] not in (signal.SIGINT, signal.SIGTERM):
                    continue
                now = time.monotonic()
                if began is None:
                    began = now
                    self._deadline = now + self.wait_secs
                    if self._on_stop is not None:
                        with contextlib.suppress(Exception):
                            self._on_stop()
                elif now - began >= _REPEAT_SIGNAL_SECS:
                    warning = "Shutdown: second signal, exiting without waiting."
                    break
        _exit_now(self._exit_code, warning)


class _HubProtocol(H11Protocol):
    """Keeps reading while a request is answered, so that a disconnect is noticed.

    uvicorn stops reading when more bytes follow a request, until its answer is
    sent, and a socket that is not read does not report that its client left.
    """

    def handle_events(self) -> None:
        super().handle_events()
        if self.conn.their_state is h11.SEND_BODY:
            return  # uvicorn limits the body bytes that the app has not read
        if len(self.conn.trailing_data[0]) > _MAX_HEADER_BYTES:
            self.transport.close()
        else:
            self.flow.resume_reading()


class _HubServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # ShutdownSignals keeps them


def _without_message(kind: type[BaseException] | None, trace: TracebackType | None) -> str:
    frames = "".join(traceback.format_tb(trace))
    return f"Traceback (most recent call last):\n{frames}{kind.__name__ if kind else None}"


def _drop_exception_messages() -> None:
    """Log the SDK's and uvicorn's exceptions as a type and frames, with no message.

    Done where records are made, so it holds for every logger of theirs and
    every handler, whenever either is added.
    """
    make_record = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record: logging.LogRecord = make_record(*args, **kwargs)
        if record.exc_info and record.name.partition(".")[0] in _REQUEST_LOGGERS:
            # Formatters append exc_text as it is, in place of the exception.
            record.exc_text = _without_message(record.exc_info[0], record.exc_info[2])
            record.exc_info = None
        return record

    logging.setLogRecordFactory(factory)


def _log_loop_error(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    """Replaces asyncio's report, which prints exception messages and task results."""
    error = context.get("exception")
    if error is None:
        logger.error("asyncio: %s", context["message"])
    else:
        logger.error("asyncio: %s", _without_message(type(error), error.__traceback__))


async def _serve(
    server: Server,
    *,
    binding: HttpBinding,
    search_limit: SearchLimit,
    index_store: ReopeningIndexStore,
    signals: ShutdownSignals,
) -> NoReturn:
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_log_loop_error)
    loop.set_default_executor(
        ThreadPoolExecutor(max_workers=default_pool_size(search_limit.max_running))
    )

    failed = False
    if not signals.requested:
        app = server.streamable_http_app(
            streamable_http_path=MCP_PATH,
            stateless_http=True,
            json_response=True,
            transport_security=binding.security,
        )
        config = uvicorn.Config(
            check_host_headers(cancel_on_disconnect(app)),
            # httptools, uvicorn's first choice, puts no limit on headers.
            http=_HubProtocol,
            h11_max_incomplete_event_size=_MAX_HEADER_BYTES,
            # No log config: keep the hub's terminal-safe handlers.
            log_config=None,
            access_log=False,
            ws="none",
            lifespan="on",
            # Without it, uvicorn reads WEB_CONCURRENCY, and an empty one stops the start.
            workers=1,
            timeout_keep_alive=_KEEP_ALIVE_SECS,
            # uvicorn types this as int, but only passes it to asyncio.wait_for,
            # which takes a float.
            timeout_graceful_shutdown=signals.remaining_for_calls(),  # type: ignore[arg-type]
        )
        http = _HubServer(config)
        stop = asyncio.Event()

        def stop_serving() -> None:
            search_limit.stop()
            # sse-starlette patches this method to end open event streams.
            http.handle_exit(signal.SIGTERM, None)
            stop.set()

        signals.attach(lambda: loop.call_soon_threadsafe(stop_serving))
        serving = asyncio.create_task(
            http.serve(sockets=list(binding.sockets)), name="hub-http-serve"
        )
        stopping = asyncio.create_task(stop.wait(), name="hub-http-stop")
        listening = asyncio.create_task(_log_when_listening(http, binding.sockets))
        await asyncio.wait({serving, stopping}, return_when=asyncio.FIRST_COMPLETED)
        listening.cancel()
        # uvicorn's own timeout starts later than the deadline, and does not cover
        # the last steps of its shutdown.
        await asyncio.wait({serving}, timeout=signals.remaining_for_calls())
        error = serving.exception() if serving.done() else None
        if isinstance(error, OSError) and error.errno == errno.EADDRINUSE:
            logger.error("Another server took the port while this one was starting.")
        elif error is not None:
            logger.error("The HTTP server failed: %s: %s", type(error).__name__, error)
        failed = error is not None or not signals.requested
        if failed:
            if error is None:
                logger.error("The HTTP server stopped before any shutdown signal.")
            signals.fail()

    closed = False
    # A search between two index reads holds no index handle, so close only
    # once every search has ended.
    if await search_limit.drain(signals.remaining_for_calls()):
        # Blocks the loop, which has nothing left to do.
        try:
            closed = index_store.close(signals.remaining())
        except Exception as exc:
            logger.warning("Closing the index failed: %s", type(exc).__name__)
    if closed:
        logger.info("Shutdown: index closed.")
    _exit_now(1 if failed else 0, None if closed else _INDEX_LEFT_OPEN)


async def _log_when_listening(http: uvicorn.Server, sockets: Sequence[socket.socket]) -> None:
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
    binding: HttpBinding,
    search_limit: SearchLimit,
    index_store: ReopeningIndexStore,
    signals: ShutdownSignals,
) -> None:
    """Serve *server* over stateless HTTP until a signal, then end the process.

    The deadline of *signals* covers the open requests, the running searches and
    the index close. The process then exits with ``os._exit`` (0, or 1 if the
    HTTP server failed), because worker threads can be stuck for minutes and
    returning would join them.
    """
    _drop_exception_messages()
    # Its only INFO message is "Terminating session: None", once per request.
    noisy = logging.getLogger("mcp.server.streamable_http")
    if noisy.getEffectiveLevel() == logging.INFO:
        noisy.setLevel(logging.WARNING)
    asyncio.run(
        _serve(
            server,
            binding=binding,
            search_limit=search_limit,
            index_store=index_store,
            signals=signals,
        )
    )
