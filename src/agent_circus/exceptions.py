"""Exceptions for agent-circus."""

from __future__ import annotations

from pathlib import Path


class AgentCircusError(Exception):
    """Base class for all agent-circus errors."""


class ConfigurationError(AgentCircusError):
    """Raised when configuration is missing, malformed, or contradictory."""


class HarnessError(ConfigurationError):
    """Raised when a harness definition or the harness selection is invalid."""


class HarnessInstallError(AgentCircusError):
    """Raised when installing a harness layer failed.

    :ivar log_path: Log of the failed harness, when there is one.
    """

    def __init__(self, message: str, log_path: Path | None = None) -> None:
        """Initialize the error.

        :param message: Human-readable error description.
        :param log_path: Log of the failed harness, when there is one.
        """
        super().__init__(message)
        self.log_path = log_path


class ProjectWorkspaceConflictError(AgentCircusError):
    """Raised when a project sandbox belongs to a different workspace.

    agent-circus never adopts a sandbox after its workspace moved: a
    workspace-scoped command stops before its first side effect when
    the recorded workspace of the sandbox differs from the current one.

    :ivar project_name: Public name of the project that owns the
        sandbox.
    :ivar current_workspace: Workspace the command ran for, or ``None``
        when unknown.
    :ivar recorded_workspace: Host workspace recorded in the sandbox's
        project-root mount, or ``None`` when unknown.
    """

    def __init__(
        self,
        message: str,
        *,
        project_name: str,
        current_workspace: Path | None,
        recorded_workspace: Path | None,
    ) -> None:
        """Initialize the error.

        :param message: Human-readable description with both paths and
            the ``[project]`` name remedy.
        :param project_name: Public project name.
        :param current_workspace: Current workspace path, if known.
        :param recorded_workspace: Recorded workspace path, if known.
        """
        super().__init__(message)
        self.project_name = project_name
        self.current_workspace = current_workspace
        self.recorded_workspace = recorded_workspace


class MsbNotFoundError(AgentCircusError):
    """Raised when no usable ``msb`` binary can be located."""


class MsbPathNotFoundError(MsbNotFoundError):
    """Raised when ``MSB_PATH`` names a file that does not exist."""


class MsbPathConflictError(ConfigurationError):
    """Raised when ``MSB_PATH`` and the configured binary differ.

    The SDK resolver and the direct binary calls must run the same
    ``msb`` binary, so both settings together must name the same file.
    """


class MsbCommandError(AgentCircusError):
    """Raised when an ``msb`` invocation fails.

    :ivar returncode: Exit status of the failed process.
    :ivar stderr: Captured stderr, if any.
    """

    def __init__(self, message: str, *, returncode: int, stderr: str = "") -> None:
        """Initialize the error.

        :param message: Human-readable error description.
        :param returncode: Exit status of the failed process.
        :param stderr: Captured stderr, if any.
        """
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class OciError(AgentCircusError):
    """Raised when an image cannot be pulled, read, or written."""


class BaseChangeDeclined(OciError):
    """The user or the caller did not accept a base image with a new
    major version."""
