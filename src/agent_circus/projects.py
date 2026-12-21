"""Project identity and workspace ownership for agent-circus.

One agent-circus project maps to one Microsandbox sandbox. The project
name (``[project] name`` or the sanitized workspace directory name) is
the public identifier users type; ``agents-<project name>`` is the
internal sandbox name msb knows.

The sandbox reads here go through the SDK gateway: the list feeds the
discovery and the saved config classifies and verifies the sandbox.
The direct binary calls stay with :mod:`agent_circus.msb` for the
operations in the migration plan's "Remaining binary calls".

Ownership invariant
===================

A sandbox belongs to agent-circus only when both hold:

1. Its name is ``agents-<project name>`` with a canonical project name
   (:func:`agent_circus.config.project_name_from_sandbox_name`).
2. It has exactly one bind mount to
   :data:`CANONICAL_GUEST_PROJECT_ROOT`; the host side of that mount is
   the *recorded workspace* of the project.

A workspace-scoped command may operate on a sandbox only after the
recorded workspace equals the current workspace (see
:func:`same_host_path`). A sandbox whose project-root mount is missing
or ambiguous is invalid for agent-circus and no command operates on it;
nothing is guessed from the name prefix alone. Plain msb sandboxes
fail rule 1 and stay outside every project view. A sandbox moved with
its workspace is never adopted: the recorded host path stays the
authority, and a mismatch is a conflict.

This is a local association check against accidents (two workspaces
with the same directory name, a moved workspace). It is not a security
boundary against another local user who can modify Microsandbox state.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import (
    DEFAULT_WORKDIR,
    AgentCircusConfig,
    project_name_from_sandbox_name,
    resolve_project_name,
    sandbox_name_for_project,
    validate_project_name,
)
from .exceptions import (
    AgentCircusError,
    ConfigurationError,
    ProjectWorkspaceConflictError,
)
from .msb_sdk import MsbGateway, run_async
from .sandbox import (
    SandboxInfo,
    parse_inspect_bind_mounts,
)

#: Guest path every valid agent-circus project root is mounted at. The
#: default workspace mount (``[msb.mounts]`` ``.`` -> ``/workspace``)
#: records the host workspace under this path at sandbox creation.
CANONICAL_GUEST_PROJECT_ROOT = DEFAULT_WORKDIR


@dataclass(frozen=True)
class ProjectIdentity:
    """The two names of one project.

    The two fields exist so code cannot confuse the public project name
    users type with the internal sandbox name msb knows; pass the whole
    object across boundaries instead of an unqualified ``name`` string.

    :ivar project_name: Public identifier (``[project] name`` or the
        sanitized workspace directory name).
    :ivar sandbox_name: Internal msb name ``agents-<project name>``.
    """

    project_name: str
    sandbox_name: str


@dataclass(frozen=True)
class ProjectTarget:
    """A project resolved for a workspace-scoped command.

    :ivar identity: Public and internal names of the project.
    :ivar current_workspace: Workspace the command runs for, or ``None``
        when the command has no workspace (host-wide context).
    :ivar recorded_workspace: Host workspace recorded in the sandbox's
        project-root mount, or ``None`` when no valid project sandbox
        exists (yet).
    """

    identity: ProjectIdentity
    current_workspace: Path | None = None
    recorded_workspace: Path | None = None


def resolve_project_identity(
    config: AgentCircusConfig | None, workspace: Path
) -> ProjectIdentity:
    """Resolve the public and internal names of a workspace's project.

    :param config: Resolved configuration, or ``None`` to ignore an
        explicit ``[project] name`` (see
        :func:`agent_circus.config.resolve_project_name`).
    :param workspace: Workspace directory.
    :returns: The project identity.
    :raises ConfigurationError: If no canonical project name can be
        resolved.
    """
    project_name = resolve_project_name(config, workspace)
    return ProjectIdentity(
        project_name=project_name,
        sandbox_name=sandbox_name_for_project(project_name),
    )


def project_root_mount_sources(
    binds: list[tuple[str, str]],
) -> list[str]:
    """Return the host sources mounted at the canonical project root.

    :param binds: ``(host path, guest path)`` bind mounts of one sandbox
        (see :func:`agent_circus.sandbox.parse_inspect_bind_mounts`).
    :returns: Host paths, one per bind mount at
        :data:`CANONICAL_GUEST_PROJECT_ROOT`; a valid project has
        exactly one entry.
    """
    sources: list[str] = []
    for host, guest in binds:
        # Mount options (e.g. ":ro") may be attached to the guest path;
        # msb also reports them separately, so compare the bare path.
        if guest.split(":", 1)[0].rstrip("/") == CANONICAL_GUEST_PROJECT_ROOT:
            sources.append(host)
    return sources


def classify_project_sandbox(
    sandbox_name: str, binds: list[tuple[str, str]]
) -> ProjectIdentity | None:
    """Classify a sandbox as a valid agent-circus project.

    Applies both ownership rules from the module docstring: a canonical
    project name behind the reserved prefix and exactly one project-root
    mount. Unknown mount shapes and malformed inspect output are the
    caller's concern; this function only judges the parsed mounts.

    :param sandbox_name: Internal sandbox name of the candidate.
    :param binds: Parsed bind mounts of the sandbox.
    :returns: The project identity, or ``None`` when the sandbox is not
        a valid agent-circus project (foreign name, invalid name, or a
        missing/ambiguous project-root mount).
    """
    project_name = project_name_from_sandbox_name(sandbox_name)
    if project_name is None:
        return None
    if len(project_root_mount_sources(binds)) != 1:
        return None
    return ProjectIdentity(
        project_name=project_name,
        sandbox_name=sandbox_name,
    )


def classify_sandbox_inspect_output(
    sandbox_name: str, inspect_output: str
) -> ProjectIdentity | None:
    """Classify a sandbox from raw ``msb inspect`` output.

    Convenience wrapper around :func:`classify_project_sandbox` that
    parses the bind mounts. Unparseable output classifies the sandbox as
    invalid (fail closed): it is never treated as a managed project.

    :param sandbox_name: Internal sandbox name of the candidate.
    :param inspect_output: Raw stdout of ``msb inspect --format json``.
    :returns: The project identity, or ``None`` when the sandbox is not
        a valid agent-circus project or cannot be parsed.
    """
    try:
        binds = parse_inspect_bind_mounts(inspect_output)
    except ConfigurationError:
        return None
    return classify_project_sandbox(sandbox_name, binds)


def canonical_host_path(path: Path) -> Path:
    """Return the comparable form of a host path.

    Symbolic links are resolved and relative parts removed. When strict
    resolution cannot complete (a path component is missing, e.g. a
    workspace that was moved or deleted), the path falls back to a
    normalized absolute form so the comparison stays deterministic
    instead of raising.

    :param path: Host path.
    :returns: Absolute canonical path.
    """
    try:
        return path.resolve(strict=True)
    except OSError:
        return path.resolve(strict=False)


def same_host_path(a: Path | None, b: Path | None) -> bool:
    """Compare two host paths after safe canonicalization.

    Symbolic-link aliases and redundant relative components compare
    equal. A missing path still compares by its normalized absolute
    form, so a moved workspace is reported as a conflict rather than a
    false match. ``None`` (unknown) never matches, including itself:
    ownership is only confirmed by two known paths.

    :param a: First host path, or ``None``.
    :param b: Second host path, or ``None``.
    :returns: ``True`` when both paths are known and canonicalize to the
        same path.
    """
    if a is None or b is None:
        return False
    return canonical_host_path(a) == canonical_host_path(b)


def verify_workspace_ownership(
    identity: ProjectIdentity,
    current_workspace: Path | None,
    recorded_workspace: Path | None,
) -> None:
    """Raise when a sandbox's recorded workspace is not the current one.

    The association check of the module docstring, in one place. Callers
    must run it before the first side effect of a workspace-scoped
    command (see :class:`ProjectWorkspaceConflictError` for the message
    contract).

    :param identity: Identity of the project that owns the sandbox.
    :param current_workspace: Workspace the command runs for.
    :param recorded_workspace: Host workspace recorded in the sandbox;
        ``None`` when unknown (also conflicts: ownership is never
        guessed).
    :raises ProjectWorkspaceConflictError: If the paths differ or either
        is unknown.
    """
    if same_host_path(current_workspace, recorded_workspace):
        return
    current = str(current_workspace) if current_workspace is not None else "unknown"
    recorded = str(recorded_workspace) if recorded_workspace is not None else "unknown"
    raise ProjectWorkspaceConflictError(
        f"Project {identity.project_name!r} belongs to workspace {recorded}, "
        f"not {current}. agent-circus does not adopt a sandbox after its "
        "workspace moved. Run the command from the recorded workspace, or "
        "give this workspace its own project name:\n\n"
        "    [project]\n"
        '    name = "personal-learning"\n\n'
        "in .agent-circus/config.toml.",
        project_name=identity.project_name,
        current_workspace=current_workspace,
        recorded_workspace=recorded_workspace,
    )


def require_valid_project_sandbox(
    identity: ProjectIdentity,
    inspect_output: str,
    current_workspace: Path | None,
) -> ProjectTarget:
    """Build the project target of a sandbox that must be a valid project.

    Used where a workspace-scoped command found *its own* sandbox and
    may not guess: a missing or ambiguous project-root mount is an
    error naming the sandbox, not a silent ``None``. Ownership against
    the current workspace is not checked here; call
    :func:`verify_workspace_ownership` on the returned target.

    :param identity: Identity resolved for the current workspace (the
        sandbox was looked up by its internal name, so the name rule
        holds by construction).
    :param inspect_output: Raw stdout of ``msb inspect --format json``.
    :param current_workspace: Workspace the command runs for.
    :returns: The project target with the recorded workspace.
    :raises AgentCircusError: If the bind mounts cannot be read, or the
        project-root mount is missing or ambiguous, so the sandbox is
        not a valid agent-circus project.
    """
    try:
        binds = parse_inspect_bind_mounts(inspect_output)
    except ConfigurationError as e:
        raise AgentCircusError(
            f"Cannot verify that sandbox {identity.sandbox_name} is an "
            f"agent-circus project: reading its bind mounts failed: {e}"
        ) from e
    sources = project_root_mount_sources(binds)
    if len(sources) == 0:
        raise AgentCircusError(
            f"Sandbox {identity.sandbox_name} has no bind mount at "
            f"{CANONICAL_GUEST_PROJECT_ROOT}, so it is not a valid "
            "agent-circus project. Re-create it with agent-circus, or "
            "remove it with 'msb remove' if it is not needed."
        )
    if len(sources) > 1:
        raise AgentCircusError(
            f"Sandbox {identity.sandbox_name} has {len(sources)} bind "
            f"mounts at {CANONICAL_GUEST_PROJECT_ROOT} "
            f"({', '.join(sources)}), so agent-circus cannot tell which "
            "workspace it belongs to. Re-create it with agent-circus."
        )
    return ProjectTarget(
        identity=identity,
        current_workspace=current_workspace,
        recorded_workspace=Path(sources[0]),
    )


def find_sandbox_entry(gateway: MsbGateway, sandbox_name: str) -> SandboxInfo | None:
    """Return the sandbox list entry of a sandbox, host-wide.

    The read goes through the gateway, so the discovery sees the same
    runtime the other commands use.

    :param gateway: SDK gateway.
    :param sandbox_name: Internal sandbox name to look up.
    :returns: The list entry, or ``None`` when no sandbox has that name.
    :raises AgentCircusError: If the gateway list fails.
    """
    entries = run_async(gateway.list_sandboxes(running_only=False))
    return next((entry for entry in entries if entry.name == sandbox_name), None)


def resolve_workspace_project_target(
    gateway: MsbGateway,
    config: AgentCircusConfig,
    workspace: Path,
    *,
    allow_create: bool = False,
    require_existing: bool = False,
) -> ProjectTarget:
    """Resolve and verify the project target of a workspace-scoped command.

    This is the one resolver every workspace-scoped command runs before
    its first side effect: it resolves the project identity, finds the
    project's sandbox host-wide, classifies it, and verifies that the
    recorded workspace is the current one. When the sandbox does not
    exist, the command decides what happens next via the modes: creation
    proceeds, everything else fails with the normal missing-sandbox
    error, which stays distinct from a conflict.

    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory of the command.
    :param allow_create: Return a target without a sandbox when none
        exists, so the command can create it.
    :param require_existing: Fail with the missing-sandbox error when no
        sandbox exists. Mutually exclusive with *allow_create*.
    :returns: The verified project target.
    :raises ConfigurationError: If no canonical project name can be
        resolved, or both modes are set.
    :raises AgentCircusError: If the sandbox is missing (without
        *allow_create*), its inspection or classification fails, or the
        recorded workspace differs from *workspace*.
    :raises ProjectWorkspaceConflictError: If the sandbox's recorded
        workspace differs from *workspace*.
    """
    if allow_create and require_existing:
        raise ConfigurationError(
            "resolve_workspace_project_target: allow_create and "
            "require_existing are mutually exclusive"
        )
    identity = resolve_project_identity(config, workspace)
    entry = find_sandbox_entry(gateway, identity.sandbox_name)
    if entry is None:
        if allow_create:
            return ProjectTarget(identity=identity, current_workspace=workspace)
        raise AgentCircusError(
            f"Project {identity.project_name!r} has no sandbox "
            f"({identity.sandbox_name}). Run 'agent-circus up' first."
        )
    saved = run_async(gateway.saved_config(identity.sandbox_name))
    target = require_valid_project_sandbox(identity, saved, workspace)
    verify_workspace_ownership(identity, workspace, target.recorded_workspace)
    return target


def resolve_named_project_target(
    gateway: MsbGateway, project_name: str
) -> ProjectTarget:
    """Resolve a project target by public project name, host-wide.

    Named operations (``rm -f <project>``) are an intentional host-wide
    interface: the recorded workspace is returned but deliberately not
    compared with any current workspace. Internal sandbox names are
    rejected as public names by the reserved-prefix rule.

    :param gateway: SDK gateway.
    :param project_name: Public project name typed by the user.
    :returns: The classified project target.
    :raises ConfigurationError: If the name is not a canonical project
        name (including reserved ``agents-*`` names).
    :raises AgentCircusError: If no sandbox exists for the project, or
        its inspection or classification fails.
    """
    validate_project_name(project_name)
    identity = ProjectIdentity(
        project_name=project_name,
        sandbox_name=sandbox_name_for_project(project_name),
    )
    entry = find_sandbox_entry(gateway, identity.sandbox_name)
    if entry is None:
        raise AgentCircusError(
            f"No agent-circus project named {project_name!r} "
            f"(no sandbox {identity.sandbox_name})."
        )
    saved = run_async(gateway.saved_config(identity.sandbox_name))
    return require_valid_project_sandbox(identity, saved, None)
