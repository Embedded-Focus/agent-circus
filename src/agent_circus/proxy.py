"""Central HTTP proxy on the host: routes ``<daemon>.<sandbox>.localhost``.

``agent-circus proxy`` listens on one local port and forwards every
connection to the router forward of the target sandbox (found via
``msb inspect``), which in turn routes to the daemon inside the guest.

Routing happens per connection, not per request: after the first
request head, bytes are copied both ways without interpretation. This
handles WebSockets, SSE and chunked bodies. The shortcut: a client that
reuses one keep-alive connection for a different Host stays on the
first backend; browsers do not do this over plain HTTP/1.1. Reverse
proxies do, so a connection for a public daemon host name carries one
response only (see :func:`pipe_single_response`).

This module duplicates the small HTTP helpers of the guest router
(``templates/circus_router.py``): ``extract_host``, ``error_response``,
``read_head``, ``pipe`` and ``splice``. The duplication is intended:
the router must stay standalone (stdlib only, no ``agent_circus`` import).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from .config import ConfigurationError
from .dashboard_http import is_dashboard_host
from .exceptions import MsbCommandError
from .proxy_stats import parse_request_line
from .public_url import PublicUrl, is_public_host, split_public_daemon_host
from .sandbox import build_inspect_args, parse_inspect_ports_ordered, router_forward

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from subprocess import CompletedProcess

    from .dashboard_http import DashboardApp
    from .proxy_stats import ConnectionTracker


class _MsbRunner(Protocol):
    """Structural type of the invoker the resolver needs (fakes included)."""

    def run(
        self,
        args: list[str],
        *,
        capture_output: bool = True,
        timeout: float | None = None,
        check: bool = True,
    ) -> CompletedProcess[str]: ...


class RouterBackend(Protocol):
    """Async read the router resolver needs from msb.

    The SDK gateway implements this directly; the cli backend keeps
    the worker-thread invoker call.
    """

    async def saved_config(self, name: str) -> str: ...


class _RouterResolverLike(Protocol):
    """Structural type of the resolver the handler needs (fakes included)."""

    def resolve(self, sandbox: str) -> Awaitable[RouterLookup]: ...


logger = logging.getLogger(__name__)

#: TTL of a cached ``msb inspect`` answer, in seconds.
RESOLVER_TTL_S = 5.0

#: Largest accepted request head, in bytes (one HTTP/1.x request head
#: plus headers).
MAX_HEAD_BYTES = 64 * 1024
#: Seconds to wait for the request head before answering 400.
HEAD_TIMEOUT_S = 10.0
#: Copy buffer size for the byte splice.
CHUNK = 64 * 1024

#: ``<daemon>.<sandbox>`` labels, shared by the localhost and the
#: public host name grammar.
_DAEMON_SANDBOX = (
    r"(?P<daemon>[a-z0-9][a-z0-9-]{0,39})\.(?P<sandbox>[a-z0-9][a-z0-9-]*)"
)
#: Strict ``<daemon>.<sandbox>.localhost[:port]`` grammar. The check is
#: the DNS rebinding guard: a foreign domain that resolves to 127.0.0.1
#: still sends its own name in Host and is rejected here.
_PROXY_HOST = re.compile(
    "^" + _DAEMON_SANDBOX + r"\.localhost(?::\d{1,5})?$",
    re.IGNORECASE,
)
#: The ``<daemon>.<sandbox>`` part in front of the public host name
#: (already lowercased by :func:`split_public_daemon_host`).
_PUBLIC_DAEMON_PREFIX = re.compile("^" + _DAEMON_SANDBOX + "$")


def parse_proxy_host(
    host: str, public_url: PublicUrl | None = None
) -> tuple[str, str] | None:
    """Split a daemon host name into daemon and sandbox.

    Accepts ``<daemon>.<sandbox>.localhost[:port]`` and, when
    *public_url* is set, ``<daemon>.<sandbox>.<public host name>[:port]``
    (both case-insensitive).

    :param host: Host header value.
    :param public_url: The public URL of the proxy, if configured.
    :returns: ``(daemon, sandbox)`` (lowercased), or ``None`` for any
        other host. This strict check is the DNS rebinding guard: a
        foreign domain that resolves to 127.0.0.1 still sends its own
        name in Host.
    """
    match = _PROXY_HOST.fullmatch(host.strip())
    if match is None:
        prefix = split_public_daemon_host(host, public_url)
        if prefix is None:
            return None
        match = _PUBLIC_DAEMON_PREFIX.fullmatch(prefix)
        if match is None:
            return None
    return match.group("daemon").lower(), match.group("sandbox").lower()


def extract_host(head: bytes) -> str | None:
    """Return the Host header value of a request head, or None.

    :param head: Raw request head bytes (headers separated by CRLF).
    :returns: The Host header value (latin-1 decoded), or ``None`` when
        the head carries no Host header.
    """
    for line in head.split(b"\r\n")[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"host":
            return value.strip().decode("latin-1")
    return None


def error_response(status: int, reason: str, text: str) -> bytes:
    """Render a plain-text HTTP error response.

    :param status: HTTP status code.
    :param reason: HTTP reason phrase.
    :param text: Human-readable body text.
    :returns: The full response bytes (head plus body).
    """
    body = (text + "\n").encode()
    return (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode() + body


async def read_head(reader: asyncio.StreamReader) -> bytes | None:
    """Read up to and including the blank line that ends the request head.

    :param reader: Client-side stream reader.
    :returns: The head bytes, or ``None`` when the peer closed early, the
        head exceeded the stream limit, the read timed out, or the
        connection failed.
    """
    try:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S)
    except (
        TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        ConnectionError,
    ):
        return None


async def pipe(
    src: asyncio.StreamReader,
    dst: asyncio.StreamWriter,
    on_data: Callable[[bytes], None] | None = None,
) -> None:
    """Copy bytes until EOF, then half-close *dst*.

    :param src: Stream to read from.
    :param dst: Stream to write to; its write end is half-closed at EOF.
    :param on_data: Optional callback invoked with every chunk before it
        is written to *dst* (used for connection accounting).
    """
    try:
        while data := await src.read(CHUNK):
            if on_data is not None:
                on_data(data)
            dst.write(data)
            await dst.drain()
        if dst.can_write_eof():
            dst.write_eof()
    except (ConnectionError, OSError, RuntimeError):
        pass


async def splice(
    cr,
    cw,
    ur,
    uw,
    on_up: Callable[[bytes], None] | None = None,
    on_down: Callable[[bytes], None] | None = None,
    *,
    single_response: bool = False,
) -> None:
    """Copy both directions until both end, then close both writers.

    :param cr: Client-side stream reader.
    :param cw: Client-side stream writer.
    :param ur: Upstream stream reader.
    :param uw: Upstream stream writer.
    :param on_up: Optional callback for client -> upstream chunks.
    :param on_down: Optional callback for upstream -> client chunks.
    :param single_response: Mark the first response with
        ``Connection: close`` (see :func:`pipe_single_response`).
    """
    down = pipe_single_response if single_response else pipe
    try:
        await asyncio.gather(pipe(cr, uw, on_up), down(ur, cw, on_down))
    finally:
        for w in (uw, cw):
            w.close()
            with contextlib.suppress(Exception):
                await w.wait_closed()


def response_status(head: bytes) -> int | None:
    """Return the status code of an HTTP/1.x response head.

    :param head: Raw response head bytes, starting with the status line.
    :returns: The status code, or ``None`` when the status line is
        malformed.
    """
    parts = head.split(b"\r\n", 1)[0].split(b" ", 2)
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def close_after_response(head: bytes) -> bytes:
    """Return *head* with ``Connection: close`` instead of keep-alive.

    Drops every ``Connection`` and ``Keep-Alive`` header and appends
    ``Connection: close``. The client then closes the connection after
    this response and cannot send a second request on it.

    :param head: Raw response head bytes, ending with a blank line.
    :returns: The changed response head, ending with a blank line.
    """
    lines = head.rstrip(b"\r\n").split(b"\r\n")
    kept = [
        line
        for line in lines[1:]
        if line.partition(b":")[0].strip().lower() not in (b"connection", b"keep-alive")
    ]
    return b"\r\n".join([lines[0], *kept, b"Connection: close"]) + b"\r\n\r\n"


async def pipe_single_response(
    src: asyncio.StreamReader,
    dst: asyncio.StreamWriter,
    on_data: Callable[[bytes], None] | None = None,
) -> None:
    """Copy one response with ``Connection: close``, then copy bytes.

    A reverse proxy keeps idle connections to the proxy in a pool and
    reuses them for any Host. The proxy routes per connection, so a
    reused connection would carry the next request, for example a shell
    request with the token, to the daemon of the first request. With
    ``Connection: close`` on the first final response, the reverse proxy
    closes the connection instead. Interim responses (``1xx``) pass
    unchanged; ``101 Switching Protocols`` turns the connection into a
    tunnel that is never reused, so it also passes unchanged.

    :param src: Upstream stream reader.
    :param dst: Client-side stream writer.
    :param on_data: Optional callback invoked with every chunk before it
        is written to *dst* (used for connection accounting).
    """
    try:
        while True:
            head = await src.readuntil(b"\r\n\r\n")
            status = response_status(head)
            final = status is None or status == 101 or status >= 200
            if final and status != 101:
                head = close_after_response(head)
            if on_data is not None:
                on_data(head)
            dst.write(head)
            await dst.drain()
            if final:
                break
    except (
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        ConnectionError,
        OSError,
        RuntimeError,
    ):
        # No complete response head: end the client connection, so the
        # reverse proxy cannot reuse it.
        dst.close()
        return
    await pipe(src, dst, on_data)


@dataclass(frozen=True)
class RouterLookup:
    """Result of a sandbox router lookup.

    :ivar status: ``"ok"`` with an *address*, ``"unknown"`` when msb does
        not know the sandbox, ``"no-router"`` when it was created without
        the router port.
    :ivar address: ``(host, host_port)`` of the router forward, if any.
    """

    status: Literal["ok", "unknown", "no-router"]
    address: tuple[str, int] | None = None


class RouterResolver:
    """Map a sandbox name to the host address of its router forward.

    Calls ``msb inspect`` (in a worker thread) and caches each answer,
    including "not found", for *ttl* seconds, so a burst of connections
    to one sandbox does not spawn an inspect per connection.
    """

    def __init__(
        self,
        invoker: _MsbRunner,
        ttl: float = RESOLVER_TTL_S,
        *,
        backend: RouterBackend | None = None,
    ) -> None:
        """Store the invoker, the cache TTL, and the read backend.

        :param invoker: Invoker bound to the resolved msb binary; the
            cli backend reads through it.
        :param ttl: Seconds an inspect answer stays cached.
        :param backend: Async read backend (the SDK gateway on the sdk
            backend); ``None`` runs ``msb inspect`` in a worker thread.
        """
        self._invoker = invoker
        self._ttl = ttl
        self._backend = backend
        self._cache: dict[str, tuple[float, RouterLookup]] = {}

    async def resolve(self, sandbox: str) -> RouterLookup:
        """Return the router lookup of a sandbox, from cache when fresh.

        :param sandbox: Sandbox name.
        :returns: The lookup result.
        """
        now = time.monotonic()
        cached = self._cache.get(sandbox)
        if cached is not None and now - cached[0] < self._ttl:
            return cached[1]
        lookup = await self._inspect(sandbox)
        self._cache[sandbox] = (now, lookup)
        return lookup

    async def _inspect(self, sandbox: str) -> RouterLookup:
        """Read the sandbox's saved config and parse the ports.

        :param sandbox: Sandbox name.
        :returns: The lookup result; failures degrade to ``"unknown"``.
        """
        try:
            if self._backend is not None:
                inspect_output = await self._backend.saved_config(sandbox)
            else:
                result = await asyncio.to_thread(
                    self._invoker.run, build_inspect_args(sandbox), check=False
                )
                if result.returncode != 0:
                    return RouterLookup(status="unknown")
                inspect_output = result.stdout
        except MsbCommandError as e:
            logger.debug("Router inspect for %s failed: %s", sandbox, e)
            return RouterLookup(status="unknown")
        try:
            ports = parse_inspect_ports_ordered(inspect_output)
        except ConfigurationError as e:
            logger.debug("Router inspect parse for %s failed: %s", sandbox, e)
            return RouterLookup(status="unknown")
        forward = router_forward(ports)
        if forward is None:
            return RouterLookup(status="no-router")
        return RouterLookup(status="ok", address=forward)


async def handle(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    resolver: _RouterResolverLike,
    tracker: ConnectionTracker | None = None,
    dashboard: DashboardApp | None = None,
    public_url: PublicUrl | None = None,
) -> None:
    """Forward one proxy connection to a sandbox router.

    Reads the request head, validates the Host, resolves the sandbox's
    router and splices the connection. The guest router answers 404 and
    502 for unknown or down daemons itself. Connections addressed to a
    dashboard host (a loopback name or the public host name) are
    answered by the dashboard and not tracked.

    :param reader: Client-side stream reader.
    :param writer: Client-side stream writer.
    :param resolver: Sandbox-to-router resolver.
    :param tracker: Optional connection tracker for dashboard accounting.
    :param dashboard: Optional dashboard app for dashboard hosts.
    :param public_url: The public URL of the proxy, if configured.
    """
    head = await read_head(reader)
    if head is not None and dashboard is not None:
        _method, path = parse_request_line(head)
        request_host = extract_host(head)
        if is_dashboard_host(request_host) or is_public_host(request_host, public_url):
            # The shell is a dashboard feature: on a daemon host,
            # /api/shell belongs to the daemon.
            if path == "/api/shell":
                await dashboard.handle_shell(head, reader, writer)
                return
            writer.write(await dashboard.respond(head))
            await writer.drain()
            writer.close()
            return
    peername = writer.get_extra_info("peername")
    if isinstance(peername, tuple) and len(peername) >= 2:
        client = f"{peername[0]}:{peername[1]}"
    else:
        client = "-"
    host = extract_host(head) if head is not None else None
    if tracker is not None:
        host_hint = host
        parsed_hint = (
            parse_proxy_host(host_hint, public_url) if host_hint is not None else None
        )
        record = tracker.open(
            client=client,
            head=head,
            host=host_hint,
            sandbox=parsed_hint[1] if parsed_hint else None,
            daemon=parsed_hint[0] if parsed_hint else None,
        )

    def fail(status: int, reason: str, text: str) -> None:
        """Answer an error, account it and close the connection."""
        if tracker is not None and record is not None:
            tracker.reject(record, status, text)
        writer.write(error_response(status, reason, text))

    async def finish() -> None:
        """Drain, close the client and stop accounting."""
        await writer.drain()
        writer.close()
        if tracker is not None and record is not None:
            tracker.close(record)

    if head is None:
        fail(400, "Bad Request", "Malformed or oversized request head")
        await finish()
        return
    host = extract_host(head)
    parsed = parse_proxy_host(host, public_url) if host is not None else None
    if parsed is None:
        fail(
            421,
            "Misdirected Request",
            "Use http://<daemon>.<sandbox>.localhost:<port>/ — open "
            "http://localhost:<port>/ for the dashboard, or list URLs "
            "with: agent-circus urls",
        )
        await finish()
        return
    daemon, sandbox = parsed
    lookup = await resolver.resolve(sandbox)
    if lookup.status == "unknown":
        fail(404, "Not Found", f"No sandbox named {sandbox!r}")
        await finish()
        return
    if lookup.status == "no-router" or lookup.address is None:
        fail(
            502,
            "Bad Gateway",
            f"Sandbox {sandbox!r} was created without the router port. "
            "Re-create it: agent-circus rm -f && agent-circus up",
        )
        await finish()
        return
    address = lookup.address
    try:
        ur, uw = await asyncio.open_connection(*address, limit=MAX_HEAD_BYTES)
    except OSError:
        fail(
            502,
            "Bad Gateway",
            f"Sandbox {sandbox!r} does not answer. Is it running? Start "
            "it with: agent-circus up",
        )
        await finish()
        return
    logger.debug("%s -> %s:%s (%s)", host, address[0], address[1], daemon)
    uw.write(head)
    await uw.drain()
    on_up = None
    on_down = None
    if tracker is not None and record is not None:
        on_up = lambda data: tracker.add_up(record, data)
        on_down = lambda data: tracker.add_down(record, data)
    try:
        await splice(
            reader,
            writer,
            ur,
            uw,
            on_up=on_up,
            on_down=on_down,
            # Requests on a public daemon host come from a reverse proxy
            # that reuses connections across hosts.
            single_response=split_public_daemon_host(host, public_url) is not None,
        )
    finally:
        if tracker is not None and record is not None:
            tracker.close(record)


async def serve(
    port: int,
    resolver: RouterResolver,
    *,
    tracker: ConnectionTracker | None = None,
    dashboard: DashboardApp | None = None,
    public_url: PublicUrl | None = None,
) -> None:
    """Run the proxy server until cancelled.

    Binds ``127.0.0.1`` (required) and ``::1`` (best effort; browsers may
    try ``::1`` first for ``*.localhost``). Never binds a wildcard
    address.

    :param port: Host port to listen on.
    :param resolver: Sandbox-to-router resolver.
    :param tracker: Optional connection tracker for dashboard accounting.
    :param dashboard: Optional dashboard app for dashboard hosts.
    :param public_url: The public URL of the proxy, if configured.
    """
    loop = asyncio.get_running_loop()
    background: set[asyncio.Task[None]] = set()

    def _accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = loop.create_task(
            _guarded(reader, writer, resolver, tracker, dashboard, public_url)
        )
        background.add(task)
        task.add_done_callback(background.discard)

    servers = [
        await asyncio.start_server(
            _accepted, host="127.0.0.1", port=port, limit=MAX_HEAD_BYTES
        )
    ]
    try:
        v6 = await asyncio.start_server(
            _accepted, host="::1", port=port, limit=MAX_HEAD_BYTES
        )
        servers.append(v6)
    except OSError as e:
        logger.debug("IPv6 proxy listener on [::1]:%s not available: %s", port, e)
    # The CLI command already echoes the listening line to the terminal;
    # a per-connection log would be too noisy, so this stays at debug.
    # Collection starts only after both bind attempts, so a bind failure
    # never leaves a dashboard task behind.
    if dashboard is not None:
        dashboard.start()
    try:
        await asyncio.gather(*(server.serve_forever() for server in servers))
    finally:
        if dashboard is not None:
            await dashboard.close()
        for server in servers:
            server.close()
            await server.wait_closed()


async def _guarded(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    resolver: _RouterResolverLike,
    tracker: ConnectionTracker | None = None,
    dashboard: DashboardApp | None = None,
    public_url: PublicUrl | None = None,
) -> None:
    """Run one handler and log instead of raising, so one bad connection
    never kills the server."""
    try:
        await handle(reader, writer, resolver, tracker, dashboard, public_url)
    except Exception:
        logger.exception("Proxy connection handler failed")
        with contextlib.suppress(Exception):
            writer.close()
