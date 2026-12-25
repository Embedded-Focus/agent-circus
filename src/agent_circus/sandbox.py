"""Pure helpers for the ``msb`` sandbox lifecycle subcommands.

argv builders and output parsers return/accept plain data so they can be
unit-tested without msb installed. Execution lives in
:mod:`agent_circus.msb`.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from .config import DEFAULT_MEMORY, ROUTER_GUEST_PORT, PortForward
from .exceptions import ConfigurationError

SANDBOX_COMMANDS = ("run", "create", "start", "stop", "list", "remove")

#: Guest path of the dedicated docker data disk.
DOCKER_DATA_GUEST_PATH = "/var/lib/docker"

#: Root disk kinds as serialized by msb (mirrors the SDK's ``RootDiskKind``).
ROOT_DISK_KINDS = frozenset({"managed", "tmpfs", "flat", "disk-image"})


def build_run_args(
    *,
    name: str,
    image: str,
    memory: str = DEFAULT_MEMORY,
    cpus: int | None = None,
    mounts: list[tuple[str, str]] | None = None,
    file_mounts: list[tuple[str, str]] | None = None,
    net: str | None = None,
    port_forwards: tuple[PortForward, ...] | list[PortForward] | None = None,
    env: dict[str, str] | None = None,
    workdir: str | None = None,
    docker_disk: str | None = None,
    docker_volume: str | None = None,
    root_disk: str | None = None,
    init: str | None = None,
    trust_host_cas: bool = False,
    detach: bool = True,
    vsock: list[tuple[str, int]] | None = None,
) -> list[str]:
    """Build argv for ``msb run`` (first-time sandbox boot).

    The boot must go through ``msb run --detach --init ...`` so
    s6-overlay becomes PID 1 and starts the services (CA import, SSH
    agent bridge, dockerd); ``msb create`` and ``msb exec`` do not.

    :param name: Sandbox name (``agents-<project>``).
    :param image: Image reference to boot.
    :param memory: Memory limit (e.g. ``"4G"``).
    :param cpus: Optional CPU count.
    :param mounts: ``(host path, guest spec)`` pairs (guest spec may
        include options, e.g. ``"/workspace:ro"``). A list because the
        same host path may be mounted at several guest targets (git
        worktree mirror).
    :param file_mounts: ``(host file, guest spec)`` pairs of single-file
        mounts (shadow masks), sent as ``--mount-file``; kept apart from
        *mounts* so the workspace directory bind stays the canonical
        project-root mount. A guest spec may include options, e.g.
        ``"/workspace/.env:ro"``.
    :param net: Optional network profile (e.g. ``"public,private"``).
    :param port_forwards: Optional guest ports to publish on the host.
    :param env: Optional sandbox-level environment variables.
    :param workdir: Optional guest working directory.
    :param docker_disk: Optional size of a dedicated ext4 disk for the
        docker data root, sent as ``--mount-owned`` (or ``--mount-named``
        when *docker_volume* is set). ``None`` sends no disk: dockerd
        then has no usable storage backend.
    :param docker_volume: Optional name of a persistent msb volume for
        the docker data root; sent as ``--mount-named`` so the volume
        survives sandbox removal. Requires *docker_disk*.
    :param root_disk: Optional root disk spec sent as ``--root-disk``
        verbatim (e.g. ``"flat:32G"``); ``None`` keeps the msb default.
    :param init: Value for ``--init`` (PID 1 handoff); ``None`` sends no
        flag.
    :param trust_host_cas: Send ``--trust-host-cas`` so msb ships the
        host's trusted CAs into the guest.
    :param detach: Whether to boot detached (default True).
    :param vsock: Optional host Unix socket routes as ``(absolute host
        path, guest port)`` pairs, sent as ``--vsock``.
    :returns: Argv list for :class:`agent_circus.msb.MsbInvoker`.
    """
    args = ["run", "--name", name, "--memory", memory]
    if cpus is not None:
        args += ["--cpus", str(cpus)]
    for host, guest in mounts or []:
        args += ["--volume", f"{host}:{guest}"]
    for host, guest in file_mounts or []:
        args += ["--mount-file", f"{host}:{guest}"]
    if root_disk is not None:
        args += ["--root-disk", root_disk]
    if docker_disk is not None:
        if docker_volume is not None:
            args += [
                "--mount-named",
                f"{docker_volume}:{DOCKER_DATA_GUEST_PATH}:kind=disk,size={docker_disk}",
            ]
        else:
            args += [
                "--mount-owned",
                f"{DOCKER_DATA_GUEST_PATH}:kind=disk,size={docker_disk}",
            ]
    elif docker_volume is not None:
        raise ValueError("docker_volume requires docker_disk")
    if net:
        args += ["--net", net]
    if init is not None:
        args += ["--init", init]
    if trust_host_cas:
        args.append("--trust-host-cas")
    for forward in port_forwards or ():
        token = f"{forward.host}:{forward.host_port}:{forward.guest_port}"
        if forward.protocol == "udp":
            token += "/udp"
        args += ["--port", token]
    for host_socket, port in vsock or []:
        args += ["--vsock", f"{host_socket}:{port}"]
    for key, value in (env or {}).items():
        args += ["--env", f"{key}={value}"]
    if workdir:
        args += ["--workdir", workdir]
    if detach:
        args.append("--detach")
    args.append(image)
    return args


def build_list_args(
    *, running_only: bool = True, json_format: bool = True
) -> list[str]:
    """Build argv for ``msb list``.

    :param running_only: Restrict output to running sandboxes.
    :param json_format: Request machine-readable JSON output.
    :returns: Argv list.
    """
    args = ["list"]
    if running_only:
        args.append("--running")
    if json_format:
        args += ["--format", "json"]
    return args


def build_inspect_args(name: str, *, json_format: bool = True) -> list[str]:
    """Build argv for ``msb inspect``.

    :param name: Sandbox name.
    :param json_format: Request machine-readable JSON output.
    :returns: Argv list.
    """
    args = ["inspect", name]
    if json_format:
        args += ["--format", "json"]
    return args


def build_copy_args(name: str, source: str, guest_destination: str) -> list[str]:
    """Build argv for a host-to-guest ``msb copy``.

    :param name: Sandbox name.
    :param source: Absolute host path to copy from.
    :param guest_destination: Absolute guest path to copy to; prefixed
        with ``<name>:`` here so callers pass plain guest paths.
    :returns: Argv list for :class:`agent_circus.msb.MsbInvoker`.
    """
    return ["copy", "-q", source, f"{name}:{guest_destination}"]


def build_stop_args(name: str, *, force: bool = False) -> list[str]:
    """Build argv for ``msb stop``.

    :param name: Sandbox name.
    :param force: Kill immediately instead of graceful shutdown.
    :returns: Argv list.
    """
    args = ["stop"]
    if force:
        args.append("--force")
    args.append(name)
    return args


def build_start_args(name: str) -> list[str]:
    """Build argv for ``msb start``.

    :param name: Sandbox name.
    :returns: Argv list.
    """
    return ["start", name]


def build_remove_args(name: str, *, force: bool = False) -> list[str]:
    """Build argv for ``msb remove``.

    :param name: Sandbox name.
    :param force: Stop the sandbox if running, then remove it.
    :returns: Argv list.
    """
    args = ["remove"]
    if force:
        args.append("--force")
    args.append(name)
    return args


def build_metrics_args() -> list[str]:
    """Build argv for a bulk ``msb metrics`` request.

    Without a sandbox name the command reports every sandbox in one
    JSON array, so one command collects the metrics of all sandboxes.

    :returns: Argv list for :class:`agent_circus.msb.MsbInvoker`.
    """
    return ["metrics", "--format", "json"]


@dataclass(frozen=True)
class SandboxMetrics:
    """Resource sample of one sandbox from ``msb metrics`` output.

    Every value field is ``None`` when the report left it out; a field
    that is present but malformed makes the whole record invalid (see
    :func:`parse_metrics_output`), so a non-``None`` field is always a
    safe value.

    CPU percentages are use across all cores: a ``cpu_percent`` of 100
    means one fully busy core, not a saturated sandbox. Divide by
    ``cpu_count`` to get the share of the allocated CPU capacity.

    :ivar name: Sandbox name.
    :ivar state: Sample state, ``"running"`` or ``"stalled"``. A
        stalled sandbox did not answer its metrics request in time; its
        values are the last known ones.
    :ivar cpu_percent: CPU use across cores (0..100 per core), if reported.
    :ivar cpu_count: Allocated CPU count, if reported positively.
    :ivar memory_used_bytes: Guest memory in use, if reported.
    :ivar memory_limit_bytes: Guest memory limit, if reported.
    :ivar root_used_bytes: Writable root filesystem used bytes, if reported.
    :ivar root_free_bytes: Writable root filesystem free bytes (including
        blocks reserved for root), if reported.
    """

    name: str
    state: Literal["running", "stalled"]
    cpu_percent: float | None = None
    cpu_count: int | None = None
    memory_used_bytes: int | None = None
    memory_limit_bytes: int | None = None
    root_used_bytes: int | None = None
    root_free_bytes: int | None = None


def _valid_count(value: Any) -> bool:
    """Return whether *value* is a non-negative integer (no Boolean)."""
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


#: Raised by the optional-value helpers for a present but malformed
#: value (a missing field is simply ``None``, not an error).
class _MalformedValue(Exception):
    """A field was present but violated its type rule."""


def _optional_number(value: Any) -> float | None:
    """Validate an optional CPU percentage value.

    :param value: Raw field value.
    :returns: The value as a finite, non-negative float, or ``None``
        when the field is absent.
    :raises _MalformedValue: If the value is a Boolean, not numeric,
        non-finite, or negative.
    """
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value < 0
    ):
        raise _MalformedValue("cpu_percent")
    return float(value)


def _optional_count(value: Any) -> int | None:
    """Validate an optional byte-count value.

    :param value: Raw field value.
    :returns: The value, or ``None`` when the field is absent.
    :raises _MalformedValue: If the value is not a non-negative integer
        (Booleans and floats are rejected).
    """
    if value is None:
        return None
    if not _valid_count(value):
        raise _MalformedValue("byte count")
    return value


def _parse_metrics_record(entry: Any) -> SandboxMetrics | None:
    """Parse one entry of msb metrics output, or ``None`` when invalid.

    :param entry: One element of the top-level JSON array.
    :returns: The parsed sample, or ``None`` when the entry is not a
        valid report (wrong shape, unknown state, a malformed top-level
        ``cpus`` field, or any present metric violating its type rule).
    """
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    state = entry.get("state")
    if not isinstance(name, str) or not name:
        return None
    if state not in ("running", "stalled"):
        return None
    # ``cpus`` belongs to the report itself. Current msb releases also
    # serialize every metric next to ``name`` and ``state``. Accept the
    # short-lived nested shape too so dashboards keep working across an
    # msb downgrade.
    cpu_count: int | None = None
    if "cpus" in entry:
        raw_cpus = entry["cpus"]
        if not isinstance(raw_cpus, int) or isinstance(raw_cpus, bool) or raw_cpus <= 0:
            return None
        cpu_count = raw_cpus
    if "metrics" in entry:
        report = entry["metrics"]
        if not isinstance(report, dict):
            return None
    else:
        report = entry
    try:
        cpu_percent = _optional_number(report.get("cpu_percent"))
        memory_used = _optional_count(report.get("memory_bytes"))
        memory_limit = _optional_count(report.get("memory_limit_bytes"))
        root_used = _optional_count(report.get("upper_used_bytes"))
        root_free = _optional_count(report.get("upper_free_bytes"))
    except _MalformedValue:
        return None
    return SandboxMetrics(
        name=name,
        state=state,
        cpu_percent=cpu_percent,
        cpu_count=cpu_count,
        memory_used_bytes=memory_used,
        memory_limit_bytes=memory_limit,
        root_used_bytes=root_used,
        root_free_bytes=root_free,
    )


def parse_metrics_output(output: str) -> dict[str, SandboxMetrics]:
    """Parse ``msb metrics --format json`` output.

    The parse is defensive: msb is beta and its schema may change
    between releases. A record is used only when its name is a non-empty
    string, its state is ``"running"`` or ``"stalled"``, and every
    present metric satisfies the documented type rules (no Booleans, no
    negative numbers, no non-finite floats, integer byte counts, a
    positive integer ``cpus``). One malformed record is dropped; the
    other records survive.

    :param output: Raw stdout of the metrics command.
    :returns: Parsed metrics by sandbox name. Dropped records are
        absent; a name reported twice keeps the last valid sample.
    :raises ConfigurationError: If the output is not valid JSON or the
        top level is not a JSON array.
    """
    try:
        document = json.loads(output)
    except json.JSONDecodeError as e:
        raise ConfigurationError(
            f"Could not parse msb metrics output as JSON: {e}"
        ) from e
    if not isinstance(document, list):
        raise ConfigurationError(
            "Unexpected msb metrics output shape: expected a JSON array"
        )
    metrics: dict[str, SandboxMetrics] = {}
    for entry in document:
        parsed = _parse_metrics_record(entry)
        if parsed is not None:
            metrics[parsed.name] = parsed
    return metrics


def build_volume_list_args() -> list[str]:
    """Build argv for ``msb volume list`` with JSON output.

    :returns: Argv list.
    """
    return ["volume", "list", "--format", "json"]


def build_volume_remove_args(name: str) -> list[str]:
    """Build argv for ``msb volume remove``.

    :param name: Volume name.
    :returns: Argv list.
    """
    return ["volume", "remove", name]


def parse_inspect_ports_ordered(output: str) -> list[tuple[str, int, int, str]]:
    """Extract published ports from ``msb inspect --format json`` output.

    msb reports port mappings under ``config.network.ports`` (with an
    ``active_config`` mirror) as objects of ``host_bind``, ``host_port``,
    ``guest_port``, and ``protocol``. Ranges given on the command line are
    expanded to one entry per port. The parse is defensive: msb is beta
    and its schema may change between releases.

    :param output: Raw stdout of the inspect command.
    :returns: ``(host, host_port, guest_port, protocol)`` tuples in
        msb's order (duplicates preserved); an empty list when no ports
        are published.
    :raises ConfigurationError: If the output is not valid JSON, has an
        unexpected shape, or contains a malformed port entry.
    """
    config = _load_inspect_config(output)
    network = config.get("network")
    ports = network.get("ports") if isinstance(network, dict) else None
    if ports is None:
        # A sandbox without published ports may omit the table entirely.
        return []
    if not isinstance(ports, list):
        raise ConfigurationError("Unexpected msb inspect output: network.ports")
    published: list[tuple[str, int, int, str]] = []
    for index, entry in enumerate(ports):
        if not isinstance(entry, dict):
            raise ConfigurationError(
                f"Unexpected msb inspect port entry at index {index}: expected an object"
            )
        host = entry.get("host_bind", "127.0.0.1")
        protocol = entry.get("protocol", "tcp")
        host_port = entry.get("host_port")
        guest_port = entry.get("guest_port")
        if (
            not isinstance(host, str)
            or not isinstance(protocol, str)
            or isinstance(host_port, bool)
            or not isinstance(host_port, int)
            or isinstance(guest_port, bool)
            or not isinstance(guest_port, int)
        ):
            raise ConfigurationError(
                f"Malformed msb inspect port entry at index {index}"
            )
        published.append((host, host_port, guest_port, protocol))
    return published


def parse_inspect_ports(output: str) -> frozenset[tuple[str, int, int, str]]:
    """Extract published ports as a set, for order-insensitive compares.

    Thin wrapper around :func:`parse_inspect_ports_ordered` for callers
    that compare against :func:`configured_ports`.

    :param output: Raw stdout of the inspect command.
    :returns: Set of ``(host, host_port, guest_port, protocol)`` tuples;
        an empty set when no ports are published.
    :raises ConfigurationError: If the output is not valid JSON, has an
        unexpected shape, or contains a malformed port entry.
    """
    return frozenset(parse_inspect_ports_ordered(output))


def inspect_resources_cpus(output: str) -> int | None:
    """Return the allocated CPU count from the saved config.

    The bulk metrics report carries no CPU count (spike gap G11), so
    the dashboard merges it from the saved config's
    ``spec.resources.cpus``.

    :param output: Raw stdout of ``msb inspect --format json``, or the
        SDK gateway's saved-config document.
    :returns: ``spec.resources.cpus`` as a positive integer, or ``None``
        when the config omits it or the shape is unexpected. An
        unparseable document also yields ``None``: the count is
        optional enrichment, and the dedicated readers report the bad
        output.
    """
    try:
        config = _load_inspect_config(output)
        resources = config.get("resources")
    except ConfigurationError:
        return None
    if not isinstance(resources, dict):
        return None
    cpus = resources.get("cpus")
    if isinstance(cpus, bool) or not isinstance(cpus, int) or cpus <= 0:
        return None
    return cpus


def configured_ports(
    port_forwards: tuple[PortForward, ...] | list[PortForward],
) -> frozenset[tuple[str, int, int, str]]:
    """Normalize configured port forwards to the parsed-inspect shape.

    :param port_forwards: Port forwards from :class:`agent_circus.config.AgentCircusConfig`.
    :returns: Set of ``(host, host_port, guest_port, protocol)`` tuples,
        matching :func:`parse_inspect_ports`.
    """
    return frozenset(
        (f.host, f.host_port, f.guest_port, f.protocol) for f in port_forwards
    )


def router_forward(
    ports: Iterable[tuple[str, int, int, str]],
) -> tuple[str, int] | None:
    """Return ``(host, host_port)`` of the router forward, if published.

    :param ports: ``(host, host_port, guest_port, protocol)`` tuples as
        returned by :func:`parse_inspect_ports_ordered`.
    :returns: The first TCP entry with ``guest_port == ROUTER_GUEST_PORT``.
        A wildcard host (``0.0.0.0``, ``::``, empty) maps to ``127.0.0.1``.
        ``None`` when there is no such entry.
    """
    for host, host_port, guest_port, protocol in ports:
        if protocol == "tcp" and guest_port == ROUTER_GUEST_PORT:
            if host in ("0.0.0.0", "::", ""):
                host = "127.0.0.1"
            return host, host_port
    return None


@dataclass(frozen=True)
class GuestDiskConfig:
    """Disk-relevant settings extracted from ``msb inspect`` output.

    Every field is ``None``/``False`` when the corresponding setting was
    not found confidently. Callers must treat "not found" as "cannot
    verify" and skip drift warnings instead of reporting a mismatch.

    The schema mirrors microsandbox's persisted sandbox config (see
    ``VolumeMount::serialize`` and ``RootDisk`` in
    ``packages/microsandbox-types/rust/lib/domain.rs``): volume mounts are
    internally tagged with ``"type"`` (``Owned``/``Bind``/``Named``/
    ``Tmpfs``/``DiskImage``), an ``Owned`` mount carries its storage in a
    nested ``storage`` object tagged with ``kind`` (``disk``/``directory``),
    and the root disk is tagged with ``kind`` (``managed``/``tmpfs``/
    ``flat``/``disk-image``).

    :ivar root_disk_kind: Root disk kind (``managed``, ``tmpfs``,
        ``flat``, ``disk-image``), if found.
    :ivar root_disk_size_mib: Root disk size in MiB, if reported.
    :ivar docker_disk_size_mib: Size (``capacity_mib``) of the mount-owned
        docker data disk at :data:`DOCKER_DATA_GUEST_PATH`, if present.
    :ivar docker_volume_name: Name of the named msb volume mounted at
        :data:`DOCKER_DATA_GUEST_PATH`, if present.
    :ivar mounts_seen: ``True`` when at least one mount entry with a
        known shape was found, so absence of a docker disk is meaningful.
    """

    root_disk_kind: str | None = None
    root_disk_size_mib: int | None = None
    docker_disk_size_mib: int | None = None
    docker_volume_name: str | None = None
    mounts_seen: bool = False


def parse_size_mib(spec: str) -> int | None:
    """Parse a msb-style size string into MiB.

    Accepts an integer or decimal value followed by an optional binary
    unit suffix (``K``, ``M``, ``G``, ``T``, ``P``, case-insensitive,
    with optional ``i``/``B`` decoration). Bare numbers without a unit
    are rejected: their unit is undefined in the msb grammar.

    :param spec: Size string (e.g. ``"10G"``, ``"512MiB"``).
    :returns: Size in MiB, or ``None`` when the string cannot be parsed.
    """
    match = re.fullmatch(
        r"(\d+(?:\.\d+)?)\s*([KMGTP])(?:I?B)?", spec.strip(), re.IGNORECASE
    )
    if match is None:
        return None
    value = float(match.group(1))
    factor = 1024 ** {"K": 1, "M": 2, "G": 3, "T": 4, "P": 5}[match.group(2).upper()]
    return round(value * factor / (1024 * 1024))


def parse_root_disk_spec(
    spec: str,
) -> tuple[str | None, int | None]:
    """Parse a ``--root-disk`` spec into ``(kind, size_mib)``.

    :param spec: Spec string as configured (e.g. ``"flat:32G"``, ``"16G"``).
    :returns: Kind and size in MiB; ``(None, None)`` for forms agent-circus
        does not model (e.g. user-supplied disk images), so drift checks
        skip the comparison.
    """
    for prefix in ("flat", "tmpfs"):
        if spec.startswith(f"{prefix}:"):
            return prefix, parse_size_mib(spec.split(":", 1)[1])
    size = parse_size_mib(spec)
    if size is not None:
        return "managed", size
    return None, None


def _walk_dicts(node: Any) -> Iterator[dict[str, Any]]:
    """Yield every dictionary in a JSON-like structure, depth-first.

    :param node: Parsed JSON value.
    :yields: Each dictionary found anywhere in the structure.
    """
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_dicts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_dicts(item)


def _load_inspect_document(output: str) -> dict[str, Any]:
    """Parse inspect output into its top-level JSON object.

    :param output: Raw stdout of an ``msb inspect --format json`` command.
    :returns: The parsed document.
    :raises ConfigurationError: If the output is not valid JSON or not
        an object.
    """
    try:
        document = json.loads(output)
    except json.JSONDecodeError as e:
        raise ConfigurationError(
            f"Could not parse msb inspect output as JSON: {e}"
        ) from e
    if not isinstance(document, dict):
        raise ConfigurationError("Unexpected msb inspect output: expected an object")
    return document


def _load_inspect_config(
    output: str, *, prefer_active: bool = False, require_active: bool = False
) -> dict[str, Any]:
    """Extract the persisted sandbox config object from inspect output.

    msb keeps two documents: ``config`` (the saved creation settings)
    and ``active_config`` (the live settings of a running sandbox).

    :param output: Raw stdout of an ``msb inspect --format json`` command.
    :param prefer_active: Read ``active_config`` first (a running
        sandbox's live mounts); ``False`` reads ``config`` first (a
        stopped sandbox's saved creation mounts). The other document is
        the fallback when the preferred one is absent.
    :param require_active: Fail when ``active_config`` is absent instead
        of falling back to ``config``. A running sandbox must be judged
        by its live settings: its saved ``config`` can describe mounts
        it no longer has. Implies ``prefer_active``.
    :returns: The selected config object.
    :raises ConfigurationError: If the output is not valid JSON, does
        not have the expected top-level shape, or (with
        *require_active*) has no ``active_config`` object.
    """
    document = _load_inspect_document(output)
    if require_active:
        config = document.get("active_config")
        if not isinstance(config, dict):
            raise ConfigurationError(
                "Unexpected msb inspect output: no 'active_config' object "
                "for a running sandbox"
            )
        return config
    primary, fallback = (
        ("active_config", "config") if prefer_active else ("config", "active_config")
    )
    config = document.get(primary, document.get(fallback))
    if not isinstance(config, dict):
        raise ConfigurationError(
            "Unexpected msb inspect output: no 'config' or 'active_config' object"
        )
    return config


def parse_inspect_bind_mounts(output: str) -> list[tuple[str, str]]:
    """Extract bind mounts from ``msb inspect --format json`` output.

    Reads the saved ``config`` document first and falls back to
    ``active_config`` when it is absent (see :func:`_load_inspect_config`).
    Ownership classification and drift checks run on whatever document
    the output carries. For shadow masks, use
    :func:`parse_inspect_mask_mounts` instead: it reads the document
    that matches the sandbox state and reports the read-only option.

    The parse is defensive: only entries whose ``type`` is ``"Bind"``
    with string ``host`` and ``guest`` fields are returned (the shape of
    microsandbox's persisted ``VolumeMount::Bind``); anything else is
    ignored.

    :param output: Raw stdout of the inspect command.
    :returns: ``(host_path, guest_path)`` pairs of all bind mounts.
    :raises ConfigurationError: If the output is not valid JSON or does
        not have the expected top-level shape.
    """
    config = _load_inspect_config(output)
    return [
        (entry["host"], entry["guest"])
        for entry in _walk_dicts(config)
        if entry.get("type") == "Bind"
        and isinstance(entry.get("host"), str)
        and isinstance(entry.get("guest"), str)
    ]


def parse_inspect_mask_mounts(
    output: str, *, active: bool = False
) -> list[tuple[str, str, bool]]:
    """Extract bind mounts with their read-only option from inspect output.

    The shadow-mask checks need the sandbox's real mounts, not the
    creation settings: msb stores the creation settings in ``config``
    and the live settings of a running sandbox in ``active_config``, and
    the two can differ. Callers pass ``active=True`` for a running
    sandbox and ``active=False`` (saved creation mounts) before starting
    a stopped one.

    The parse is defensive: only entries whose ``type`` is ``"Bind"``
    with string ``host`` and ``guest`` fields are returned; anything
    else is ignored. A mount counts as read-only only when its
    ``options.readonly`` is the JSON boolean ``true``; a missing
    ``options`` object or a non-boolean value counts as writable.

    :param output: Raw stdout of an ``msb inspect --format json`` command.
    :param active: Read the live ``active_config`` document (a running
        sandbox); ``False`` reads the saved ``config`` document (a
        stopped sandbox). The selected document must be present, with no
        fallback: the check must judge the mounts of the sandbox's own
        state, and a fallback would let the other state's mounts pass.
    :returns: ``(host_path, guest_path, readonly)`` per bind mount.
    :raises ConfigurationError: If the output is not valid JSON, or the
        document for the requested state is missing.
    """
    document = _load_inspect_document(output)
    key, state = ("active_config", "running") if active else ("config", "stopped")
    config = document.get(key)
    if not isinstance(config, dict):
        raise ConfigurationError(
            f"Unexpected msb inspect output: no {key!r} object for a {state} sandbox"
        )
    mounts: list[tuple[str, str, bool]] = []
    for entry in _walk_dicts(config):
        if entry.get("type") != "Bind":
            continue
        host = entry.get("host")
        guest = entry.get("guest")
        if not isinstance(host, str) or not isinstance(guest, str):
            continue
        options = entry.get("options")
        readonly = (
            options.get("readonly") is True if isinstance(options, dict) else False
        )
        mounts.append((host, guest, readonly))
    return mounts


def parse_inspect_disk_config(output: str) -> GuestDiskConfig:
    """Extract disk settings from ``msb inspect --format json`` output.

    The parse is defensive: msb is beta and its schema may change between
    releases. Entries are recognized by the shapes of microsandbox's
    persisted sandbox config: volume mounts tagged with ``"type"`` (an
    ``Owned`` mount nests its ``storage`` object with ``kind: "disk"`` and
    ``capacity_mib``) and the root disk tagged with ``kind`` (``managed``,
    ``tmpfs``, ``flat``, ``disk-image``); anything else is ignored. The
    docker disk is assumed to be the sandbox's only mount-owned disk,
    which holds while sandboxes are created by agent-circus. A ``Named``
    mount at :data:`DOCKER_DATA_GUEST_PATH` is the persistent docker
    volume; msb reports no size for it here.

    :param output: Raw stdout of the inspect command.
    :returns: Extracted settings; fields stay ``None`` when not found.
    :raises ConfigurationError: If the output is not valid JSON or does
        not have the expected top-level shape.
    """
    config = _load_inspect_config(output)

    result = GuestDiskConfig()
    for entry in _walk_dicts(config):
        mount_type = entry.get("type")
        if mount_type == "Owned" and isinstance(entry.get("storage"), dict):
            storage = entry["storage"]
            if storage.get("kind") == "disk":
                capacity = storage.get("capacity_mib")
                result = GuestDiskConfig(
                    root_disk_kind=result.root_disk_kind,
                    root_disk_size_mib=result.root_disk_size_mib,
                    docker_disk_size_mib=(
                        capacity if isinstance(capacity, int) else None
                    ),
                    docker_volume_name=result.docker_volume_name,
                    mounts_seen=True,
                )
            else:
                result = GuestDiskConfig(
                    root_disk_kind=result.root_disk_kind,
                    root_disk_size_mib=result.root_disk_size_mib,
                    docker_disk_size_mib=result.docker_disk_size_mib,
                    docker_volume_name=result.docker_volume_name,
                    mounts_seen=True,
                )
            continue
        if isinstance(mount_type, str) and mount_type in {
            "Bind",
            "Named",
            "Tmpfs",
            "DiskImage",
        }:
            named_volume = (
                entry.get("name")
                if mount_type == "Named"
                and entry.get("guest") == DOCKER_DATA_GUEST_PATH
                and isinstance(entry.get("name"), str)
                and entry.get("name")
                else None
            )
            result = GuestDiskConfig(
                root_disk_kind=result.root_disk_kind,
                root_disk_size_mib=result.root_disk_size_mib,
                docker_disk_size_mib=result.docker_disk_size_mib,
                docker_volume_name=(named_volume or result.docker_volume_name),
                mounts_seen=True,
            )
            continue
        kind = entry.get("kind")
        if (
            result.root_disk_kind is None
            and isinstance(kind, str)
            and kind in ROOT_DISK_KINDS
            and any(key in entry for key in ("size_mib", "path", "fstype", "clone"))
        ):
            size = entry.get("size_mib")
            result = GuestDiskConfig(
                root_disk_kind=kind,
                root_disk_size_mib=size if isinstance(size, int) else None,
                docker_disk_size_mib=result.docker_disk_size_mib,
                docker_volume_name=result.docker_volume_name,
                mounts_seen=result.mounts_seen,
            )
    return result


def parse_inspect_named_volumes(output: str) -> dict[str, str]:
    """Extract named volume mounts from ``msb inspect --format json`` output.

    Reads the saved ``config`` document first and falls back to
    ``active_config`` when it is absent (see :func:`_load_inspect_config`).
    Only entries whose ``type`` is ``"Named"`` with non-empty string
    ``name`` and ``guest`` fields are returned.

    :param output: Raw stdout of the inspect command.
    :returns: Guest path to volume name mapping.
    :raises ConfigurationError: If the output is not valid JSON or does
        not have the expected top-level shape.
    """
    config = _load_inspect_config(output)
    volumes: dict[str, str] = {}
    for entry in _walk_dicts(config):
        if entry.get("type") != "Named":
            continue
        name = entry.get("name")
        guest = entry.get("guest")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(guest, str) or not guest:
            continue
        volumes[guest] = name
    return volumes


@dataclass(frozen=True)
class SandboxInfo:
    """A single entry of ``msb list`` output.

    Field extraction is defensive: msb is beta and its JSON schema may
    change between releases; unexpected entries are preserved in
    :attr:`raw`.

    :ivar name: Sandbox name.
    :ivar status: Lifecycle status (e.g. ``Running``, ``Stopped``).
    :ivar id: Sandbox identifier, if present.
    :ivar created_at: Creation timestamp (epoch seconds), if present.
    :ivar updated_at: Last-update timestamp (epoch seconds), if present.
    :ivar ports: Published port mappings as ``(host, host_port,
        guest_port, protocol)`` tuples in msb's order; only populated
        by commands that inspect the sandbox (e.g. ``ps``).
    :ivar raw: The original JSON entry; the SDK gateway preserves only
        the fields it fills itself (currently ``image``).
    """

    name: str
    status: str | None = None
    id: str | None = None
    created_at: float | None = None
    updated_at: float | None = None
    ports: tuple[tuple[str, int, int, str], ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)


def sandbox_image(sandbox: SandboxInfo) -> str | None:
    """Return the image reference that msb reports for a sandbox.

    msb list entries carry the sandbox's image as a top-level string
    field. Older or unexpected entries may miss it; a missing or empty
    value means "unknown", not "no image".

    :param sandbox: Parsed ``msb list`` entry.
    :returns: The image reference, or ``None`` when msb reports none.
    """
    value = sandbox.raw.get("image")
    if isinstance(value, str) and value:
        return value
    return None


def parse_timestamp(value: Any) -> float | None:
    """Convert an msb timestamp field to epoch seconds.

    msb serializes timestamps in JSON output as RFC 3339 strings (e.g.
    ``"2026-11-06T23:41:00+00:00"``); older releases used epoch numbers.
    Both are accepted.

    :param value: Raw value of a timestamp field.
    :returns: Epoch seconds, or ``None`` when the value is missing or of
        an unexpected type/format.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return None


def parse_sandbox_list_output(output: str) -> list[SandboxInfo]:
    """Parse ``msb list --format json`` output.

    Accepts a top-level JSON array of entries, or an object with a
    ``sandboxes`` array (in case msb changes to a paginated envelope).
    The status is read from ``status`` or ``state``, whichever is present.
    Timestamps may be RFC 3339 strings (current msb) or epoch numbers
    (older releases).

    Note: current msb releases do not report ``id`` or ``updated_at`` in
    list output, so those fields stay ``None``.

    :param output: Raw stdout of the list command.
    :returns: Parsed sandbox entries.
    :raises ConfigurationError: If the output is not valid JSON or has an
        unexpected shape.
    """
    try:
        document = json.loads(output)
    except json.JSONDecodeError as e:
        raise ConfigurationError(f"Could not parse msb list output as JSON: {e}") from e
    if isinstance(document, dict):
        if "sandboxes" not in document:
            raise ConfigurationError(
                "Unexpected msb list output shape: object without 'sandboxes'"
            )
        document = document["sandboxes"]
    if not isinstance(document, list):
        raise ConfigurationError(
            "Unexpected msb list output shape: expected a JSON array"
        )
    sandboxes: list[SandboxInfo] = []
    for index, entry in enumerate(document):
        if not isinstance(entry, dict):
            raise ConfigurationError(
                f"Unexpected msb list entry at index {index}: expected an object"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigurationError(
                f"msb list entry at index {index} has no valid 'name'"
            )
        status = entry.get("status", entry.get("state"))
        sandboxes.append(
            SandboxInfo(
                name=name,
                status=status if isinstance(status, str) else None,
                id=entry.get("id") if isinstance(entry.get("id"), str) else None,
                created_at=parse_timestamp(entry.get("created_at")),
                updated_at=parse_timestamp(entry.get("updated_at")),
                raw=entry,
            )
        )
    return sandboxes


@dataclass(frozen=True)
class VolumeInfo:
    """A single entry of ``msb volume list --format json`` output.

    :ivar name: Volume name.
    :ivar kind: Volume kind as reported (``disk`` or ``dir``), if present.
    :ivar capacity_bytes: Disk capacity in bytes, if reported.
    """

    name: str
    kind: str | None = None
    capacity_bytes: int | None = None


def parse_volume_list_output(output: str) -> list[VolumeInfo]:
    """Parse ``msb volume list --format json`` output.

    The parse is defensive: msb is beta and its schema may change between
    releases. ``used_bytes`` is deliberately not parsed because msb's
    reported used-space value is not reliable for provisioned volumes.

    :param output: Raw stdout of the volume list command.
    :returns: Parsed volume entries.
    :raises ConfigurationError: If the output is not valid JSON or has an
        unexpected shape.
    """
    try:
        document = json.loads(output)
    except json.JSONDecodeError as e:
        raise ConfigurationError(
            f"Could not parse msb volume list output as JSON: {e}"
        ) from e
    if not isinstance(document, list):
        raise ConfigurationError(
            "Unexpected msb volume list output shape: expected a JSON array"
        )
    volumes: list[VolumeInfo] = []
    for index, entry in enumerate(document):
        if not isinstance(entry, dict):
            raise ConfigurationError(
                f"Unexpected msb volume list entry at index {index}: expected an object"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigurationError(
                f"msb volume list entry at index {index} has no valid 'name'"
            )
        kind = entry.get("kind")
        capacity = entry.get("capacity_bytes")
        volumes.append(
            VolumeInfo(
                name=name,
                kind=kind if isinstance(kind, str) else None,
                capacity_bytes=(
                    capacity
                    if not isinstance(capacity, bool) and isinstance(capacity, int)
                    else None
                ),
            )
        )
    return volumes
