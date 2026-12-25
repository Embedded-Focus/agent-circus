"""Configuration loading and validation for agent-circus.

agent-circus reads the project ``.agent-circus/config.toml`` file, plus a
user-global config. The ``[msb]`` table holds the settings that map
directly to the msb binary: ``msb.binary``, ``[msb.sandbox]``,
``[msb.network]``, and ``[msb.mounts]``. All other agent-circus settings
live in top-level tables (``[project]``, ``[image]``, ``[agent]``,
``[tracing]``, ``[skills]``, ``[[daemons]``, ``[hooks]``, ``[env]``).
Unknown or misplaced config keys stop the command with a
:class:`ConfigurationError`.
"""

from __future__ import annotations

import logging
import os
import posixpath
import re
import stat
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from .exceptions import ConfigurationError, OciError
from .oci.reference import parse_reference
from .system_skills import agent_circus_state_dir, expand_store_path

logger = logging.getLogger(__name__)

#: Keys already reported by :func:`warn_unsupported_keys` in this process.
_WARNED_KEYS: set[str] = set()

#: Whether the 1.x deploy-mode warning was already shown in this process.
_DEPLOY_MODE_WARNED = False

CONFIG_DIR_NAME = ".agent-circus"
CONFIG_FILE_NAME = "config.toml"

USER_CONFIG_DIR_ENV_VAR = "XDG_CONFIG_HOME"

#: Base URL of the user documentation pages. Messages link here instead of
#: to a local file, because a ``uvx`` user has no checkout of the repository.
DOCS_URL = "https://github.com/Embedded-Focus/agent-circus/blob/main/docs"

#: Top-level config keys interpreted by agent-circus. Any other key
#: raises, except for the 1.x keys in :data:`LEGACY_TOP_LEVEL_KEYS`,
#: which warn.
SUPPORTED_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "shadow",
        "msb",
        "project",
        "logging",
        "env",
        "env_passthrough",
        "additional_dirs",
        "port_forwards",
        "git",
        "ssh",
        "hosts",
        "image",
        "agent",
        "tracing",
        "skills",
        "daemons",
        "data_stores",
        "hooks",
        "uv",
        "harnesses",
    }
)

#: Keys allowed under ``[msb]``: settings that map directly to the msb
#: binary.
MSB_TABLE_KEYS: frozenset[str] = frozenset({"binary", "sandbox", "network", "mounts"})

#: Top-level keys from agent-circus 1.x that 2.x does not support.
#: These get a migration warning instead of an error.
LEGACY_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "mcp_servers",
        "ca_certs",
        "runtime",
        "llama_cpp",
        "claude_mem",
        "host_credentials",
    }
)

#: agent-circus settings that used to live under ``[msb]`` and the
#: top-level table they moved to.
MSB_MOVED_KEYS: dict[str, str] = {
    "image": "[image]",
    "agent": "[agent]",
    "tracing": "[tracing]",
    "skills": "[skills]",
    "daemons": "[[daemons]]",
    "hooks": "[hooks]",
    "env": "[env]",
}

#: Default reference of the base image that harness layers are installed
#: on and added to.
DEFAULT_BASE_IMAGE = "ghcr.io/embedded-focus/agent-circus-base:1"

#: Valid values of ``[image] pull``: when agent-circus checks the
#: registry for a new base image.
PULL_POLICIES = ("missing", "always", "never")
#: Default of ``[image] pull``: pull only when no usable base is stored.
DEFAULT_PULL_POLICY = "missing"
DEFAULT_MEMORY = "4G"
DEFAULT_INIT = "auto"
"""Default ``--init`` value: msb detects s6-overlay's ``/init``."""

INIT_NONE = "none"
"""``[msb.sandbox] init`` value that sends no ``--init`` flag."""

DEFAULT_STOP_TIMEOUT = 45
"""Seconds agent-circus waits for an s6 shutdown before forcing a stop."""

DEFAULT_DOCKER_STOP_TIMEOUT = 20
"""Seconds dockerd may take to stop containers at shutdown."""

DEFAULT_NETWORK_MODE = "public,private"
DEFAULT_AGENT_COMMAND: tuple[str, ...] = ("pi",)

#: Internal prefix of every agent-circus sandbox name. The prefix is
#: reserved for agent-circus: project names must not start with it, so
#: ``agents-<project name>`` stays unambiguous in both directions (see
#: :func:`project_name_from_sandbox_name`).
DEFAULT_SANDBOX_NAME_PREFIX = "agents"

#: Largest accepted project name. The derived sandbox name
#: ``agents-<project>`` is used as a URL subdomain, so the pair must fit
#: one DNS label of 63 characters.
MAX_PROJECT_NAME_LENGTH = 63 - len(DEFAULT_SANDBOX_NAME_PREFIX) - 1

#: Canonical project-name grammar: lowercase letters, digits, and
#: hyphens, starting and ending with a letter or digit, no reserved
#: ``agents-`` prefix. Explicit ``[project] name`` values must already
#: match; only the default name is sanitized (see
#: :func:`sanitize_project_name`).
PROJECT_NAME_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0," + str(MAX_PROJECT_NAME_LENGTH - 2) + r"}[a-z0-9])?$"
)

#: Sandbox-name prefix that project names may not start with, with the
#: trailing hyphen that separates it from the project name.
_RESERVED_PROJECT_PREFIX = f"{DEFAULT_SANDBOX_NAME_PREFIX}-"
DEFAULT_WORKDIR = "/workspace"
#: Default host bind address for published ports (msb's own default too).
DEFAULT_PORT_HOST = "127.0.0.1"
DEFAULT_MOUNTS: dict[str, str] = {".": "/workspace"}
ADDITIONAL_DIRS_GUEST_BASE = "/workspaces"

#: Default of ``[git] worktree_mirror`` when the key is not set.
DEFAULT_WORKTREE_MIRROR = True

#: Suffix of the persistent docker volume name (see
#: :func:`docker_volume_name_for_sandbox`).
DOCKER_VOLUME_SUFFIX = "-docker"

#: Infix of a data store volume name (see :func:`data_volume_name`).
DATA_VOLUME_INFIX = ".data."

#: vsock port the host SSH agent is exposed on (guest connects to CID 2).
SSH_AGENT_VSOCK_PORT = 22022
#: Guest path of the bridged SSH agent socket.
SSH_AGENT_GUEST_SOCKET = "/run/ssh-agent.sock"
#: Sandbox env var telling the image's s6 services to start the bridge.
#: Not prefixed with ``MSB_``: msb reserves that prefix for its own env
#: vars and rejects ``--env`` values using it.
SSH_AGENT_PORT_ENV_VAR = "CIRCUS_SSH_AGENT_VSOCK_PORT"
#: Guest directory for copied SSH config files (the guest runs as root).
SSH_GUEST_DIR = "/root/.ssh"

#: Guest home directory. The guest runs as root, but msb does not
#: guarantee ``HOME`` in the VM boot environment that s6 services (and
#: thus daemons) inherit. Daemons get this as a default ``HOME`` so
#: harnesses resolve their config below ``$HOME`` like in an interactive
#: ``agent-circus exec`` shell.
GUEST_HOME = "/root"

#: Sandbox env var read by the image's dockerd service (seconds at
#: shutdown). Not prefixed with ``MSB_``: msb reserves that prefix.
DOCKERD_SHUTDOWN_TIMEOUT_ENV_VAR = "CIRCUS_DOCKERD_SHUTDOWN_TIMEOUT"

#: Default guest venv path injected as ``UV_PROJECT_ENVIRONMENT`` (see
#: ``[uv] project_environment``). The venv lives on the guest root
#: filesystem, which can execute native binaries; a venv on the virtiofs
#: workspace share cannot (microsandbox denies it, os error 13). All uv
#: projects in the sandbox share this one environment: uv overwrites it
#: on every sync (uv docs recommend a fixed absolute path for a single
#: project in CI or Docker images).
UV_PROJECT_ENVIRONMENT_DEFAULT = f"{GUEST_HOME}/venvs/workspace"

#: Host file that ``[hosts]`` entries are read from.
DEFAULT_HOSTS_FILE = "/etc/hosts"

#: Guest TCP port of the circus-router s6 service (one per sandbox).
ROUTER_GUEST_PORT = 7780
#: Default host port of ``agent-circus proxy``.
DEFAULT_PROXY_PORT = 7700
#: Host environment variable that overrides the proxy port.
PROXY_PORT_ENV_VAR = "AGENT_CIRCUS_PROXY_PORT"
#: Domain suffix of proxy URLs (browsers resolve *.localhost to loopback).
PROXY_DOMAIN = "localhost"

#: Host header value of the guest router's own status endpoint. The
#: underscore keeps it out of the daemon name grammar.
ROUTER_STATUS_HOST = "_circus"
#: Path of the guest router's status endpoint.
ROUTER_STATUS_PATH = "/status"
#: Version of the router status JSON. Bump on incompatible changes.
ROUTER_STATUS_API = 1

#: Host path (in private agent-circus state, outside every guest share)
#: of the empty file mounted read-only over each shadowed guest path. One
#: file serves every project: it stays empty, and guests see it read-only.
SHADOW_SOURCE_DIR_NAME = "shadow-masks"
SHADOW_SOURCE_FILE_NAME = "empty"


#: Error for each 2.x ``[image]`` key that agent-circus 3.0 removed.
#: The keys stay known only so the error can name the 3.0 replacement
#: instead of "unknown key"; a set key always fails, whatever its value.
_REMOVED_IMAGE_KEY_ERRORS: dict[str, str] = {
    "tag": (
        "image.tag was removed in agent-circus 3.0: up now pulls a base "
        "image and adds the harnesses itself. Remove the key. See "
        "MIGRATING.md."
    ),
    "dockerfile": (
        "image.dockerfile was removed in agent-circus 3.0: agent-circus no "
        "longer builds images. For extra system packages, use a provision "
        "hook, a harness definition, or your own base image in image.base. "
        "See MIGRATING.md."
    ),
    "platform": (
        "image.platform was removed in agent-circus 3.0: the platform now "
        "comes from the host CPU. Remove the key. See MIGRATING.md."
    ),
}


@dataclass(frozen=True)
class ImageConfig:
    """Image settings (``[image]``).

    :ivar base: Reference of the base image that harness layers are
        installed on and added to.
    :ivar pull: Pull policy of the base image: missing, always, or
        never; up and build can override it with --pull.
    """

    base: str = DEFAULT_BASE_IMAGE
    pull: str = DEFAULT_PULL_POLICY


@dataclass(frozen=True)
class SandboxConfig:
    """Sandbox resource settings (``[msb.sandbox]``).

    The sandbox name itself is derived from the workspace directory, not
    configured: ``agents-<sanitized project name>``.

    :ivar memory: Memory limit string passed to ``msb`` verbatim.
    :ivar cpus: Optional CPU count.
    :ivar root_disk: Optional ``--root-disk`` spec (e.g. ``"flat:32G"``);
        ``None`` keeps msb's managed default root.
    :ivar docker_disk: Optional size of a dedicated ext4 disk mounted at
        ``/var/lib/docker`` (the docker opt-in); ``None`` disables docker.
    :ivar docker_disk_persist: Keep the docker data disk in a named msb
        volume that survives sandbox removal; requires ``docker_disk``.
    :ivar init: Value for ``--init`` at sandbox creation (``"auto"``,
        ``"none"`` sends no flag, or an absolute path to another init);
        applies at creation only.
    :ivar stop_timeout: Host-side seconds agent-circus waits for an s6
        shutdown before forcing the stop.
    :ivar docker_stop_timeout: Seconds dockerd may take to stop
        containers at shutdown; sent as sandbox env at creation.
    """

    memory: str = DEFAULT_MEMORY
    cpus: int | None = None
    root_disk: str | None = None
    docker_disk: str | None = None
    docker_disk_persist: bool = False
    init: str = DEFAULT_INIT
    stop_timeout: int = DEFAULT_STOP_TIMEOUT
    docker_stop_timeout: int = DEFAULT_DOCKER_STOP_TIMEOUT


def docker_enabled(config: AgentCircusConfig) -> bool:
    """Return whether the sandbox provides a usable docker storage backend.

    Docker 29 needs a real filesystem under ``/var/lib/docker``, which
    only a dedicated docker disk provides. A flat root disk is not
    possible any more: msb cannot boot loaded images with one.

    :param config: Resolved agent-circus configuration.
    :returns: ``True`` when dockerd can create containers in the sandbox.
    """
    return config.sandbox.docker_disk is not None


@dataclass(frozen=True)
class ProjectConfig:
    """Public project identity settings (``[project]``).

    :ivar name: Explicit canonical project name, or ``None`` to derive
        the name from the workspace directory name (see
        :func:`resolve_project_name`). Unlike the derived default, an
        explicit name is used verbatim and must already be canonical;
        parsing rejects invalid values instead of sanitizing them.
    """

    name: str | None = None


@dataclass(frozen=True)
class NetworkConfig:
    """Network profile settings (``[msb.network]``).

    :ivar mode: Network profile passed as ``--net``.
    :ivar trust_host_cas: Ship the host's trusted CAs into the guest
        (``--trust-host-cas``); applied at sandbox creation only.
    """

    mode: str = DEFAULT_NETWORK_MODE
    trust_host_cas: bool = False


@dataclass(frozen=True)
class SkillsConfig:
    """System skill store settings (``[skills]``).

    :ivar store: Host path of the system skill store, or ``None`` for
        the default location (see :func:`agent_circus.system_skills.system_skills_store`);
        ``~`` is allowed and expanded there.
    """

    store: str | None = None


@dataclass(frozen=True)
class AgentConfig:
    """Default exec target (``[agent]``).

    :ivar workdir: Explicit guest working directory, or None when unset
        (see resolve_agent_workdir).
    """

    command: tuple[str, ...] = DEFAULT_AGENT_COMMAND
    workdir: str | None = None


@dataclass(frozen=True)
class TracingConfig:
    """Trace settings for agent executions (``[tracing]``).

    :ivar enabled: Enable tracing for every ``exec`` command.
    :ivar directory: Host trace root. Relative paths use the workspace as base.
    :ivar sample_interval: Interval in seconds for resource samples.
    :ivar repetition_threshold: Number of equal bytes that creates an event.
    :ivar capture_payloads: Save raw ACP streams when ``True``.
    :ivar max_payload_bytes: Maximum bytes saved for each raw ACP stream.
    """

    enabled: bool = False
    directory: str = ".agent-circus/traces"
    sample_interval: float = 1.0
    repetition_threshold: int = 64
    capture_payloads: bool = False
    max_payload_bytes: int = 100 * 1024 * 1024


@dataclass(frozen=True)
class PortForward:
    """An entry of the ``[[port_forwards]]`` array.

    Publishes a guest port on the host. The field names follow
    agent-circus (``container_port``) so the same table works in both
    tools; ``guest_port`` is accepted as an msb-native alias. The
    ``service`` field of agent-circus entries is accepted but ignored:
    agent-circus runs one sandbox per workspace, so there is nothing to
    select a service from.

    :ivar guest_port: Port inside the sandbox.
    :ivar host_port: Port on the host; defaults to ``guest_port``.
    :ivar host: Host bind address; defaults to ``127.0.0.1`` (msb's own
        default, keeping published ports off the network by default).
    :ivar protocol: ``"tcp"`` or ``"udp"``.
    """

    guest_port: int
    host_port: int
    host: str = DEFAULT_PORT_HOST
    protocol: str = "tcp"


#: Allowed daemon names: lowercase letters, digits and "-", starting with
#: a letter or digit, at most 40 characters. The name is used in guest
#: paths, so it must stay filesystem- and shell-safe.
DAEMON_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

#: Mount paths that are refused as exact paths. Their subfolders can be
#: data stores.
_DATA_STORE_RESERVED_EXACT: frozenset[str] = frozenset(
    {
        "/bin",
        "/boot",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/opt",
        "/root",
        "/sbin",
        "/srv",
        "/tmp",
        "/var",
        "/var/lib",
        "/var/log",
    }
)

#: Reserved mount paths that are rejected together with every path below
#: them.
_DATA_STORE_RESERVED_TREES: tuple[str, ...] = (
    "/dev",
    "/proc",
    "/run",
    "/sys",
    "/usr",
    "/opt/harnesses",
    "/workspace",
    "/workspaces",
    "/var/lib/docker",
    "/var/lib/agent-circus",
)

#: Characters that a data store mount path can contain. msb builds the
#: disk id from the path and accepts only this portable subset.
_DATA_STORE_MOUNT_PATH_PATTERN = re.compile(r"^[A-Za-z0-9/_-]+$")

#: Valid environment variable names (POSIX shell identifiers).
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Built-in harnesses selected when ``[harnesses] enabled`` is not set.
DEFAULT_HARNESSES: tuple[str, ...] = (
    "claude-code",
    "codex",
    "mistral-vibe",
    "opencode",
    "pi",
)

#: Harness names: lower case, digits, and "-", at most 40 characters.
HARNESS_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")

#: Keys of ``[harnesses]`` that are not harness names.
RESERVED_HARNESS_NAMES: frozenset[str] = frozenset({"enabled", "installer"})

#: Keys of a ``[versions]`` table.
VERSION_KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")

#: Version values: "2.1.337", "1.0.0-rc.1", "latest", ...
VERSION_VALUE_PATTERN = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")

#: Harness setting names: lower case, digits, and "_", at most 40
#: characters, starting with a letter so each name gives a valid
#: environment variable suffix.
HARNESS_SETTING_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,39}")

DEFAULT_INSTALLER_MEMORY = "4G"
DEFAULT_INSTALLER_CPUS = 2
#: A plain size keeps the managed root disk and only makes it bigger.
#: A ``flat:`` spec cannot boot images loaded with ``msb load`` (msb
#: then wants a pre-materialized rootfs artifact that only ``msb pull``
#: produces), and the installer does not run docker.
DEFAULT_INSTALLER_ROOT_DISK = "16G"


@dataclass(frozen=True)
class DataStoreConfig:
    """A named disk volume mounted in the sandbox (``[[data_stores]]``).

    :ivar name: Unique store name (see :data:`DAEMON_NAME_PATTERN`).
    :ivar mount_path: Absolute normalized guest path of the store.
    :ivar size: Size string such as ``"10G"``; must be at least 1G.
    """

    name: str
    mount_path: str
    size: str


@dataclass(frozen=True)
class DaemonConfig:
    """A long-running process supervised in the sandbox (``[[daemons]]``).

    :ivar name: Unique daemon name (see :data:`DAEMON_NAME_PATTERN`).
    :ivar command: Command and arguments, run without a shell.
    :ivar autostart: Start the daemon on every sandbox boot.
    :ivar port: Optional guest TCP port the daemon listens on; used to
        wait for readiness and to show a URL. It does not forward a port.
    :ivar expose: Route the daemon's port through the central proxy (only
        effective with a port).
    :ivar workdir: Optional guest working directory.
    :ivar env: Extra environment variables for the daemon.
    :ivar env_passthrough: Host environment variables passed to the
        daemon (same matching rules as the top-level ``env_passthrough``).
    """

    name: str
    command: tuple[str, ...]
    autostart: bool = True
    port: int | None = None
    expose: bool = True
    workdir: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    env_passthrough: tuple[str, ...] = ()


#: Hook names in run order.
HOOK_NAMES: tuple[str, ...] = ("provision", "startup")

#: Largest accepted hook script in bytes (UTF-8). The script travels as one
#: ``msb exec`` argument, and Linux limits one argument to 128 KiB.
MAX_HOOK_SCRIPT_BYTES = 64 * 1024

#: Default of ``required`` per hook name.
HOOK_REQUIRED_DEFAULTS: dict[str, bool] = {"provision": True, "startup": False}


@dataclass(frozen=True)
class HookConfig:
    """A project hook (``[hooks]`` ``provision`` or ``startup``).

    :ivar name: ``provision`` or ``startup``.
    :ivar script: Inline script, or ``None`` when *file* is set.
    :ivar file: Host path of the script file, or ``None`` when *script* is set.
        Relative paths are resolved against the workspace root.
    :ivar required: Fail the command when the hook fails.
    :ivar timeout: Guest timeout in seconds, or ``None`` for no timeout.
    :ivar workdir: Guest working directory, or ``None`` for the agent workdir.
    :ivar env: Extra environment variables for the hook.
    :ivar env_passthrough: Extra host variables for the hook (same matching
        rules as the top-level ``env_passthrough``).
    """

    name: str
    script: str | None = None
    file: str | None = None
    required: bool = False
    timeout: int | None = None
    workdir: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    env_passthrough: tuple[str, ...] = ()


@dataclass(frozen=True)
class HooksConfig:
    """Project hooks (``[hooks]``).

    :ivar provision: Hook run once per sandbox and when its script changes.
    :ivar startup: Hook run once per guest boot.
    """

    provision: HookConfig | None = None
    startup: HookConfig | None = None


@dataclass(frozen=True)
class AdditionalDir:
    """An entry of the ``[[additional_dirs]]`` array.

    Mirrors the agent-circus semantics: an extra host directory mounted
    into the guest under ``/workspaces/<name>``.

    :ivar path: Absolute path on the host.
    :ivar name: Guest mount name (``/workspaces/<name>``).
    :ivar readonly: Mount read-only when ``True``.
    """

    path: str
    name: str
    readonly: bool = False


@dataclass(frozen=True)
class SshConfig:
    """SSH agent forwarding settings (``[ssh]``, agent-circus compatible).

    :ivar config_path: Absolute host path of an SSH config file copied
        to ``/root/.ssh/config``, or ``None``.
    :ivar known_hosts_path: Absolute host path of a known_hosts file
        copied to ``/root/.ssh/known_hosts``, or ``None``.
    """

    config_path: str | None = None
    known_hosts_path: str | None = None


@dataclass(frozen=True)
class GitConfig:
    """Git settings (``[git]``, agent-circus compatible).

    :ivar worktree_mirror: Mount the workspace a second time at its
        host absolute path. Defaults to ``True`` when the key is not set.
    :ivar worktree_mirror_explicit: Whether the configuration sets
        ``worktree_mirror``.
    :ivar config_path: Explicit absolute host path of the gitconfig to
        forward, or ``None`` to search the default locations.
    :ivar signing_key_path: Absolute host path of an SSH public key used
        for commit signing, or ``None``.
    """

    worktree_mirror: bool = DEFAULT_WORKTREE_MIRROR
    worktree_mirror_explicit: bool = False
    config_path: str | None = None
    signing_key_path: str | None = None


@dataclass(frozen=True)
class HostsConfig:
    """Host entry forwarding settings (``[hosts]``, agent-circus compatible).

    Selected lines of the host's hosts file are written into the guest's
    ``/etc/hosts`` after every boot, start, and reuse, so matching names
    resolve inside the sandbox without a DNS change.

    :ivar patterns: fnmatch globs or ``re:``-prefixed regexes matched
        case-insensitively against host names. When any name of a hosts
        line matches, all names of that line are forwarded.
    :ivar file: Host path of the hosts file to read.
    """

    patterns: tuple[str, ...] = ()
    file: str = DEFAULT_HOSTS_FILE


@dataclass(frozen=True)
class UVConfig:
    """uv project environment settings (``[uv]``).

    :ivar project_environment: When true (the default), agent-circus sets
        ``UV_PROJECT_ENVIRONMENT`` to :data:`UV_PROJECT_ENVIRONMENT_DEFAULT`
        in the sandbox, so uv project venvs live on the guest root
        filesystem instead of the workspace share. Set it to ``false`` to
        opt out and manage ``UV_PROJECT_ENVIRONMENT`` (or per-project
        ``.venv`` directories) yourself.
    """

    project_environment: bool = True


@dataclass(frozen=True)
class HarnessInstallerConfig:
    """Settings of the harness installer sandbox (``[harnesses.installer]``).

    Nothing uses them before Phase 4.

    :ivar memory: Memory of the installer sandbox, for example ``"4G"``.
    :ivar cpus: Number of CPUs of the installer sandbox.
    :ivar root_disk: Root disk of the installer sandbox, for example
        ``"16G"``.
    """

    memory: str = DEFAULT_INSTALLER_MEMORY
    cpus: int = DEFAULT_INSTALLER_CPUS
    root_disk: str = DEFAULT_INSTALLER_ROOT_DISK


@dataclass(frozen=True)
class HarnessesConfig:
    """Harness selection and version pins (``[harnesses]``).

    :ivar enabled: Harness names to install, in the order given; the
        selection sorts them later. An empty tuple selects no harness.
    :ivar pins: Harness name -> version key -> version that replaces the
        matching default of the definition's ``[versions]`` table. Pins
        are checked against the definitions later, in
        :func:`agent_circus.harness.select_harnesses`.
    :ivar settings: Harness name -> setting name -> value from
        ``[harnesses.<name>.settings]``. Settings are checked against the
        definitions later, in :func:`agent_circus.harness.select_harnesses`.
    :ivar installer: Settings of the installer sandbox.
    """

    enabled: tuple[str, ...] = DEFAULT_HARNESSES
    pins: dict[str, dict[str, str]] = field(default_factory=dict)
    settings: dict[str, dict[str, str]] = field(default_factory=dict)
    installer: HarnessInstallerConfig = field(default_factory=HarnessInstallerConfig)


@dataclass(frozen=True)
class AgentCircusConfig:
    """Resolved agent-circus configuration.

    :ivar binary: Optional explicit path to the ``msb`` binary.
    :ivar project: Public project identity settings (``[project]``).
    :ivar image: Image build/import settings.
    :ivar sandbox: Sandbox resource settings.
    :ivar network: Network profile settings.
    :ivar skills: System skill store settings.
    :ivar agent: Default exec target.
    :ivar tracing: Trace settings for agent executions.
    :ivar mounts: Host path -> guest path mapping (options may be appended
        to the guest path, e.g. ``"/workspace:ro"``). Defaults to mounting
        the workspace at ``/workspace`` per the documented workflow.
    :ivar additional_dirs: Extra host directories mounted under
        ``/workspaces/<name>`` (agent-circus compatible).
    :ivar port_forwards: Guest ports published on the host
        (``[[port_forwards]]``, agent-circus compatible).
    :ivar daemons: Long-running processes supervised in the sandbox
        (``[[daemons]]``).
    :ivar data_stores: Named disk volumes mounted in the sandbox
        (``[[data_stores]]``).
    :ivar hooks: Project hooks (``[hooks]``).
    :ivar env: Non-secret variables from ``[env]``; set at
        sandbox creation and passed with every exec, hook and daemon.
    :ivar env_passthrough: Host environment variables to pass into the
        sandbox. Literal names are required to exist on the host; entries
        are otherwise treated as glob or ``re:``-prefixed regex patterns
        (like agent-circus's ``filter_env``).
    :ivar git_worktree_mirror: Mount the workspace a second time at its
        exact host absolute path (``[git] worktree_mirror``) so Git's
        recorded paths stay valid across the sandbox boundary. The
        dataclass default is ``False``; :func:`parse_config` applies the
        documented default of ``true`` when parsed from a configuration.
    :ivar git_worktree_mirror_explicit: Whether ``[git] worktree_mirror``
        is set in the configuration.
    :ivar git: Git settings; ``None`` when the ``[git]`` table is absent.
    :ivar uv: uv project environment settings (``[uv]``).
    :ivar harnesses: Harness selection and version pins (``[harnesses]``).
    :ivar shadow: Workspace-relative paths hidden from agents in the
        sandbox (top-level ``shadow`` list). Each path must resolve to an
        existing regular file below a mounted share; the guest reads an
        empty file at the same path instead. Empty by default.
    :ivar ssh: SSH agent forwarding settings; ``None`` disables forwarding.
    :ivar hosts: Host entry forwarding; ``None`` disables it.
    :ivar logging_level: Log level for agent-circus's own logging.
    :ivar logging_file: Optional log file path.
    """

    binary: str | None = None
    project: ProjectConfig = field(default_factory=ProjectConfig)
    image: ImageConfig = field(default_factory=ImageConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    tracing: TracingConfig = field(default_factory=TracingConfig)
    mounts: dict[str, str] = field(default_factory=dict)
    additional_dirs: tuple[AdditionalDir, ...] = ()
    port_forwards: tuple[PortForward, ...] = ()
    daemons: tuple[DaemonConfig, ...] = ()
    data_stores: tuple[DataStoreConfig, ...] = ()
    hooks: HooksConfig = field(default_factory=HooksConfig)
    env: dict[str, str] = field(default_factory=dict)
    env_passthrough: tuple[str, ...] = ()
    git_worktree_mirror: bool = False
    git_worktree_mirror_explicit: bool = False
    git: GitConfig | None = None
    uv: UVConfig = field(default_factory=UVConfig)
    harnesses: HarnessesConfig = field(default_factory=HarnessesConfig)
    shadow: tuple[str, ...] = ()
    ssh: SshConfig | None = None
    hosts: HostsConfig | None = None
    logging_level: str = "INFO"
    logging_file: str | None = None


def get_project_config_path(workspace: Path) -> Path:
    """Return the project-local config file path.

    :param workspace: Workspace directory.
    :returns: Path to ``<workspace>/.agent-circus/config.toml``.
    """
    return workspace / CONFIG_DIR_NAME / CONFIG_FILE_NAME


def get_user_config_path(environ: dict[str, str] | None = None) -> Path:
    """Return the user-global config file path.

    Mirrors agent-circus: ``$XDG_CONFIG_HOME/agent-circus/config.toml``,
    defaulting to ``~/.config/agent-circus/config.toml``.

    :param environ: Environment mapping, defaults to :data:`os.environ`.
    :returns: Path to the user-global config file.
    """
    env = os.environ if environ is None else environ
    xdg = Path(env.get(USER_CONFIG_DIR_ENV_VAR, Path.home() / ".config"))
    return xdg / "agent-circus" / CONFIG_FILE_NAME


def _load_toml(path: Path) -> dict[str, Any]:
    """Load a TOML file into a dictionary.

    :param path: File to read.
    :returns: Parsed TOML document.
    :raises ConfigurationError: If the file cannot be read or parsed.
    """
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except OSError as e:
        raise ConfigurationError(f"Cannot read config file {path}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigurationError(f"Invalid TOML in {path}: {e}") from e


def _merge_layers(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Merge two config layers key by key, *override* winning.

    Tables (``dict`` values) merge recursively, so a table in the
    override keeps the untouched keys of the base table. Everything
    else — arrays of tables (``[[daemons]]``, ...), plain lists, scalars
    — is replaced as a whole by the override value. Neither input is
    modified.

    :param base: Lower-precedence layer (the user config).
    :param override: Higher-precedence layer (the project config).
    :returns: New merged dictionary.
    """
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _merge_layers(merged[key], value)
        else:
            merged[key] = value
    return merged


def read_config_layers(
    workspace: Path, environ: dict[str, str] | None = None
) -> dict[str, Any]:
    """Read and merge the config layers (project-local wins).

    Tables merge key by key (the project value wins, other user keys
    stay); arrays of tables, lists, and scalars are replaced as a whole
    by the project value (see :func:`_merge_layers`).

    :param workspace: Workspace directory.
    :param environ: Environment mapping for the XDG lookup.
    :returns: Merged raw configuration dictionary.
    :raises ConfigurationError: If a config file is invalid.
    """
    merged: dict[str, Any] = {}
    for path in (get_user_config_path(environ), get_project_config_path(workspace)):
        if path.is_file():
            merged = _merge_layers(merged, _load_toml(path))
    return merged


def warn_unsupported_keys(config: dict[str, Any]) -> None:
    """Log a warning for every unsupported top-level config key.

    Unsupported keys are usually left over from agent-circus 1.x. Each
    key is reported at most once per process, because the function may
    run more than once per command. The ``ca_certs`` key gets a
    dedicated message that names the 2.x replacement.

    :param config: Merged raw configuration dictionary.
    """
    for key in config:
        if key in _WARNED_KEYS:
            continue
        if key == "ca_certs":
            logger.warning(
                "agent-circus does not support [ca_certs]; ignoring it. Add the "
                "certificates to the host CA store and set "
                "msb.network.trust_host_cas = true instead; see MIGRATING.md."
            )
            _WARNED_KEYS.add(key)
            continue
        if key in LEGACY_TOP_LEVEL_KEYS:
            logger.warning(
                "Config key [%s] is from agent-circus 1.x and has no effect "
                "in 2.x; see MIGRATING.md",
                key,
            )
            _WARNED_KEYS.add(key)


def warn_legacy_deploy_mode(workspace: Path) -> None:
    """Warn once per process about 1.x deploy-mode files.

    agent-circus 1.x deploy mode copied templates into
    ``.agent-circus/``; 2.x ignores them. This check looks at files
    only; it never calls Docker.

    :param workspace: Workspace directory.
    """
    global _DEPLOY_MODE_WARNED
    if _DEPLOY_MODE_WARNED:
        return
    if (workspace / ".agent-circus" / "compose.yaml").is_file():
        logger.warning(
            "This workspace has files from agent-circus 1.x deploy mode "
            "(.agent-circus/compose.yaml); 2.x ignores them. See MIGRATING.md"
        )
        _DEPLOY_MODE_WARNED = True


def validate_project_name(name: str) -> str:
    """Validate a project name against the canonical grammar.

    Used for explicit ``[project] name`` values and for names the CLI
    accepts as public identifiers. Such names are used verbatim, so they
    must already be canonical; they are never sanitized here.

    :param name: Candidate project name.
    :returns: The validated name, unchanged.
    :raises ConfigurationError: If the name is not a non-empty string,
        violates :data:`PROJECT_NAME_PATTERN`, or starts with the
        reserved ``agents-`` prefix.
    """
    if not isinstance(name, str) or not name:
        raise ConfigurationError("A project name must be a non-empty string")
    if name.startswith(_RESERVED_PROJECT_PREFIX):
        raise ConfigurationError(
            f"Project name {name!r} uses the reserved "
            f"{_RESERVED_PROJECT_PREFIX!r} prefix, which agent-circus uses "
            "for internal sandbox names"
        )
    if not PROJECT_NAME_PATTERN.fullmatch(name):
        raise ConfigurationError(
            f"Project name {name!r} is not a canonical project name "
            "(lowercase letters, digits and hyphens, no leading or trailing "
            f"hyphen, at most {MAX_PROJECT_NAME_LENGTH} characters)"
        )
    return name


def resolve_project_name(config: AgentCircusConfig | None, workspace: Path) -> str:
    """Return the public project name for a workspace.

    An explicit ``[project] name`` wins; it is validated again here so
    programmatically built configurations cannot bypass the grammar.
    Without one, the workspace directory name is sanitized into a
    candidate (see :func:`sanitize_project_name`). The sanitized default
    is validated too: a directory whose name cannot become a canonical
    project name fails instead of producing an unclassifiable sandbox.

    :param config: Resolved configuration, or ``None`` to ignore any
        configured name and use the sanitized workspace directory name.
    :param workspace: Workspace directory.
    :returns: The canonical project name.
    :raises ConfigurationError: If no canonical project name can be
        resolved; the message names the ``[project]`` escape hatch.
    """
    explicit = config.project.name if config is not None else None
    if explicit is not None:
        return validate_project_name(explicit)
    candidate = sanitize_project_name(workspace.name)
    if not candidate:
        raise ConfigurationError(
            f"Cannot derive a sandbox name from workspace {str(workspace)!r}: "
            "the directory name is not a valid project name. Set "
            '[project] name = "my-project" in .agent-circus/config.toml.'
        )
    try:
        return validate_project_name(candidate)
    except ConfigurationError as e:
        raise ConfigurationError(
            f"Cannot derive a sandbox name from workspace {str(workspace)!r}: {e} "
            'Set [project] name = "my-project" in .agent-circus/config.toml.'
        ) from e


def sandbox_name_for_project(project_name: str) -> str:
    """Derive the internal sandbox name of a project.

    :param project_name: Canonical project name (see
        :func:`validate_project_name`).
    :returns: ``agents-<project name>``.
    """
    return f"{DEFAULT_SANDBOX_NAME_PREFIX}-{project_name}"


def project_name_from_sandbox_name(sandbox_name: str) -> str | None:
    """Extract the project name from an internal sandbox name.

    The inverse of :func:`sandbox_name_for_project`. Because project
    names may not start with the reserved prefix, the mapping is
    unambiguous in both directions.

    :param sandbox_name: Candidate sandbox name.
    :returns: The canonical project name, or ``None`` when the name is
        outside the ``agents-`` namespace (a plain msb sandbox) or its
        remainder is not a canonical project name (including the bare
        ``agents-`` name).
    """
    if not sandbox_name.startswith(_RESERVED_PROJECT_PREFIX):
        return None
    candidate = sandbox_name[len(_RESERVED_PROJECT_PREFIX) :]
    try:
        return validate_project_name(candidate)
    except ConfigurationError:
        return None


def sanitize_project_name(name: str) -> str:
    """Sanitize a raw directory name into a default project name.

    Lowercases, replaces runs of non-alphanumeric characters with a single
    hyphen, and strips leading/trailing hyphens. This sanitization is for
    the *derived default* only: an explicit ``[project] name`` is not
    sanitized, it must already be canonical (see
    :func:`validate_project_name`). The result is a candidate, not a
    guarantee: :func:`resolve_project_name` validates it.

    :param name: Raw name (usually the workspace directory name).
    :returns: Sanitized name; empty string if nothing remains.
    """
    sanitized = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return sanitized


def resolve_mounts(mounts: dict[str, str], workspace: Path) -> dict[str, str]:
    """Resolve relative host paths in mount specifications.

    A host path of ``.`` is replaced with the absolute workspace path so
    the mount is independent of the CLI's working directory.

    :param mounts: Raw mount mapping from configuration.
    :param workspace: Workspace directory.
    :returns: Mount mapping with resolved host paths.
    """
    resolved: dict[str, str] = {}
    for host, guest in mounts.items():
        resolved[str(workspace) if host == "." else host] = guest
    return resolved


def _parse_additional_dirs(raw: Any) -> tuple[AdditionalDir, ...]:
    """Parse the ``[[additional_dirs]]`` array.

    Mirrors the agent-circus fields: ``path`` (required, absolute),
    ``readonly`` (default ``False``), and ``name`` (default: the basename
    of *path*). Names and paths must be unique across entries. Unknown
    keys raise.

    :param raw: Raw value or ``None``.
    :returns: Tuple of parsed entries.
    :raises ConfigurationError: If the value is malformed or ambiguous.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigurationError(
            "additional_dirs must be an array of tables ([[additional_dirs]])"
        )
    dirs: list[AdditionalDir] = []
    names: set[str] = set()
    paths: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigurationError(f"additional_dirs[{index}] must be a table")
        _reject_unknown_keys(
            entry, f"additional_dirs[{index}]", ("path", "readonly", "name")
        )
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise ConfigurationError(
                f"additional_dirs[{index}].path must be a non-empty string"
            )
        if not os.path.isabs(path):
            raise ConfigurationError(
                f"additional_dirs[{index}].path must be an absolute path"
            )
        readonly = entry.get("readonly", False)
        if not isinstance(readonly, bool):
            raise ConfigurationError(
                f"additional_dirs[{index}].readonly must be a boolean"
            )
        name = entry.get("name", os.path.basename(os.path.normpath(path)))
        if not isinstance(name, str) or not name:
            raise ConfigurationError(
                f"additional_dirs[{index}].name must be a non-empty string"
            )
        if name in names:
            raise ConfigurationError(
                f"additional_dirs[{index}].name {name!r} duplicates an earlier entry"
            )
        if path in paths:
            raise ConfigurationError(
                f"additional_dirs[{index}].path {path!r} duplicates an earlier entry"
            )
        names.add(name)
        paths.add(path)
        dirs.append(AdditionalDir(path=path, name=name, readonly=readonly))
    return tuple(dirs)


def effective_mounts(
    config: AgentCircusConfig, workspace: Path
) -> list[tuple[str, str]]:
    """Combine ``[msb.mounts]``, the git worktree mirror, and
    ``additional_dirs`` into msb volumes.

    Resolves the ``.`` workspace mount to the absolute workspace path,
    optionally adds the git worktree mirror (the workspace mounted a
    second time at its exact host absolute path), and appends every
    additional directory as ``/workspaces/<name>``, read-only when the
    entry says so.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :returns: ``(host path, guest mount specification)`` pairs. A list
        because the same host path may appear at several guest targets.
    :raises ConfigurationError: If a guest target collides with another.
    """
    resolved = resolve_mounts(config.mounts, workspace)
    mounts: list[tuple[str, str]] = list(resolved.items())
    taken = {guest.split(":", 1)[0] for guest in resolved.values()}
    if config.git_worktree_mirror:
        host_path = str(workspace)
        if host_path in taken:
            raise ConfigurationError(
                f"git.worktree_mirror cannot mount the workspace at {host_path!r}: "
                "the path is already used as a mount target"
            )
        mounts.append((host_path, host_path))
        taken.add(host_path)
    for entry in config.additional_dirs:
        guest = f"{ADDITIONAL_DIRS_GUEST_BASE}/{entry.name}"
        if guest in taken:
            raise ConfigurationError(
                f"additional_dirs entry {entry.name!r} conflicts with the "
                f"existing mount target {guest}"
            )
        taken.add(guest)
        mounts.append((entry.path, f"{guest}:ro" if entry.readonly else guest))
    return mounts


def parse_shadow_paths(raw: Any) -> tuple[str, ...]:
    """Parse the top-level ``shadow`` list of workspace-relative paths.

    Entries are literal relative paths below a mounted share (the
    workspace, its git worktree mirror, or an ``additional_dirs``
    directory). The parser accepts only the portable subset and rejects
    everything a sandbox could not mask safely: absolute paths, empty or
    ``.`` entries, and any path containing a ``..`` component. Entries
    are normalized (``./a/.env`` becomes ``a/.env``) and deduplicated,
    keeping the first occurrence's position.

    Whether an entry names an existing regular file on a share is checked
    later, against the resolved share list (see
    :func:`resolve_shadow_masks`).

    :param raw: Raw configuration value or ``None``.
    :returns: Tuple of normalized relative paths in configuration order.
    :raises ConfigurationError: If the value is not a list of non-empty
        strings, or an entry is absolute or escapes the workspace.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigurationError("shadow must be a list of strings")
    result: list[str] = []
    for entry in raw:
        if not entry:
            raise ConfigurationError("shadow entries must be non-empty strings")
        if PurePosixPath(entry).is_absolute():
            raise ConfigurationError(
                f"shadow entry {entry!r} must be a path relative to the "
                "project root, not an absolute path"
            )
        normalized = posixpath.normpath(entry)
        if normalized in (".", ""):
            raise ConfigurationError(
                f"shadow entry {entry!r} does not name a file below the project root"
            )
        if normalized.startswith("../") or "/../" in f"/{normalized}/":
            raise ConfigurationError(
                f"shadow entry {entry!r} must stay below the project root"
            )
        if normalized not in result:
            result.append(normalized)
    return tuple(result)


def share_exposes_file(share_dir: str | Path, host_file: str | Path) -> bool:
    """Tell whether a mounted share directory exposes a host file.

    The comparison runs on resolved (symlink-free) paths, so a share
    reached through a symbolic link still matches the file it exposes.
    A share equal to the file itself exposes nothing (shares mount
    directories), so equality returns ``False``.

    :param share_dir: Host directory of the mount.
    :param host_file: Absolute host path of the file.
    :returns: ``True`` when the file lies below the share directory.
    """
    real_dir = Path(os.path.realpath(share_dir))
    real_file = Path(os.path.realpath(host_file))
    return real_file != real_dir and real_file.is_relative_to(real_dir)


def mask_guest_targets(host_file: Path, shares: Sequence[tuple[str, str]]) -> list[str]:
    """Map one host file through every share that exposes it.

    All comparisons and the relative path run on resolved (symlink-free)
    paths, so a share root reached through a symbolic link produces the
    alias target the guest actually sees (``/extra/.env``, not a path
    that escapes the alias).

    A directory share mounted at ``guest_dir`` exposes the file at
    ``guest_dir`` plus the path of the file relative to the share's
    resolved host directory. This is how one workspace file becomes
    readable at several guest paths (the canonical workspace mount, the
    git worktree mirror, a custom mount of a subdirectory).

    :param host_file: Absolute host path of the file.
    :param shares: ``(host directory, guest directory)`` pairs.
    :returns: Guest paths where the file is visible, in share order.
    :raises ConfigurationError: If a share binds the file itself (a
        direct file bind); its guest destination would then hold the
        original bytes with an undefined order against the mask.
    """
    real_file = Path(os.path.realpath(host_file))
    targets: list[str] = []
    for host_dir, guest_dir in shares:
        real_dir = Path(os.path.realpath(host_dir))
        if real_dir == real_file:
            raise ConfigurationError(
                f"A mount binds the shadowed file {str(host_file)!r} itself "
                f"at guest path {guest_dir!r}. Remove that mount and re-run "
                "the command; the mask cannot be ordered against a direct "
                "bind of the same file."
            )
        if not real_file.is_relative_to(real_dir):
            continue
        relative = real_file.relative_to(real_dir).as_posix()
        targets.append(posixpath.join(guest_dir, relative))
    return targets


def _reject_source_inside_shares(
    source: Path, shares: Sequence[tuple[str, str]]
) -> None:
    """Raise when a share would expose the shadow source file.

    The source file must stay in private host state. A share that
    contains it would let the guest read (and, without ``:ro``, change)
    the file behind every mask.

    :param source: Host path of the shared empty source file.
    :param shares: ``(host directory, guest directory)`` pairs.
    :raises ConfigurationError: If a share directory contains or equals
        the source path.
    """
    for host_dir, _guest_dir in shares:
        if share_exposes_file(host_dir, source) or os.path.realpath(
            host_dir
        ) == os.path.realpath(source):
            raise ConfigurationError(
                f"The shadow source file {str(source)!r} is inside the "
                f"mounted share {str(host_dir)!r}. Mounts must not expose "
                "agent-circus state; move the share or set XDG_STATE_HOME "
                "to a directory outside all mounted shares."
            )


def resolve_shadow_masks(
    config: AgentCircusConfig,
    workspace: Path,
    shares: Sequence[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """Resolve configured shadow paths to file masks over every share.

    Each shadow path is resolved against the project root first: the
    file must exist there as a regular file with no symbolic link in
    its path. The host file is then mapped through every directory share
    that exposes it (the canonical workspace mount, the git worktree
    mirror, custom ``[msb.mounts]`` entries, and ``additional_dirs``),
    and each resulting guest path gets its own mask. A custom mount of a
    workspace subdirectory therefore cannot bypass the mask.

    Only existing regular files are supported. A missing file, a
    directory, or a symlink anywhere in the masked path stops the
    command, before any sandbox starts. The host file itself is never
    read or written: the mask source is the shared empty file from
    :func:`shadow_source_file`, which must stay outside every share.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :param shares: Full mount list of the sandbox as ``(host path,
        guest spec)`` pairs. Callers pass
        :func:`agent_circus.harness.collect_sandbox_mounts` so the
        source-containment check also sees the harness config and skill
        mounts the launch path adds; ``None`` uses only the configured
        shares.
    :returns: ``(source file path, guest target path)`` pairs, one per
        covered guest path, in entry then share order.
    :raises ConfigurationError: If a shadow path does not resolve to an
        existing regular file below the project root, its masked path
        contains a symlink, a mask target would cover a directory
        mount, or a share would expose the source file.
    """
    if not config.shadow:
        return []
    source = str(shadow_source_file())
    if shares is None:
        shares = effective_mounts(config, workspace)
    share_pairs = [(host, guest.split(":", 1)[0]) for host, guest in shares]
    _reject_source_inside_shares(Path(source), share_pairs)
    guest_dirs = {guest for _host, guest in share_pairs}
    masks: list[tuple[str, str]] = []
    seen_targets: set[str] = set()
    for rel in config.shadow:
        host_file = workspace / rel
        _reject_symlinked_mask_path(workspace, rel, host_file)
        if host_file.is_dir():
            raise ConfigurationError(
                f"shadow entry {rel!r} matches {str(host_file)!r}, which "
                "is not a regular file; only regular files can be shadowed"
            )
        if not host_file.is_file():
            raise ConfigurationError(
                f"shadow entry {rel!r} is not an existing file below the "
                "project root. Create the file on the host, or remove the "
                "entry from the shadow configuration."
            )
        for target in mask_guest_targets(host_file, share_pairs):
            if target in guest_dirs:
                raise ConfigurationError(
                    f"shadow entry {rel!r} would mask {target!r}, which is "
                    "a directory mount target in the sandbox"
                )
            if target not in seen_targets:
                seen_targets.add(target)
                masks.append((source, target))
    return masks


def _path_has_symlink(root: Path, rel: str) -> bool:
    """Tell whether any path component below *root* is a symlink.

    :param root: Share root directory (never itself checked).
    :param rel: Workspace-relative path below the root.
    :returns: ``True`` when *root/rel* or any of its parent components is
        a symbolic link.
    """
    current = root
    for part in PurePosixPath(rel).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _reject_symlinked_mask_path(root: Path, rel: str, host_file: Path) -> None:
    """Raise when the masked host path contains a symlink component.

    A symlink could point outside its share, so the masked path would no
    longer be the file the user named. Such a path is rejected instead of
    masked, both for the final component and for parent components.

    :param root: Share root directory.
    :param rel: Workspace-relative path below the root.
    :param host_file: Resolved host path (used in the error message).
    :raises ConfigurationError: If any component of the path is a symlink.
    """
    if _path_has_symlink(root, rel):
        raise ConfigurationError(
            f"shadow entry {rel!r} resolves to {str(host_file)!r}, which "
            "contains a symbolic link; shadow paths must be plain "
            "directories and files below the share"
        )


def shadow_source_file(environ: dict[str, str] | None = None) -> Path:
    """Return the host path of the shared empty shadow source file.

    The file lives in private agent-circus state, outside every guest
    share, so masking a workspace file cannot recurse through the share
    that exposes it.

    :param environ: Environment mapping for the XDG lookup.
    :returns: Path of the empty file (not created; see
        :func:`ensure_shadow_source_file`).
    """
    return (
        agent_circus_state_dir(environ)
        / SHADOW_SOURCE_DIR_NAME
        / SHADOW_SOURCE_FILE_NAME
    )


def ensure_shadow_source_file(environ: dict[str, str] | None = None) -> Path:
    """Create the shared empty shadow source file if needed.

    The file is created empty and never written again. A sandbox start
    re-mounts the host path, so a deleted file is recreated silently.
    An existing file must be an empty regular file and not a symbolic
    link: a filled or linked source would change what every mask shows
    (or leak a host file into the guest). Creating uses an exclusive
    open, so a concurrent start cannot truncate or follow a link.

    :param environ: Environment mapping for the XDG lookup.
    :returns: Path of the empty file.
    :raises ConfigurationError: If the file cannot be created, is a
        symbolic link, is not a regular file, or is not empty.
    """
    path = shadow_source_file(environ)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            existing = path.lstat()
        except FileNotFoundError:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            return path
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
            raise ConfigurationError(
                f"The shadow source file {str(path)!r} must be a regular "
                "file, not a symbolic link or another file type. Remove it "
                "and run the command again."
            )
        if existing.st_size:
            raise ConfigurationError(
                f"The shadow source file {str(path)!r} is not empty, but "
                "every mask shows it as the file content. Remove it and run "
                "the command again; agent-circus recreates it empty."
            )
        return path
    except OSError as e:
        raise ConfigurationError(
            f"Cannot create the shadow source file {str(path)!r}: {e}"
        ) from e


def resolve_agent_workdir(config: AgentCircusConfig, workspace: Path) -> str:
    """Return the guest working directory for agent commands.

    An explicit ``[agent] workdir`` wins. Otherwise the host path of
    the workspace is used when the git worktree mirror is on, so Git
    records paths that are valid on the host, and ``/workspace`` when
    it is off.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :returns: Guest working directory.
    """
    if config.agent.workdir is not None:
        return config.agent.workdir
    if config.git_worktree_mirror:
        return str(workspace)
    return DEFAULT_WORKDIR


def sandbox_name_for_workspace(
    workspace: Path, config: AgentCircusConfig | None = None
) -> str:
    """Derive the internal sandbox name for a workspace.

    This is the project-identity rule in one place: the public project
    name (see :func:`resolve_project_name`) becomes the internal
    ``agents-<project name>`` sandbox name.

    :param workspace: Workspace directory.
    :param config: Resolved configuration; ``None`` ignores an explicit
        ``[project] name`` and uses the sanitized workspace directory
        name.
    :returns: ``agents-<project name>``.
    :raises ConfigurationError: If no canonical project name can be
        resolved.
    """
    return sandbox_name_for_project(resolve_project_name(config, workspace))


def docker_volume_name_for_sandbox(sandbox_name: str) -> str:
    """Derive the persistent docker volume name of a sandbox.

    :param sandbox_name: Internal sandbox name (``agents-<project>``).
    :returns: ``<sandbox name>-docker``.
    """
    return f"{sandbox_name}{DOCKER_VOLUME_SUFFIX}"


def data_volume_name(sandbox_name: str, store: str) -> str:
    """Derive the named volume of a data store.

    :param sandbox_name: Internal sandbox name (``agents-<project>``).
    :param store: Store name from the configuration.
    :returns: ``<sandbox name>.data.<store>``.
    """
    return f"{sandbox_name}{DATA_VOLUME_INFIX}{store}"


def guest_paths_overlap(first: str, second: str) -> bool:
    """Tell whether two guest paths are equal or nested.

    :param first: Normalized absolute guest path.
    :param second: Normalized absolute guest path.
    :returns: ``True`` when the paths are equal or one lies below the
        other. Sibling paths such as ``/data`` and ``/data2`` do not
        overlap.
    """
    first_path = PurePosixPath(first)
    second_path = PurePosixPath(second)
    return first_path.is_relative_to(second_path) or second_path.is_relative_to(
        first_path
    )


def _parse_data_stores(raw: Any) -> tuple[DataStoreConfig, ...]:
    """Parse the ``[[data_stores]]`` array.

    Each entry needs a unique name matching :data:`DAEMON_NAME_PATTERN`,
    an absolute normalized mount path, and a size of at least 1G. Mount
    paths must not overlap each other or reserved guest paths.

    :param raw: Raw array value or ``None``.
    :returns: Tuple of parsed data stores in configuration order.
    :raises ConfigurationError: If an entry is malformed, reserved, or
        overlaps another store.
    """
    from .sandbox import parse_size_mib

    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigurationError("data_stores must be a list of tables")
    stores: list[DataStoreConfig] = []
    names: set[str] = set()
    for index, entry in enumerate(raw):
        label = f"data_stores[{index}]"
        if not isinstance(entry, dict):
            raise ConfigurationError(f"{label} must be a table")
        for key in ("services", "seed_from", "seed_mode"):
            if key in entry:
                raise ConfigurationError(
                    f"{label}.{key} is from agent-circus 1.x and does not exist "
                    "any more; see MIGRATING.md"
                )
        known_keys = ("name", "mount_path", "size")
        unknown = sorted(key for key in entry if key not in known_keys)
        if unknown:
            raise ConfigurationError(
                f"{label} has unknown key(s): {', '.join(unknown)}"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not DAEMON_NAME_PATTERN.fullmatch(name):
            raise ConfigurationError(
                f"{label}.name must match [a-z0-9][a-z0-9-]* (at most 40 characters)"
            )
        if name in names:
            raise ConfigurationError(f"{label}.name {name!r} is used more than once")
        names.add(name)
        size = entry.get("size")
        if size is None:
            raise ConfigurationError(f'{label}.size is required, for example "10G"')
        size_mib = parse_size_mib(size) if isinstance(size, str) else None
        if size_mib is None or size_mib < 1024:
            raise ConfigurationError(
                f'{label}.size must be at least 1G, for example "10G"'
            )
        mount_path = entry.get("mount_path")
        if (
            not isinstance(mount_path, str)
            or not mount_path.startswith("/")
            or mount_path.endswith("/")
            or any(part in ("", ".", "..") for part in mount_path.split("/")[1:])
        ):
            raise ConfigurationError(
                f"{label}.mount_path must be a normalized absolute path"
            )
        if not _DATA_STORE_MOUNT_PATH_PATTERN.fullmatch(mount_path):
            raise ConfigurationError(
                f"{label}.mount_path {mount_path!r} can contain only letters, "
                'digits, "/", "_", and "-", because msb refuses other characters'
            )
        if mount_path in _DATA_STORE_RESERVED_EXACT or any(
            mount_path == root or mount_path.startswith(root + "/")
            for root in _DATA_STORE_RESERVED_TREES
        ):
            raise ConfigurationError(f"{label}.mount_path {mount_path!r} is reserved")
        for earlier in stores:
            if guest_paths_overlap(mount_path, earlier.mount_path):
                raise ConfigurationError(
                    f"{label}.mount_path {mount_path!r} overlaps the store "
                    f"{earlier.mount_path!r}"
                )
        stores.append(DataStoreConfig(name=name, mount_path=mount_path, size=size))
    return tuple(stores)


def _parse_project(raw: Any) -> ProjectConfig:
    """Parse the ``[project]`` table.

    An explicit ``name`` must already be canonical: it is validated with
    :func:`validate_project_name` and never sanitized, so a typo fails
    the command instead of silently renaming the project.

    :param raw: Raw table value or ``None``.
    :returns: Parsed project identity settings.
    :raises ConfigurationError: If the table is malformed or the name is
        not canonical.
    """
    if raw is None:
        return ProjectConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("project must be a table")
    _reject_unknown_keys(raw, "project", ("name",))
    name = raw.get("name")
    if name is not None:
        name = validate_project_name(name)
    return ProjectConfig(name=name)


def _parse_image(raw: Any) -> ImageConfig:
    """Parse the ``[image]`` table.

    :param raw: Raw table value or ``None``.
    :returns: Parsed image config.
    :raises ConfigurationError: If the table is malformed, or it sets a
        2.x key that agent-circus 3.0 removed (see
        :data:`_REMOVED_IMAGE_KEY_ERRORS`).
    """
    if raw is None:
        return ImageConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("image must be a table")
    for key in raw:
        if key in _REMOVED_IMAGE_KEY_ERRORS:
            raise ConfigurationError(_REMOVED_IMAGE_KEY_ERRORS[key])
    _reject_unknown_keys(raw, "image", ("base", "pull"))
    base = raw.get("base", DEFAULT_BASE_IMAGE)
    if not isinstance(base, str) or not base:
        raise ConfigurationError("image.base must be a non-empty string")
    try:
        parse_reference(base)
    except OciError as error:
        raise ConfigurationError(f"image.base: {error}") from error
    pull = raw.get("pull", DEFAULT_PULL_POLICY)
    if pull not in PULL_POLICIES:
        raise ConfigurationError("image.pull must be one of missing, always, never")
    return ImageConfig(base=base, pull=pull)


def _parse_sandbox(raw: Any) -> SandboxConfig:
    """Parse the ``[msb.sandbox]`` table.

    :param raw: Raw table value or ``None``.
    :returns: Parsed sandbox config.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return SandboxConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("msb.sandbox must be a table")
    _reject_unknown_keys(
        raw,
        "msb.sandbox",
        (
            "memory",
            "cpus",
            "root_disk",
            "docker_disk",
            "docker_disk_persist",
            "init",
            "stop_timeout",
            "docker_stop_timeout",
        ),
    )
    memory = raw.get("memory", DEFAULT_MEMORY)
    if not isinstance(memory, str) or not memory:
        raise ConfigurationError("msb.sandbox.memory must be a non-empty string")
    cpus = raw.get("cpus")
    if cpus is not None and not isinstance(cpus, int):
        raise ConfigurationError("msb.sandbox.cpus must be an integer")

    # Size/spec strings are passed to msb verbatim: msb is the authority on
    # the grammar and validates it at sandbox creation.
    root_disk = raw.get("root_disk")
    if root_disk is not None and (not isinstance(root_disk, str) or not root_disk):
        raise ConfigurationError(
            'msb.sandbox.root_disk must be a non-empty string (e.g. "16G")'
        )
    if isinstance(root_disk, str) and root_disk.startswith("flat:"):
        raise ConfigurationError(
            "msb.sandbox.root_disk: flat: root disks do not boot images that "
            "agent-circus loads with msb load. Use docker_disk for docker, and "
            'a plain size such as "16G" for more root space.'
        )
    docker_disk = raw.get("docker_disk")
    if docker_disk is not None and (
        not isinstance(docker_disk, str) or not docker_disk
    ):
        raise ConfigurationError(
            'msb.sandbox.docker_disk must be a non-empty string (e.g. "10G")'
        )
    docker_disk_persist = raw.get("docker_disk_persist", False)
    if not isinstance(docker_disk_persist, bool):
        raise ConfigurationError("msb.sandbox.docker_disk_persist must be a boolean")
    if docker_disk_persist and docker_disk is None:
        raise ConfigurationError(
            "msb.sandbox.docker_disk_persist requires msb.sandbox.docker_disk "
            '(e.g. "20G")'
        )
    init = raw.get("init", DEFAULT_INIT)
    if (
        not isinstance(init, str)
        or not init
        or not (init in ("auto", "none") or init.startswith("/"))
    ):
        raise ConfigurationError(
            'msb.sandbox.init must be "auto", "none" or an absolute path'
        )

    timeouts: dict[str, int] = {}
    for key in ("stop_timeout", "docker_stop_timeout"):
        value = raw.get(
            key,
            DEFAULT_STOP_TIMEOUT
            if key == "stop_timeout"
            else DEFAULT_DOCKER_STOP_TIMEOUT,
        )
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigurationError(
                f"msb.sandbox.{key} must be a positive integer (seconds)"
            )
        timeouts[key] = value
    if timeouts["stop_timeout"] <= timeouts["docker_stop_timeout"]:
        raise ConfigurationError(
            "msb.sandbox.stop_timeout must be greater than "
            "msb.sandbox.docker_stop_timeout"
        )
    return SandboxConfig(
        memory=memory,
        cpus=cpus,
        root_disk=root_disk,
        docker_disk=docker_disk,
        docker_disk_persist=docker_disk_persist,
        init=init,
        stop_timeout=timeouts["stop_timeout"],
        docker_stop_timeout=timeouts["docker_stop_timeout"],
    )


def _parse_network(raw: Any) -> NetworkConfig:
    """Parse the ``[msb.network]`` table.

    :param raw: Raw table value or ``None``.
    :returns: Parsed network config.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return NetworkConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("msb.network must be a table")
    _reject_unknown_keys(raw, "msb.network", ("mode", "trust_host_cas"))
    mode = raw.get("mode", DEFAULT_NETWORK_MODE)
    if not isinstance(mode, str) or not mode:
        raise ConfigurationError("msb.network.mode must be a non-empty string")
    trust_host_cas = raw.get("trust_host_cas", False)
    if not isinstance(trust_host_cas, bool):
        raise ConfigurationError("msb.network.trust_host_cas must be a boolean")
    return NetworkConfig(mode=mode, trust_host_cas=trust_host_cas)


def _parse_skills(raw: Any) -> SkillsConfig:
    """Parse the ``[skills]`` table.

    The store path is validated here (absolute after ``~`` expansion),
    so a bad value fails at config load; it is kept unexpanded and
    ``system_skills_store()`` expands it again on use.

    :param raw: Raw table value or ``None``.
    :returns: Parsed skills config.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return SkillsConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("skills must be a table")
    _reject_unknown_keys(raw, "skills", ("store",))
    store = raw.get("store")
    if store is not None:
        if not isinstance(store, str) or not store:
            raise ConfigurationError("skills.store must be a non-empty string")
        expand_store_path(store)
    return SkillsConfig(store=store)


def _parse_tracing(raw: Any) -> TracingConfig:
    """Parse the ``[tracing]`` table.

    :param raw: Raw table value or ``None``.
    :returns: Parsed trace settings.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return TracingConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("tracing must be a table")
    _reject_unknown_keys(
        raw,
        "tracing",
        (
            "enabled",
            "directory",
            "sample_interval",
            "repetition_threshold",
            "capture_payloads",
            "max_payload_bytes",
        ),
    )
    enabled = raw.get("enabled", False)
    directory = raw.get("directory", ".agent-circus/traces")
    sample_interval = raw.get("sample_interval", 1.0)
    repetition_threshold = raw.get("repetition_threshold", 64)
    capture_payloads = raw.get("capture_payloads", False)
    max_payload_bytes = raw.get("max_payload_bytes", 100 * 1024 * 1024)

    if not isinstance(enabled, bool):
        raise ConfigurationError("tracing.enabled must be a boolean")
    if not isinstance(directory, str) or not directory:
        raise ConfigurationError("tracing.directory must be a non-empty string")
    if (
        isinstance(sample_interval, bool)
        or not isinstance(sample_interval, int | float)
        or sample_interval <= 0
    ):
        raise ConfigurationError("tracing.sample_interval must be greater than zero")
    if (
        isinstance(repetition_threshold, bool)
        or not isinstance(repetition_threshold, int)
        or repetition_threshold < 2
    ):
        raise ConfigurationError(
            "tracing.repetition_threshold must be an integer of at least 2"
        )
    if not isinstance(capture_payloads, bool):
        raise ConfigurationError("tracing.capture_payloads must be a boolean")
    if (
        isinstance(max_payload_bytes, bool)
        or not isinstance(max_payload_bytes, int)
        or max_payload_bytes < 1
    ):
        raise ConfigurationError("tracing.max_payload_bytes must be a positive integer")
    return TracingConfig(
        enabled=enabled,
        directory=directory,
        sample_interval=float(sample_interval),
        repetition_threshold=repetition_threshold,
        capture_payloads=capture_payloads,
        max_payload_bytes=max_payload_bytes,
    )


def _validate_port(value: Any, label: str) -> int:
    """Validate a port number.

    :param value: Raw value from the configuration.
    :param label: Field name used in the error message.
    :returns: The validated port number.
    :raises ConfigurationError: If the value is not an integer in
        ``1..65535``.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigurationError(f"{label} must be an integer")
    if not 1 <= value <= 65535:
        raise ConfigurationError(f"{label} must be in range 1..65535")
    return value


def _parse_port_forwards(raw: Any) -> tuple[PortForward, ...]:
    """Parse the ``[[port_forwards]]`` array.

    Accepts agent-circus entries (``container_port`` plus an ignored
    ``service``) and msb-native entries (``guest_port``). ``host``,
    ``host_port``, and ``protocol`` are optional. Unknown keys raise;
    setting both ``guest_port`` and ``container_port`` raises.

    :param raw: Raw array value or ``None``.
    :returns: Tuple of validated port forwards.
    :raises ConfigurationError: If an entry is malformed.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigurationError("port_forwards must be a list of tables")
    forwards: list[PortForward] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigurationError(f"port_forwards[{index}] must be a table")
        _reject_unknown_keys(
            entry,
            f"port_forwards[{index}]",
            (
                "guest_port",
                "container_port",
                "service",
                "host_port",
                "host",
                "protocol",
            ),
        )
        if "guest_port" in entry and "container_port" in entry:
            raise ConfigurationError(
                f"port_forwards[{index}]: set either guest_port or "
                "container_port, not both"
            )
        guest_port = entry.get("guest_port", entry.get("container_port"))
        if guest_port is None:
            raise ConfigurationError(
                f"port_forwards[{index}] needs a guest_port (or container_port)"
            )
        guest_port = _validate_port(guest_port, f"port_forwards[{index}] guest_port")
        host_port = entry.get("host_port", guest_port)
        host_port = _validate_port(host_port, f"port_forwards[{index}] host_port")
        host = entry.get("host", DEFAULT_PORT_HOST)
        if not isinstance(host, str) or not host:
            raise ConfigurationError(
                f"port_forwards[{index}] host must be a non-empty string"
            )
        protocol = entry.get("protocol", "tcp")
        if protocol not in ("tcp", "udp"):
            raise ConfigurationError(
                f"port_forwards[{index}] protocol must be 'tcp' or 'udp'"
            )
        if guest_port == ROUTER_GUEST_PORT and protocol == "tcp":
            raise ConfigurationError(
                f"port_forwards[{index}] guest_port {ROUTER_GUEST_PORT} is "
                "reserved for the agent-circus router"
            )
        forwards.append(
            PortForward(
                guest_port=guest_port,
                host_port=host_port,
                host=host,
                protocol=protocol,
            )
        )
    return tuple(forwards)


def _parse_daemons(raw: Any) -> tuple[DaemonConfig, ...]:
    """Parse the ``[[daemons]]`` array.

    Each entry needs a unique ``name`` matching
    :data:`DAEMON_NAME_PATTERN` and a non-empty ``command`` list. All
    other fields are optional.

    :param raw: Raw array value or ``None``.
    :returns: Tuple of parsed daemon configs in configuration order.
    :raises ConfigurationError: If an entry is malformed or a name is
        used twice.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigurationError("daemons must be a list of tables")
    daemons: list[DaemonConfig] = []
    names: set[str] = set()
    for index, entry in enumerate(raw):
        label = f"daemons[{index}]"
        if not isinstance(entry, dict):
            raise ConfigurationError(f"{label} must be a table")
        known_keys = (
            "name",
            "command",
            "autostart",
            "port",
            "expose",
            "workdir",
            "env",
            "env_passthrough",
        )
        unknown = sorted(key for key in entry if key not in known_keys)
        if unknown:
            raise ConfigurationError(
                f"{label} has unknown key(s): {', '.join(unknown)}"
            )
        name = entry.get("name")
        if not isinstance(name, str) or not DAEMON_NAME_PATTERN.fullmatch(name):
            raise ConfigurationError(
                f"{label}.name must match [a-z0-9][a-z0-9-]* (at most 40 characters)"
            )
        if name in names:
            raise ConfigurationError(f"{label}.name {name!r} is used more than once")
        names.add(name)
        command = entry.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part for part in command)
        ):
            raise ConfigurationError(
                f"{label}.command must be a non-empty list of strings"
            )
        autostart = entry.get("autostart", True)
        if not isinstance(autostart, bool):
            raise ConfigurationError(f"{label}.autostart must be true or false")
        port = entry.get("port")
        if port is not None:
            port = _validate_port(port, f"{label}.port")
        if port == ROUTER_GUEST_PORT:
            raise ConfigurationError(
                f"{label}.port {ROUTER_GUEST_PORT} is reserved for the "
                "agent-circus router"
            )
        expose = entry.get("expose", True)
        if not isinstance(expose, bool):
            raise ConfigurationError(f"{label}.expose must be true or false")
        if "expose" in entry and expose and port is None:
            raise ConfigurationError(f"{label}.expose needs a port")
        workdir = entry.get("workdir")
        if workdir is not None and (not isinstance(workdir, str) or not workdir):
            raise ConfigurationError(f"{label}.workdir must be a non-empty string")
        env = _parse_string_dict(entry.get("env"), f"{label}.env")
        for key in env:
            if not _ENV_NAME_PATTERN.fullmatch(key):
                raise ConfigurationError(
                    f"{label}.env key {key!r} is not a valid environment variable name"
                )
        env_passthrough = entry.get("env_passthrough")
        if env_passthrough is None:
            env_passthrough = ()
        elif not isinstance(env_passthrough, list) or not all(
            isinstance(item, str) and item for item in env_passthrough
        ):
            raise ConfigurationError(
                f"{label}.env_passthrough must be a list of non-empty strings"
            )
        daemons.append(
            DaemonConfig(
                name=name,
                command=tuple(command),
                autostart=autostart,
                port=port,
                expose=expose,
                workdir=workdir,
                env=env,
                env_passthrough=tuple(env_passthrough),
            )
        )
    return tuple(daemons)


def exposed_routes(daemons: Sequence[DaemonConfig]) -> dict[str, int]:
    """Return the daemon routes for the guest router.

    :param daemons: Configured daemons.
    :returns: Mapping of daemon name to guest TCP port, for every daemon
        with a port and ``expose`` set, in configuration order.
    """
    return {
        daemon.name: daemon.port
        for daemon in daemons
        if daemon.port is not None and daemon.expose
    }


def resolve_proxy_port(
    cli_value: int | None, environ: Mapping[str, str] | None = None
) -> int:
    """Return the host port of the central proxy.

    Precedence: *cli_value*, then ``AGENT_CIRCUS_PROXY_PORT``, then
    :data:`DEFAULT_PROXY_PORT`.

    :param cli_value: Port given on the command line, if any.
    :param environ: Environment mapping, defaults to :data:`os.environ`.
    :returns: The resolved host port.
    :raises ConfigurationError: If the environment value is not a port
        number in 1..65535.
    """
    if cli_value is not None:
        return cli_value
    env = os.environ if environ is None else environ
    raw = env.get(PROXY_PORT_ENV_VAR)
    if raw is None:
        return DEFAULT_PROXY_PORT
    try:
        return _validate_port(int(raw), f"{PROXY_PORT_ENV_VAR}")
    except ValueError as e:
        raise ConfigurationError(
            f"{PROXY_PORT_ENV_VAR} must be an integer in range 1..65535"
        ) from e


def proxy_url(daemon: str, sandbox: str, port: int) -> str:
    """Return the proxy URL of a daemon.

    :param daemon: Daemon name (first subdomain label).
    :param sandbox: Sandbox name (second subdomain label).
    :param port: Host port of the central proxy.
    :returns: URL like ``http://opencode-web.agents-foo.localhost:7700/``.
    """
    return f"http://{daemon}.{sandbox}.{PROXY_DOMAIN}:{port}/"


def _parse_hooks(raw: Any) -> HooksConfig:
    """Parse the ``[hooks]`` table.

    Each hook accepts either a plain string (an inline script) or a table
    with one of ``script`` / ``file`` plus optional settings. Unknown hook
    names and unknown keys are rejected. The 1.x image-build hook names
    ``base_root`` and ``base_user`` get a dedicated error.

    :param raw: Raw table value or ``None``.
    :returns: Parsed hooks configuration.
    :raises ConfigurationError: If the table or a hook entry is malformed.
    """
    if raw is None:
        return HooksConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("hooks must be a table")
    unknown = sorted(key for key in raw if key not in HOOK_NAMES)
    if unknown:
        for key in unknown:
            if key in ("base_root", "base_user"):
                raise ConfigurationError(
                    f"hooks.{key} is an agent-circus 1.x image-build hook. "
                    "agent-circus 2.x has the provision and startup hooks "
                    "instead; see MIGRATING.md"
                )
        raise ConfigurationError(f"hooks has unknown key(s): {', '.join(unknown)}")
    hooks: dict[str, HookConfig | None] = {}
    for name in HOOK_NAMES:
        if name not in raw:
            hooks[name] = None
            continue
        label = f"hooks.{name}"
        value = raw[name]
        if isinstance(value, str):
            if not value.strip():
                raise ConfigurationError(f"{label} must not be empty")
            hook = HookConfig(
                name=name, script=value, required=HOOK_REQUIRED_DEFAULTS[name]
            )
        elif isinstance(value, dict):
            hook = _parse_hook_table(name, label, value)
        else:
            raise ConfigurationError(f"{label} must be a string or a table")
        if hook.script is not None and (
            len(hook.script.encode("utf-8")) > MAX_HOOK_SCRIPT_BYTES
        ):
            raise ConfigurationError(f"{label} script is larger than 64 KiB")
        hooks[name] = hook
    return HooksConfig(provision=hooks["provision"], startup=hooks["startup"])


def _parse_hook_table(name: str, label: str, value: dict[str, Any]) -> HookConfig:
    """Parse one ``[hooks.<name>]`` table.

    :param name: Hook name (``provision`` or ``startup``).
    :param label: Config key label used in error messages.
    :param value: Raw hook table.
    :returns: Parsed hook config.
    :raises ConfigurationError: If the table is malformed.
    """
    known_keys = (
        "script",
        "file",
        "required",
        "timeout",
        "workdir",
        "env",
        "env_passthrough",
    )
    unknown = sorted(key for key in value if key not in known_keys)
    if unknown:
        raise ConfigurationError(f"{label} has unknown key(s): {', '.join(unknown)}")
    script = value.get("script")
    file = value.get("file")
    if script is not None and file is not None:
        raise ConfigurationError(f"{label}: set either script or file, not both")
    if script is None and file is None:
        raise ConfigurationError(f"{label} needs script or file")
    if script is not None:
        if not isinstance(script, str) or not script.strip():
            raise ConfigurationError(f"{label}.script must be a non-empty string")
    else:
        if not isinstance(file, str) or not file:
            raise ConfigurationError(f"{label}.file must be a non-empty string")
    required = value.get("required", HOOK_REQUIRED_DEFAULTS[name])
    if not isinstance(required, bool):
        raise ConfigurationError(f"{label}.required must be true or false")
    timeout = value.get("timeout")
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0
    ):
        raise ConfigurationError(
            f"{label}.timeout must be a positive integer (seconds)"
        )
    workdir = value.get("workdir")
    if workdir is not None and (not isinstance(workdir, str) or not workdir):
        raise ConfigurationError(f"{label}.workdir must be a non-empty string")
    env = _parse_string_dict(value.get("env"), f"{label}.env")
    for key in env:
        if not _ENV_NAME_PATTERN.fullmatch(key):
            raise ConfigurationError(
                f"{label}.env key {key!r} is not a valid environment variable name"
            )
    env_passthrough = value.get("env_passthrough")
    if env_passthrough is None:
        env_passthrough = ()
    elif not isinstance(env_passthrough, list) or not all(
        isinstance(item, str) and item for item in env_passthrough
    ):
        raise ConfigurationError(
            f"{label}.env_passthrough must be a list of non-empty strings"
        )
    return HookConfig(
        name=name,
        script=script,
        file=file,
        required=required,
        timeout=timeout,
        workdir=workdir,
        env=env,
        env_passthrough=tuple(env_passthrough),
    )


def load_hook_script(hook: HookConfig, workspace: Path) -> str:
    """Return the hook script text for a hook.

    Inline scripts are returned verbatim; ``file`` hooks are read from the
    host. Relative file paths resolve against *workspace*.

    :param hook: Parsed hook configuration.
    :param workspace: Workspace directory used to resolve relative paths.
    :returns: The hook script text.
    :raises ConfigurationError: If the file cannot be read, is too large,
        is not UTF-8 text, or is empty.
    """
    if hook.script is not None:
        return hook.script
    if hook.file is None:
        raise ConfigurationError(f"hooks.{hook.name} needs script or file")
    path = Path(hook.file).expanduser()
    if not path.is_absolute():
        path = workspace / path
    try:
        data = path.read_bytes()
    except OSError as e:
        raise ConfigurationError(
            f"hooks.{hook.name}.file {str(path)!r} cannot be read: {e}"
        ) from e
    if len(data) > MAX_HOOK_SCRIPT_BYTES:
        raise ConfigurationError(
            f"hooks.{hook.name}.file {str(path)!r} is larger than 64 KiB"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ConfigurationError(
            f"hooks.{hook.name}.file {str(path)!r} is not UTF-8 text"
        ) from e
    if not text.strip():
        raise ConfigurationError(f"hooks.{hook.name}.file {str(path)!r} is empty")
    return text


def _parse_agent(raw: Any) -> AgentConfig:
    """Parse the ``[agent]`` table.

    :param raw: Raw table value or ``None``.
    :returns: Parsed agent config.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return AgentConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("agent must be a table")
    _reject_unknown_keys(raw, "agent", ("command", "workdir"))
    command = raw.get("command")
    if command is None:
        command = list(DEFAULT_AGENT_COMMAND)
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(part, str) and part for part in command)
    ):
        raise ConfigurationError("agent.command must be a non-empty list of strings")
    workdir = raw.get("workdir")
    if workdir is not None and (not isinstance(workdir, str) or not workdir):
        raise ConfigurationError("agent.workdir must be a non-empty string")
    return AgentConfig(command=tuple(command), workdir=workdir)


def _parse_git(raw: Any) -> GitConfig | None:
    """Parse the ``[git]`` table.

    All three keys are interpreted (``worktree_mirror``, ``config_path``,
    ``signing_key_path``); unknown keys raise. File existence is checked
    later and never raises here.

    :param raw: Raw table value or ``None``.
    :returns: Parsed settings, or ``None`` when the table is absent.
    :raises ConfigurationError: If the table or a path is malformed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigurationError("git must be a table")
    raw_mirror = raw.get("worktree_mirror")
    if raw_mirror is not None and not isinstance(raw_mirror, bool):
        raise ConfigurationError("git.worktree_mirror must be a boolean")
    worktree_mirror = DEFAULT_WORKTREE_MIRROR if raw_mirror is None else raw_mirror

    paths: dict[str, str | None] = {}
    for key in ("config_path", "signing_key_path"):
        value = raw.get(key)
        if value is None:
            paths[key] = None
            continue
        if not isinstance(value, str) or not value:
            raise ConfigurationError(f"git.{key} must be a non-empty string")
        expanded = os.path.expanduser(value)
        if not os.path.isabs(expanded):
            raise ConfigurationError(f"git.{key} must be an absolute path")
        paths[key] = expanded

    _reject_unknown_keys(
        raw, "git", ("worktree_mirror", "config_path", "signing_key_path")
    )
    return GitConfig(
        worktree_mirror=worktree_mirror,
        worktree_mirror_explicit=raw_mirror is not None,
        config_path=paths["config_path"],
        signing_key_path=paths["signing_key_path"],
    )


def _parse_uv(raw: Any) -> UVConfig:
    """Parse the ``[uv]`` table.

    :param raw: Raw table value or ``None``.
    :returns: Parsed settings.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return UVConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("uv must be a table")
    _reject_unknown_keys(raw, "uv", ("project_environment",))
    project_environment = raw.get("project_environment")
    if project_environment is not None and not isinstance(project_environment, bool):
        raise ConfigurationError("uv.project_environment must be a boolean")
    return UVConfig(
        project_environment=(
            True if project_environment is None else project_environment
        )
    )


def _parse_ssh(raw: Any) -> SshConfig | None:
    """Parse the ``[ssh]`` table.

    The table's presence enables SSH agent forwarding, even when empty.
    ``config_path`` and ``known_hosts_path`` are optional; ``~`` is
    expanded. Unknown keys raise.

    :param raw: Raw table value or ``None``.
    :returns: Parsed settings, or ``None`` when the table is absent.
    :raises ConfigurationError: If the table or a path is malformed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigurationError("ssh must be a table")

    paths: dict[str, str | None] = {}
    for key in ("config_path", "known_hosts_path"):
        value = raw.get(key)
        if value is None:
            paths[key] = None
            continue
        if not isinstance(value, str) or not value:
            raise ConfigurationError(f"ssh.{key} must be a non-empty string")
        expanded = os.path.expanduser(value)
        if not os.path.isabs(expanded):
            raise ConfigurationError(f"ssh.{key} must be an absolute path")
        paths[key] = expanded

    _reject_unknown_keys(raw, "ssh", ("config_path", "known_hosts_path"))
    return SshConfig(
        config_path=paths["config_path"],
        known_hosts_path=paths["known_hosts_path"],
    )


def _parse_hosts(raw: Any) -> HostsConfig | None:
    """Parse the ``[hosts]`` table.

    ``patterns`` is a list of non-empty strings; ``re:``-prefixed entries
    must compile as regexes. ``file`` defaults to :data:`DEFAULT_HOSTS_FILE`
    and must be an absolute host path (``~`` is expanded). Unknown keys
    raise.

    :param raw: Raw table value or ``None``.
    :returns: Parsed settings, or ``None`` when the table is absent.
    :raises ConfigurationError: If the table or a field is malformed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigurationError("hosts must be a table")

    patterns = raw.get("patterns", [])
    if not isinstance(patterns, list) or not all(
        isinstance(p, str) and p for p in patterns
    ):
        raise ConfigurationError("hosts.patterns must be a list of non-empty strings")
    for p in patterns:
        if p.startswith("re:"):
            try:
                re.compile(p[3:], re.IGNORECASE)
            except re.error as e:
                raise ConfigurationError(
                    f"hosts.patterns entry {p!r} is not a valid regular expression: {e}"
                ) from e

    file = raw.get("file", DEFAULT_HOSTS_FILE)
    if not isinstance(file, str) or not file:
        raise ConfigurationError("hosts.file must be a non-empty string")
    file = os.path.expanduser(file)
    if not os.path.isabs(file):
        raise ConfigurationError("hosts.file must be an absolute path")

    _reject_unknown_keys(raw, "hosts", ("patterns", "file"))
    return HostsConfig(patterns=tuple(patterns), file=file)


def _parse_harness_installer(raw: Any) -> HarnessInstallerConfig:
    """Parse the ``[harnesses.installer]`` table.

    :param raw: Raw table, or ``None`` when absent.
    :returns: The parsed installer settings.
    :raises ConfigurationError: When the table or one of its values has
        a wrong type.
    """
    if raw is None:
        return HarnessInstallerConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("harnesses.installer must be a table")
    _reject_unknown_keys(raw, "harnesses.installer", ("memory", "cpus", "root_disk"))
    memory = raw.get("memory", DEFAULT_INSTALLER_MEMORY)
    if not isinstance(memory, str) or not memory:
        raise ConfigurationError(
            "harnesses.installer.memory must be a non-empty string"
        )
    cpus = raw.get("cpus", DEFAULT_INSTALLER_CPUS)
    if isinstance(cpus, bool) or not isinstance(cpus, int) or cpus <= 0:
        raise ConfigurationError("harnesses.installer.cpus must be a positive integer")
    root_disk = raw.get("root_disk", DEFAULT_INSTALLER_ROOT_DISK)
    if not isinstance(root_disk, str) or not root_disk:
        raise ConfigurationError(
            "harnesses.installer.root_disk must be a non-empty string"
        )
    if root_disk.startswith("flat:"):
        raise ConfigurationError(
            "harnesses.installer.root_disk: flat: root disks do not boot "
            "images that agent-circus loads with msb load. Use docker_disk "
            'for docker, and a plain size such as "16G" for more root space.'
        )
    return HarnessInstallerConfig(memory=memory, cpus=cpus, root_disk=root_disk)


def _parse_harness_versions(raw: Any, name: str) -> dict[str, str]:
    """Parse the ``[harnesses.<name>.versions]`` table.

    :param raw: Raw table, or ``None`` when absent.
    :param name: Harness name, used in error messages.
    :returns: Version key -> version.
    :raises ConfigurationError: When the table, a key, or a value has a
        wrong type or format.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"harnesses.{name}.versions must be a table")
    versions: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not VERSION_KEY_PATTERN.fullmatch(key):
            raise ConfigurationError(
                f"harnesses.{name}.versions.{key} is not a valid version key"
            )
        if not isinstance(value, str) or not VERSION_VALUE_PATTERN.fullmatch(value):
            raise ConfigurationError(
                f"harnesses.{name}.versions.{key} must be a version such as "
                '"1.2.3" or "latest"'
            )
        versions[key] = value
    return versions


def _parse_harness_settings(raw: Any, name: str) -> dict[str, str]:
    """Parse the ``[harnesses.<name>.settings]`` table.

    Values must be strings. Unknown setting names and secret values are
    checked against the definition later, in
    :func:`agent_circus.harness.select_harnesses`.

    :param raw: Raw table, or ``None`` when absent.
    :param name: Harness name, used in error messages.
    :returns: Setting name -> string value.
    :raises ConfigurationError: When the table or a value has a wrong
        type.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"harnesses.{name}.settings must be a table")
    settings: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            raise ConfigurationError(
                f"harnesses.{name}.settings.{key} must be a string"
            )
        settings[key] = value
    return settings


def _parse_harnesses(raw: Any) -> HarnessesConfig:
    """Parse the ``[harnesses]`` table.

    Every key except ``enabled`` and ``installer`` is a harness name;
    its table holds the version pins and settings of that harness.

    :param raw: Raw table, or ``None`` when absent.
    :returns: The parsed harness selection.
    :raises ConfigurationError: When the table, a name, a pin, or a
        setting has a wrong type or format.
    """
    if raw is None:
        return HarnessesConfig()
    if not isinstance(raw, dict):
        raise ConfigurationError("harnesses must be a table")
    enabled_raw = raw.get("enabled", list(DEFAULT_HARNESSES))
    if not isinstance(enabled_raw, list) or not all(
        isinstance(name, str) for name in enabled_raw
    ):
        raise ConfigurationError("harnesses.enabled must be a list of harness names")
    seen: set[str] = set()
    enabled: list[str] = []
    for name in enabled_raw:
        if not HARNESS_NAME_PATTERN.fullmatch(name):
            raise ConfigurationError(
                f"harnesses.enabled lists {name!r}, which is not a valid harness name"
            )
        if name in RESERVED_HARNESS_NAMES:
            raise ConfigurationError(
                f"harnesses.enabled lists {name!r}, which is a reserved name"
            )
        if name in seen:
            raise ConfigurationError(f"harnesses.enabled lists {name!r} twice")
        seen.add(name)
        enabled.append(name)
    pins: dict[str, dict[str, str]] = {}
    settings: dict[str, dict[str, str]] = {}
    for key, value in raw.items():
        if key in RESERVED_HARNESS_NAMES:
            continue
        if not HARNESS_NAME_PATTERN.fullmatch(key):
            raise ConfigurationError(f"harnesses.{key} is not a valid harness name")
        if not isinstance(value, dict):
            raise ConfigurationError(f"harnesses.{key} must be a table")
        _reject_unknown_keys(value, f"harnesses.{key}", ("versions", "settings"))
        pins[key] = _parse_harness_versions(value.get("versions"), key)
        settings[key] = _parse_harness_settings(value.get("settings"), key)
    return HarnessesConfig(
        enabled=tuple(enabled),
        pins=pins,
        settings=settings,
        installer=_parse_harness_installer(raw.get("installer")),
    )


def _reject_unknown_keys(
    raw: dict[str, Any], label: str, known: frozenset[str] | tuple[str, ...]
) -> None:
    """Raise when *raw* contains a key outside *known*.

    :param raw: Raw table from the configuration.
    :param label: Config key label used in the error message.
    :param known: Keys the table accepts.
    :raises ConfigurationError: If an unknown key is present.
    """
    unknown = sorted(key for key in raw if key not in known)
    if unknown:
        raise ConfigurationError(f"{label} has unknown key(s): {', '.join(unknown)}")


def _require_canonical_workspace_mount(mounts: dict[str, str]) -> None:
    """Require the ``[msb.mounts]`` ``"."`` entry to target ``/workspace``.

    The project identity mount is fixed: the ownership classifier
    (:mod:`agent_circus.projects`) recognizes a project sandbox by its
    bind mount at ``/workspace``, and the guest tooling expects the
    workspace there. A custom destination would let ``up`` create a
    sandbox that every later command rejects as foreign, so the invalid
    state is rejected here, during configuration parsing, before any
    sandbox is created or changed. Extra mounts (``"/data" = "/data"``)
    and the git worktree mirror are unaffected: the mirror mounts the
    workspace a second time and does not replace the canonical mount.

    :param mounts: Parsed ``[msb.mounts]`` table.
    :raises ConfigurationError: If no ``"."`` entry exists, or its
        guest destination (before mount options) is not
        :data:`DEFAULT_WORKDIR`.
    """
    guest = mounts.get(".")
    if guest is None:
        raise ConfigurationError(
            '[msb.mounts] must map "." (the workspace) to '
            f"{DEFAULT_WORKDIR}; the "
            '"." entry is missing, so the project root would not be '
            "mounted at the canonical guest path"
        )
    destination = guest.split(":", 1)[0]
    if destination != DEFAULT_WORKDIR:
        raise ConfigurationError(
            f'[msb.mounts] must map "." (the workspace) to '
            f"{DEFAULT_WORKDIR}, not {destination!r}. The guest project "
            "root is fixed, not a default you can replace; mount extra "
            "directories with their own entries instead"
        )


def _parse_string_dict(raw: Any, label: str) -> dict[str, str]:
    """Parse a ``KEY = "value"`` table into a plain string dict.

    :param raw: Raw table value or ``None``.
    :param label: Config key label used in error messages.
    :returns: Parsed string mapping.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{label} must be a table")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            raise ConfigurationError(f"{label}.{key} must be a string")
        result[key] = value
    return result


def _parse_env(raw: Any) -> dict[str, str]:
    """Parse the top-level ``[env]`` table.

    Values are passed through verbatim: values containing ``$`` are
    guest shell words that expand when a guest shell evaluates them.

    :param raw: Raw ``[env]`` table or ``None``.
    :returns: Parsed variables.
    :raises ConfigurationError: If the table is malformed, a name is not
        a valid environment variable name, or a name starts with
        ``MSB_``.
    """
    merged = _parse_string_dict(raw, "env")
    for key in merged:
        if not _ENV_NAME_PATTERN.fullmatch(key):
            raise ConfigurationError(
                f"env key {key!r} is not a valid environment variable name"
            )
        if key.startswith("MSB_"):
            raise ConfigurationError(
                f"env key {key!r} uses the MSB_ prefix, which msb reserves"
            )
    return merged


def _parse_env_passthrough(raw: Any) -> tuple[str, ...]:
    """Parse the ``env_passthrough`` list.

    :param raw: Raw value or ``None``.
    :returns: Tuple of variable names.
    :raises ConfigurationError: If the value is malformed.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(
        isinstance(name, str) and name for name in raw
    ):
        raise ConfigurationError("env_passthrough must be a list of non-empty strings")
    return tuple(raw)


def _parse_logging(raw: Any) -> tuple[str, str | None]:
    """Parse the ``[logging]`` table.

    :param raw: Raw table value or ``None``.
    :returns: Tuple of ``(level, file)``.
    :raises ConfigurationError: If the table is malformed.
    """
    if raw is None:
        return "INFO", None
    if not isinstance(raw, dict):
        raise ConfigurationError("logging must be a table")
    _reject_unknown_keys(raw, "logging", ("level", "file"))
    level = raw.get("level", "INFO")
    if not isinstance(level, str) or not level:
        raise ConfigurationError("logging.level must be a non-empty string")
    log_file = raw.get("file")
    if log_file is not None and not isinstance(log_file, str):
        raise ConfigurationError("logging.file must be a string")
    return level, log_file


def parse_config(config: dict[str, Any]) -> AgentCircusConfig:
    """Parse and validate a merged raw configuration.

    :param config: Merged raw configuration dictionary.
    :returns: Validated :class:`AgentCircusConfig`.
    :raises ConfigurationError: If any supported key is malformed or a
        key is misplaced.
    """
    warn_unsupported_keys(config)
    for key in config:
        if key in SUPPORTED_TOP_LEVEL_KEYS or key in LEGACY_TOP_LEVEL_KEYS:
            continue
        raise ConfigurationError(
            f"unknown config key [{key}]; see the Configuration Reference at "
            f"{DOCS_URL}/configuration.md#configuration-reference"
        )
    msb_raw = config.get("msb")
    if msb_raw is not None and not isinstance(msb_raw, dict):
        raise ConfigurationError("msb must be a table")
    msb_raw = msb_raw or {}
    for key in msb_raw:
        if key in MSB_TABLE_KEYS:
            continue
        if key in MSB_MOVED_KEYS:
            raise ConfigurationError(
                f"msb.{key} is not supported; use {MSB_MOVED_KEYS[key]}"
            )
        raise ConfigurationError(
            f"msb.{key} is not a supported key; allowed: "
            f"{', '.join(sorted(MSB_TABLE_KEYS))}"
        )
    binary = msb_raw.get("binary")
    if binary is not None and not isinstance(binary, str):
        raise ConfigurationError("msb.binary must be a string")
    mounts = _parse_string_dict(msb_raw.get("mounts"), "msb.mounts") or dict(
        DEFAULT_MOUNTS
    )
    _require_canonical_workspace_mount(mounts)
    level, log_file = _parse_logging(config.get("logging"))
    git = _parse_git(config.get("git"))
    return AgentCircusConfig(
        binary=binary,
        project=_parse_project(config.get("project")),
        image=_parse_image(config.get("image")),
        sandbox=_parse_sandbox(msb_raw.get("sandbox")),
        network=_parse_network(msb_raw.get("network")),
        skills=_parse_skills(config.get("skills")),
        agent=_parse_agent(config.get("agent")),
        tracing=_parse_tracing(config.get("tracing")),
        mounts=mounts,
        additional_dirs=_parse_additional_dirs(config.get("additional_dirs")),
        port_forwards=_parse_port_forwards(config.get("port_forwards")),
        daemons=_parse_daemons(config.get("daemons")),
        data_stores=_parse_data_stores(config.get("data_stores")),
        hooks=_parse_hooks(config.get("hooks")),
        env=_parse_env(config.get("env")),
        env_passthrough=_parse_env_passthrough(config.get("env_passthrough")),
        git_worktree_mirror=(
            git.worktree_mirror if git is not None else DEFAULT_WORKTREE_MIRROR
        ),
        git_worktree_mirror_explicit=(
            git.worktree_mirror_explicit if git is not None else False
        ),
        git=git,
        uv=_parse_uv(config.get("uv")),
        harnesses=_parse_harnesses(config.get("harnesses")),
        shadow=parse_shadow_paths(config.get("shadow")),
        ssh=_parse_ssh(config.get("ssh")),
        hosts=_parse_hosts(config.get("hosts")),
        logging_level=level,
        logging_file=log_file,
    )


def apply_worktree_mirror_default(
    config: AgentCircusConfig, workspace: Path
) -> AgentCircusConfig:
    """Turn off a default worktree mirror that cannot be mounted.

    The mirror mounts the workspace at its host path. When that path is
    already a guest mount target (for example a workspace whose host path
    is ``/workspace``) or an ``additional_dirs`` target, or is ``/``, a
    default mirror is turned off with an INFO message. An explicit
    ``worktree_mirror = true`` is returned unchanged, so
    :func:`effective_mounts` still reports the conflict.

    :param config: Parsed configuration.
    :param workspace: Workspace directory (absolute host path).
    :returns: The configuration, with the mirror turned off if needed.
    """
    if not config.git_worktree_mirror or config.git_worktree_mirror_explicit:
        return config
    host = str(workspace)
    targets = {
        guest.split(":", 1)[0]
        for guest in resolve_mounts(config.mounts, workspace).values()
    }
    targets.update(
        f"{ADDITIONAL_DIRS_GUEST_BASE}/{entry.name}" for entry in config.additional_dirs
    )
    if host == "/" or host in targets:
        logger.info(
            "Not mounting the git worktree mirror: the workspace path %s is "
            "already used in the sandbox. Set [git] worktree_mirror = false "
            "to silence this message.",
            host,
        )
        return replace(config, git_worktree_mirror=False)
    return config


def load_user_skills_config(
    environ: dict[str, str] | None = None,
) -> SkillsConfig:
    """Read ``[skills]`` from the user-global config only.

    The system skill store is the same for all projects, so the project
    config is deliberately not consulted (a ``[skills]`` table there
    raises; see :func:`_reject_project_skills`). Reading ``[skills]``
    from the merged layers would also lose the distinction between the
    two files, because the merge cannot tell where a key came from.

    :param environ: Environment mapping for the XDG lookup.
    :returns: Parsed skills settings; the default when there is no user
        config file.
    """
    path = get_user_config_path(environ)
    if not path.is_file():
        return SkillsConfig()
    document = _load_toml(path)
    return _parse_skills(document.get("skills"))


def _reject_project_skills(
    workspace: Path, environ: dict[str, str] | None = None
) -> None:
    """Raise when the project config tries to set ``[skills]``.

    A malformed project config is reported by the normal load, so only
    a parseable document is checked here.

    :param workspace: Workspace directory holding the project config.
    :param environ: Environment mapping for the XDG lookup.
    :raises ConfigurationError: If the project config sets ``[skills]``.
    """
    project_path = get_project_config_path(workspace)
    if not project_path.is_file():
        return
    try:
        document = _load_toml(project_path)
    except ConfigurationError:
        return
    if "skills" in document:
        raise ConfigurationError(
            f"[skills] in {project_path} is not supported. Set it in the "
            f"user config {get_user_config_path(environ)}; the system skill "
            "store is the same for all projects."
        )


def load_config(
    workspace: Path, environ: dict[str, str] | None = None
) -> AgentCircusConfig:
    """Load, merge, and validate agent-circus configuration.

    ``[skills]`` is taken from the user-global config only (see
    :func:`load_user_skills_config`); a ``[skills]`` table in the
    project config raises. Shortcoming: the project
    file is read twice per ``load_config`` (here and in
    :func:`read_config_layers`); the files are small.

    :param workspace: Workspace directory.
    :param environ: Environment mapping for the XDG lookup.
    :returns: Resolved configuration.
    :raises ConfigurationError: If a config file is invalid.
    """
    _reject_project_skills(workspace, environ)
    warn_legacy_deploy_mode(workspace)
    config = apply_worktree_mirror_default(
        parse_config(read_config_layers(workspace, environ)), workspace
    )
    return replace(config, skills=load_user_skills_config(environ))
