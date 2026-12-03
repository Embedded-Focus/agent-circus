"""Tests for the automatic build engine selection."""

from subprocess import CompletedProcess, TimeoutExpired
from typing import Any

import pytest

from agent_circus.engines import (
    DOCKER_PROBE,
    PODMAN_PROBE,
    resolve_build_engine,
)
from agent_circus.exceptions import BuildEngineError


class FakeRun:
    """Records probe argv and returns configured exit codes or errors.

    A result value is an exit code (``int``), a ``(returncode, stderr)``
    tuple, or an exception to raise.
    """

    def __init__(self, results: dict[str, Any]):
        self.results = results
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> CompletedProcess[str]:
        self.calls.append(list(argv))
        outcome = self.results.get(argv[0])
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, tuple):
            returncode, stderr = outcome
            return CompletedProcess(argv, returncode, stderr=stderr)
        return CompletedProcess(argv, outcome if outcome is not None else 0)


PERMISSION_DENIED_STDERR = (
    "permission denied while trying to connect to the Docker daemon socket "
    "at unix:///var/run/docker.sock"
)

STOPPED_DAEMON_STDERR = (
    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
    "Is the docker daemon running?"
)


def which_factory(on_path: set[str]):
    """Build a ``which`` replacement from a set of names on PATH."""

    def which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in on_path else None

    return which


def test_resolve_build_engine_prefers_working_podman():
    run = FakeRun({"podman": 0, "docker": 0})
    assert resolve_build_engine(
        None, which=which_factory({"podman", "docker"}), run=run
    ) == (
        "podman",
        True,
    )
    assert run.calls == [PODMAN_PROBE]


def test_resolve_build_engine_falls_back_to_working_docker():
    run = FakeRun({"docker": 0})
    assert resolve_build_engine(None, which=which_factory({"docker"}), run=run) == (
        "docker",
        True,
    )
    assert run.calls == [DOCKER_PROBE]


def test_resolve_build_engine_skips_failing_podman():
    run = FakeRun({"podman": 125, "docker": 0})
    assert resolve_build_engine(
        None, which=which_factory({"podman", "docker"}), run=run
    ) == (
        "docker",
        True,
    )


def test_resolve_build_engine_reports_docker_without_daemon_access():
    run = FakeRun({"docker": (1, PERMISSION_DENIED_STDERR)})
    with pytest.raises(BuildEngineError) as exc_info:
        resolve_build_engine(None, which=which_factory({"docker"}), run=run)
    assert "docker group" in str(exc_info.value)
    assert "root rights" in str(exc_info.value)


def test_resolve_build_engine_reports_stopped_docker_daemon():
    run = FakeRun({"docker": (1, STOPPED_DAEMON_STDERR)})
    with pytest.raises(BuildEngineError) as exc_info:
        resolve_build_engine(None, which=which_factory({"docker"}), run=run)
    message = str(exc_info.value)
    assert "Make sure that the Docker daemon runs" in message
    assert STOPPED_DAEMON_STDERR in message
    assert "running?." not in message
    assert "docker group" not in message


def test_resolve_build_engine_reports_docker_timeout():
    run = FakeRun({"docker": TimeoutExpired(cmd=DOCKER_PROBE, timeout=30)})
    with pytest.raises(BuildEngineError) as exc_info:
        resolve_build_engine(None, which=which_factory({"docker"}), run=run)
    message = str(exc_info.value)
    assert "no answer within 30 seconds" in message
    assert "docker group" not in message


def test_resolve_build_engine_keeps_podman_failure_with_docker_failure():
    run = FakeRun(
        {
            "podman": (125, "Error: some podman error"),
            "docker": (1, PERMISSION_DENIED_STDERR),
        }
    )
    with pytest.raises(BuildEngineError) as exc_info:
        resolve_build_engine(None, which=which_factory({"podman", "docker"}), run=run)
    message = str(exc_info.value)
    assert message.startswith(
        'podman is installed, but "podman version" failed: Error: some podman error.'
    )
    assert "docker group" in message


def test_resolve_build_engine_reports_missing_engines():
    run = FakeRun({})
    with pytest.raises(BuildEngineError) as exc_info:
        resolve_build_engine(None, which=which_factory(set()), run=run)
    assert "No container engine found" in str(exc_info.value)
    assert run.calls == []


def test_resolve_build_engine_treats_timeout_as_not_working():
    run = FakeRun({"podman": TimeoutExpired(cmd=PODMAN_PROBE, timeout=30), "docker": 0})
    assert resolve_build_engine(
        None, which=which_factory({"podman", "docker"}), run=run
    ) == (
        "docker",
        True,
    )


def test_resolve_build_engine_uses_explicit_engine_without_probe():
    run = FakeRun({})
    assert resolve_build_engine("docker", which=which_factory({"docker"}), run=run) == (
        "docker",
        False,
    )
    assert run.calls == []


def test_resolve_build_engine_rejects_unknown_engine():
    run = FakeRun({})
    with pytest.raises(BuildEngineError) as exc_info:
        resolve_build_engine("nerdctl", which=which_factory({"podman"}), run=run)
    assert "Unsupported build engine" in str(exc_info.value)
    assert run.calls == []
