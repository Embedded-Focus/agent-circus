"""Dashboard data collection: sandbox state, router status and hints.

The dashboard shows every msb sandbox and the daemons inside the
running ones. All data comes from ``msb list`` / ``msb inspect`` /
``msb metrics`` (cached, refreshed at most every
:data:`REFRESH_INTERVAL_S`) and from the running guest routers' status
endpoints (see ``templates/circus_router.py``). The module keeps the
pure view-building functions separate from the I/O, so most tests need
no sockets.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol

from .config import (
    ROUTER_GUEST_PORT,
    ROUTER_STATUS_API,
    ROUTER_STATUS_HOST,
    ROUTER_STATUS_PATH,
    proxy_url,
)
from .daemons import parse_status_output
from .dashboard_history import ResourceHistory
from .exceptions import ConfigurationError, MsbCommandError
from .exec_ import build_exec_args
from .msb_sdk import ExecOutcome
from .projects import classify_project_sandbox, project_root_mount_sources
from .sandbox import (
    DOCKER_DATA_GUEST_PATH,
    SandboxInfo,
    SandboxMetrics,
    build_inspect_args,
    build_list_args,
    build_metrics_args,
    inspect_resources_cpus,
    parse_inspect_bind_mounts,
    parse_inspect_ports_ordered,
    parse_metrics_output,
    parse_sandbox_list_output,
    router_forward,
)

if TYPE_CHECKING:
    from .proxy import _MsbRunner

#: Minimum seconds between two msb list refreshes.
REFRESH_INTERVAL_S = 3.0

#: Seconds to wait for one bulk ``msb metrics`` command.
METRICS_TIMEOUT_S = 10.0


class DashboardBackend(Protocol):
    """Async reads the dashboard collector needs from msb.

    The SDK gateway implements this directly; the cli backend uses
    :class:`InvokerDashboardBackend`, which runs the binary calls in
    worker threads. Methods raise :class:`MsbCommandError` (or
    :class:`ConfigurationError` for unusable output) on failure.
    """

    async def list_sandboxes(self) -> list[SandboxInfo]: ...

    async def saved_config(self, name: str) -> str: ...

    async def metrics(
        self, *, timeout: float | None = None
    ) -> dict[str, SandboxMetrics]: ...

    async def read_log(
        self, name: str, command: Sequence[str], *, timeout: float
    ) -> ExecOutcome: ...


class InvokerDashboardBackend:
    """CLI-backend adapter: run the msb calls in worker threads.

    The collector's event loop must not block on the binary, so the
    adapter keeps the ``asyncio.to_thread`` wrappers the collector used
    before the backend seam existed.

    :param invoker: Invoker bound to the resolved msb binary.
    """

    def __init__(self, invoker: _MsbRunner) -> None:
        """Store the invoker to run the msb calls with.

        :param invoker: Invoker bound to the resolved msb binary.
        """
        self._invoker = invoker

    async def read_log(
        self, name: str, command: Sequence[str], *, timeout: float
    ) -> ExecOutcome:
        """Run one captured guest command and collect its output.

        :param name: Sandbox name.
        :param command: Command and arguments.
        :param timeout: Seconds to wait for the command.
        :returns: Exit code and output text.
        :raises MsbCommandError: If the command cannot run.
        """
        result = await asyncio.to_thread(
            self._invoker.run,
            build_exec_args(name, list(command), tty=None),
            check=False,
            timeout=timeout,
        )
        return ExecOutcome(
            exit_code=result.returncode,
            stdout=result.stdout or "",
            stderr=result.stderr or "",
        )

    async def list_sandboxes(self) -> list[SandboxInfo]:
        """Run ``msb list --format json`` and parse the entries.

        :returns: All sandbox entries.
        :raises MsbCommandError: If the command fails.
        :raises ConfigurationError: If the output cannot be parsed.
        """
        result = await asyncio.to_thread(
            self._invoker.run, build_list_args(running_only=False), check=False
        )
        if result.returncode != 0:
            raise MsbCommandError(
                "msb list failed",
                returncode=result.returncode,
                stderr=result.stderr or "",
            )
        return parse_sandbox_list_output(result.stdout)

    async def saved_config(self, name: str) -> str:
        """Run ``msb inspect`` and return the raw output.

        :param name: Sandbox name.
        :returns: The inspect output document.
        :raises MsbCommandError: If the command fails.
        """
        result = await asyncio.to_thread(
            self._invoker.run, build_inspect_args(name), check=False
        )
        if result.returncode != 0:
            raise MsbCommandError(
                "msb inspect failed",
                returncode=result.returncode,
                stderr=result.stderr or "",
            )
        return result.stdout

    async def metrics(
        self, *, timeout: float | None = None
    ) -> dict[str, SandboxMetrics]:
        """Run one bulk ``msb metrics`` command and parse the records.

        The adapter passes *timeout* to the subprocess, so the command
        cannot hang the refresh round.

        :param timeout: Seconds to wait for the command; ``None`` waits
            without a limit.
        :returns: Valid samples by sandbox name.
        :raises MsbCommandError: If the command fails or times out.
        :raises ConfigurationError: If the output is not a usable
            document.
        """
        result = await asyncio.to_thread(
            self._invoker.run,
            build_metrics_args(),
            check=False,
            timeout=timeout if timeout is not None else METRICS_TIMEOUT_S,
        )
        if result.returncode != 0:
            raise MsbCommandError(
                "msb metrics failed",
                returncode=result.returncode,
                stderr=result.stderr or "",
            )
        return parse_metrics_output(result.stdout)


#: Router state as shown per sandbox.
RouterState = Literal["ok", "stopped", "no-router", "unreachable", "outdated"]

_DAEMON_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RouterStatus:
    """Parsed answer of a guest router's status endpoint.

    :ivar started_at: Router process start time (epoch seconds).
    :ivar routes: Mapping of daemon name to guest TCP port.
    :ivar reachable: Per-daemon TCP reachability of the routed port.
    :ivar daemon_status: Raw output of the guest status script, or
        ``None`` when there is no script.
    :ivar filesystems: Filesystem use reported by the router, keyed by
        mount path. A missing entry means the router did not report that
        filesystem (not a separate mount, or inspection failed); it is
        not an error.
    """

    started_at: float | None
    routes: dict[str, int]
    reachable: dict[str, bool]
    daemon_status: str | None
    filesystems: dict[str, dict[str, int]] = field(default_factory=dict)


def parse_router_status_response(raw: bytes) -> RouterStatus | None:
    """Parse a raw HTTP response of the router status endpoint.

    :param raw: The full response bytes.
    :returns: The status, or ``None`` when the response is not a 200
        with a JSON object of api version ROUTER_STATUS_API (an outdated
        router answers 400).
    """
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep:
        return None
    status_line = head.split(b"\r\n", 1)[0]
    parts = status_line.split(b" ")
    if len(parts) < 2 or not parts[1].isdigit() or int(parts[1]) != 200:
        return None
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("api") != ROUTER_STATUS_API:
        return None
    started_at = payload.get("started_at")
    if isinstance(started_at, bool) or not isinstance(started_at, int | float):
        started_at = None
    routes: dict[str, int] = {}
    raw_routes = payload.get("routes")
    if isinstance(raw_routes, dict):
        routes = {
            name: port
            for name, port in raw_routes.items()
            if isinstance(name, str)
            and isinstance(port, int)
            and not isinstance(port, bool)
        }
    reachable: dict[str, bool] = {}
    raw_reachable = payload.get("reachable")
    if isinstance(raw_reachable, dict):
        reachable = {
            name: flag
            for name, flag in raw_reachable.items()
            if isinstance(name, str) and isinstance(flag, bool)
        }
    daemon_status = payload.get("daemon_status")
    if not isinstance(daemon_status, str):
        daemon_status = None
    filesystems: dict[str, dict[str, int]] = {}
    raw_filesystems = payload.get("filesystems")
    if isinstance(raw_filesystems, dict):
        for mount, entry in raw_filesystems.items():
            if not isinstance(mount, str) or not isinstance(entry, dict):
                continue
            values = {
                key: entry[key]
                for key in ("total_bytes", "used_bytes", "available_bytes")
                if not isinstance(entry.get(key), bool)
                and isinstance(entry.get(key), int)
                and entry[key] >= 0
            }
            if len(values) == 3:
                filesystems[mount] = values
    return RouterStatus(
        started_at=float(started_at) if started_at is not None else None,
        routes=routes,
        reachable=reachable,
        daemon_status=daemon_status,
        filesystems=filesystems,
    )


async def fetch_router_status(
    address: tuple[str, int], timeout: float = 2.0
) -> RouterStatus | Literal["unreachable", "outdated"]:
    """Ask a sandbox router for its status.

    :param address: ``(host, host_port)`` of the sandbox's router
        forward.
    :param timeout: Seconds for the whole exchange.
    :returns: The parsed status; ``"unreachable"`` when the router does
        not answer in time, ``"outdated"`` when the answer is not a
        current status payload.
    """

    async def _exchange() -> bytes:
        reader, writer = await asyncio.open_connection(*address)
        request = (
            f"GET {ROUTER_STATUS_PATH} HTTP/1.1\r\n"
            f"Host: {ROUTER_STATUS_HOST}\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
        writer.write(request)
        await writer.drain()
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await reader.read(1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > 1024 * 1024:
                break
        writer.close()
        return b"".join(chunks)

    try:
        raw = await asyncio.wait_for(_exchange(), timeout)
    except (TimeoutError, OSError):
        return "unreachable"
    status = parse_router_status_response(raw)
    if status is None:
        return "outdated"
    return status


@dataclass(frozen=True)
class InspectFacts:
    """Static facts of a sandbox from ``msb inspect``.

    :ivar ports: Published ports as ``(host, host_port, guest_port,
        protocol)`` tuples in msb's order.
    :ivar workspace: Host path of the workspace bind mount, or ``None``.
    :ivar binds: All ``(host path, guest path)`` bind mounts, the input
        of the shared project classifier.
    :ivar cpus: Allocated CPU count from ``spec.resources.cpus``, or
        ``None`` when the config does not report one. The bulk metrics
        report carries no CPU count (G11), so the dashboard merges it
        from here.
    """

    ports: tuple[tuple[str, int, int, str], ...]
    workspace: str | None
    binds: tuple[tuple[str, str], ...] = ()
    cpus: int | None = None


def inspect_facts(output: str) -> InspectFacts:
    """Extract ports, the workspace host path, and the CPU count.

    The workspace is the host path of the bind mount whose guest path is
    the canonical guest project root (``/workspace``).

    :param output: Raw stdout of ``msb inspect --format json`` (the SDK
        backend serves the saved config document instead).
    :returns: The extracted facts.
    :raises ConfigurationError: If the output cannot be parsed.
    """
    ports = parse_inspect_ports_ordered(output)
    binds = parse_inspect_bind_mounts(output)
    # The shared helper owns the canonical-root comparison; its first
    # source is the recorded workspace of the sandbox.
    sources = project_root_mount_sources(binds)
    workspace = sources[0] if sources else None
    return InspectFacts(
        ports=tuple(ports),
        workspace=workspace,
        binds=tuple(binds),
        cpus=inspect_resources_cpus(output),
    )


def build_daemon_views(
    status: RouterStatus, sandbox: str, proxy_port: int
) -> list[dict]:
    """Build the daemon view dicts of one running sandbox.

    :param status: The router's status answer.
    :param sandbox: Sandbox name (for the proxy URLs).
    :param proxy_port: Host port of the central proxy.
    :returns: One dict per daemon, sorted by name.
    """
    parsed = parse_status_output(status.daemon_status) if status.daemon_status else {}
    names = sorted(set(parsed) | set(status.routes))
    views: list[dict] = []
    for name in names:
        port = status.routes.get(name)
        exposed = port is not None
        state = parsed[name].state if name in parsed else "unknown"
        pid = parsed[name].pid if name in parsed else None
        uptime_s = parsed[name].seconds if name in parsed else None
        views.append(
            {
                "name": name,
                "port": port,
                "exposed": exposed,
                "url": proxy_url(name, sandbox, proxy_port) if exposed else None,
                "state": state,
                "pid": pid,
                "uptime_s": uptime_s,
                "reachable": status.reachable.get(name) if exposed else None,
            }
        )
    return views


def build_hints(sandbox: dict, *, metrics_missing: bool = False) -> list[dict]:
    """Build the "what to do now" hints of one sandbox view.

    Every hint carries a copyable command; commands are prefixed with
    ``cd <workspace> && `` when the workspace is known. Sandboxes that
    are not managed by agent-circus get no hints.

    :param sandbox: A sandbox view dict (as built by
        :func:`build_sandbox_view`, with ``hints`` not yet set).
    :param metrics_missing: ``True`` when ``msb metrics`` ran and gave a
        usable document, but it has no record for this sandbox. Only
        a running sandbox gets the resulting hint.
    :returns: A list of ``{"level", "text", "command"}`` dicts.
    """
    if not sandbox.get("managed"):
        return []
    workspace = sandbox.get("workspace")

    def command(cmd: str) -> str:
        return f"cd {shlex.quote(workspace)} && {cmd}" if workspace else cmd

    hints: list[dict] = []
    router_state = sandbox.get("router", {}).get("state")
    if router_state == "stopped":
        hints.append(
            {
                "level": "info",
                "text": "Sandbox is stopped.",
                "command": command("agent-circus up"),
            }
        )
    elif router_state == "no-router":
        hints.append(
            {
                "level": "warning",
                "text": "Created without the router port. The proxy cannot "
                "reach its daemons.",
                "command": command("agent-circus rm -f && agent-circus up"),
            }
        )
    elif router_state == "unreachable":
        hints.append(
            {
                "level": "error",
                "text": "The router in this sandbox does not answer.",
                "command": command("agent-circus up"),
            }
        )
    elif router_state == "outdated":
        hints.append(
            {
                "level": "info",
                "text": "The router is older than this agent-circus. Daemon "
                "details are not available.",
                "command": command("agent-circus up"),
            }
        )
    if metrics_missing and sandbox.get("running"):
        # msb 0.8.4 keeps writing the sample of a VM that ran through a
        # host suspend, but `msb metrics` no longer reports it; only a
        # new VM process gets a sample that msb accepts again. See
        # docs/known-issues.md.
        hints.append(
            {
                "level": "info",
                "text": "msb reports no CPU, RAM or root disk metrics for "
                "this sandbox. A known cause is a host suspend. Restart "
                "the sandbox to get them back.",
                "command": command("agent-circus stop && agent-circus start"),
            }
        )
    for daemon in sandbox.get("daemons", []):
        name = daemon["name"]
        if daemon["state"] == "failed":
            hints.append(
                {
                    "level": "error",
                    "text": f"Daemon {name} failed (crash limit reached).",
                    "command": command(f"agent-circus daemon restart {name}"),
                }
            )
        elif (
            daemon["state"] == "running"
            and daemon["exposed"]
            and daemon["reachable"] is False
        ):
            hints.append(
                {
                    "level": "warning",
                    "text": f"Daemon {name} runs but does not listen on "
                    f"port {daemon['port']}.",
                    "command": command(f"agent-circus daemon logs {name}"),
                }
            )
        elif daemon["state"] == "stopped":
            hints.append(
                {
                    "level": "info",
                    "text": f"Daemon {name} is stopped.",
                    "command": command(f"agent-circus daemon start {name}"),
                }
            )
    return hints


def build_sandbox_resources(
    running: bool,
    metrics: SandboxMetrics | None,
    router: RouterStatus | str | None,
    sampled_at: float,
) -> dict | None:
    """Join the resource sources of one sandbox into the API contract.

    The result keeps partial data: a failed source only removes its own
    fields. A missing disk entry means that the source did not report
    that disk, not an error. Memory available is ``max(limit - used, 0)``
    and root-disk total is used plus available, because msb reports the
    root free value including blocks reserved for root.

    :param running: Whether the sandbox is currently running.
    :param metrics: Host sample from the bulk ``msb metrics`` command,
        or ``None`` without a valid sample.
    :param router: The router status answer (its ``filesystems`` supply
        the docker disk), one of the failure strings, or ``None``.
    :param sampled_at: Epoch-seconds time of the collector refresh.
    :returns: The ``resources`` object of the sandbox view, or ``None``
        for a stopped sandbox or when no source is valid.
    """
    if not running:
        return None
    disks: list[dict] = []
    if (
        metrics is not None
        and metrics.root_used_bytes is not None
        and metrics.root_free_bytes is not None
    ):
        disks.append(
            {
                "id": "root",
                "label": "Root disk",
                "mount": "/",
                "used_bytes": metrics.root_used_bytes,
                "available_bytes": metrics.root_free_bytes,
                "total_bytes": metrics.root_used_bytes + metrics.root_free_bytes,
            }
        )
    docker = (
        router.filesystems.get(DOCKER_DATA_GUEST_PATH)
        if isinstance(router, RouterStatus)
        else None
    )
    if docker is not None:
        disks.append(
            {
                "id": "docker",
                "label": "Docker disk",
                "mount": DOCKER_DATA_GUEST_PATH,
                "used_bytes": docker["used_bytes"],
                "available_bytes": docker["available_bytes"],
                "total_bytes": docker["total_bytes"],
            }
        )
    if metrics is None and not disks:
        return None
    memory_used = metrics.memory_used_bytes if metrics is not None else None
    memory_limit = metrics.memory_limit_bytes if metrics is not None else None
    return {
        # A fresh router response proves liveness, so a docker disk
        # without host metrics still reports a running sample.
        "sample_state": metrics.state if metrics is not None else "running",
        "sampled_at": sampled_at,
        "cpu_percent": metrics.cpu_percent if metrics is not None else None,
        "cpu_count": metrics.cpu_count if metrics is not None else None,
        "memory_used_bytes": memory_used,
        "memory_available_bytes": (
            max(memory_limit - memory_used, 0)
            if memory_used is not None and memory_limit is not None
            else None
        ),
        "memory_limit_bytes": memory_limit,
        "disks": disks,
    }


def build_sandbox_view(
    info: SandboxInfo,
    facts: InspectFacts | None,
    router: RouterStatus | str | None,
    proxy_port: int,
    *,
    metrics: SandboxMetrics | None = None,
    sampled_at: float | None = None,
    metrics_missing: bool = False,
) -> dict:
    """Build the dashboard view dict of one sandbox.

    :param info: The ``msb list`` entry.
    :param facts: Inspected ports and workspace, or ``None`` when the
        inspect failed.
    :param router: The router status answer, one of the failure strings
        (``"unreachable"``/``"outdated"``), or ``None``.
    :param proxy_port: Host port of the central proxy.
    :param metrics: Host resource sample, or ``None`` when unavailable.
    :param sampled_at: Epoch-seconds time of the collector refresh, used
        as the ``resources.sampled_at`` value.
    :param metrics_missing: ``True`` when a usable ``msb metrics``
        document has no record for this sandbox (see :func:`build_hints`).
    :returns: The sandbox view dict with ``hints`` and ``resources`` keys.
    """
    running = (info.status or "").lower() == "running"
    # Managed means a valid agent-circus project by the shared ownership
    # rule (canonical name plus exactly one project-root mount); the
    # classifier decides, the dashboard never guesses from the prefix.
    identity = (
        classify_project_sandbox(info.name, list(facts.binds))
        if facts is not None
        else None
    )
    managed = identity is not None
    ports = list(facts.ports) if facts is not None else []
    if running:
        forward = router_forward(ports) if ports else None
    else:
        forward = None
    if not running:
        router_state: RouterState = "stopped"
    elif forward is None:
        router_state = "no-router"
    elif router == "unreachable":
        router_state = "unreachable"
    elif router == "outdated":
        router_state = "outdated"
    elif isinstance(router, RouterStatus):
        router_state = "ok"
    else:
        router_state = "no-router"
    daemons = (
        build_daemon_views(router, info.name, proxy_port)
        if router_state == "ok" and isinstance(router, RouterStatus)
        else []
    )
    view = {
        "name": info.name,
        # Public project name (what ``agent-circus ps`` shows); the
        # internal ``name`` stays the msb sandbox name for URLs and
        # API scopes.
        "project": identity.project_name if identity is not None else None,
        "status": info.status,
        "running": running,
        "managed": managed,
        "created_at": info.created_at,
        "workspace": facts.workspace if facts is not None else None,
        "router": {
            "state": router_state,
            "address": f"{forward[0]}:{forward[1]}" if forward else None,
            "started_at": router.started_at
            if isinstance(router, RouterStatus)
            else None,
        },
        "ports": [
            {"host": host, "host_port": hp, "guest_port": gp, "protocol": proto}
            for host, hp, gp, proto in ports
            if not (proto == "tcp" and gp == ROUTER_GUEST_PORT)
        ],
        "daemons": daemons,
    }
    view["resources"] = build_sandbox_resources(
        running, metrics, router, sampled_at if sampled_at is not None else 0.0
    )
    view["hints"] = build_hints(view, metrics_missing=metrics_missing)
    return view


class DashboardCollector:
    """Collect dashboard state on demand, with short-lived caching.

    ``sandboxes()`` refreshes the sandbox views when the cached data is
    older than :data:`REFRESH_INTERVAL_S`; concurrent callers wait for
    the same refresh instead of starting a second one. Inspect facts are
    cached per sandbox while the creation time stays the same (ports and
    mounts are fixed at creation). Resource metrics are best-effort: a
    failed ``msb metrics`` run or a bad document only clears the
    resource data of the current refresh, never the other fields.
    """

    def __init__(
        self,
        invoker: _MsbRunner,
        proxy_port: int,
        *,
        clock: Callable[[], float] = time.time,
        router_fetch=fetch_router_status,
        history: ResourceHistory | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        backend: DashboardBackend | None = None,
    ) -> None:
        """Store the invoker, the backend, and the settings.

        The invoker stays for the guest exec calls (daemon logs), which
        are not part of the backend seam. *backend* serves the list,
        saved-config, and metrics reads; ``None`` uses the cli backend
        adapter around *invoker*.

        :param invoker: Invoker bound to the resolved msb binary.
        :param proxy_port: Host port of the central proxy.
        :param clock: Epoch-seconds callable (injected for tests).
        :param router_fetch: Async router status fetcher (injected for
            tests).
        :param history: Resource history store (injected for tests);
            ``None`` creates one bound to *clock*.
        :param sleep: Awaitable delay used between collection rounds
            (injected for tests; production uses :func:`asyncio.sleep`).
        :param backend: Read backend (the SDK gateway on the sdk
            backend); ``None`` runs the msb binary calls in worker
            threads.
        """
        self._invoker = invoker
        self._backend = (
            backend if backend is not None else InvokerDashboardBackend(invoker)
        )
        self._proxy_port = proxy_port
        self._clock = clock
        self._router_fetch = router_fetch
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._views: list[dict] = []
        self._generated_at: float | None = None
        self._refresh_error: str | None = None
        self._metrics_error: str | None = None
        self._facts_cache: dict[str, tuple[float | None, InspectFacts | None]] = {}
        self._history = history if history is not None else ResourceHistory(clock=clock)

    async def _collect_metrics(self) -> dict[str, SandboxMetrics]:
        """Fetch one bulk metrics sample for all sandboxes.

        The fetch runs under :data:`METRICS_TIMEOUT_S`, so a sandbox
        that does not answer cannot hang the refresh round.

        :returns: Valid samples by sandbox name; empty when the fetch
            fails or the report is not a usable document. Sets
            :attr:`_metrics_error` to a short safe message on failure
            (never raw stderr or exception details).
        """
        self._metrics_error = None
        try:
            return await self._backend.metrics(timeout=METRICS_TIMEOUT_S)
        except (MsbCommandError, OSError, TimeoutError) as e:
            self._metrics_error = "msb metrics failed"
            logger.debug("msb metrics command failed: %s", e)
            return {}
        except ConfigurationError as e:
            self._metrics_error = "msb metrics returned unusable output"
            logger.debug("msb metrics parse failed: %s", e)
            return {}

    async def _refresh(self) -> None:
        """Run one list, inspect, router-status and metrics round."""
        try:
            infos = await self._backend.list_sandboxes()
        except (MsbCommandError, ConfigurationError) as e:
            stderr_line = str(getattr(e, "stderr", "") or "").strip().splitlines()
            detail = stderr_line[0] if stderr_line else str(e)
            self._refresh_error = f"msb list failed: {detail}"
            return
        self._refresh_error = None
        self._generated_at = self._clock()

        async def facts_for(info: SandboxInfo) -> tuple[str, InspectFacts | None]:
            """Read one sandbox's saved config, reusing cached facts."""
            cached = self._facts_cache.get(info.name)
            if (
                cached is not None
                and cached[0] is not None
                and cached[0] == info.created_at
            ):
                return info.name, cached[1]
            try:
                facts = inspect_facts(await self._backend.saved_config(info.name))
            except (MsbCommandError, ConfigurationError):
                facts = None
            if info.created_at is not None and facts is not None:
                self._facts_cache[info.name] = (info.created_at, facts)
            return info.name, facts

        fact_pairs = await asyncio.gather(*(facts_for(info) for info in infos))
        facts_by_name = dict(fact_pairs)
        gone = set(self._facts_cache) - {info.name for info in infos}
        for name in gone:
            del self._facts_cache[name]

        async def router_for(info: SandboxInfo) -> RouterStatus | str | None:
            """Fetch the router status of one running sandbox."""
            if (info.status or "").lower() != "running":
                return None
            facts = facts_by_name.get(info.name)
            if facts is None or not facts.ports:
                return None
            forward = router_forward(facts.ports)
            if forward is None:
                return None
            return await self._router_fetch(forward)

        routers = await asyncio.gather(*(router_for(info) for info in infos))
        metrics = await self._collect_metrics()
        # The bulk metrics report carries no CPU count (gap G11), so the
        # saved config's spec.resources.cpus fills it. A sample the
        # config cannot enrich keeps the CPU column empty, like before.
        for name, sample in metrics.items():
            facts = facts_by_name.get(name)
            if sample.cpu_count is None and facts is not None and facts.cpus:
                metrics[name] = replace(sample, cpu_count=facts.cpus)
        # Only a usable document can prove that a record is missing; a
        # failed command already shows the metrics banner instead.
        metrics_usable = self._metrics_error is None
        if (
            self._metrics_error is None
            and not metrics
            and any((info.status or "").lower() == "running" for info in infos)
        ):
            self._metrics_error = "msb metrics returned no running sandbox records"
        views = [
            build_sandbox_view(
                info,
                facts_by_name.get(info.name),
                router,
                self._proxy_port,
                metrics=metrics.get(info.name),
                sampled_at=self._generated_at,
                metrics_missing=metrics_usable and info.name not in metrics,
            )
            for info, router in zip(infos, routers)
        ]
        # Foreign VMs never reach the response, the resource history,
        # or the traffic presentation: the shared classifier decided
        # per sandbox, so a plain or malformed VM is absent everywhere.
        views = [view for view in views if view["managed"]]
        views.sort(
            key=lambda v: (
                not v["running"],
                v["name"],
            )
        )
        self._views = views
        # The refresh succeeded, so this is the complete view list the
        # store needs for its retention and removal rules. A failed
        # refresh returns above and keeps the previous history.
        self._history.record(views)

    async def sandboxes(
        self,
    ) -> tuple[list[dict], float | None, str | None, str | None]:
        """Return the sandbox views, refreshing stale data first.

        :returns: ``(sandbox views, generated_at, refresh_error,
            metrics_error)``. On a failed refresh the previous views are
            kept and ``refresh_error`` describes the failure.
            ``metrics_error`` is the resource-metrics failure of the last
            refresh, or ``None``; it never removes other data.
        """
        now = self._clock()
        if self._generated_at is None or now - self._generated_at >= REFRESH_INTERVAL_S:
            async with self._lock:
                if (
                    self._generated_at is None
                    or self._clock() - self._generated_at >= REFRESH_INTERVAL_S
                ):
                    await self._refresh()
        return self._views, self._generated_at, self._refresh_error, self._metrics_error

    def history_snapshot(
        self,
        sandbox: str | None = None,
        *,
        limit: int | None = None,
    ) -> dict[str, list[dict]]:
        """Return a deep-copied resource history snapshot.

        The returned samples are the raw ``resources`` dicts of past
        refreshes (running samples only, oldest first). The caller
        cannot reach the mutable store.

        :param sandbox: Restrict the snapshot to this sandbox; ``None``
            covers every retained sandbox.
        :param limit: Return only the newest *limit* samples per
            sandbox; ``None`` returns the full retained window.
        :returns: Mapping of sandbox name to sample list.
        """
        return self._history.snapshot(sandbox, limit=limit)

    async def collect_forever(self) -> None:
        """Refresh the dashboard state until cancelled.

        The background collection keeps resource history growing while
        no dashboard page is open. Each round calls :meth:`sandboxes`
        (which shares the refresh lock with API callers) and then waits
        :data:`REFRESH_INTERVAL_S`. Cancellation stops the loop
        promptly; any other unexpected exception is logged and the loop
        continues after the normal interval. Known command failures
        never raise here: they become ``refresh_error`` or
        ``metrics_error`` values.

        :raises asyncio.CancelledError: When the task is cancelled.
        """
        while True:
            try:
                await self.sandboxes()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Dashboard background collection failed")
            await self._sleep(REFRESH_INTERVAL_S)

    async def running_managed_view(self, name: str) -> dict[str, Any] | None:
        """Return the view of a running managed sandbox, refreshing first.

        :param name: Sandbox name.
        :returns: The sandbox view (with ``workspace``), or ``None``
            when the sandbox is unknown, not managed or not running.
        """
        await self.sandboxes()  # make sure the views are fresh
        return next(
            (
                v
                for v in self._views
                if v["name"] == name and v["managed"] and v["running"]
            ),
            None,
        )

    async def daemon_log(self, sandbox: str, daemon: str, lines: int) -> str:
        """Return the last lines of a daemon log or the router log.

        :param sandbox: Name of a running managed sandbox.
        :param daemon: Daemon name, or ``"_router"`` for the router log.
        :param lines: Number of trailing lines (1..1000).
        :returns: The log text (stdout, plus stderr after a separator
            when the command failed).
        :raises KeyError: If the sandbox is not a running managed
            sandbox in the last views or the daemon is unknown.
        """
        from .daemons import build_logs_command
        from .router import ROUTER_LOG_DIR

        view = await self.running_managed_view(sandbox)
        if view is None:
            raise KeyError(f"no running managed sandbox named {sandbox!r}")
        if daemon == "_router":
            command = ["tail", "-n", str(lines), f"{ROUTER_LOG_DIR}/current"]
        else:
            if not _DAEMON_NAME.fullmatch(daemon) or not any(
                d["name"] == daemon for d in view["daemons"]
            ):
                raise KeyError(f"no daemon named {daemon!r} in sandbox {sandbox!r}")
            command = build_logs_command(daemon, lines, follow=False)
        result = await self._backend.read_log(sandbox, command, timeout=10)
        text = result.stdout
        if result.exit_code != 0 and result.stderr:
            text += "\n--- stderr ---\n" + result.stderr
        return text
