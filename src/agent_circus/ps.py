"""Output formatting for the ``agent-circus ps`` command.

The table format mirrors ``docker compose ps``: a column-aligned table
with a header row and docker-style relative creation times. The public
identity column is ``PROJECT``; the internal sandbox name appears only
in JSON output, under its own key.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ROUTER_GUEST_PORT

#: Seconds per minute/hour/day, kept as floats for duration arithmetic.
_SECONDS_PER_HOUR = 3600.0
_SECONDS_PER_DAY = 86400.0

#: Placeholder for missing values in table cells.
_PLACEHOLDER = "-"


@dataclass(frozen=True)
class ProjectStatus:
    """One agent-circus project as shown by ``ps``.

    :ivar project_name: Public project name (the identity users type).
    :ivar sandbox_name: Internal msb sandbox name; JSON only, never the
        primary table column.
    :ivar workspace: Host workspace recorded in the sandbox's
        project-root mount.
    :ivar status: Lifecycle status from ``msb list`` (e.g. ``Running``).
    :ivar id: Sandbox identifier from ``msb list``, if present.
    :ivar created_at: Creation timestamp (epoch seconds), if present.
    :ivar updated_at: Last-update timestamp (epoch seconds), if present.
    :ivar ports: Published port mappings as ``(host, host_port,
        guest_port, protocol)`` tuples in msb's order.
    """

    project_name: str
    sandbox_name: str
    workspace: Path | None
    status: str | None = None
    id: str | None = None
    created_at: float | None = None
    updated_at: float | None = None
    ports: tuple[tuple[str, int, int, str], ...] = ()


def human_duration(seconds: float) -> str:
    """Format a duration in seconds the way ``docker ps`` does.

    Mirrors Docker's ``HumanDuration`` wording, so ``ps`` output reads
    familiar to container users.

    :param seconds: Non-negative duration in seconds.
    :returns: Human-readable duration (e.g. ``"42 seconds"``,
        ``"About an hour"``, ``"3 days"``).
    """
    whole = int(seconds)
    if whole < 0:
        return "<invalid>"
    if whole == 1:
        return "1 second"
    if whole < 60:
        return f"{whole} seconds"
    minutes = whole // 60
    if minutes == 1:
        return "About a minute"
    if minutes < 60:
        return f"{minutes} minutes"
    hours = int(seconds // _SECONDS_PER_HOUR)
    if hours == 1:
        return "About an hour"
    if hours < 48:
        return f"{hours} hours"
    if hours < 24 * 7 * 2:
        return f"{hours // 24} days"
    if hours < 24 * 30 * 2:
        return f"{hours // 24 // 7} weeks"
    if hours < 24 * 365 * 2:
        return f"{hours // 24 // 30} months"
    return f"{int(seconds // _SECONDS_PER_DAY // 365)} years"


def format_created(created_at: float | None, *, now: float) -> str:
    """Format a creation timestamp as a docker-style relative age.

    :param created_at: Epoch seconds of the creation time, or ``None``.
    :param now: Reference epoch seconds (usually the current time).
    :returns: Relative age (e.g. ``"2 minutes ago"``), or ``"-"`` when
        the timestamp is unknown.
    """
    if created_at is None:
        return _PLACEHOLDER
    return f"{human_duration(max(now - created_at, 0.0))} ago"


def format_port_entry(host: str, host_port: int, guest_port: int, protocol: str) -> str:
    """Format one port mapping the way ``podman ps`` does.

    :param host: Host bind address.
    :param host_port: Port on the host.
    :param guest_port: Port inside the sandbox.
    :param protocol: ``"tcp"`` or ``"udp"``.
    :returns: Mapping string (e.g. ``"127.0.0.1:8000->8000/tcp"``).
    """
    return f"{host}:{host_port}->{guest_port}/{protocol}"


def is_internal_port(guest_port: int, protocol: str) -> bool:
    """Report whether a port mapping is agent-circus internal plumbing.

    The only internal mapping today is the TCP forward to the guest
    router port that agent-circus adds for the proxy at sandbox
    creation. It carries no user meaning, so the table hides it.

    :param guest_port: Port inside the sandbox.
    :param protocol: ``"tcp"`` or ``"udp"``.
    :returns: ``True`` for an internal mapping.
    """
    return guest_port == ROUTER_GUEST_PORT and protocol == "tcp"


def format_project_table(
    projects: list[ProjectStatus], *, now: float | None = None
) -> str:
    """Format project entries as a ``docker compose ps``-style table.

    Columns are ``PROJECT``, ``CREATED``, ``STATUS``, ``PORTS``. The
    internal sandbox name and the msb sandbox ID (which msb 0.8.x does
    not report) stay out of the table; JSON output carries them. Cells
    are padded to the column width and separated by two spaces;
    trailing padding is trimmed. Port mappings render podman-style and
    are comma-joined, without the internal router forward; a project
    without user-visible ports gets an empty cell.

    :param projects: Entries to format.
    :param now: Reference time for the relative ages; defaults to the
        current time (injected for deterministic tests).
    :returns: The table without a trailing newline.
    """
    if now is None:
        now = time.time()
    header = ("PROJECT", "CREATED", "STATUS", "PORTS")
    rows: list[tuple[str, str, str, str]] = []
    for project in projects:
        rows.append(
            (
                project.project_name,
                format_created(project.created_at, now=now),
                project.status or _PLACEHOLDER,
                ", ".join(
                    format_port_entry(*port)
                    for port in project.ports
                    if not is_internal_port(port[2], port[3])
                ),
            )
        )
    widths = [
        max(len(header[i]), *(len(row[i]) for row in rows)) if rows else len(header[i])
        for i in range(len(header))
    ]
    lines = ["  ".join(h.ljust(w) for h, w in zip(header, widths)).rstrip()]
    lines.extend(
        "  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip()
        for row in rows
    )
    return "\n".join(lines)


def format_project_json(projects: list[ProjectStatus]) -> str:
    """Format project entries as a JSON array.

    The shape is stable for scripting: every entry carries ``project``
    (the public name) and ``sandbox_name`` (the internal msb name) as
    distinct keys, plus ``workspace``, ``status``, ``created_at``,
    ``updated_at`` and ``ports``, with ``null`` for values msb did not
    report and an empty ``ports`` array when no port mappings are
    known. Each port object carries ``internal``: ``true`` for the
    internal router forward that the table hides, ``false`` otherwise.

    :param projects: Entries to format.
    :returns: JSON document (2-space indent) without a trailing newline.
    """
    entries: list[dict[str, Any]] = [
        {
            "project": project.project_name,
            "sandbox_name": project.sandbox_name,
            "workspace": (
                str(project.workspace) if project.workspace is not None else None
            ),
            "status": project.status,
            "id": project.id,
            "created_at": project.created_at,
            "updated_at": project.updated_at,
            "ports": [
                {
                    "host": host,
                    "host_port": host_port,
                    "guest_port": guest_port,
                    "protocol": protocol,
                    "internal": is_internal_port(guest_port, protocol),
                }
                for host, host_port, guest_port, protocol in project.ports
            ],
        }
        for project in projects
    ]
    return json.dumps(entries, indent=2)
