"""Selection of the host container engine for image builds.

``build`` and ``up --build`` need a working container engine on the host.
An explicit ``--engine`` choice is always honored. Without one, the
engines in :data:`BUILD_ENGINES` are probed in order and the first one
that works wins.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable

from .exceptions import BuildEngineError

#: Candidate engines, in automatic probe order.
BUILD_ENGINES: tuple[str, ...] = ("podman", "docker")

#: Probe that shows Podman itself works; it needs no daemon.
PODMAN_PROBE = ["podman", "version"]

#: Probe that shows the Docker daemon is reachable. ``docker version``
#: would also succeed without daemon access, so the probe uses
#: ``docker info`` instead: it talks to the daemon and fails when the
#: account may not use the Docker socket.
DOCKER_PROBE = ["docker", "info", "--format", "{{.ServerVersion}}"]

#: Seconds before a hanging probe counts as a broken engine.
PROBE_TIMEOUT_S = 30

_DOCKER_NO_DAEMON_MESSAGE = (
    "Docker is installed, but your account cannot use the Docker daemon. "
    "Install Podman, which builds without root rights, or add your account "
    "to the docker group. Membership in the docker group gives root rights "
    "on the host."
)

_NO_ENGINE_MESSAGE = (
    "No container engine found to build the sandbox image. "
    "Install Podman (recommended) or Docker."
)

_PODMAN_BROKEN_MESSAGE = (
    'podman is installed, but "podman version" failed. ' + _NO_ENGINE_MESSAGE
)


def _probe_works(
    argv: list[str],
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    """Run one engine probe and report whether the engine works.

    :param argv: Probe command to run.
    :param run: Callable that executes the probe (patched in tests).
    :returns: ``True`` when the probe exits with 0. A timeout, an
        :class:`OSError`, or any other exit code means the engine does
        not work.
    """
    try:
        result = run(
            argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT_S, check=False
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def resolve_build_engine(
    requested: str | None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str, bool]:
    """Choose the container engine that builds the image.

    With *requested* set, that engine is returned without any probe:
    an explicit choice is never overridden and never tested. With
    ``None``, the engines in :data:`BUILD_ENGINES` are probed in order
    and the first one that works is returned.

    The function never runs ``sudo``: a build through ``sudo`` would
    give the image files root ownership, and membership in the ``docker``
    group is a host security decision that the user must make.

    :param requested: Engine name from ``--engine``, or ``None`` for
        the automatic probe.
    :param which: PATH lookup (patched in tests).
    :param run: Probe executor (patched in tests).
    :returns: Tuple of the engine name and whether it was chosen
        automatically (``False`` for an explicit *requested* engine).
    :raises BuildEngineError: If *requested* is not in
        :data:`BUILD_ENGINES`, or if no engine on ``PATH`` works.
    """
    if requested is not None:
        if requested not in BUILD_ENGINES:
            raise BuildEngineError(
                f"Unsupported build engine {requested!r}. Use podman or docker."
            )
        return requested, False

    podman_found = which("podman") is not None
    if podman_found and _probe_works(PODMAN_PROBE, run):
        return "podman", True
    docker_found = which("docker") is not None
    if docker_found and _probe_works(DOCKER_PROBE, run):
        return "docker", True

    if docker_found:
        # Docker exists but its probe failed; the daemon probe only
        # fails without daemon access, so that is the cause to report.
        raise BuildEngineError(_DOCKER_NO_DAEMON_MESSAGE)
    if podman_found:
        raise BuildEngineError(_PODMAN_BROKEN_MESSAGE)
    raise BuildEngineError(_NO_ENGINE_MESSAGE)
