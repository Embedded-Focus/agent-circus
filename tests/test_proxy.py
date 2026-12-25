"""Tests for the central host proxy (agent-circus proxy)."""

import asyncio
import contextlib
import importlib.util
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, ClassVar, cast

if TYPE_CHECKING:
    from agent_circus.dashboard_http import DashboardApp

import pytest
from conftest import CallsGateway
from typer.testing import CliRunner

import agent_circus.cli as cli_module
import agent_circus.proxy as proxy_module
from agent_circus.cli import app
from agent_circus.proxy import (
    RouterLookup,
    RouterResolver,
    handle,
    parse_proxy_host,
)
from agent_circus.public_url import PublicUrl

runner = CliRunner()

TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "agent_circus"
    / "templates"
    / "circus_router.py"
)


def _load_router_module():
    spec = importlib.util.spec_from_file_location("circus_router_proxy", TEMPLATE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("opencode-web.agents-foo.localhost", ("opencode-web", "agents-foo")),
        ("opencode-web.agents-foo.localhost:7700", ("opencode-web", "agents-foo")),
        ("OpenCode-Web.Agents-Foo.localhost", ("opencode-web", "agents-foo")),
    ],
)
def test_parse_proxy_host_accepts_daemon_sandbox_localhost(host, expected):
    assert parse_proxy_host(host) == expected


@pytest.mark.parametrize(
    "host",
    [
        "evil.com",
        "a.b.localhost.evil.com",
        "localhost",
        "a.localhost",
        "a.b.c.localhost",
        "localhost.",
        "",
    ],
)
def test_parse_proxy_host_rejects_foreign_domains(host):
    assert parse_proxy_host(host) is None


PUBLIC = PublicUrl("https", "circus.example", None, daemons=True)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("web.agents-foo.circus.example", ("web", "agents-foo")),
        ("Web.Agents-Foo.Circus.Example:443", ("web", "agents-foo")),
        ("web.agents-foo.localhost:7700", ("web", "agents-foo")),
    ],
)
def test_parse_proxy_host_accepts_public_daemon_hosts(host, expected):
    assert parse_proxy_host(host, PUBLIC) == expected


@pytest.mark.parametrize(
    "host",
    [
        "circus.example",
        "agents-foo.circus.example",
        "a.web.agents-foo.circus.example",
        "web.agents-foo.evilcircus.example",
        "web.agents_foo.circus.example",
        "web.agents-foo.circus.example.evil.com",
    ],
)
def test_parse_proxy_host_rejects_other_public_names(host):
    assert parse_proxy_host(host, PUBLIC) is None


def test_parse_proxy_host_ignores_public_names_without_public_url():
    assert parse_proxy_host("web.agents-foo.circus.example") is None


class FakeInvoker:
    """Counts inspect calls; returns a scripted ports payload."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=self.behavior.get("inspect_rc", 0),
                stdout=self.behavior.get("inspect_json", "{}"),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


def test_resolver_caches_within_ttl(monkeypatch):
    FakeInvoker.behavior = {
        "inspect_json": json.dumps(
            {
                "config": {
                    "network": {
                        "ports": [
                            {
                                "guest_port": 7780,
                                "host_bind": "127.0.0.1",
                                "host_port": 51234,
                                "protocol": "tcp",
                            }
                        ]
                    }
                }
            }
        )
    }
    invoker = FakeInvoker(Path("/fake"))
    resolver = RouterResolver(invoker, CallsGateway(invoker.run))
    clock = {"now": 0.0}
    monkeypatch.setattr(
        proxy_module, "time", SimpleNamespace(monotonic=lambda: clock["now"])
    )

    async def scenario():
        first = await resolver.resolve("agents-foo")
        clock["now"] += 1.0
        second = await resolver.resolve("agents-foo")
        clock["now"] += 10.0
        third = await resolver.resolve("agents-foo")
        return first, second, third

    first, second, third = asyncio.run(scenario())
    assert first == second == RouterLookup("ok", ("127.0.0.1", 51234))
    assert third == RouterLookup("ok", ("127.0.0.1", 51234))
    # Two inspects: one initial, one after the TTL elapsed.
    assert len(FakeInvoker.behavior["calls"]) == 2


def test_resolver_unknown_sandbox():
    FakeInvoker.behavior = {"inspect_rc": 1}
    resolver = RouterResolver(
        FakeInvoker(Path("/fake")), CallsGateway(FakeInvoker(Path("/fake")).run)
    )
    assert asyncio.run(resolver.resolve("agents-nope")) == RouterLookup("unknown")


def test_resolver_no_router_forward():
    FakeInvoker.behavior = {
        "inspect_json": json.dumps(
            {
                "config": {
                    "network": {
                        "ports": [
                            {
                                "guest_port": 8000,
                                "host_bind": "127.0.0.1",
                                "host_port": 8000,
                                "protocol": "tcp",
                            }
                        ]
                    }
                }
            }
        )
    }
    resolver = RouterResolver(
        FakeInvoker(Path("/fake")), CallsGateway(FakeInvoker(Path("/fake")).run)
    )
    assert asyncio.run(resolver.resolve("agents-foo")) == RouterLookup("no-router")


async def _read_all(reader: asyncio.StreamReader) -> bytes:
    chunks = []
    while True:
        try:
            chunk = await asyncio.wait_for(reader.read(4096), 2.0)
        except TimeoutError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _proxy_scenario(
    lookup: RouterLookup,
    host: str,
    tmp_path: Path,
    public_url: PublicUrl | None = None,
):
    """Run a full proxy + guest-router + backend chain; return response bytes."""

    async def scenario():
        router = _load_router_module()

        async def backend(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            body = b"backend-ok"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await writer.drain()
            writer.close()

        backend_server = await asyncio.start_server(backend, "127.0.0.1", 0)
        backend_port = backend_server.sockets[0].getsockname()[1]
        routes_file = tmp_path / "routes.json"
        await asyncio.to_thread(
            routes_file.write_text, json.dumps({"web": backend_port})
        )
        router_server = await asyncio.start_server(
            lambda r, w: router.handle(r, w, router.Routes(str(routes_file))),
            "127.0.0.1",
            0,
        )
        router_port = router_server.sockets[0].getsockname()[1]

        # The proxy uses a stub resolver that returns the scripted lookup,
        # pointing at the real guest-router server above.
        if lookup.status == "ok" and lookup.address == ("127.0.0.1", 0):
            effective = RouterLookup("ok", ("127.0.0.1", router_port))
        else:
            effective = lookup

        class StubResolver:
            async def resolve(self, sandbox: str) -> RouterLookup:
                return effective

        proxy_server = await asyncio.start_server(
            lambda r, w: handle(  # type: ignore[arg-type]
                r, w, StubResolver(), public_url=public_url
            ),
            "127.0.0.1",
            0,
        )
        proxy_port = proxy_server.sockets[0].getsockname()[1]
        try:
            cr, cw = await asyncio.open_connection("127.0.0.1", proxy_port)
            cw.write(f"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            await cw.drain()
            data = await _read_all(cr)
            cw.close()
            return data
        finally:
            for server in (backend_server, router_server, proxy_server):
                server.close()
                await server.wait_closed()

    return asyncio.run(scenario())


def test_proxy_routes_through_router_to_daemon(tmp_path):
    # RouterLookup("ok", ("127.0.0.1", 0)) means: point the stub at the
    # real router server started inside the scenario.
    data = _proxy_scenario(
        RouterLookup("ok", ("127.0.0.1", 0)), "web.agents-foo.localhost:7700", tmp_path
    )
    assert data.startswith(b"HTTP/1.1 200 OK")
    assert b"backend-ok" in data


def test_proxy_routes_public_daemon_host_through_router(tmp_path):
    data = _proxy_scenario(
        RouterLookup("ok", ("127.0.0.1", 0)),
        "web.agents-foo.circus.example",
        tmp_path,
        public_url=PUBLIC,
    )
    assert data.startswith(b"HTTP/1.1 200 OK")
    assert b"backend-ok" in data


def test_proxy_rejects_public_daemon_host_without_public_url(tmp_path):
    data = _proxy_scenario(
        RouterLookup("ok", ("127.0.0.1", 0)),
        "web.agents-foo.circus.example",
        tmp_path,
    )
    assert data.startswith(b"HTTP/1.1 421")


def test_proxy_rejects_foreign_host_with_421(tmp_path):
    data = _proxy_scenario(RouterLookup("ok", ("127.0.0.1", 1)), "evil.com", tmp_path)
    assert data.startswith(b"HTTP/1.1 421 Misdirected Request")


def test_proxy_reports_missing_router_with_502(tmp_path):
    data = _proxy_scenario(
        RouterLookup("no-router"), "web.agents-foo.localhost", tmp_path
    )
    assert data.startswith(b"HTTP/1.1 502 Bad Gateway")
    assert b"Re-create it" in data


def test_proxy_command_reports_port_in_use(tmp_path, monkeypatch):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"")
    monkeypatch.setattr(cli_module, "_resolve_invoker", lambda w: (None, None))
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    try:
        port = blocker.getsockname()[1]
        result = runner.invoke(app, ["proxy", "-p", str(port), "-w", str(tmp_path)])
        assert result.exit_code == 1
        assert "is in use" in result.output
        assert "AGENT_CIRCUS_PROXY_PORT" in result.output
    finally:
        blocker.close()


def test_serve_starts_and_closes_the_dashboard_on_shutdown():
    """serve() starts collection after the listeners and closes the
    app (task plus shells) exactly once when it stops."""

    async def scenario():
        import agent_circus.proxy as pm

        calls = {"start": 0, "close": 0, "close_all": 0}

        class Shells:
            async def close_all(self):
                calls["close_all"] += 1

        class Dashboard:
            shells = Shells()

            def start(self):
                calls["start"] += 1

            async def close(self):
                calls["close"] += 1
                await self.shells.close_all()

        task = asyncio.create_task(
            pm.serve(
                0,
                RouterResolver(
                    _FakeInvoker(Path("/fake")),
                    CallsGateway(_FakeInvoker(Path("/fake")).run),
                ),
                dashboard=cast("DashboardApp", Dashboard()),
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return calls

    calls = asyncio.run(scenario())
    assert calls["start"] == 1
    assert calls["close"] == 1
    assert calls["close_all"] == 1


def test_serve_bind_failure_never_starts_the_dashboard():
    """A listener bind failure aborts serve() before start(), so no
    dashboard task or shell cleanup can be left behind."""

    async def scenario():
        import agent_circus.proxy as pm

        calls = {"start": 0, "close": 0}

        class Shells:
            async def close_all(self):
                return None

        class Dashboard:
            shells = Shells()

            def start(self):
                calls["start"] += 1

            async def close(self):
                calls["close"] += 1

        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = blocker.sockets[0].getsockname()[1]
        try:
            task = asyncio.create_task(
                pm.serve(
                    port,
                    RouterResolver(
                        _FakeInvoker(Path("/fake")),
                        CallsGateway(_FakeInvoker(Path("/fake")).run),
                    ),
                    dashboard=cast("DashboardApp", Dashboard()),
                )
            )
            with contextlib.suppress(OSError):
                await task
        finally:
            blocker.close()
            await blocker.wait_closed()
        return calls

    calls = asyncio.run(scenario())
    assert calls == {"start": 0, "close": 0}


class _FakeInvoker:
    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        from types import SimpleNamespace

        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


# ---- one response per connection on public daemon hosts --------------------

from agent_circus.proxy import close_after_response, response_status


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"HTTP/1.1 200 OK\r\n\r\n", 200),
        (b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n", 101),
        (b"HTTP/1.0 404\r\n\r\n", 404),
        (b"garbage\r\n\r\n", None),
        (b"HTTP/1.1 abc OK\r\n\r\n", None),
    ],
)
def test_response_status_reads_the_status_line(head, expected):
    assert response_status(head) == expected


def test_close_after_response_replaces_keep_alive_headers():
    head = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Length: 2\r\n"
        b"connection: keep-alive\r\n"
        b"Keep-Alive: timeout=5\r\n"
        b"X-Test: 1\r\n\r\n"
    )
    assert close_after_response(head) == (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Length: 2\r\n"
        b"X-Test: 1\r\n"
        b"Connection: close\r\n\r\n"
    )


def _keep_alive_scenario(
    host: str, requests: list[bytes], responses: list[bytes]
) -> tuple[list[bytes], list[bytes]]:
    """Send *requests* on one client connection through the proxy.

    A keep-alive daemon answers each request head with the next entry
    of *responses* (a request with ``Content-Length`` is read with its
    body first).

    :returns: ``(heads the daemon received, raw data the client
        received after each request)``.
    """
    seen: list[bytes] = []

    async def scenario():
        async def daemon(reader, writer):
            for response in responses:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionError):
                    break
                seen.append(head)
                for line in head.split(b"\r\n"):
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        await reader.readexactly(int(value))
                writer.write(response)
                await writer.drain()
            writer.close()

        daemon_server = await asyncio.start_server(daemon, "127.0.0.1", 0)
        daemon_port = daemon_server.sockets[0].getsockname()[1]

        class StubResolver:
            async def resolve(self, sandbox: str) -> RouterLookup:
                return RouterLookup("ok", ("127.0.0.1", daemon_port))

        proxy_server = await asyncio.start_server(
            lambda r, w: handle(  # type: ignore[arg-type]
                r, w, StubResolver(), public_url=PUBLIC
            ),
            "127.0.0.1",
            0,
        )
        proxy_port = proxy_server.sockets[0].getsockname()[1]
        received: list[bytes] = []
        try:
            cr, cw = await asyncio.open_connection("127.0.0.1", proxy_port)
            for request in requests:
                cw.write(request.replace(b"{host}", host.encode()))
                await cw.drain()
                received.append(await _read_all(cr))
            cw.close()
            return seen, received
        finally:
            for server in (daemon_server, proxy_server):
                server.close()
                await server.wait_closed()

    return asyncio.run(scenario())


_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n\r\nok"


def test_public_daemon_response_tells_the_client_to_close():
    seen, received = _keep_alive_scenario(
        "web.agents-foo.circus.example",
        [b"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n"],
        [_OK],
    )
    # A reverse proxy closes the connection after this response, so it
    # cannot reuse the connection for a request to another host.
    assert received[0].startswith(b"HTTP/1.1 200 OK\r\n")
    assert b"\r\nConnection: close\r\n" in received[0]
    assert b"keep-alive" not in received[0]
    assert received[0].endswith(b"\r\n\r\nok")
    assert len(seen) == 1


def test_localhost_daemon_connection_keeps_keep_alive():
    seen, received = _keep_alive_scenario(
        "web.agents-foo.localhost:7700",
        [
            b"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n",
            b"GET /two HTTP/1.1\r\nHost: {host}\r\n\r\n",
        ],
        [_OK, _OK],
    )
    assert received[0] == _OK
    assert len(seen) == 2


def test_public_daemon_post_body_reaches_the_daemon():
    seen, received = _keep_alive_scenario(
        "web.agents-foo.circus.example",
        [b"POST / HTTP/1.1\r\nHost: {host}\r\nContent-Length: 5\r\n\r\nhello"],
        [_OK],
    )
    assert received[0].startswith(b"HTTP/1.1 200 OK\r\n")
    assert len(seen) == 1


def test_public_daemon_interim_and_upgrade_responses_pass_unchanged():
    upgrade = (
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
    )
    _seen, received = _keep_alive_scenario(
        "web.agents-foo.circus.example",
        [b"GET /ws HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n\r\n"],
        [b"HTTP/1.1 103 Early Hints\r\nLink: </a.css>\r\n\r\n" + upgrade],
    )
    assert received[0] == (
        b"HTTP/1.1 103 Early Hints\r\nLink: </a.css>\r\n\r\n" + upgrade
    )


def test_public_daemon_interim_response_then_final_gets_close():
    _seen, received = _keep_alive_scenario(
        "web.agents-foo.circus.example",
        [b"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n"],
        [b"HTTP/1.1 100 Continue\r\n\r\n" + _OK],
    )
    assert received[0].startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n")
    assert b"\r\nConnection: close\r\n" in received[0]


def test_public_daemon_without_response_closes_the_client_connection():
    async def scenario():
        async def daemon(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.close()

        daemon_server = await asyncio.start_server(daemon, "127.0.0.1", 0)
        daemon_port = daemon_server.sockets[0].getsockname()[1]

        class StubResolver:
            async def resolve(self, sandbox: str) -> RouterLookup:
                return RouterLookup("ok", ("127.0.0.1", daemon_port))

        proxy_server = await asyncio.start_server(
            lambda r, w: handle(  # type: ignore[arg-type]
                r, w, StubResolver(), public_url=PUBLIC
            ),
            "127.0.0.1",
            0,
        )
        proxy_port = proxy_server.sockets[0].getsockname()[1]
        cr, cw = await asyncio.open_connection("127.0.0.1", proxy_port)
        try:
            cw.write(b"GET / HTTP/1.1\r\nHost: web.agents-foo.circus.example\r\n\r\n")
            await cw.drain()
            # The client gets EOF instead of waiting for a response that
            # never comes.
            return await asyncio.wait_for(cr.read(), 2)
        finally:
            cw.close()
            for server in (daemon_server, proxy_server):
                server.close()
                await server.wait_closed()

    assert asyncio.run(scenario()) == b""


def test_proxy_rejects_public_daemon_host_without_public_daemons(tmp_path):
    data = _proxy_scenario(
        RouterLookup("ok", ("127.0.0.1", 0)),
        "web.agents-foo.circus.example",
        tmp_path,
        public_url=PublicUrl("https", "circus.example", None),
    )
    assert data.startswith(b"HTTP/1.1 421")
