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


def _as_sentence(detail: str) -> str:
    """End a probe detail with a period unless it already ends a sentence.

    Engine errors such as "Is the docker daemon running?" bring their own
    punctuation; a second period after them reads as a typo.
    """
    return detail if detail.endswith((".", "!", "?")) else f"{detail}."


def _docker_failure_message(detail: str) -> str:
    """Select the message for a failed Docker probe from its detail.

    :param detail: First stderr line of the failed ``docker info``.
    :returns: The docker group advice for a permission error, and a
        daemon health message for every other failure.
    """
    if "permission denied" in detail.lower():
        return _DOCKER_NO_DAEMON_MESSAGE
    return (
        f'Docker is installed, but "docker info" failed: {_as_sentence(detail)} '
        "Make sure that the Docker daemon runs, or install Podman."
    )


def _run_probe(
    argv: list[str],
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[bool, str]:
    """Run one engine probe and return whether the engine works.

    :param argv: Probe command to run.
    :param run: Callable that executes the probe (patched in tests).
    :returns: Tuple of a flag that is ``True`` when the probe exited
        with 0, and a short failure detail (empty when it worked). The
        detail is the first stderr line, the exit code when stderr is
        empty, the timeout text, or the OS error text.
    """
    try:
        result = run(
            argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired:
        return False, f"no answer within {PROBE_TIMEOUT_S} seconds"
    except OSError as e:
        return False, e.strerror or str(e)
    if result.returncode == 0:
        return True, ""
    stderr_line = next(
        (line.strip() for line in (result.stderr or "").splitlines() if line.strip()),
        "",
    )
    return False, stderr_line or f"exit code {result.returncode}"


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
    podman_works, podman_detail = (
        _run_probe(PODMAN_PROBE, run) if podman_found else (False, "")
    )
    if podman_found and podman_works:
        return "podman", True

    docker_found = which("docker") is not None
    if docker_found:
        docker_works, docker_detail = _run_probe(DOCKER_PROBE, run)
        if docker_works:
            return "docker", True
        # docker info needs the daemon, so it fails both without daemon
        # access and without a running daemon; only the first case is
        # fixed by the docker group.
        message = _docker_failure_message(docker_detail)
    else:
        message = _NO_ENGINE_MESSAGE

    prefix = (
        f'podman is installed, but "podman version" failed: '
        f"{_as_sentence(podman_detail)} "
        if podman_found
        else ""
    )
    raise BuildEngineError(prefix + message)
