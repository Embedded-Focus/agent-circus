"""Media type constants and the host platform for OCI images."""

from __future__ import annotations

import platform as _platform

from agent_circus.exceptions import OciError

INDEX_MEDIA_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)

MANIFEST_MEDIA_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)


def host_platform(machine: str | None = None) -> str:
    """Return the platform of the host as ``linux/<architecture>``.

    The guest operating system of a sandbox is always Linux, also on a
    macOS host, so the OS part of the platform is always ``linux``.

    :param machine: CPU architecture such as ``x86_64``; defaults to
        :func:`platform.machine`.
    :returns: ``linux/amd64`` or ``linux/arm64``.
    :raises OciError: When the machine is an unsupported architecture.
    """
    if machine is None:
        machine = _platform.machine()
    machine = machine.lower()
    if machine in ("x86_64", "amd64"):
        return "linux/amd64"
    if machine in ("aarch64", "arm64"):
        return "linux/arm64"
    raise OciError(f"Unsupported CPU architecture: {machine}")
