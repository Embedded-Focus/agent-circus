"""Shared drift comparisons between a sandbox and the configuration.

The ``up``/``start`` lifecycle commands and ``agent-circus doctor`` must
classify drift the same way, so every rule lives here exactly once. The
module is neutral: it imports neither caller, never invokes ``msb``,
and never mutates anything — no files, processes, or sockets. It does
not own or format lifecycle warnings; some resolvers it calls log at
debug level. It reads host directories only where a rule needs them
(the agent config and skill resolvers check ``$HOME`` paths). Each
function receives already-parsed data and returns booleans, missing
paths, or short problem descriptions. Message formatting stays with
the callers.
"""

from __future__ import annotations

import os
from pathlib import Path

from .config import (
    DATA_VOLUME_INFIX,
    ROUTER_GUEST_PORT,
    AgentCircusConfig,
    data_volume_name,
    docker_volume_name_for_sandbox,
    mask_guest_targets,
    shadow_source_file,
    share_exposes_file,
)
from .exceptions import ConfigurationError
from .harness import (
    SelectedHarnesses,
    resolve_agent_config_mounts,
    resolve_agent_skill_mounts,
)
from .sandbox import (
    GuestDiskConfig,
    configured_ports,
    parse_root_disk_spec,
    parse_size_mib,
)
from .system_skills import resolve_system_skill_mounts


def port_forwards_match(
    config: AgentCircusConfig,
    published: frozenset[tuple[str, int, int, str]],
) -> bool:
    """Compare configured port forwards with a sandbox's published ports.

    The router forward that agent-circus itself adds at creation (guest
    port :data:`ROUTER_GUEST_PORT`) is ignored on both sides, because it
    is not part of the user's ``[[port_forwards]]`` configuration.

    :param config: Resolved agent-circus configuration.
    :param published: ``(host, host_port, guest_port, protocol)`` tuples
        parsed from ``msb inspect``.
    :returns: ``True`` when the sandbox publishes exactly the configured
        forwards (ignoring the router forward).
    """
    configured = configured_ports(config.port_forwards)
    if not configured:
        return True
    published = frozenset(
        p for p in published if not (p[2] == ROUTER_GUEST_PORT and p[3] == "tcp")
    )
    return published == configured


def disk_drift_problems(
    config: AgentCircusConfig, name: str, guest: GuestDiskConfig
) -> list[str]:
    """Compare the configured disk settings with a sandbox's disks.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name (for the expected docker volume name).
    :param guest: Disk config parsed from ``msb inspect``.
    :returns: Human-readable problem descriptions; empty when the
        sandbox matches the configuration.
    """
    problems: list[str] = []

    # Docker data disk: compare presence and size. A smaller persisted
    # disk is a drift; a larger one is fine (the user raised it via
    # `msb modify`-style growth or manually). Named volume sizes are not
    # in the inspect output; they are checked at creation instead.
    requested_docker_disk = config.sandbox.docker_disk
    expected_volume = (
        docker_volume_name_for_sandbox(name)
        if config.sandbox.docker_disk_persist
        else None
    )
    if expected_volume is not None:
        if guest.docker_volume_name == expected_volume:
            pass
        elif guest.docker_volume_name is not None:
            problems.append(
                f"sandbox uses docker volume {guest.docker_volume_name}, but the "
                f"config expects {expected_volume}"
            )
        elif guest.docker_disk_size_mib is not None:
            problems.append(
                "docker_disk_persist is set, but the sandbox keeps docker data "
                "on a private disk that is deleted with the sandbox"
            )
        elif guest.mounts_seen:
            problems.append(
                f"persistent docker volume {expected_volume} is not mounted "
                "in the sandbox"
            )
    elif guest.docker_volume_name is not None:
        problems.append(
            f"sandbox uses persistent docker volume {guest.docker_volume_name}, "
            "but msb.sandbox.docker_disk_persist is not set"
        )
    elif requested_docker_disk is not None:
        if guest.docker_disk_size_mib is None:
            if guest.mounts_seen:
                problems.append(
                    f"docker_disk={requested_docker_disk} is not present in the sandbox"
                )
        else:
            wanted = parse_size_mib(requested_docker_disk)
            if wanted is not None and guest.docker_disk_size_mib < wanted:
                problems.append(
                    f"docker disk is {guest.docker_disk_size_mib} MiB, smaller than "
                    f"the configured {requested_docker_disk}"
                )
    elif guest.docker_disk_size_mib is not None:
        problems.append(
            "sandbox has a docker data disk but the config does not set "
            "msb.sandbox.docker_disk"
        )

    # Root disk: compare kind always, size only when both are known. With
    # no root_disk configured, the expected kind is msb's managed default.
    requested_kind, requested_size_mib = (
        parse_root_disk_spec(config.sandbox.root_disk)
        if config.sandbox.root_disk is not None
        else ("managed", None)
    )
    if (
        requested_kind is not None
        and guest.root_disk_kind is not None
        and guest.root_disk_kind != requested_kind
    ):
        problems.append(
            f"root disk kind is {guest.root_disk_kind}, but the config asks "
            f"for {requested_kind}"
        )
    elif (
        guest.root_disk_kind == requested_kind
        and requested_size_mib is not None
        and guest.root_disk_size_mib is not None
        and guest.root_disk_size_mib < requested_size_mib
    ):
        problems.append(
            f"root disk is {guest.root_disk_size_mib} MiB, smaller than the "
            f"configured {requested_size_mib} MiB"
        )
    return problems


def data_store_drift_problems(
    config: AgentCircusConfig, name: str, mounted: dict[str, str]
) -> list[str]:
    """Compare configured data stores with a sandbox's named volume mounts.

    :param config: Resolved agent-circus configuration, with harness stores
        merged into it.
    :param name: Sandbox name (for the expected data store volume names).
    :param mounted: Guest path to volume name mapping from
        :func:`agent_circus.sandbox.parse_inspect_named_volumes`.
    :returns: Human-readable problem descriptions; empty when the sandbox
        matches the configuration.
    """
    problems: list[str] = []
    configured = {
        data_volume_name(name, store.name): store for store in config.data_stores
    }
    for store in config.data_stores:
        volume = data_volume_name(name, store.name)
        if mounted.get(store.mount_path) != volume:
            problems.append(
                f"data store {store.name} is not mounted at {store.mount_path}"
            )
    prefix = f"{name}{DATA_VOLUME_INFIX}"
    reported: set[str] = set()
    for volume in mounted.values():
        if (
            volume.startswith(prefix)
            and volume not in configured
            and volume not in reported
        ):
            reported.add(volume)
            problems.append(
                f"the sandbox still mounts the data store volume {volume}, "
                "which is not configured"
            )
    return problems


def worktree_mirror_mount_missing(
    config: AgentCircusConfig, workspace: Path, binds: list[tuple[str, str]]
) -> bool:
    """Tell whether the sandbox lacks the git worktree mirror mount.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory whose host path is mirrored.
    :param binds: Bind mounts parsed from ``msb inspect``.
    :returns: ``True`` when the mirror is configured but not mounted.
    """
    if not config.git_worktree_mirror:
        return False
    host_path = str(workspace)
    return (host_path, host_path) not in binds


def shadow_mask_problems(
    config: AgentCircusConfig,
    workspace: Path,
    masks: list[tuple[str, str]],
    mounts: list[tuple[str, str, bool]],
) -> tuple[list[str], list[str]]:
    """Compare the requested shadow masks with a sandbox's mounts.

    A mask is a read-only bind mount of the shared empty source file
    (the host side of every mask, see
    :func:`agent_circus.config.shadow_source_file`) at one guest target.
    A mount of the source file that is writable does not count as a
    mask: it would let the guest fill the file behind every mask.

    The sandbox's own directory mounts also count: an older sandbox can
    still carry a share (a git worktree mirror, a custom mount) that
    the current configuration dropped, and that share would expose a
    masked file at an unmasked guest path. Every sandbox directory
    mount that contains the masked host file therefore adds an implied
    target that must be covered too.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path); host
        anchor for the sandbox-implied targets.
    :param masks: ``(source file, guest target)`` pairs the current
        configuration requests (see
        :func:`agent_circus.config.resolve_shadow_masks`); empty when
        the configuration has no shadow entries.
    :param mounts: ``(host, guest, readonly)`` triples of the sandbox's
        bind mounts, parsed from the inspect document that matches the
        sandbox state (see
        :func:`agent_circus.sandbox.parse_inspect_mask_mounts`).
    :returns: Tuple of ``(missing, stale)`` guest target lists. *missing*
        holds requested targets with no matching read-only mount;
        *stale* holds mounts of the source file whose target the
        configuration no longer requests. Guest paths are compared
        without mount options.
    :raises ConfigurationError: If a sandbox directory mount would
        expose the source file itself, or a sandbox mount binds a
        masked file directly.
    """
    source = str(shadow_source_file())
    targets: dict[str, str] = {target: src for src, target in masks}
    if config.shadow:
        dir_mounts = [(host, guest) for host, guest, _ro in mounts if host != source]
        for host_dir, _guest_dir in dir_mounts:
            if share_exposes_file(host_dir, source) or os.path.realpath(
                host_dir
            ) == os.path.realpath(source):
                raise ConfigurationError(
                    f"Sandbox mounts expose the shadow source file "
                    f"{source!r} through the share {host_dir!r}. Remove that "
                    "mount from the configuration and re-create the sandbox."
                )
        for rel in config.shadow:
            # masks were resolved upstream, so the file exists below the
            # workspace. Reuses the creation-time mapping, so a direct
            # file bind raises and a symlinked share root maps to the
            # alias target the guest actually sees.
            host_file = workspace / rel
            for target in mask_guest_targets(host_file, dir_mounts):
                targets.setdefault(target, source)
    mounted = {
        (host, guest.split(":", 1)[0])
        for host, guest, readonly in mounts
        if host == source and readonly
    }
    missing = sorted(
        target for target, src in targets.items() if (src, target) not in mounted
    )
    wanted_targets = set(targets)
    stale = sorted(
        guest.split(":", 1)[0]
        for host, guest, _readonly in mounts
        if host == source and guest.split(":", 1)[0] not in wanted_targets
    )
    return missing, stale


def host_cas_drift(config: AgentCircusConfig, answer: str) -> bool:
    """Compare ``trust_host_cas`` with the guest bundle probe answer.

    :param config: Resolved agent-circus configuration.
    :param answer: ``"present"`` or ``"absent"``, as printed by the
        host CA probe in the guest.
    :returns: ``True`` when the sandbox was created with the opposite
        setting.
    """
    return (answer == "present") != config.network.trust_host_cas


def missing_agent_config_mounts(
    binds: list[tuple[str, str]], harnesses: SelectedHarnesses
) -> list[str]:
    """Return the guest paths of agent config mounts missing in a sandbox.

    :param binds: Bind mounts parsed from ``msb inspect``.
    :param harnesses: The selected harnesses.
    :returns: Missing guest paths, in harness name order.
    """
    expected = resolve_agent_config_mounts(harnesses, warn_missing=False)
    return [guest for host, guest in expected if (host, guest) not in binds]


def missing_agent_skill_mounts(
    config: AgentCircusConfig,
    binds: list[tuple[str, str]],
    harnesses: SelectedHarnesses,
) -> list[str]:
    """Return the guest paths of skill mounts missing in a sandbox.

    The ``:ro`` option is stripped before comparing, because ``msb
    inspect`` may report the read-only flag separately from the guest
    path.

    :param config: Resolved agent-circus configuration.
    :param binds: Bind mounts parsed from ``msb inspect``.
    :param harnesses: The selected harnesses.
    :returns: Missing guest paths, in harness name order.
    """
    expected = resolve_agent_skill_mounts(harnesses) + resolve_system_skill_mounts(
        config, create=False
    )
    mounted = {(host, guest.split(":", 1)[0]) for host, guest in binds}
    wanted = [(host, guest.split(":", 1)[0]) for host, guest in expected]
    return [guest for host, guest in wanted if (host, guest) not in mounted]
