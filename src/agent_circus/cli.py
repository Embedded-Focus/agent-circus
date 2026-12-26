"""Main CLI entry point for agent-circus."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import webbrowser
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from . import __version__
from . import doctor as doctor_module
from .base_image import (
    PullPolicy,
    StoredBase,
    ensure_stored_base,
    obtain_base,
    stored_base,
)
from .composite import (
    PreparedImage,
    current_composite_tag,
    current_layer_keys,
    outdated_agent_circus_images,
    prepare_composite_image,
)
from .composite_index import (
    default_composite_index_path,
    load_composite_index,
)
from .config import (
    ADDITIONAL_DIRS_GUEST_BASE,
    DATA_VOLUME_INFIX,
    DEFAULT_INIT,
    DEFAULT_PORT_HOST,
    DEFAULT_PROXY_PORT,
    DEFAULT_WORKDIR,
    DOCKERD_SHUTDOWN_TIMEOUT_ENV_VAR,
    DOCS_URL,
    GUEST_HOME,
    HOOK_NAMES,
    INIT_NONE,
    PROXY_DOMAIN,
    PROXY_PORT_ENV_VAR,
    ROUTER_GUEST_PORT,
    SSH_AGENT_VSOCK_PORT,
    AgentCircusConfig,
    DaemonConfig,
    DataStoreConfig,
    HookConfig,
    PortForward,
    data_volume_name,
    docker_enabled,
    docker_volume_name_for_sandbox,
    effective_mounts,
    ensure_shadow_source_file,
    exposed_routes,
    guest_paths_overlap,
    load_config,
    load_hook_script,
    proxy_url,
    resolve_agent_workdir,
    resolve_mounts,
    resolve_proxy_port,
    resolve_shadow_masks,
    sandbox_name_for_workspace,
)
from .daemons import (
    EXIT_SVSCAN_NOT_READY,
    SVSCAN_WAIT_INTERVAL_S,
    SVSCAN_WAIT_TRIES,
    build_install_script,
    build_logs_command,
    build_port_wait_script,
    build_restart_script,
    build_start_script,
    build_status_script,
    build_stop_all_script,
    build_stop_script,
    encode_env_files,
    format_duration,
    parse_status_output,
)
from .dashboard import DashboardCollector
from .dashboard_http import DashboardApp
from .doctor import skill_link_inputs
from .drift import (
    data_store_drift_problems,
    disk_drift_problems,
    host_cas_drift,
    missing_agent_config_mounts,
    missing_agent_skill_mounts,
    port_forwards_match,
    shadow_mask_problems,
    worktree_mirror_mount_missing,
)
from .envs import merged_env, parse_env_assignments, uv_project_environment
from .exceptions import (
    AgentCircusError,
    BaseChangeDeclined,
    ConfigurationError,
    HarnessError,
    HarnessInstallError,
    MsbCommandError,
    OciError,
)
from .exec_ import (
    S6_PID1_COMM,
    SSH_AGENT_PROBE_ENV,
    exec_command_with_env,
    host_cas_probe_command,
    install_executable_command,
    prepare_ssh_dir_command,
    repair_codex_daemon_command,
    ssh_agent_probe_command,
    write_claude_trust_command,
    write_gitconfig_command,
    write_hosts_command,
    write_maki_trust_command,
    write_trust_command,
)
from .gitconfig import (
    GIT_GUEST_HOST_CONFIG,
    GIT_GUEST_SIGNING_KEY,
    check_ssh_public_key,
    render_managed_gitconfig,
    resolve_host_gitconfig,
)
from .gitworktree import (
    GIT_WRAPPER_GUEST_PATH,
    SANDBOX_WORKTREES_DIR,
    ensure_not_linked_worktree,
    ensure_sandbox_worktrees_dir,
    find_missing_worktrees,
    git_wrapper_script,
    has_sandbox_worktrees,
    repair_guest_path_worktrees,
)
from .harness import (
    HarnessSource,
    SelectedHarnesses,
    SettingDefinition,
    agent_config_file_copies,
    collect_sandbox_mounts,
    harness_locations,
    missing_harness_config_dir,
    resolve_agent_config_mounts,
    resolve_agent_skill_mounts,
    resolve_harness_settings,
    select_harnesses,
    with_harnesses,
)
from .harness_installer import harness_installer_lock_path, install_layers
from .harness_scaffold import create_harness_definition
from .hooks import (
    EXIT_RUNNER_FAILED,
    EXIT_TIMEOUT,
    HARNESS_HOOK_PREFIX,
    build_check_env,
    build_check_script,
    build_run_env,
    hook_key_hash,
    log_path,
    parse_check_output,
)
from .hooks import build_logs_command as build_hook_logs_command
from .hooks import build_run_args as build_hook_run_args
from .hooks import build_status_script as build_hook_status_script
from .hooks import parse_status_output as parse_hook_status_output
from .hostports import can_bind, find_occupied_ports, pick_free_port
from .hosts import (
    loopback_names,
    read_hosts_file,
    render_host_block,
    select_host_lines,
    validate_host_lines,
)
from .images import (
    ImageEntry,
    build_image_list_args,
    build_image_remove_args,
    parse_image_entries,
    parse_image_list_output,
)
from .layers import LayerCache, harness_statuses, layer_cache_dir
from .logs import (
    GUEST_LOG_SOURCES,
    KERNEL_SOURCE,
    LogSource,
    build_follow_logs_script,
    build_log_files_script,
    build_logs_script,
    build_plain_follow_script,
    log_label,
    normalize_log_line,
    parse_log_files_output,
    resolve_log_sources,
)
from .msb import (
    MsbInvoker,
    check_version,
    kvm_access_problem,
    probe_version,
    resolve_msb_binary,
)
from .msb_sdk import (
    TRUST_HOST_CAS_LABEL,
    ExecOutcome,
    MsbGateway,
    create_gateway,
    run_async,
)
from .oci.blobs import BlobCache, default_blob_cache_dir
from .oci.platform import host_platform
from .oci.state import default_state_path, load_base_state
from .project_init import write_project_config
from .projects import (
    ProjectIdentity,
    ProjectTarget,
    classify_project_sandbox,
    find_sandbox_entry,
    project_name_from_sandbox_name,
    project_root_mount_sources,
    require_valid_project_sandbox,
    resolve_named_project_target,
    resolve_project_identity,
    resolve_workspace_project_target,
    verify_workspace_ownership,
)
from .proxy import RouterResolver, serve
from .proxy_stats import ConnectionTracker
from .prune import (
    PruneInputs,
    PrunePlan,
    PruneResult,
    format_size,
    image_label,
    plan_prune,
    run_prune,
)
from .ps import ProjectStatus, format_project_json, format_project_table
from .public_url import PublicUrl, parse_public_url
from .router import (
    EXIT_NO_PYTHON,
    build_router_install_script,
    encode_router_script,
)
from .sandbox import (
    SandboxInfo,
    VolumeInfo,
    build_inspect_args,
    build_volume_remove_args,
    parse_inspect_bind_mounts,
    parse_inspect_disk_config,
    parse_inspect_mask_mounts,
    parse_inspect_named_volumes,
    parse_inspect_ports,
    parse_inspect_ports_ordered,
    parse_root_disk_spec,
    parse_size_mib,
    router_forward,
    sandbox_image,
)
from .skills import (
    find_broken_skill_links,
)
from .skills_installer import InstallerError, installer_lock, run_skills_installer
from .ssh_agent import (
    refresh_agent_link,
    ssh_file_copies,
    ssh_sandbox_env,
)
from .system_skills import (
    resolve_system_skill_mounts,
    system_skills_store,
)
from .tracing import TraceSession
from .utils import setup_logging
from .volumes import format_capacity, format_volume_json, format_volume_table
from .webshell import (
    SHELL_SCRIPT,
    ShellLaunch,
    ShellManager,
    ShellProcess,
    load_or_create_shell_token,
    read_shell_token,
    shell_launch_for_workspace,
    shell_token_path,
)

app = typer.Typer(
    name="agent-circus",
    help="Manage AI coding-agent sandboxes with Microsandbox.",
    no_args_is_help=True,
)

daemon_app = typer.Typer(
    help="Start, stop, restart and read the logs of a configured daemon.",
    no_args_is_help=True,
)
app.add_typer(daemon_app, name="daemon")

hook_app = typer.Typer(
    help="Run a project hook or read its log.",
    no_args_is_help=True,
)
app.add_typer(hook_app, name="hook")

harness_app = typer.Typer(
    help="Install, list, and create harness definitions and layers.",
    no_args_is_help=True,
)
app.add_typer(harness_app, name="harness")

image_app = typer.Typer(
    help="Pull the base image and remove unused images and layers.",
    no_args_is_help=True,
)
app.add_typer(image_app, name="image")

logger = logging.getLogger(__name__)

#: Attempts the dockerd readiness probe makes before giving up.
DOCKERD_PROBE_ATTEMPTS = 20

#: Seconds to wait for one dockerd probe attempt before retrying.
DOCKERD_PROBE_DELAY = 1.5

#: Retry budget for the ``ssh-add -l`` probe while the guest bridge starts.
SSH_AGENT_PROBE_ATTEMPTS = 10
SSH_AGENT_PROBE_DELAY = 0.5

#: Seconds between ``msb list`` polls while waiting for an s6 shutdown.
STOP_POLL_INTERVAL = 0.5

#: Seconds the best-effort guest ``sync`` before a stop may take. Short,
#: so a stuck guest delays the stop by at most this.
STOP_SYNC_TIMEOUT_S = 5.0

#: Seconds the clean stop before a removal gets in addition to
#: ``stop_timeout``. It covers the stop of the daemons and the sync.
REMOVE_STOP_MARGIN_S = 30.0

#: Seconds agent-circus waits for an autostarted daemon's port to open.
DAEMON_READY_TIMEOUT = 30

#: Seconds a streaming cleanup waits after SIGTERM before SIGKILL.
_STREAM_CLEANUP_TIMEOUT_S = 5.0


def _monotonic() -> float:
    """Return :func:`time.monotonic`; indirection eases test patching."""
    return time.monotonic()


#: Log file used by ``exec --acp`` when neither ``--log-file`` nor the
#: ``[logging]`` config selects one. ACP mode never writes logs to stderr
#: (the ACP backend treats any stderr output as an API error), so a file
#: is mandatory; the default keeps the logs in a predictable place.
DEFAULT_ACP_LOG_FILE = Path(tempfile.gettempdir()) / "agent-circus-acp.log"


def _configure_acp_logging(settings: object) -> None:
    """Reconfigure logging for ACP mode: log file only, never stderr.

    Must run before any config load or sandbox probe so that their
    warnings stay off stderr. Fatal errors that immediately precede a
    ``typer.Exit`` keep using ``typer.echo(..., err=True)``: the process
    is about to die anyway, and the backend should surface the reason.

    :param settings: Value of ``ctx.obj`` as set by the ``main`` callback
        (a dict with ``log_level`` and ``log_file`` keys).
    """
    options = settings if isinstance(settings, dict) else {}
    level = options.get("log_level") or "INFO"
    log_file = options.get("log_file") or DEFAULT_ACP_LOG_FILE
    setup_logging(level=str(level), log_file=Path(log_file), to_stderr=False)


def _acp_stderr_log_path(settings: object) -> Path:
    """Return the log file that receives guest stderr in ACP mode.

    The same file the ACP logging writes: the guest's stderr events
    join the agent-circus log lines, and the terminal stays clean (the
    ACP backend treats stderr as an error channel).

    :param settings: Value of ``ctx.obj`` as set by the ``main``
        callback.
    :returns: The log file path.
    """
    options = settings if isinstance(settings, dict) else {}
    return Path(options.get("log_file") or DEFAULT_ACP_LOG_FILE)


@app.callback()
def main(
    ctx: typer.Context,
    log_level: Annotated[
        str | None,
        typer.Option(
            "--log-level",
            envvar="LOGLEVEL",
            help="Set the log level (DEBUG, INFO, WARNING, ERROR, CRITICAL).",
        ),
    ] = None,
    log_file: Annotated[
        Path | None,
        typer.Option(
            "--log-file",
            envvar="LOGFILE",
            help=(
                "Path to a log file. Logs are written to stderr and this "
                "file; in ACP mode (exec --acp) only to this file."
            ),
        ),
    ] = None,
) -> None:
    """Manage AI coding-agent sandboxes with Microsandbox."""
    # The workspace option is per-command, so fall back to the current
    # directory for the [logging] defaults. A malformed config must not
    # break unrelated commands; the invoked command surfaces the error.
    if log_level is None or log_file is None:
        config_logger = logging.getLogger("agent_circus.config")
        # Silence config warnings from this probe load; the command's own
        # config load re-emits them to the fully configured handlers
        # (otherwise they would run through the last-resort handler to
        # stderr before setup_logging has been called).
        config_logger.disabled = True
        try:
            config = load_config(Path("."))
        except AgentCircusError:
            config = None
        finally:
            config_logger.disabled = False
        if config is not None:
            log_level = log_level or config.logging_level
            log_file = log_file or (
                Path(config.logging_file) if config.logging_file else None
            )
    setup_logging(level=log_level or "INFO", log_file=log_file)
    # Resolved settings for commands that must reconfigure logging
    # (exec --acp switches to file-only); obj propagates to subcommands.
    ctx.obj = {"log_level": log_level or "INFO", "log_file": log_file}


@app.command()
def init(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help="Project name. Default: the sanitized directory name.",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Replace an existing .agent-circus/config.toml.",
        ),
    ] = False,
    shadow: Annotated[
        list[str] | None,
        typer.Option(
            "--shadow",
            help="Workspace-relative file to hide from agents in the sandbox "
            "(repeatable). The file must already exist.",
        ),
    ] = None,
) -> None:
    """Write a starter .agent-circus/config.toml into the project."""
    try:
        config_path, project_name = write_project_config(
            workspace, name, force, shadow=shadow
        )
    except ConfigurationError as e:
        print(f"Error: {e}")
        raise typer.Exit(code=1) from e
    print(f"Created {config_path.resolve()} with project name {project_name}.")
    print("Edit the file, then run: agent-circus up")


@app.command()
def version(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    msb_path: Annotated[
        bool,
        typer.Option(
            "--msb-path",
            help="Print only the resolved msb binary path (for scripts).",
        ),
    ] = False,
) -> None:
    """Show agent-circus and msb versions, and verify they match."""
    config = load_config(workspace)
    try:
        binary = resolve_msb_binary(config.binary)
    except AgentCircusError as e:
        print(f"msb binary: not usable ({e})")
        raise typer.Exit(code=1) from e
    if msb_path:
        print(binary)
        return
    print(f"agent-circus {__version__}")
    print(f"msb binary: {binary}")
    actual = check_version(binary)
    print(f"msb version: {actual or 'unknown'}")


@app.command(
    name="msb",
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
        "help_option_names": [],
        "allow_interspersed_args": False,
    },
)
def msb_(
    ctx: typer.Context,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help=(
                "Workspace directory path. Read only when it comes before "
                "the msb arguments; everything after 'msb' belongs to msb."
            ),
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Run the resolved msb binary with the given arguments.

    Everything after 'msb' goes to msb unchanged, including --help; msb
    commands use the internal sandbox name agents-<project>. The binary
    is the same one all other commands use: MSB_PATH, then [msb]
    binary from the configuration, then the bundled binary. MSB_PATH
    and [msb] binary together must name the same file. The command
    replaces its own process with msb, so msb gets the signals and the
    terminal and sets the exit code. An invalid configuration does not
    block the command; the default binary search (bundled binary, then
    ``msb`` on ``PATH``) applies then.
    """
    try:
        config = load_config(workspace)
    except AgentCircusError as e:
        logger.warning(
            "Ignoring the agent-circus configuration because it is invalid: "
            "%s. Using the default msb binary.",
            e,
        )
        configured_binary = None
    else:
        configured_binary = config.binary
    try:
        binary = resolve_msb_binary(configured_binary)
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    # os.execv does not flush Python buffers, so unflushed text is lost.
    sys.stdout.flush()
    sys.stderr.flush()
    for handler in logging.getLogger().handlers:
        handler.flush()
    try:
        os.execv(binary, [str(binary), *ctx.args])
    except OSError as e:
        typer.echo(f"Error: cannot run {binary}: {e.strerror}", err=True)
        raise typer.Exit(code=1) from e


@app.command()
def doctor(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            help="Add safe diagnostic detail (never secret values).",
        ),
    ] = False,
    format_: Annotated[
        str,
        typer.Option(
            "--format",
            help="Output format: text (default) or json.",
        ),
    ] = "text",
) -> None:
    """Check workspace, configuration, and sandbox health (read-only).

    Doctor changes nothing: it reads files, probes ports, runs read-only
    msb commands, and runs small fixed probes in a running sandbox.
    Every problem comes with a remedy, but doctor does not apply it.

    Exit code 0 means no failed check; exit code 1 means at least one
    check failed. Warnings and skipped checks alone keep exit code 0.

    For scripts and bug reports use --format json. It prints one JSON
    document and nothing else.

    Examples:
        agent-circus doctor
        agent-circus doctor --verbose
        agent-circus doctor --format json
    """
    if format_ not in ("text", "json"):
        raise typer.BadParameter(
            f"unsupported --format {format_!r} (expected text or json)"
        )
    context = doctor_module.build_context(workspace, verbose=verbose)
    results = run_async(doctor_module.collect_results(context))
    report = doctor_module.DoctorReport(results=results)
    if format_ == "json":
        print(json.dumps(report.to_json(), indent=2))
    else:
        print(report.to_text())
    if not report.ok:
        raise typer.Exit(code=1)


def _list_sandboxes(gateway: MsbGateway, *, running_only: bool) -> list[SandboxInfo]:
    """List the sandboxes through the gateway (sync wrapper).

    :param gateway: The SDK gateway.
    :param running_only: Restrict the query to running sandboxes.
    :returns: Sandbox entries.
    :raises AgentCircusError: If the gateway list fails.
    """
    return run_async(gateway.list_sandboxes(running_only=running_only))


@app.command(name="ps")
def ps(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    show_all: Annotated[
        bool,
        typer.Option(
            "--all",
            "-a",
            help="Show every agent-circus project on this host, not only "
            "this workspace's.",
        ),
    ] = False,
    running_only: Annotated[
        bool,
        typer.Option(
            "--running",
            help="Only list running projects (default: all states).",
        ),
    ] = False,
    format_: Annotated[
        str,
        typer.Option(
            "--format",
            help="Output format: table (docker compose ps style) or json.",
        ),
    ] = "table",
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Only print project names, one per line.",
        ),
    ] = False,
) -> None:
    """Show project status for this workspace (or all projects).

    Projects are the public identities; plain Microsandbox VMs without a
    valid agent-circus project root mount are never listed. By default
    only this workspace's project is shown, in any state. ``--all``
    lists every agent-circus project on this host.

    The table output mirrors ``docker compose ps``. For scripts use
    ``--format json`` or ``--quiet``; both stay silent when no project
    matches.

    Examples:
        agent-circus ps                       # Table for this workspace
        agent-circus ps --all                 # Every agent-circus project
        agent-circus ps --running             # Only running projects
        agent-circus ps --format json         # Machine-readable output
        agent-circus ps --all --quiet | xargs agent-circus rm -f
    """
    if format_ not in ("table", "json"):
        print(f"Error: unsupported --format {format_!r} (expected table or json)")
        raise typer.Exit(code=1)

    config, _invoker = _resolve_invoker(workspace)
    identity = resolve_project_identity(config, workspace)
    try:
        selected = run_async(
            _ps_via_sdk(
                config.binary,
                identity,
                workspace,
                show_all=show_all,
                running_only=running_only,
            )
        )
    except AgentCircusError as e:
        print(f"Error: {e}")
        raise typer.Exit(code=1) from e

    # Machine-readable formats stay parseable: no prose on stdout.
    if quiet:
        for project in selected:
            print(project.project_name)
        return

    if format_ == "json":
        print(format_project_json(selected))
        return

    # Mirror docker compose ps: an empty selection still prints the
    # header row.
    print(format_project_table(selected))


def _project_status_from_inspect(
    entry: SandboxInfo, inspect_output: str
) -> ProjectStatus | None:
    """Build the project status of one sandbox from its inspect output.

    The same inspect result classifies the sandbox and provides the
    ports, so each candidate VM is inspected at most once. A sandbox
    that is not a valid agent-circus project yields ``None``.

    :param entry: The ``msb list`` entry of the candidate.
    :param inspect_output: Raw stdout of its ``msb inspect`` call.
    :returns: The project status, or ``None`` when the sandbox is not a
        valid agent-circus project.
    :raises ConfigurationError: If the inspect output cannot be parsed.
    """
    binds = parse_inspect_bind_mounts(inspect_output)
    identity = classify_project_sandbox(entry.name, binds)
    if identity is None:
        return None
    sources = project_root_mount_sources(binds)
    return ProjectStatus(
        project_name=identity.project_name,
        sandbox_name=identity.sandbox_name,
        workspace=Path(sources[0]),
        status=entry.status,
        id=entry.id,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
        ports=tuple(parse_inspect_ports_ordered(inspect_output)),
    )


async def _collect_all_project_statuses(
    gateway: MsbGateway, sandboxes: list[SandboxInfo]
) -> list[ProjectStatus]:
    """Classify every listed sandbox into project statuses via the SDK.

    The saved
    config comes from the gateway.

    :param gateway: The SDK gateway.
    :param sandboxes: Gateway list entries.
    :returns: Statuses of valid agent-circus projects, in list order.
    """
    statuses: list[ProjectStatus] = []
    for entry in sandboxes:
        if project_name_from_sandbox_name(entry.name) is None:
            continue
        try:
            inspect_output = await gateway.saved_config(entry.name)
            status = _project_status_from_inspect(entry, inspect_output)
        except AgentCircusError as e:
            typer.echo(
                f"Warning: excluding sandbox {entry.name}: {e}",
                err=True,
            )
            continue
        if status is not None:
            statuses.append(status)
    return statuses


async def _collect_workspace_project_status(
    gateway: MsbGateway,
    identity: ProjectIdentity,
    workspace: Path,
    sandboxes: list[SandboxInfo],
) -> list[ProjectStatus]:
    """Build the current workspace's project status via the SDK.

    The saved
    config comes from the gateway.

    :param gateway: The SDK gateway.
    :param identity: Project identity of the current workspace.
    :param workspace: Workspace the command runs for.
    :param sandboxes: Gateway list entries.
    :returns: Zero or one status.
    :raises AgentCircusError: If the sandbox exists but its inspection,
        classification, or workspace ownership fails.
    """
    entry = next((s for s in sandboxes if s.name == identity.sandbox_name), None)
    if entry is None:
        return []
    inspect_output = await gateway.saved_config(identity.sandbox_name)
    target = require_valid_project_sandbox(identity, inspect_output, workspace)
    verify_workspace_ownership(
        identity, target.current_workspace, target.recorded_workspace
    )
    status = _project_status_from_inspect(entry, inspect_output)
    return [status] if status is not None else []


def _boot_settings_sdk(
    config: AgentCircusConfig,
    workspace: Path,
    link: Path | None,
    *,
    image: str,
    sandbox_mounts: list[tuple[str, str]],
    shadow_masks: list[tuple[str, str]],
    port_forwards: tuple[PortForward, ...] | list[PortForward],
    docker_volume: str | None,
    uv_environment: str | None,
    data_volumes: Sequence[tuple[str, str, int]] = (),
) -> dict[str, Any]:
    """Map the boot settings to the gateway's ``boot()`` arguments.

    The same inputs :func:`agent_circus.sandbox.build_run_args` turns
    into argv, parsed into the typed values the gateway maps further
    into the SDK shapes. Parsing failures fail loudly (see the gateway
    docstring): a setting the SDK cannot express must not boot with a
    different shape than the binary backend would send.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :param link: Host agent link path for the vsock route, or ``None``.
    :param image: Image reference to boot.
    :param sandbox_mounts: ``(host, guest spec)`` directory shares.
    :param shadow_masks: ``(host file, guest path)`` single-file binds.
    :param port_forwards: Port forwards to publish.
    :param docker_volume: Persistent docker volume name, or ``None``.
    :param uv_environment: ``UV_PROJECT_ENVIRONMENT`` value, or ``None``.
    :param data_volumes: ``(volume name, guest path, size in MiB)``
        tuples for the data stores.
    :returns: Keyword arguments for :meth:`MsbGateway.boot`.
    :raises ConfigurationError: If a setting cannot be parsed.
    """
    mounts: list[tuple[str, str, bool]] = []
    for host, guest_spec in sandbox_mounts:
        guest, _, options = guest_spec.partition(":")
        if options not in ("", "ro", "rw"):
            raise ConfigurationError(
                f"Unsupported mount options {options!r} on {guest!r}; the "
                "SDK backend knows ro and rw"
            )
        mounts.append((host, guest, options == "ro"))
    # Shadow masks are always read-only, like the binary path's ":ro"
    # suffix. Every mask shares one host file (shadow_source_file), so
    # a guest write would leak into every other sandbox's masks.
    for host, guest in shadow_masks:
        mounts.append((host, guest, True))
    memory_mib = parse_size_mib(config.sandbox.memory)
    if memory_mib is None:
        raise ConfigurationError(
            f"Cannot parse msb.sandbox.memory {config.sandbox.memory!r} as a size"
        )
    root_disk_kind, root_disk_size_mib = (
        parse_root_disk_spec(config.sandbox.root_disk)
        if config.sandbox.root_disk
        else (None, None)
    )
    if config.sandbox.root_disk and root_disk_kind is None:
        raise ConfigurationError(
            f"Root disk spec {config.sandbox.root_disk!r} cannot be "
            "mapped on the sdk backend; use a size (16G) or a "
            "flat:/tmpfs: prefix"
        )
    docker_disk_mib = (
        parse_size_mib(config.sandbox.docker_disk)
        if config.sandbox.docker_disk
        else None
    )
    if config.sandbox.docker_disk and docker_disk_mib is None:
        raise ConfigurationError(
            f"Cannot parse msb.sandbox.docker_disk "
            f"{config.sandbox.docker_disk!r} as a size"
        )
    env = {
        **({"UV_PROJECT_ENVIRONMENT": uv_environment} if uv_environment else {}),
        **_sandbox_creation_env(config.env),
        DOCKERD_SHUTDOWN_TIMEOUT_ENV_VAR: str(config.sandbox.docker_stop_timeout),
        **(ssh_sandbox_env() if link else {}),
    }
    vsock = {str(link): SSH_AGENT_VSOCK_PORT} if link else None
    return {
        "image": image,
        "memory_mib": memory_mib,
        "cpus": config.sandbox.cpus,
        "mounts": mounts,
        "docker_disk_mib": docker_disk_mib,
        "docker_volume": docker_volume,
        "data_volumes": list(data_volumes),
        "network_mode": config.network.mode,
        "ports": [
            (f.host, f.host_port, f.guest_port, f.protocol) for f in port_forwards
        ],
        "env": env,
        "workdir": resolve_agent_workdir(config, workspace),
        "root_disk_kind": root_disk_kind,
        "root_disk_size_mib": root_disk_size_mib,
        "init": (None if config.sandbox.init == INIT_NONE else config.sandbox.init),
        "trust_host_cas": config.network.trust_host_cas,
        "vsock": vsock,
    }


async def _boot_via_sdk(
    config: AgentCircusConfig,
    workspace: Path,
    name: str,
    link: Path | None,
    *,
    image: str,
    sandbox_mounts: list[tuple[str, str]],
    shadow_masks: list[tuple[str, str]],
    port_forwards: tuple[PortForward, ...] | list[PortForward],
    docker_volume: str | None,
    uv_environment: str | None,
    data_volumes: Sequence[tuple[str, str, int]] = (),
) -> None:
    """Create and boot the sandbox through the SDK gateway.

    One coroutine per command keeps the one-``run_async`` rule.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :param name: Internal sandbox name (``agents-<project>``).
    :param link: Host agent link path for the vsock route, or ``None``.
    :param image: Image reference to boot.
    :param sandbox_mounts: ``(host, guest spec)`` directory shares.
    :param shadow_masks: ``(host file, guest spec)`` single-file binds.
    :param port_forwards: Port forwards to publish.
    :param docker_volume: Persistent docker volume name, or ``None``.
    :param uv_environment: ``UV_PROJECT_ENVIRONMENT`` value, or ``None``.
    :param data_volumes: ``(volume name, guest path, size in MiB)``
        tuples for the data stores.
    :raises ConfigurationError: If a setting cannot be mapped.
    :raises AgentCircusError: If the boot fails. A boot that failed
        because a disk volume is attached to another running sandbox
        leaves no half-created sandbox behind: the failed sandbox is
        removed best effort before the error re-raises.
    """
    gateway = create_gateway(config.binary)
    try:
        await gateway.boot(
            name,
            **_boot_settings_sdk(
                config,
                workspace,
                link,
                image=image,
                sandbox_mounts=sandbox_mounts,
                shadow_masks=shadow_masks,
                port_forwards=port_forwards,
                docker_volume=docker_volume,
                uv_environment=uv_environment,
                data_volumes=data_volumes,
            ),
        )
    except MsbCommandError as e:
        if "already attached" in str(e):
            logger.debug(
                "Removing the half-created sandbox %s after a disk volume "
                "refused to attach",
                name,
            )
            try:
                await gateway.remove(name, force=True)
            except AgentCircusError as cleanup_error:
                logger.debug(
                    "Removing the half-created sandbox %s failed: %s",
                    name,
                    cleanup_error,
                )
        raise


async def _ps_via_sdk(
    config_binary: str | None,
    identity: ProjectIdentity,
    workspace: Path,
    *,
    show_all: bool,
    running_only: bool,
) -> list[ProjectStatus]:
    """Collect the ``ps`` statuses through the SDK gateway.

    The whole command runs in this one coroutine, so the command keeps
    the one-``run_async`` rule (see the plan's "Async rules").

    :param config_binary: Configured ``[msb] binary`` setting.
    :param identity: Project identity of the current workspace.
    :param workspace: Workspace the command runs for.
    :param show_all: List every project on the host.
    :param running_only: Restrict the listing to running sandboxes.
    :returns: The project statuses.
    :raises AgentCircusError: If a gateway call fails.
    """
    gateway = create_gateway(config_binary)
    sandboxes = await gateway.list_sandboxes(running_only=running_only)
    if show_all:
        return await _collect_all_project_statuses(gateway, sandboxes)
    return await _collect_workspace_project_status(
        gateway, identity, workspace, sandboxes
    )


@app.command()
def volumes(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    format_: Annotated[
        str,
        typer.Option(
            "--format",
            help="Output format: table or json.",
        ),
    ] = "table",
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Only print volume names, one per line.",
        ),
    ] = False,
) -> None:
    """List Microsandbox volumes (including persistent docker volumes).

    Volumes are host-level msb resources, so every volume msb knows
    about is listed; there is no per-workspace filter. This workspace's
    persistent docker volume is named ``agents-<project>-docker`` (see
    ``agent-circus ps`` for the project name).

    Only ``agents-<project>-docker`` volumes hold the docker images
    and container data of one workspace, kept after the sandbox is
    removed; deleting such a volume deletes that data. Any other volume
    may hold different data, so check what a volume belongs to before
    deleting it with ``msb volume rm <name>``.

    Examples:
        agent-circus volumes               # Table of every msb volume
        agent-circus volumes --format json # Machine-readable output
        agent-circus volumes --quiet       # Names only, one per line
    """
    if format_ not in ("table", "json"):
        print(f"Error: unsupported --format {format_!r} (expected table or json)")
        raise typer.Exit(code=1)

    config = load_config(workspace)
    binary = resolve_msb_binary(config.binary)
    check_version(binary)
    try:
        volumes = run_async(create_gateway(config.binary).list_volumes())
    except (MsbCommandError, ConfigurationError) as e:
        print(f"Error: {e}")
        raise typer.Exit(code=1) from e

    # Machine-readable formats stay parseable: no prose on stdout.
    if quiet:
        for volume in volumes:
            print(volume.name)
        return

    if format_ == "json":
        print(format_volume_json(volumes))
        return

    # Mirror ps: an empty selection still prints the header row.
    print(format_volume_table(volumes))


def _resolve_invoker(workspace: Path) -> tuple[AgentCircusConfig, MsbInvoker]:
    """Load config for *workspace* and build an msb invoker.

    Configuration errors are surfaced as a clean CLI error here, so
    every command that loads the configuration reports a rejected
    setting (for example a noncanonical workspace mount) the same way,
    before any side effect.

    :param workspace: Workspace directory.
    :returns: Tuple of the parsed config and a bound invoker.
    :raises typer.Exit: With code 1 when configuration or binary
        resolution fails.
    """
    try:
        config = load_config(workspace)
        binary = resolve_msb_binary(config.binary)
        check_version(binary)
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    return config, MsbInvoker(binary)


def _dashboard_backend(config: AgentCircusConfig | None) -> MsbGateway:
    """Return the dashboard/proxy read backend.

    The dashboard collector and the proxy resolver share one gateway,
    so both read through the pinned binary in the running loop.

    :param config: Loaded configuration, or ``None`` when unreadable.
    :returns: The SDK gateway.
    :raises AgentCircusError: If the binary cannot be resolved.
    """
    return create_gateway(config.binary if config else None)


def _docker_volumes(gateway: MsbGateway) -> dict[str, VolumeInfo] | None:
    """Return existing msb volumes by name.

    :param gateway: The SDK gateway.
    :returns: Volumes keyed by name, or ``None`` when the list could not
        be read (the failure is logged at debug level).
    """
    try:
        volumes = run_async(gateway.list_volumes())
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Could not list msb volumes: %s", e)
        return None
    return {volume.name: volume for volume in volumes}


def _sandbox_data_volumes(gateway: MsbGateway, sandbox_name: str) -> list[str] | None:
    """Return the data store volumes saved in a sandbox configuration.

    Only named volumes in the sandbox's saved configuration whose names
    start with the sandbox data store prefix count. A missing or
    unreadable configuration returns ``None`` so callers keep the data.

    :param gateway: The SDK gateway.
    :param sandbox_name: Internal sandbox name (``agents-<project>``).
    :returns: Sorted volume names, or ``None`` when the saved
        configuration cannot be read.
    """
    try:
        saved = run_async(gateway.saved_config(sandbox_name))
        named = parse_inspect_named_volumes(saved)
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Could not read the data store volumes of %s: %s", sandbox_name, e)
        return None
    prefix = f"{sandbox_name}{DATA_VOLUME_INFIX}"
    return sorted({name for name in named.values() if name.startswith(prefix)})


def _finish_data_volumes(
    invoker: MsbInvoker,
    volumes: list[str] | None,
    project_name: str,
    *,
    delete: bool,
) -> bool:
    """Report or delete the data store volumes of a removed sandbox.

    :param invoker: Invoker bound to the resolved msb binary.
    :param volumes: Result of :func:`_sandbox_data_volumes` taken before
        removal, or ``None`` when it could not be read.
    :param project_name: Public project name for the warning.
    :param delete: Delete the volumes instead of keeping them.
    :returns: ``True`` when the command can exit successfully; ``False``
        when a requested deletion failed or the volumes were unreadable.
    """
    if volumes is None:
        typer.echo(
            f"Warning: could not read which data stores {project_name} used. "
            "No data store was deleted. List all volumes with: agent-circus volumes",
            err=True,
        )
        return not delete
    ok = True
    for volume in volumes:
        if not delete:
            typer.echo(
                f"Kept data store volume {volume}. Delete it with: "
                f"agent-circus msb volume rm {volume}"
            )
            continue
        try:
            invoker.run(build_volume_remove_args(volume))
        except AgentCircusError as e:
            typer.echo(
                f"Error: could not delete data store volume {volume}: {e}",
                err=True,
            )
            ok = False
            continue
        typer.echo(f"✓ Deleted data store volume {volume}")
    return ok


def _finish_docker_volume(
    invoker: MsbInvoker,
    volumes: dict[str, VolumeInfo] | None,
    volume: str,
    *,
    delete: bool,
) -> None:
    """Delete or report the persistent docker volume of a removed sandbox.

    The delete runs the msb binary directly: a volume removal has no
    gateway operation, and the command already runs outside an event
    loop at this point.

    :param invoker: Invoker bound to the resolved msb binary.
    :param volumes: Result of :func:`_docker_volumes` taken before removal.
    :param volume: Docker volume name of the removed sandbox.
    :param delete: Delete the volume instead of keeping it.
    :raises typer.Exit: If deleting the volume fails.
    """
    if volumes is None or volume not in volumes:
        return
    if delete:
        try:
            invoker.run(build_volume_remove_args(volume))
        except AgentCircusError as e:
            typer.echo(f"Error: could not delete docker volume {volume}: {e}", err=True)
            raise typer.Exit(code=1) from e
        typer.echo(f"✓ Deleted docker volume {volume}")
        return
    info = volumes[volume]
    if info.capacity_bytes is None:
        size = "unknown size"
    else:
        size = format_capacity(info.capacity_bytes)
    typer.echo(
        f"Kept docker volume {volume} ({size}) with its docker images. "
        f"Delete it with: msb volume rm {volume}"
    )


@app.command()
def remove(
    names: Annotated[
        list[str] | None,
        typer.Argument(
            help=(
                "Projects to remove (host-wide). Defaults to this workspace's project."
            ),
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Skip confirmation and stop running projects before removal.",
        ),
    ] = False,
    volumes: Annotated[
        bool,
        typer.Option(
            "--volumes",
            help="Also delete the persistent docker volume (all docker images and data in it).",
        ),
    ] = False,
    data: Annotated[
        bool,
        typer.Option(
            "--data",
            help="Also delete the data stores of the project. This cannot be undone.",
        ),
    ] = False,
) -> None:
    """Remove agent-circus projects and their guest state.

    Projects are named by their public project name; internal sandbox
    names (agents-...) are rejected. Host-mounted files (e.g. the
    workspace bind mount) are not affected. With names, removal is
    host-wide and can run from any workspace. Without names, this
    workspace's project is removed and its recorded workspace must
    match. Without --force, a confirmation prompt is shown and a
    running project is not stopped. A persistent docker volume is kept
    unless --volumes is given. Data store volumes are kept unless
    --data is given.
    """
    _config, invoker = _resolve_invoker(workspace)
    try:
        if names:
            targets = [
                resolve_named_project_target(create_gateway(_config.binary), name)
                for name in names
            ]
        else:
            targets = [
                resolve_workspace_project_target(
                    create_gateway(_config.binary),
                    _config,
                    workspace,
                    require_existing=True,
                )
            ]
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    existing = _docker_volumes(create_gateway(_config.binary))
    data_volumes_by_sandbox = {
        target.identity.sandbox_name: _sandbox_data_volumes(
            create_gateway(_config.binary), target.identity.sandbox_name
        )
        for target in targets
    }

    if not force:
        _fail_on_running_targets(invoker, targets)
        described = ", ".join(_describe_project_target(target) for target in targets)
        data_names = [
            volume
            for target in targets
            for volume in (data_volumes_by_sandbox[target.identity.sandbox_name] or [])
        ]
        delete_data_names = data_names if data else []
        if volumes and not delete_data_names:
            typer.echo(
                f"This will remove project(s): {described}, "
                "and delete their persistent docker volumes."
            )
        elif delete_data_names:
            typer.echo(
                f"This will remove project(s): {described}"
                + (", and delete their persistent docker volumes" if volumes else "")
                + ", and delete these data store volumes: "
                + ", ".join(delete_data_names)
                + "."
            )
        else:
            typer.echo(f"This will remove project(s): {described}.")
        if not typer.confirm("Are you sure you want to continue?"):
            typer.echo("Aborted.")
            raise typer.Exit(code=0)

    failed = False
    for target in targets:
        sandbox_name = target.identity.sandbox_name
        if force:
            _stop_before_removal(invoker, _config, sandbox_name)
        try:
            run_async(create_gateway(_config.binary).remove(sandbox_name, force=force))
        except AgentCircusError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e
        typer.echo(f"✓ Removed project {target.identity.project_name}")
        _finish_docker_volume(
            invoker,
            existing,
            docker_volume_name_for_sandbox(sandbox_name),
            delete=volumes,
        )
        if not _finish_data_volumes(
            invoker,
            data_volumes_by_sandbox[sandbox_name],
            target.identity.project_name,
            delete=data,
        ):
            failed = True
    if failed:
        raise typer.Exit(code=1)


def _fail_on_running_targets(invoker: MsbInvoker, targets: list[ProjectTarget]) -> None:
    """Stop a removal without --force when a target project is running.

    msb refuses to remove a running sandbox and reports only its own
    error. Checking before the confirmation prompt gives a hint that
    names the fix, and no project is removed when one of several is
    running. When msb cannot list the sandboxes, the check is skipped
    and msb's own error still applies.

    :param invoker: Invoker bound to the resolved msb binary.
    :param targets: The resolved removal targets.
    :raises typer.Exit: With code 1 when a target project is running.
    """
    try:
        running = {
            entry.name
            for entry in _list_sandboxes(
                create_gateway(str(invoker.binary)), running_only=True
            )
        }
    except AgentCircusError as e:
        logger.debug("Cannot list running sandboxes before removal: %s", e)
        return
    names = [
        target.identity.project_name
        for target in targets
        if target.identity.sandbox_name in running
    ]
    if not names:
        return
    if len(names) == 1:
        subject, pronoun = f"Project {names[0]} is running", "it"
    else:
        subject, pronoun = f"Projects {', '.join(names)} are running", "them"
    typer.echo(
        f"Error: {subject}. Use 'agent-circus rm -f' to stop and remove {pronoun}.",
        err=True,
    )
    raise typer.Exit(code=1)


def _describe_project_target(target: ProjectTarget) -> str:
    """Describe a removal target for the confirmation prompt.

    :param target: The resolved project target.
    :returns: ``project (workspace: <path>)``, with an unknown marker
        when the recorded workspace is unavailable.
    """
    recorded = (
        str(target.recorded_workspace)
        if target.recorded_workspace is not None
        else "unknown"
    )
    return f"{target.identity.project_name} (workspace: {recorded})"


app.command(name="rm", hidden=True)(remove)


def _fail_on_missing_kvm_access() -> None:
    """Stop when the current user cannot read and write /dev/kvm.

    msb stops with SIGABRT and without a cause in that case, so the
    check runs before every boot or start of a sandbox.

    :raises typer.Exit: With code 1 when KVM is unusable.
    """
    problem = kvm_access_problem()
    if problem is not None:
        typer.echo(f"Error: {problem.summary} {problem.remedy}", err=True)
        raise typer.Exit(code=1)


@app.command()
def build(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    print_tag: Annotated[
        bool,
        typer.Option(
            "--print-tag",
            help="Print the image tag that build would use, then exit. Prepares nothing.",
        ),
    ] = False,
    pull: Annotated[
        str | None,
        typer.Option(
            "--pull",
            help=(
                "When to check the registry for a new base image: missing, "
                "always, or never. Overrides [image] pull."
            ),
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Accept a new base image major version without asking.",
        ),
    ] = False,
    tar_dir: Annotated[
        Path | None,
        typer.Option(
            "--tar-dir",
            help=(
                "Directory for the temporary image archive. Defaults to "
                "TMPDIR, then ~/.cache/agent-circus."
            ),
        ),
    ] = None,
) -> None:
    """Prepare the composite image for this project (no sandbox).

    Pulls the base image by the pull policy, installs the missing
    harness layers in the installer sandbox, composes the composite
    image, and loads it into msb.
    """
    if print_tag:
        # Before _resolve_invoker: the tag is computed without the
        # network and without msb.
        try:
            config = load_config(workspace)
        except AgentCircusError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e
        try:
            harnesses = select_harnesses(config.harnesses, workspace)
        except HarnessError as e:
            typer.echo(
                "Error: the image is not prepared yet. Run agent-circus build first.",
                err=True,
            )
            raise typer.Exit(code=1) from e
        tag = current_composite_tag(config, harnesses)
        if tag is None:
            typer.echo(
                "Error: the image is not prepared yet. Run agent-circus build first.",
                err=True,
            )
            raise typer.Exit(code=1)
        typer.echo(tag)
        return
    config, invoker = _resolve_invoker(workspace)
    harnesses = _select_harnesses_or_exit(config, workspace)
    tag = _prepare_image_or_exit(
        invoker,
        config,
        harnesses,
        pull=_pull_or_config(config, pull),
        assume_yes=yes,
        interactive=sys.stdin.isatty(),
        tar_dir=tar_dir,
        progress=typer.echo,
    )
    typer.echo(f"Image {tag} is ready.")


def _pull_or_config(config: AgentCircusConfig, pull: str | None) -> PullPolicy:
    """Return the pull policy from the option, else from the config.

    :param config: Resolved agent-circus configuration.
    :param pull: Value of the ``--pull`` option, or ``None``.
    :returns: The pull policy.
    :raises typer.Exit: With code 2 when the option value is invalid.
    """
    if pull is None:
        return PullPolicy(config.image.pull)
    try:
        return PullPolicy(pull)
    except ValueError as e:
        raise typer.BadParameter(
            "must be one of missing, always, never", param_hint="--pull"
        ) from e


def _major_change_confirmation(
    assume_yes: bool, interactive: bool
) -> Callable[[str, str], bool]:
    """Return the callback that decides on a base major version change.

    Shared by the commands that pull the base: ``--yes`` accepts the
    change, a terminal asks the user, and without a terminal the change
    is declined.

    :param assume_yes: Accept the change without asking (``--yes``).
    :param interactive: Ask the question on the terminal.
    :returns: The callback; it answers whether the change is accepted.
    """
    if assume_yes:
        return lambda old, new: True
    if interactive:
        return _confirm_major_change
    return lambda old, new: False


def _prepare_image_or_exit(
    invoker: MsbInvoker,
    config: AgentCircusConfig,
    harnesses: SelectedHarnesses,
    *,
    pull: PullPolicy,
    assume_yes: bool,
    interactive: bool,
    tar_dir: Path | None,
    progress: Callable[[str], None],
) -> str:
    """Prepare the composite image, or stop the command with an error.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param harnesses: The selected harnesses.
    :param pull: Pull policy for the base.
    :param assume_yes: Accept a new base major version without asking.
    :param interactive: Ask the major-version question on the terminal.
    :param tar_dir: Directory for the temporary archive.
    :param progress: Receives progress lines.
    :returns: The composite tag.
    :raises typer.Exit: With code 1 when the preparation fails.
    """
    confirm = _major_change_confirmation(assume_yes, interactive)
    try:
        prepared = prepare_composite_image(
            invoker,
            config,
            harnesses,
            pull,
            confirm_major_change=confirm,
            tar_dir=tar_dir,
            progress=progress,
        )
    except BaseChangeDeclined:
        typer.echo(
            "Error: the base image changes to a new major version. Run "
            "'agent-circus up --yes' to accept it.",
            err=True,
        )
        raise typer.Exit(code=1) from None
    except HarnessInstallError as e:
        _print_install_failure(e)
        raise typer.Exit(code=1) from e
    except (OciError, HarnessError, MsbCommandError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if prepared.loaded:
        _remove_outdated_composite_images(invoker, prepared, progress)
    return prepared.tag


def _confirm_major_change(old: str, new: str) -> bool:
    """Ask the user whether a new base major version is accepted.

    :param old: Image-api of the stored base.
    :param new: Image-api of the pulled base.
    :returns: ``True`` when the user answers yes.
    """
    return typer.confirm(
        f"The base image changes from image-api {old} to {new}. All harness "
        "layers are installed again (about a minute). Existing sandboxes "
        "keep their old image. Continue?",
        default=False,
    )


@image_app.command("pull")
def image_pull(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Accept a new base image major version without asking.",
        ),
    ] = False,
) -> None:
    """Check the registry for a new base image and store it.

    Stores the base blobs and the state file; it does not load the base
    into msb and does not prepare the composite image. New sandboxes use
    the new base; existing sandboxes keep their old image until they are
    re-created. The command never runs msb.
    """
    try:
        config = load_config(workspace)
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    reference = config.image.base
    state_path = default_state_path()
    old_state = load_base_state(state_path)
    # The old digest only counts when the state names the same reference
    # and platform; anything else counts as a new base.
    old_digest = (
        old_state.manifest_digest
        if old_state is not None
        and old_state.reference == reference
        and old_state.platform == host_platform()
        else None
    )
    try:
        base = obtain_base(
            reference,
            BlobCache(default_blob_cache_dir()),
            state_path,
            PullPolicy.ALWAYS,
            confirm_major_change=_major_change_confirmation(yes, sys.stdin.isatty()),
        )
    except BaseChangeDeclined:
        typer.echo(
            "Error: the base image changes to a new major version. Run "
            "'agent-circus image pull --yes' to accept it.",
            err=True,
        )
        raise typer.Exit(code=1) from None
    except OciError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    hex12 = base.image.manifest_digest.removeprefix("sha256:")[:12]
    if old_digest == base.image.manifest_digest:
        typer.echo(
            f"The base image {reference} is up to date "
            f"(image-api {base.image_api}, {hex12})."
        )
        return
    typer.echo(
        f"Stored the new base image {reference} (image-api {base.image_api}, {hex12})."
    )
    typer.echo(
        "New sandboxes use it. Existing sandboxes keep their old image "
        "until you re-create them."
    )


@image_app.command("prune")
def image_prune(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print what would be removed, and change nothing.",
        ),
    ] = False,
    legacy: Annotated[
        bool,
        typer.Option(
            "--legacy",
            help="Also remove unused agent-circus 2.x images.",
        ),
    ] = False,
) -> None:
    """Remove unused images, harness layers, and base blobs.

    Removes composite images that no sandbox uses, harness layers that
    neither a kept image nor this project needs, and blobs of old bases,
    and prints the freed space. Files changed in the last hour stay, and
    everything a sandbox uses stays. With --dry-run nothing is changed.
    Prune never needs a valid project configuration; without one it
    keeps only what sandboxes and the index need.
    """
    # Prune never needs a valid project: a broken config only warns and
    # prune continues without the current tag and keys.
    try:
        config = load_config(workspace)
    except AgentCircusError as e:
        typer.echo(
            f"Warning: cannot read the project configuration ({e}); prune "
            "keeps only what sandboxes and the index need.",
            err=True,
        )
        config = None
    try:
        binary = resolve_msb_binary(config.binary if config else None)
        check_version(binary)
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    invoker = MsbInvoker(binary)

    harnesses = None
    if config is not None:
        try:
            harnesses = select_harnesses(config.harnesses, workspace)
        except HarnessError as e:
            typer.echo(
                f"Warning: cannot read the project configuration ({e}); prune "
                "keeps only what sandboxes and the index need.",
                err=True,
            )

    current_tag: str | None = None
    current_keys: frozenset[str] | None = None
    if config is not None and harnesses is not None:
        current_tag = current_composite_tag(config, harnesses)
        current_keys = current_layer_keys(config, harnesses)

    if dry_run:
        # The dry run only reads, so it needs no lock.
        try:
            inputs = _collect_prune_inputs(config, current_tag, current_keys, legacy)
        except AgentCircusError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e
        _print_prune_plan(plan_prune(inputs))
        return

    # Plan and run while the installer lock is held, so no install adds
    # or removes layers while prune decides what to remove.
    try:
        with installer_lock(
            harness_installer_lock_path(), description="agent-circus image prune"
        ):
            inputs = _collect_prune_inputs(config, current_tag, current_keys, legacy)
            plan = plan_prune(inputs)
            result = run_prune(
                invoker,
                plan,
                layer_cache=LayerCache(layer_cache_dir()),
                index_path=default_composite_index_path(),
                progress=typer.echo,
            )
    except (AgentCircusError, InstallerError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    _print_prune_result(result)


def _prune_inputs(
    invoker: MsbInvoker,
    current_tag: str | None,
    current_keys: frozenset[str] | None,
    legacy: bool,
) -> PruneInputs:
    """Collect the plain inputs of the prune plan.

    Lists the msb images and sandboxes, reads the base image state
    file, and snapshots the caches. One state file holds the stored
    base for all projects, so the stored base comes from the state
    file, not from the project configuration: prune keeps the base
    that the state file names.

    :param invoker: Invoker bound to the resolved msb binary.
    :param current_tag: Composite tag of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param current_keys: Layer keys of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param legacy: Also remove unused 2.x images.
    :returns: The inputs for :func:`plan_prune`.
    :raises AgentCircusError: When msb cannot list images or sandboxes.
    """
    image_result = invoker.run(build_image_list_args())
    images = parse_image_entries(image_result.stdout)
    sandboxes = _list_sandboxes(create_gateway(str(invoker.binary)), running_only=False)
    return _prune_inputs_from(
        sandboxes,
        images,
        current_tag=current_tag,
        current_keys=current_keys,
        legacy=legacy,
    )


def _collect_prune_inputs(
    config: AgentCircusConfig | None,
    current_tag: str | None,
    current_keys: frozenset[str] | None,
    legacy: bool,
) -> PruneInputs:
    """Collect the prune plan inputs on the selected backend.

    The sdk backend lists the sandboxes and images through the gateway
    in one event loop; the cli backend runs the ``msb list`` and
    ``msb image list`` calls.

    :param config: Loaded configuration, or ``None`` when unreadable.
    :param current_tag: Composite tag of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param current_keys: Layer keys of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param legacy: Also remove unused 2.x images.
    :returns: The inputs for :func:`plan_prune`.
    :raises AgentCircusError: When a list call fails.
    """
    return run_async(
        _prune_inputs_sdk(
            config.binary if config else None,
            current_tag,
            current_keys,
            legacy,
        )
    )


async def _prune_inputs_sdk(
    config_binary: str | None,
    current_tag: str | None,
    current_keys: frozenset[str] | None,
    legacy: bool,
) -> PruneInputs:
    """Collect the prune plan inputs through the SDK gateway.

    Same result as :func:`_prune_inputs`; the sandbox and image lists
    come from the gateway. Image removal during the prune stays on the
    binary invoker (see the Phase 2 task list in the plan).

    :param config_binary: Configured ``[msb] binary`` setting.
    :param current_tag: Composite tag of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param current_keys: Layer keys of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param legacy: Also remove unused 2.x images.
    :returns: The inputs for :func:`plan_prune`.
    :raises AgentCircusError: When a gateway call fails.
    """
    gateway = create_gateway(config_binary)
    sandboxes = await gateway.list_sandboxes(running_only=False)
    images = await gateway.list_images()
    return _prune_inputs_from(
        sandboxes,
        images,
        current_tag=current_tag,
        current_keys=current_keys,
        legacy=legacy,
    )


def _prune_inputs_from(
    sandboxes: list[SandboxInfo],
    images: list[ImageEntry],
    *,
    current_tag: str | None,
    current_keys: frozenset[str] | None,
    legacy: bool,
) -> PruneInputs:
    """Build the prune inputs from listed sandboxes and images.

    Reads the base image state file and snapshots the caches; one
    state file holds the stored base for all projects, so the stored
    base comes from the state file, not from the project
    configuration.

    :param sandboxes: All sandbox entries.
    :param images: All cached images.
    :param current_tag: Composite tag of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param current_keys: Layer keys of the current workspace, or
        ``None`` when the project configuration is unreadable.
    :param legacy: Also remove unused 2.x images.
    :returns: The inputs for :func:`plan_prune`.
    """
    images_in_use = frozenset(
        reference
        for sandbox in sandboxes
        if (reference := sandbox_image(sandbox)) is not None
    )
    # One state file holds the stored base for all projects; prune keeps
    # the base that the state file names, not the base of this config.
    state_path = default_state_path()
    state = load_base_state(state_path)
    stored = (
        stored_base(state.reference, BlobCache(default_blob_cache_dir()), state_path)
        if state is not None
        else None
    )
    return PruneInputs(
        images=images,
        images_in_use=images_in_use,
        current_tag=current_tag,
        current_keys=current_keys,
        stored_base=stored,
        index=load_composite_index(default_composite_index_path()),
        layer_listing=LayerCache(layer_cache_dir()).entries(),
        blob_listing=BlobCache(default_blob_cache_dir()).entries(),
        now=datetime.now(UTC),
        legacy=legacy,
    )


def _print_prune_plan(plan: PrunePlan) -> None:
    """Print the plan lines of a dry run, then stop.

    Every line says "Would"; nothing is changed.

    :param plan: The plan to describe.
    """
    for removal in plan.images:
        typer.echo(
            f"Would remove image {image_label(removal.reference, removal.size_bytes)}."
        )
    freed_layers = _plan_freed_layers(plan)
    freed_blobs = _plan_freed_blobs(plan)
    _print_prune_kind_lines(
        len(plan.layers), freed_layers, len(plan.blobs), freed_blobs, would=True
    )
    total = (
        sum(removal.size_bytes or 0 for removal in plan.images)
        + freed_layers
        + freed_blobs
    )
    has_removals = bool(
        plan.images
        or plan.layers
        or plan.orphan_layers
        or plan.blobs
        or plan.temporary_blobs
    )
    # A removal with an unknown size still counts as a removal.
    if not has_removals:
        typer.echo("Nothing to remove.")
    elif total > 0:
        typer.echo(f"Would free about {format_size(total)}.")


def _plan_freed_layers(plan: PrunePlan) -> int:
    """Return the harness layer kind size of a plan (orphans included)."""
    return sum(layer.size for layer in plan.layers) + sum(
        orphan.size for orphan in plan.orphan_layers
    )


def _plan_freed_blobs(plan: PrunePlan) -> int:
    """Return the base blob kind size of a plan (temporary files included)."""
    return sum(blob.size for blob in plan.blobs) + sum(
        item.size for item in plan.temporary_blobs
    )


def _print_prune_result(result: PruneResult) -> None:
    """Print the summary lines of a finished prune run.

    The per-image lines were already printed while the run removed the
    images; this prints one summary line per kind, then the total.

    :param result: The finished run.
    """
    _print_prune_kind_lines(
        len(result.removed_layer_keys),
        result.freed_layers,
        len(result.removed_blob_digests),
        result.freed_blobs,
        would=False,
    )
    # A removal with an unknown size still counts as a removal.
    has_removals = bool(
        result.removed_images
        or result.removed_layer_keys
        or result.removed_orphan_paths
        or result.removed_blob_digests
        or result.removed_temporary_paths
    )
    if not has_removals:
        typer.echo("Nothing to remove.")
    elif result.freed_total > 0:
        typer.echo(f"Freed about {format_size(result.freed_total)}.")


def _print_prune_kind_lines(
    layer_count: int,
    freed_layers: int,
    blob_count: int,
    freed_blobs: int,
    *,
    would: bool,
) -> None:
    """Print one summary line per kind, leaving out empty kinds.

    A layer kind with a size but no full layer (only orphan files) is
    reported as leftover files, not as "0 harness layers".

    :param layer_count: Number of removed harness layers; orphan files
        count into the size but not into this number.
    :param freed_layers: Freed size of the harness layers, orphans
        included.
    :param blob_count: Number of removed blobs; temporary files count
        into the size but not into this number.
    :param freed_blobs: Freed size of the blobs, temporary files
        included.
    :param would: Use the dry-run wording ("Would remove").
    """
    verb = "Would remove" if would else "Removed"
    if layer_count > 0:
        word = "layer" if layer_count == 1 else "layers"
        typer.echo(
            f"{verb} {layer_count} harness {word} ({format_size(freed_layers)})."
        )
    elif freed_layers > 0:
        typer.echo(
            f"{verb} leftover files from the layer cache ({format_size(freed_layers)})."
        )
    if blob_count > 0 or freed_blobs > 0:
        word = "blob" if blob_count == 1 else "blobs"
        typer.echo(f"{verb} {blob_count} base {word} ({format_size(freed_blobs)}).")


def _remove_outdated_composite_images(
    invoker: MsbInvoker, prepared: PreparedImage, progress: Callable[[str], None]
) -> None:
    """Remove agent-circus 3.0 images that no sandbox uses.

    Never fails the command: a failed cleanup only logs.

    :param invoker: Invoker bound to the resolved msb binary.
    :param prepared: The prepared image (its tag and base tag stay).
    :param progress: Receives the result lines.
    """
    try:
        result = invoker.run(build_image_list_args())
        references = parse_image_list_output(result.stdout)
    except AgentCircusError as e:
        logger.debug("Cannot list msb images; skipping old-image cleanup: %s", e)
        return
    keep = {prepared.tag}
    if prepared.base_tag is not None:
        keep.add(prepared.base_tag)
    for reference in outdated_agent_circus_images(references, keep):
        removal = invoker.run(build_image_remove_args(reference), check=False)
        if removal.returncode == 0:
            progress(f"Removed old image {reference}.")
        elif "in use" in (removal.stderr or ""):
            progress(f"Kept old image {reference}: a sandbox still uses it.")
        else:
            logger.warning(
                "Could not remove old image %s: %s",
                reference,
                (removal.stderr or "").strip(),
            )


@app.command(
    name="skills",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    add_help_option=False,
)
def skills(ctx: typer.Context) -> None:
    """Install and manage system skills for all sandboxes (runs the skills CLI in a VM).

    Forwards its arguments to the ``skills`` CLI (npm, vercel-labs/skills)
    inside a short-lived installer sandbox that mounts the system skill
    store read-write; ``-g`` is added where the CLI needs it. Every
    command boots a VM and can take up to a minute. The installer uses
    the configured
    network profile and needs access to npm and the git host; private
    repositories do not work (no SSH agent, no git credentials). dockerd
    in the installer has no disk and fails, which is harmless. A running
    agent may briefly see a half-copied skill during an install.
    """
    args = list(ctx.args)
    try:
        config = load_config(Path.cwd())
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if not args:
        store = system_skills_store(config.skills.store)
        typer.echo(
            "Usage: agent-circus skills add|remove|list|update|check|find "
            "[arguments]\n"
            f"System skill store: {store}",
            err=True,
        )
        raise typer.Exit(code=2)
    try:
        binary = resolve_msb_binary(config.binary)
        check_version(binary)
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    invoker = MsbInvoker(binary)
    try:
        returncode = run_skills_installer(invoker, config, args)
    except InstallerError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=e.exit_code) from e
    if returncode != 0:
        raise typer.Exit(code=returncode)


#: Async runner for one captured guest command, built by
#: :func:`_guest_exec`. Takes the command list (what the argv builders
#: carry after the ``--`` separator) and returns the outcome.
GuestExec = Callable[..., Coroutine[Any, Any, ExecOutcome]]


def _guest_exec(
    name: str,
    invoker: MsbInvoker,
    gateway: MsbGateway,
) -> GuestExec:
    """Return an async runner for one captured guest command.

    The command runs through :meth:`agent_circus.msb_sdk.MsbGateway.exec`.
    The runner keeps the host stdin isolated from the guest command and
    bounds the run with the given timeout. ``check=True`` raises
    :class:`MsbCommandError` on a non-zero exit.

    :param name: Sandbox name.
    :param invoker: Invoker bound to the resolved msb binary; unused,
        kept so callers can pass their resolved invoker.
    :param gateway: SDK gateway.
    :returns: The runner; it takes the command list and the ``check``,
        ``env``, and ``timeout`` keyword arguments.
    """

    async def run(
        command: Sequence[str],
        *,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        timeout: float | None = None,
    ) -> ExecOutcome:
        return await gateway.exec(
            name, command, env=env, workdir=workdir, timeout=timeout, check=check
        )

    return run


def _host_tty() -> bool:
    """Return whether the host terminal is attached to stdin and stdout.

    The sdk backend runs the interactive exec through attach, which
    connects the host terminal to a guest PTY; a pipe or a file on
    either side would hang the session, so such a command runs as a
    piped stream instead.

    :returns: ``True`` when both stdin and stdout are TTYs.
    """
    return sys.stdin.isatty() and sys.stdout.isatty()


def _guest_exec_pass_through(
    name: str,
    invoker: MsbInvoker,
    gateway: MsbGateway,
) -> Callable[..., Coroutine[Any, Any, int]]:
    """Return an async runner for one guest command with live output.

    The command streams through
    :meth:`agent_circus.msb_sdk.MsbGateway.exec_pass_through`: the
    output is written to the terminal as it arrives and the exit code
    is returned.

    :param name: Sandbox name.
    :param invoker: Invoker bound to the resolved msb binary; unused,
        kept so callers can pass their resolved invoker.
    :param gateway: SDK gateway.
    :returns: The runner; it takes the command list and the ``env``,
        ``workdir``, and ``timeout`` keyword arguments.
    """

    async def run(
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        workdir: str | None = None,
        timeout: float | None = None,
    ) -> int:
        return await gateway.exec_pass_through(
            name, command, env=env, workdir=workdir, timeout=timeout
        )

    return run


async def _probe_dockerd(
    guest_exec: GuestExec,
    name: str,
    *,
    attempts: int | None = None,
    delay: float | None = None,
) -> tuple[bool, str]:
    """Wait until dockerd answers ``docker info`` inside the guest.

    The image's s6 services start dockerd asynchronously; ``msb start``
    and freshly booted sandboxes may not have it ready yet (see the spike
    item in the plan). This probe retries until the guest answers or the
    attempt budget is exhausted.

    The probe deliberately uses plain ``docker info`` (no TTY flag on
    the binary path): that is the invocation verified manually against
    the pinned msb release; ``--no-tty`` was observed to fail the probe
    consistently even with a healthy dockerd.

    :param guest_exec: Async runner for one captured guest command.
    :param name: Sandbox name.
    :param attempts: Maximum number of probes; defaults to
        :data:`DOCKERD_PROBE_ATTEMPTS`.
    :param delay: Seconds between probes; defaults to
        :data:`DOCKERD_PROBE_DELAY`.
    :returns: Tuple of ``(ready, last_error)`` where *last_error* is the
        captured output of the final failed probe (empty when ready).
    """
    attempts = DOCKERD_PROBE_ATTEMPTS if attempts is None else attempts
    delay = DOCKERD_PROBE_DELAY if delay is None else delay
    last_error = ""
    # One message before the loop, not per attempt: the probe can wait
    # the delay budget plus the exec time of every attempt, so the real
    # wait is longer; the message should not promise a maximum.
    logger.info(
        "Waiting for dockerd to become ready in %s (about %s s or more)...",
        name,
        round(attempts * delay),
    )
    for attempt in range(attempts):
        result = await guest_exec(["docker", "info"], check=False)
        if result.exit_code == 0:
            return True, ""
        last_error = (result.stderr or result.stdout).strip()
        if attempt < attempts - 1:
            await asyncio.sleep(delay)
    return False, last_error


def _dockerd_warning(name: str, last_error: str) -> str:
    """Build the dockerd-not-ready warning including probe diagnostics.

    :param name: Sandbox name (for the manual diagnostic command).
    :param last_error: Captured output of the final failed probe.
    :returns: Multi-line warning message.
    """
    lines = [
        (
            f"Warning: dockerd did not become ready in the guest; check "
            f"/tmp/dockerd.log via: msb exec {name} -- cat /tmp/dockerd.log"
        ),
        (f"Diagnose with: msb exec {name} -- docker info && msb exec {name} -- whoami"),
    ]
    if last_error:
        truncated = last_error if len(last_error) <= 500 else last_error[:500] + "…"
        lines.append(f"Last probe error: {truncated}")
    return "\n".join(lines)


async def _check_dockerd(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str
) -> None:
    """Probe dockerd readiness or explain why docker is unavailable.

    When the sandbox has no usable docker storage backend (no docker
    disk), dockerd is never started by the image's s6 services
    and ``docker`` commands in the guest fail with a socket error. That
    state
    is reported at debug level — including for already-running
    sandboxes, which skip the boot/start paths — together with the fix.
    Otherwise dockerd readiness is probed and a failure is logged at
    debug level with diagnostics.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    """
    if not docker_enabled(config):
        logger.debug(
            "docker is not enabled for sandbox %s: the guest has no usable "
            "docker storage backend, so docker commands will fail. Enable "
            'it with docker_disk = "10G" under [msb.sandbox] in '
            ".agent-circus/config.toml, then recreate the sandbox: "
            "agent-circus rm -f && agent-circus up.",
            name,
        )
        return
    ready, last_error = await _probe_dockerd(guest_exec, name)
    if ready:
        logger.debug("dockerd is ready in the guest.")
    else:
        logger.debug("%s", _dockerd_warning(name, last_error))


def _harness_workspace_option() -> Any:
    return typer.Option(
        "--workspace",
        "-w",
        help="Workspace directory path.",
        exists=True,
        file_okay=False,
        resolve_path=True,
    )


def _layer_column(status: Any) -> str:
    """Build the LAYER cell of ``harness list`` for one harness status."""
    if status.error is not None and status.key is None:
        return f"error: {status.error}"
    if status.key is None:
        return "unknown"
    key12 = status.key[:12]
    if status.record is None:
        return "missing"
    installed = status.record.installed_versions
    if installed != status.versions:
        drift = " ".join(f"{k}={v}" for k, v in sorted(installed.items()))
        return f"cached {key12} ({drift})"
    return f"cached {key12}"


@harness_app.command("install")
def harness_install(
    names: Annotated[
        list[str] | None,
        typer.Argument(help="Harness names to install; default: all enabled."),
    ] = None,
    refresh: Annotated[
        bool,
        typer.Option(
            "--refresh",
            help="Build the layers again, also when they are cached.",
        ),
    ] = False,
    workspace: Annotated[Path, _harness_workspace_option()] = Path("."),
) -> None:
    """Install the harness layers now (skips layers that are cached)."""
    config, invoker = _resolve_invoker(workspace)
    harnesses = _select_harnesses_or_exit(config, workspace)
    if names:
        unknown = [name for name in names if not harnesses.is_selected(name)]
        if unknown:
            for name in unknown:
                typer.echo(
                    f"Error: harness {name} is not enabled. Add it to "
                    "harnesses.enabled.",
                    err=True,
                )
            raise typer.Exit(code=1)
        wanted = list(names)
    else:
        wanted = list(harnesses.names)
        if not wanted:
            typer.echo("No harness is enabled.")
            return
    try:
        base = ensure_stored_base(
            config.image.base,
            BlobCache(default_blob_cache_dir()),
            default_state_path(),
        )
    except OciError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if base.pulled:
        typer.echo(
            f"Pulled base image {config.image.base} (image-api {base.image_api})."
        )
    selected_by_name = {selected.name: selected for selected in harnesses.harnesses}
    wanted_harnesses = [selected_by_name[name] for name in wanted]
    cache = LayerCache(layer_cache_dir())
    try:
        install_layers(
            invoker,
            config,
            wanted_harnesses,
            base,
            cache,
            BlobCache(default_blob_cache_dir()),
            refresh=refresh,
            progress=typer.echo,
        )
    except HarnessInstallError as e:
        _print_install_failure(e)
        raise typer.Exit(code=1) from e
    except (HarnessError, OciError, MsbCommandError) as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e


def _print_install_failure(error: HarnessInstallError) -> None:
    """Print the message of a failed harness install and its log tail.

    :param error: The failed install.
    """
    typer.echo(f"Error: {error}", err=True)
    if error.log_path is None:
        return
    typer.echo(f"Log: {error.log_path}", err=True)
    try:
        lines = error.log_path.read_text(errors="replace").splitlines()
    except OSError as read_error:
        logger.debug("Cannot read the install log %s: %s", error.log_path, read_error)
        return
    for line in lines[-40:]:
        typer.echo(line, err=True)


@harness_app.command("new")
def harness_new(
    name: Annotated[str, typer.Argument(help="Name of the new harness.")],
    from_builtin: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Copy this built-in harness definition instead of the template.",
        ),
    ] = None,
    project: Annotated[
        bool,
        typer.Option(
            "--project",
            help="Create the definition in the project folder instead of the "
            "user folder.",
        ),
    ] = False,
    workspace: Annotated[Path, _harness_workspace_option()] = Path("."),
) -> None:
    """Create a new harness definition folder."""
    locations = dict(harness_locations(workspace))
    target_root = (
        locations[HarnessSource.PROJECT] if project else locations[HarnessSource.USER]
    )
    source = HarnessSource.PROJECT if project else HarnessSource.USER
    try:
        target = create_harness_definition(
            name, target_root, from_builtin=from_builtin, source=source
        )
    except HarnessError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    typer.echo(f"Created {target}.")
    typer.echo(f'Edit {target}/harness.toml, then add "{name}" to harnesses.enabled.')


@harness_app.command("list")
def harness_list(
    workspace: Annotated[Path, _harness_workspace_option()] = Path("."),
) -> None:
    """List the known harnesses with their source and layer state."""
    try:
        config = load_config(workspace)
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    base: StoredBase | None
    try:
        base = stored_base(
            config.image.base,
            BlobCache(default_blob_cache_dir()),
            default_state_path(),
        )
    except OciError:
        base = None
    cache = LayerCache(layer_cache_dir())
    key_base = None if base is None else (base.image_api.major, base.arch)
    statuses = harness_statuses(config, workspace, cache, key_base)
    rows = [["NAME", "SOURCE", "ENABLED", "VERSIONS", "LAYER"]]
    for status in statuses:
        source = status.source.value if status.source is not None else "-"
        enabled = "yes" if status.enabled else "no"
        versions = (
            " ".join(f"{k}={v}" for k, v in sorted(status.versions.items()))
            if status.versions
            else "-"
        )
        rows.append([status.name, source, enabled, versions, _layer_column(status)])
    typer.echo(_format_columns(rows))
    try:
        selection = select_harnesses(config.harnesses, workspace)
    except HarnessError as e:
        typer.echo(f"Warning: the harness selection is invalid: {e}")
    else:
        for selected in selection.harnesses:
            if not selected.definition.settings:
                continue
            parts: list[str] = []
            for setting in selected.definition.settings:
                labels: list[str] = []
                if setting.required:
                    labels.append("required")
                if setting.host_env is not None:
                    labels.append(f"host variable {setting.host_env}")
                if labels:
                    parts.append(f"{setting.name} ({', '.join(labels)})")
                else:
                    parts.append(setting.name)
            typer.echo(f"Settings of {selected.name}: {', '.join(parts)}")
    if base is None:
        typer.echo("No base image is stored yet. Run agent-circus harness install.")


async def _provision_reused_sandbox(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    harnesses: SelectedHarnesses,
    *,
    current: str | None,
    existing: SandboxInfo,
    sync_daemons: bool,
    quiet: bool,
    setting_values: Mapping[str, dict[str, str]] | None = None,
    missing_settings: Mapping[str, list[SettingDefinition]] | None = None,
    proxy_port: int = DEFAULT_PROXY_PORT,
) -> None:
    """Refresh a running sandbox on ``up`` (the reuse path).

    Runs the same steps as before, in the same order: the guest
    commands (trust files, config copies, hosts, SSH, git) go through
    the gateway exec on the sdk backend and through the binary invoker
    on the cli backend, and the inspect-based drift checks keep their
    binary invoker reads in worker threads.

    :param invoker: Invoker bound to the resolved msb binary.
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory.
    :param harnesses: The selected harnesses.
    :param current: Current composite image tag, or ``None`` when unknown.
    :param existing: The listed entry of the running sandbox.
    :param sync_daemons: Install the router and daemons after the hooks.
    :param quiet: Capture hook output instead of showing it.
    :param setting_values: Resolved harness setting values by harness
        name.
    :param missing_settings: Missing required harness settings by harness
        name.
    :param proxy_port: Host port of the central proxy for daemon URLs.
    """
    guest_exec = _guest_exec(name, invoker, gateway)
    pass_through = _guest_exec_pass_through(name, invoker, gateway)
    if harnesses.is_selected("pi"):
        await _ensure_pi_trust(guest_exec, config, name, workspace)
    await _ensure_agent_config_copies(invoker, gateway, name, harnesses)
    await _ensure_host_entries(guest_exec, config, name)
    if harnesses.is_selected("claude-code"):
        await _ensure_claude_trust(guest_exec, config, name, workspace)
    if harnesses.is_selected("maki"):
        await _ensure_maki_trust(guest_exec, config, name, workspace)
    if harnesses.is_selected("codex"):
        await _repair_codex_daemon(guest_exec, name)
    await _ensure_ssh_files(guest_exec, invoker, gateway, config, name)
    await _ensure_git_config(guest_exec, invoker, gateway, config, name)
    await _ensure_git_wrapper(guest_exec, config, name, workspace)
    await _check_ssh_agent(guest_exec, config, name)
    saved = await gateway.saved_config(name)
    await asyncio.to_thread(_warn_on_agent_config_mount_drift, name, harnesses, saved)
    await asyncio.to_thread(
        _warn_on_agent_skill_mount_drift, config, name, harnesses, saved
    )
    await asyncio.to_thread(_warn_on_port_drift, config, name, saved)
    await asyncio.to_thread(_warn_on_disk_drift, config, name, saved)
    await asyncio.to_thread(_warn_on_mount_drift, config, name, workspace, saved)
    await _warn_on_trust_host_cas_drift(guest_exec, config, name, saved)
    await asyncio.to_thread(
        _ensure_shadow_masks, invoker, gateway, config, name, workspace, running=True
    )
    if current is None:
        logger.debug(
            "The current composite image is unknown; skipping the image "
            "drift check for %s.",
            name,
        )
    else:
        _warn_on_image_drift(existing, current)
    await _check_dockerd(guest_exec, config, name)
    if not await _ensure_hooks(
        guest_exec,
        pass_through,
        config,
        name,
        workspace,
        harnesses,
        run_provision=sync_daemons,
        quiet=quiet,
        setting_values=setting_values,
        missing_settings=missing_settings,
        proxy_port=proxy_port,
    ):
        _exit_on_hook_failure()
    if sync_daemons:
        await _ensure_router(guest_exec, config, name)
        await _ensure_daemons(guest_exec, config, name, workspace)


async def _provision_after_start(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    harnesses: SelectedHarnesses,
) -> None:
    """Refresh a just-started sandbox before the shared tail (drift checks).

    :param invoker: Invoker bound to the resolved msb binary.
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory.
    :param harnesses: The selected harnesses.
    """
    guest_exec = _guest_exec(name, invoker, gateway)
    if harnesses.is_selected("pi"):
        await _ensure_pi_trust(guest_exec, config, name, workspace)
    await _ensure_agent_config_copies(invoker, gateway, name, harnesses)
    await _ensure_host_entries(guest_exec, config, name)
    if harnesses.is_selected("claude-code"):
        await _ensure_claude_trust(guest_exec, config, name, workspace)
    if harnesses.is_selected("maki"):
        await _ensure_maki_trust(guest_exec, config, name, workspace)
    if harnesses.is_selected("codex"):
        await _repair_codex_daemon(guest_exec, name)
    await _ensure_ssh_files(guest_exec, invoker, gateway, config, name)
    await _ensure_git_config(guest_exec, invoker, gateway, config, name)
    await _ensure_git_wrapper(guest_exec, config, name, workspace)
    await _check_ssh_agent(guest_exec, config, name)
    saved = await gateway.saved_config(name)
    await asyncio.to_thread(_warn_on_agent_config_mount_drift, name, harnesses, saved)
    await asyncio.to_thread(
        _warn_on_agent_skill_mount_drift, config, name, harnesses, saved
    )
    await asyncio.to_thread(_warn_on_port_drift, config, name, saved)
    await asyncio.to_thread(_warn_on_disk_drift, config, name, saved)
    await asyncio.to_thread(_warn_on_mount_drift, config, name, workspace, saved)
    await _warn_on_trust_host_cas_drift(guest_exec, config, name, saved)


async def _provision_after_boot(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    harnesses: SelectedHarnesses,
) -> None:
    """Refresh a freshly booted sandbox before the shared tail.

    A new sandbox cannot drift, so this runs only the guest commands.

    :param invoker: Invoker bound to the resolved msb binary.
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory.
    :param harnesses: The selected harnesses.
    """
    guest_exec = _guest_exec(name, invoker, gateway)
    if harnesses.is_selected("pi"):
        await _ensure_pi_trust(guest_exec, config, name, workspace)
    await _ensure_agent_config_copies(invoker, gateway, name, harnesses)
    await _ensure_host_entries(guest_exec, config, name)
    if harnesses.is_selected("claude-code"):
        await _ensure_claude_trust(guest_exec, config, name, workspace)
    if harnesses.is_selected("maki"):
        await _ensure_maki_trust(guest_exec, config, name, workspace)
    if harnesses.is_selected("codex"):
        await _repair_codex_daemon(guest_exec, name)
    await _ensure_ssh_files(guest_exec, invoker, gateway, config, name)
    await _ensure_git_config(guest_exec, invoker, gateway, config, name)
    await _ensure_git_wrapper(guest_exec, config, name, workspace)
    await _check_ssh_agent(guest_exec, config, name)


async def _provision_shared_tail(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    harnesses: SelectedHarnesses,
    *,
    quiet: bool,
    setting_values: Mapping[str, dict[str, str]] | None = None,
    missing_settings: Mapping[str, list[SettingDefinition]] | None = None,
    proxy_port: int = DEFAULT_PROXY_PORT,
) -> None:
    """Run the dockerd check, the hooks, the router, and the daemons.

    The tail of the start and create paths of ``up``.

    :param invoker: Invoker bound to the resolved msb binary.
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory.
    :param harnesses: The selected harnesses.
    :param quiet: Capture hook output instead of showing it.
    :param setting_values: Resolved harness setting values by harness
        name.
    :param missing_settings: Missing required harness settings by harness
        name.
    :param proxy_port: Host port of the central proxy for daemon URLs.
    """
    guest_exec = _guest_exec(name, invoker, gateway)
    pass_through = _guest_exec_pass_through(name, invoker, gateway)
    await _check_dockerd(guest_exec, config, name)
    if not await _ensure_hooks(
        guest_exec,
        pass_through,
        config,
        name,
        workspace,
        harnesses,
        run_provision=True,
        quiet=quiet,
        setting_values=setting_values,
        missing_settings=missing_settings,
        proxy_port=proxy_port,
    ):
        _exit_on_hook_failure()
    await _ensure_router(guest_exec, config, name)
    await _ensure_daemons(guest_exec, config, name, workspace)


@app.command()
def up(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    pull: Annotated[
        str | None,
        typer.Option(
            "--pull",
            help=(
                "When to check the registry for a new base image: missing, "
                "always, or never. Overrides [image] pull."
            ),
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Accept a new base image major version without asking.",
        ),
    ] = False,
    tar_dir: Annotated[
        Path | None,
        typer.Option(
            "--tar-dir",
            help=(
                "Directory for the temporary image archive. Defaults to "
                "TMPDIR, then ~/.cache/agent-circus."
            ),
        ),
    ] = None,
) -> None:
    """Ensure the workspace sandbox exists and is running (boot-only).

    Boots the sandbox via ``msb run --detach --init ...`` (so s6-overlay
    becomes PID 1 and starts the services), reuses an already-running
    sandbox, or starts a stopped one. Harnesses are then started manually
    via ``agent-circus exec``. Verifies dockerd readiness after booting or
    starting.
    """
    config, invoker = _resolve_invoker(workspace)
    # The linked-worktree guard is a pure host check and stays first;
    # then ownership is resolved and verified before the boot below: a
    # conflict must stop before anything is prepared.
    _fail_on_linked_worktree(workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, allow_create=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    _ensure_sandbox_running(
        invoker,
        config,
        workspace,
        target=target,
        pull=_pull_or_config(config, pull),
        assume_yes=yes,
        sync_daemons=True,
        tar_dir=tar_dir,
    )
    typer.echo(
        f"✓ Project {target.identity.project_name} is running. "
        "Start an agent with: agent-circus exec"
    )


def _warn_on_port_drift(
    config: AgentCircusConfig, name: str, saved_config: str
) -> None:
    """Warn when configured port forwards differ from the sandbox's ports.

    msb fixes port mappings at sandbox creation and ``msb modify`` cannot
    change them, so a config change only applies to a newly created
    sandbox. Failures here are non-fatal (probes, never raises).

    The router forward agent-circus itself adds at creation (guest port
    :data:`ROUTER_GUEST_PORT`) is filtered out before the compare.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name the document belongs to.
    :param saved_config: The sandbox's saved config as an inspect-shaped
        JSON document (from the gateway).
    """
    try:
        published = parse_inspect_ports(saved_config)
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Port drift check for %s failed: %s", name, e)
        return
    if port_forwards_match(config, published):
        return
    logger.warning(
        "Port forwards for %s differ from the configuration. "
        "msb fixes ports at sandbox creation, so the change is not applied "
        "to this sandbox. Remove and re-create it to apply: "
        "agent-circus rm -f && agent-circus up (ports: %s).",
        name,
        sorted(
            p for p in published if not (p[2] == ROUTER_GUEST_PORT and p[3] == "tcp")
        ),
    )


def _fetch_sandbox_ports(
    gateway: MsbGateway, name: str
) -> tuple[tuple[str, int, int, str], ...]:
    """Fetch a sandbox's published ports through the gateway.

    Failures are non-fatal: an unreadable saved config is logged at
    debug level and reported as no ports.

    :param gateway: The SDK gateway.
    :param name: Sandbox name to read.
    :returns: ``(host, host_port, guest_port, protocol)`` tuples in
        msb's order; empty when the sandbox publishes nothing or the
        saved config could not be read.
    """
    try:
        saved = run_async(gateway.saved_config(name))
        return tuple(parse_inspect_ports_ordered(saved))
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Port lookup for %s failed: %s", name, e)
        return ()


def _warn_on_disk_drift(
    config: AgentCircusConfig, name: str, saved_config: str
) -> None:
    """Warn when configured disk settings differ from the sandbox's disks.

    msb fixes disks at sandbox creation and ``msb modify`` cannot add
    mounts, so a config change only applies to a newly created sandbox.
    Failures here are non-fatal: an unreadable or unrecognized saved
    config skips the check instead of reporting a false mismatch.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name the document belongs to.
    :param saved_config: The sandbox's saved config document.
    """
    try:
        guest = parse_inspect_disk_config(saved_config)
        mounted = parse_inspect_named_volumes(saved_config)
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Disk drift check for %s failed: %s", name, e)
        return

    problems: list[str] = []

    if (
        config.sandbox.docker_disk_persist
        and guest.docker_volume_name == docker_volume_name_for_sandbox(name)
    ):
        logger.debug(
            "Persistent docker volume %s is mounted in sandbox %s.",
            docker_volume_name_for_sandbox(name),
            name,
        )
    problems = disk_drift_problems(config, name, guest)
    problems.extend(data_store_drift_problems(config, name, mounted))
    if not problems:
        return
    logger.warning(
        "Disk settings of sandbox %s differ from the configuration. Disks are "
        "fixed at sandbox creation, so the change is not applied to this "
        "sandbox. Remove and re-create it to apply (this deletes a private "
        "docker data disk; a persistent docker volume and data stores are "
        "kept): agent-circus rm -f && agent-circus up (%s).",
        name,
        "; ".join(problems),
    )


def _warn_on_mount_drift(
    config: AgentCircusConfig, name: str, workspace: Path, saved_config: str
) -> None:
    """Warn when the git worktree mirror is configured but the sandbox lacks it.

    msb fixes mounts at sandbox creation, so enabling
    ``[git] worktree_mirror`` only applies to a newly created sandbox.
    Failures here are non-fatal: an unreadable or unrecognized saved
    config skips the check instead of reporting a false mismatch.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name the document belongs to.
    :param workspace: Workspace directory whose host path should be mirrored.
    :param saved_config: The sandbox's saved config document.
    """
    if not config.git_worktree_mirror:
        return
    try:
        binds = parse_inspect_bind_mounts(saved_config)
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Mount drift check for %s failed: %s", name, e)
        return
    if not worktree_mirror_mount_missing(config, workspace, binds):
        return
    if config.git_worktree_mirror_explicit:
        logger.warning(
            "git.worktree_mirror is enabled in the configuration, but sandbox %s "
            "was created without the workspace mirror mount. Mounts are fixed at "
            "sandbox creation, so the change is not applied to this sandbox. "
            "Remove and re-create it to apply: agent-circus rm -f && agent-circus up.",
            name,
        )
    else:
        logger.warning(
            "Sandbox %s was created without the git worktree mirror mount, which "
            "agent-circus now adds by default ([git] worktree_mirror defaults to true). "
            "Mounts are fixed at sandbox creation. Re-create the sandbox to apply "
            "it (agent-circus rm -f && agent-circus up), or set [git] worktree_mirror = "
            "false in .agent-circus/config.toml to keep the old behavior.",
            name,
        )


def _verify_shadow_masks(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    *,
    running: bool,
) -> None:
    """Raise when a sandbox does not cover the configured shadow masks.

    Every entry point that reaches a sandbox (``up``, ``exec``,
    ``start``, ``daemon start``, ``daemon restart``, and the proxy
    shell) runs this check before it acts. A missing mask means the
    sandbox cannot hide a file the configuration asks it to hide, and
    mounts are fixed at sandbox creation, so the only repair is a
    re-create; the caller fails instead of continuing with the secret
    readable. A stale mask (the sandbox still covers a removed entry)
    only warns, because it hides more than needed, not less. An
    unreadable config fails when masking is requested and is skipped
    otherwise, mirroring :func:`_warn_on_mount_drift`.

    A running sandbox is checked against its live ``active_config``
    mounts, a stopped one against its saved ``config`` mounts (see
    :func:`agent_circus.sandbox.parse_inspect_mask_mounts`). The saved
    config comes from the gateway; the live mounts have no SDK view
    (gap G1), so a running sandbox with configured masks costs one
    binary inspect read here — the command's only one.

    :param invoker: Invoker holding the resolved msb binary (the
        live-config read stays on the binary call, G1).
    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration of *workspace*.
    :param name: Sandbox name to check.
    :param workspace: Workspace directory (absolute host path).
    :param running: Whether the sandbox is running.
    :raises ConfigurationError: If a requested mask is missing, the
        shadow configuration cannot be resolved, the sandbox mounts
        cannot be read while masking is requested, or a sandbox mount
        would expose the shadow source file.
    """
    masks = resolve_shadow_masks(config, workspace)
    if masks:
        ensure_shadow_source_file()
    try:
        if running:
            document = _fetch_active_config(invoker, name)
        else:
            document = run_async(gateway.saved_config(name))
        mounts = parse_inspect_mask_mounts(document, active=running)
    except (MsbCommandError, ConfigurationError) as e:
        if config.shadow:
            raise ConfigurationError(
                f"cannot verify the shadow masks of sandbox {name}: {e}"
            ) from e
        logger.debug("Shadow mask check for %s failed: %s", name, e)
        return
    missing, stale = shadow_mask_problems(config, workspace, masks, mounts)
    if missing:
        raise ConfigurationError(
            f"sandbox {name} does not shadow {', '.join(missing)}. Mounts are "
            "fixed at sandbox creation, so the sandbox was created without "
            "these masks. Remove and re-create it to apply: agent-circus "
            "rm -f && agent-circus up."
        )
    if stale:
        logger.warning(
            "Sandbox %s still shadows %s, but the shadow configuration no "
            "longer lists it. Mounts are fixed at sandbox creation; re-create "
            "the sandbox to remove the stale mask (agent-circus rm -f && "
            "agent-circus up).",
            name,
            ", ".join(stale),
        )


def _fetch_active_config(invoker: MsbInvoker, name: str) -> str:
    """Read a sandbox's live config through one binary inspect.

    The remaining direct ``msb inspect`` call: the shadow check needs
    ``active_config`` for a running sandbox, which the SDK does not
    expose (gap G1).

    :param invoker: Invoker holding the resolved msb binary.
    :param name: Sandbox name to inspect.
    :returns: Raw ``msb inspect --format json`` output.
    :raises MsbCommandError: If the inspect fails.
    """
    return invoker.run(build_inspect_args(name)).stdout


def _ensure_shadow_masks(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    *,
    running: bool,
) -> None:
    """Stop the command when a requested shadow mask is missing.

    CLI wrapper around :func:`_verify_shadow_masks`: prints the error and
    exits instead of raising.

    :param invoker: Invoker holding the resolved msb binary (G1 read).
    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration of *workspace*.
    :param name: Sandbox name to check.
    :param workspace: Workspace directory (absolute host path).
    :param running: Whether the sandbox is running.
    :raises typer.Exit: If the sandbox does not cover the configured
        shadow masks (see :func:`_verify_shadow_masks`).
    """
    try:
        _verify_shadow_masks(invoker, gateway, config, name, workspace, running=running)
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e


def _warn_on_image_drift(sandbox: SandboxInfo, expected_tag: str) -> None:
    """Warn when a sandbox runs another image than the current one.

    agent-circus never re-creates a sandbox on its own, because that
    deletes the files inside the sandbox. Does nothing when msb reports
    no image for the sandbox (unknown, not "no drift"). Never raises.

    :param sandbox: Parsed ``msb list`` entry of the sandbox.
    :param expected_tag: Image tag the current configuration resolves to.
    """
    actual = sandbox_image(sandbox)
    if actual is None or actual == expected_tag:
        return
    logger.warning(
        "Sandbox %s uses image %s, but the current image is %s. The sandbox "
        "keeps its old harness versions. To use the new image, re-create "
        "the sandbox: agent-circus rm -f && agent-circus up. This deletes "
        "the files inside the sandbox; your workspace files stay on the "
        "host.",
        sandbox.name,
        actual,
        expected_tag,
    )


def _inspect_trust_host_cas_label(inspect_output: str) -> str | None:
    """Return the sandbox's trust-host-cas boot label, if recorded.

    SDK boots record the setting as the
    :data:`agent_circus.msb_sdk.TRUST_HOST_CAS_LABEL` label in the
    saved config. Binary boots carry no such label, so the caller falls
    back to the guest bundle probe.

    :param inspect_output: Raw stdout of ``msb inspect --format json``.
    :returns: The label value (``"true"`` or ``"false"``), or ``None``
        when the document carries no label.
    """
    try:
        document = json.loads(inspect_output)
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    saved = document.get("config")
    if not isinstance(saved, dict):
        return None
    labels = saved.get("labels")
    if not isinstance(labels, dict):
        # The saved config may nest the spec fields one level down.
        spec = saved.get("spec")
        labels = spec.get("labels") if isinstance(spec, dict) else None
    if not isinstance(labels, dict):
        return None
    value = labels.get(TRUST_HOST_CAS_LABEL)
    return value if isinstance(value, str) else None


async def _warn_on_trust_host_cas_drift(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str, saved_config: str
) -> None:
    """Warn when ``trust_host_cas`` differs from the sandbox's setting.

    msb applies ``--trust-host-cas`` at sandbox creation only. An SDK
    boot records the setting as a sandbox label, which is read from the
    saved config; the guest bundle ``/.msb/tls/host-cas.pem`` exists
    exactly when the binary flag was set, so sandboxes without the
    label fall back to probing it. Failures here are non-fatal (probes, never
    raises).

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name the document belongs to.
    :param saved_config: The sandbox's saved config document.
    """
    label = _inspect_trust_host_cas_label(saved_config or "")
    if label is not None:
        answer = "present" if label == "true" else "absent"
    else:
        answer = await _host_cas_probe_answer(guest_exec, name)
        if answer is None:
            return
    if not host_cas_drift(config, answer):
        return
    state = "enabled" if config.network.trust_host_cas else "disabled"
    logger.warning(
        "msb.network.trust_host_cas is %s in the configuration, but sandbox "
        "%s was created with the opposite setting. msb applies it at "
        "sandbox creation only. Remove and re-create the sandbox to apply: "
        "agent-circus rm -f && agent-circus up.",
        state,
        name,
    )


async def _host_cas_probe_answer(guest_exec: GuestExec, name: str) -> str | None:
    """Probe the guest for the binary boot's host CA bundle.

    :param guest_exec: Async runner for one captured guest command.
    :param name: Sandbox name to probe.
    :returns: ``"present"``, ``"absent"``, or ``None`` when the probe
        gave no answer.
    """
    try:
        result = await guest_exec(host_cas_probe_command(), check=False)
    except MsbCommandError as e:
        logger.debug("Host CA drift check for %s failed: %s", name, e)
        return None
    answer = result.stdout.strip()
    if answer not in ("present", "absent"):
        logger.debug(
            "Host CA drift check for %s gave no answer (rc=%s)",
            name,
            result.exit_code,
        )
        return None
    return answer


def boot_port_forwards(config: AgentCircusConfig) -> tuple[PortForward, ...]:
    """Return the configured port forwards plus the router forward.

    The router forward publishes the guest's circus-router port on a
    free host port, one per sandbox. It is skipped when the sandbox runs
    without s6 (``init = "none"``), because the router cannot run there.

    :param config: Resolved agent-circus configuration.
    :returns: Port forwards to pass to ``msb run`` at creation.
    """
    if config.sandbox.init == INIT_NONE:
        return config.port_forwards
    return (
        *config.port_forwards,
        PortForward(
            guest_port=ROUTER_GUEST_PORT,
            host_port=pick_free_port(),
            host=DEFAULT_PORT_HOST,
        ),
    )


def _warn_on_occupied_router_port(invoker: MsbInvoker, name: str) -> None:
    """Warn when the recorded router host port of a sandbox is taken.

    msb re-binds the port forward of a stopped sandbox at ``msb start``;
    when another process took the host port in the meantime, the proxy
    cannot reach the sandbox. This is a warning only: the start itself
    proceeds and msb reports its own conflicts. Never raises.

    :param invoker: Invoker holding the resolved msb binary.
    :param name: Sandbox name to read.
    """
    ports = _fetch_sandbox_ports(create_gateway(str(invoker.binary)), name)
    forward = router_forward(ports)
    if forward is None:
        return
    host, host_port = forward
    if can_bind(host, host_port, "tcp"):
        return
    logger.warning(
        "Router port %s:%s of %s is taken by another process. The proxy "
        "cannot reach this sandbox until it is re-created: "
        "agent-circus rm -f && agent-circus up",
        host,
        host_port,
        name,
    )


def _fail_on_occupied_ports(config: AgentCircusConfig) -> None:
    """Hard-fail when a configured host port is already bound on the host.

    msb does not reliably fail at boot when the host port is held by
    another process (e.g. a second VM); the forward then only answers
    with empty replies. The probe is best-effort: a port grabbed between
    probe and boot is still reported by msb itself.

    :param config: Resolved agent-circus configuration.
    :raises typer.Exit: If any configured host port is occupied.
    """
    occupied = find_occupied_ports(config.port_forwards)
    if not occupied:
        return
    detail = ", ".join(
        f"{f.host}:{f.host_port} -> {f.guest_port}/{f.protocol}" for f in occupied
    )
    typer.echo(
        f"Error: host port(s) already bound by another process: {detail}. "
        "Stop the conflicting process (another VM or sandbox?) or change "
        "host_port in the [[port_forwards]] entry.",
        err=True,
    )
    raise typer.Exit(code=1)


def _workspace_guest_path(config: AgentCircusConfig, workspace: Path) -> str:
    """Return the guest path the workspace itself is mounted at.

    ACP clients open sessions with the workspace's guest path as the
    ``session/new`` cwd, independent of the agent workdir. The path is
    taken from the first effective mount whose host side is the
    workspace (the ``.`` mount, ``/workspace`` by default); the
    worktree mirror mount, which has the same host side, comes later
    and is never matched. Without a workspace mount the documented
    default is assumed.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :returns: Guest directory the workspace is mounted at.
    """
    for host_path, guest in effective_mounts(config, workspace):
        if host_path == str(workspace):
            return guest.split(":", 1)[0]
    return DEFAULT_WORKDIR


def _trusted_guest_dirs(config: AgentCircusConfig, workspace: Path) -> list[str]:
    """Return the guest directories to pre-trust for the agent harnesses.

    The guest workspace path, the exec workdir, the worktree mirror
    path (when enabled), and every ``additional_dirs`` guest target, in
    first-occurrence order and without duplicates. The workspace path
    is always included because ACP clients pass it as the session cwd
    even when the agent workdir differs.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :returns: Guest directory paths.
    """
    dirs = [
        _workspace_guest_path(config, workspace),
        resolve_agent_workdir(config, workspace),
    ]
    if config.git_worktree_mirror:
        dirs.append(str(workspace))
    dirs += [
        f"{ADDITIONAL_DIRS_GUEST_BASE}/{entry.name}" for entry in config.additional_dirs
    ]
    return list(dict.fromkeys(dirs))


async def _ensure_pi_trust(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str, workspace: Path
) -> None:
    """Pre-trust the mounted work directories for pi and pi-acp.

    Writes ``$HOME/.pi/agent/trust.json`` in the guest so the first harness
    start in a fresh sandbox does not prompt for directory trust. The write
    is idempotent and overwrites an existing trust file. Failures are
    non-fatal: pi then simply asks on first start, as before.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory (absolute host path).
    """
    try:
        result = await guest_exec(
            write_trust_command(_trusted_guest_dirs(config, workspace)), check=False
        )
        if result.exit_code == 0:
            return
        raise MsbCommandError(
            (result.stderr or result.stdout).strip(),
            returncode=result.exit_code,
            stderr=result.stderr,
        )
    except MsbCommandError as e:
        logger.warning(
            "Could not pre-trust the work directories for pi in %s; pi may ask "
            "to trust the directory on first start (%s)",
            name,
            e,
        )


async def _ensure_claude_trust(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str, workspace: Path
) -> None:
    """Pre-trust the mounted work directories for Claude Code.

    Merges ``projects[<dir>].hasTrustDialogAccepted`` into the guest's
    ``~/.claude.json`` so Claude Code skips its folder-trust dialog. Runs
    after :func:`_ensure_agent_config_copies` because the host copy
    overwrites the guest file; merging in the guest also covers hosts
    without a ``~/.claude.json``. Failures are non-fatal: Claude Code then
    asks to trust the folder, as before.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory (absolute host path).
    """
    try:
        result = await guest_exec(
            write_claude_trust_command(_trusted_guest_dirs(config, workspace)),
            check=False,
        )
        if result.exit_code == 0:
            return
        raise MsbCommandError(
            (result.stderr or result.stdout).strip(),
            returncode=result.exit_code,
            stderr=result.stderr,
        )
    except MsbCommandError as e:
        logger.warning(
            "Could not pre-trust the work directories for Claude Code in %s; "
            "Claude Code may ask to trust the folder (%s)",
            name,
            e,
        )


async def _ensure_maki_trust(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str, workspace: Path
) -> None:
    """Pre-trust the mounted work directories for Maki.

    Runs ``maki trust add <dir> --yes`` for each guest work directory so
    Maki loads the project ``.maki`` files over ACP without a trust
    prompt. Failures are non-fatal: Maki then skips the project files of
    an untrusted folder, as before.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory (absolute host path).
    """
    try:
        result = await guest_exec(
            write_maki_trust_command(_trusted_guest_dirs(config, workspace)),
            check=False,
        )
        if result.exit_code == 0:
            return
        raise MsbCommandError(
            (result.stderr or result.stdout).strip(),
            returncode=result.exit_code,
            stderr=result.stderr,
        )
    except MsbCommandError as e:
        logger.warning(
            "Could not pre-trust the work directories for Maki in %s; Maki "
            "skips the .maki files of an untrusted folder (%s)",
            name,
            e,
        )


async def _repair_codex_daemon(guest_exec: GuestExec, name: str) -> None:
    """Repair the codex app-server daemon install inside the guest.

    Codex records its daemon with an absolute ``current`` symlink, which
    dangles when the host ``~/.codex`` is bind-mounted at ``/root/.codex``
    (host and guest disagree on the absolute path). A stale control-socket
    symlink from another machine aborts daemon startup the same way. The
    repair repoints dangling symlinks so codex starts; it is idempotent and
    best-effort: failures warn and never block the boot.

    :param guest_exec: Async runner for one captured guest command.
    :param name: Sandbox name.
    """
    try:
        result = await guest_exec(repair_codex_daemon_command(), check=False)
        if result.exit_code == 0:
            return
        raise MsbCommandError(
            (result.stderr or result.stdout).strip(),
            returncode=result.exit_code,
            stderr=result.stderr,
        )
    except MsbCommandError as e:
        logger.warning(
            "Could not repair the codex app-server daemon install in %s; codex "
            "may fail with 'daemon executable not found' (%s)",
            name,
            e,
        )


async def _copy_into_guest(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    name: str,
    host_path: str | Path,
    guest_path: str,
) -> None:
    """Copy one host file into the guest, following host symlinks.

    ``msb copy`` copies a symlink as a symlink, which leaves a dangling
    link in the guest (e.g. home-manager links into ``/nix/store``) and
    makes later copies fail with ``File exists``. The host path is
    therefore resolved first. The copy runs through the gateway's
    ``copy_file`` (spike G4: single files, the guest parent is created
    first, the stale-symlink repair and one retry included).

    :param invoker: Invoker bound to the resolved msb binary; unused,
        kept so callers can pass their resolved invoker.
    :param gateway: SDK gateway.
    :param name: Sandbox name.
    :param host_path: Host file to copy (may be a symlink).
    :param guest_path: Absolute guest destination path.
    :raises MsbCommandError: If the host path cannot be resolved or the
        copy still fails after the repair.
    """
    try:
        source = str(await asyncio.to_thread(Path(host_path).resolve, strict=True))
    except OSError as e:
        raise MsbCommandError(f"cannot resolve {host_path}: {e}", returncode=1) from e
    await gateway.copy_file(name, source, guest_path)


def _missing_settings_lines(
    missing: Mapping[str, list[SettingDefinition]],
) -> list[str]:
    """Format the missing harness settings for an error or a warning.

    :param missing: Missing required settings by harness name.
    :returns: One description line and one fix line per setting.
    """
    lines: list[str] = []
    for harness_name, settings in missing.items():
        for setting in settings:
            lines.append(f"  {harness_name}.{setting.name}: {setting.description}")
            if setting.host_env is not None:
                lines.append(f"    Set the host variable {setting.host_env}.")
            else:
                lines.append(
                    f"    Set {setting.name} in [harnesses.{harness_name}.settings]."
                )
    return lines


def _exit_on_missing_settings(
    missing: Mapping[str, list[SettingDefinition]],
) -> NoReturn:
    """Print the missing harness settings error and stop the command.

    :param missing: Missing required harness settings by harness name.
    :raises typer.Exit: Always, with code 1.
    """
    typer.echo(
        "Error: the sandbox cannot start, because these harness "
        "settings are missing:\n" + "\n".join(_missing_settings_lines(missing)),
        err=True,
    )
    raise typer.Exit(code=1)


def _resolve_proxy_port_or_exit() -> int:
    """Return the central proxy host port, or stop with an error.

    :returns: The resolved host port of the central proxy.
    :raises typer.Exit: With code 1 when ``AGENT_CIRCUS_PROXY_PORT`` is
        invalid.
    """
    try:
        return resolve_proxy_port(None)
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e


def _select_harnesses_or_exit(
    config: AgentCircusConfig, workspace: Path
) -> SelectedHarnesses:
    """Load the harness selection for a workspace, or stop with an error.

    Only code paths that create, start, or check a sandbox (and ``exec``)
    call this. Commands such as ``rm``, ``ps``, and ``logs`` keep working
    when a definition is broken.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :returns: The selected harnesses.
    :raises typer.Exit: On a ``HarnessError``, after printing the message.
    """
    try:
        return select_harnesses(config.harnesses, workspace)
    except HarnessError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e


def _merge_harnesses_or_exit(
    config: AgentCircusConfig, workspace: Path
) -> tuple[AgentCircusConfig, SelectedHarnesses]:
    """Load and merge the harness selection for a workspace, or stop.

    The merge can fail on a daemon port clash, so callers that need the
    harness env or daemons call this helper instead of selecting and
    merging separately.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :returns: The merged configuration and the selected harnesses.
    :raises typer.Exit: On a ``HarnessError``, after printing the message.
    """
    harnesses = _select_harnesses_or_exit(config, workspace)
    try:
        return with_harnesses(config, harnesses), harnesses
    except HarnessError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e


def _merge_harnesses_or_warn(
    config: AgentCircusConfig, workspace: Path
) -> AgentCircusConfig:
    """Merge harness daemons for a read-only command, or warn and continue.

    A broken definition or a daemon clash must not stop the read-only
    daemon commands. On a ``HarnessError``, log a warning and return
    *config* unchanged so the project daemons still work.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    :returns: The merged configuration, or *config* unchanged on error.
    """
    try:
        harnesses = select_harnesses(config.harnesses, workspace)
        return with_harnesses(config, harnesses)
    except HarnessError as e:
        logger.warning("Harness daemons are not included: %s", e)
        return config


async def _ensure_agent_config_copies(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    name: str,
    harnesses: SelectedHarnesses,
) -> None:
    """Copy host agent harness config files into the guest (one-way).

    Refreshes every entry of the selection's config copies after boot or
    start so the guest sees the host's current settings. Host files that
    do not exist are skipped silently (the harness starts without them,
    as before); a failed copy warns and leaves the previous guest copy
    in place. The copies are best-effort and never block the boot.

    :param invoker: Invoker bound to the resolved msb binary; unused,
        kept so callers can pass their resolved invoker.
    :param gateway: SDK gateway.
    :param name: Sandbox name.
    :param harnesses: The selected harnesses.
    """
    home = Path.home()
    for harness, below_home, guest in agent_config_file_copies(harnesses):
        host_file = home / below_home
        if not host_file.is_file():
            logger.debug(
                "Skipping %s config copy: %s does not exist on the host",
                harness,
                host_file,
            )
            continue
        try:
            await _copy_into_guest(invoker, gateway, name, str(host_file), guest)
        except MsbCommandError as e:
            logger.warning(
                "Could not copy the %s config file %s into sandbox %s; the "
                "harness keeps its previous guest copy (%s)",
                harness,
                host_file,
                name,
                e,
            )


def _warn_on_agent_config_mount_drift(
    name: str, harnesses: SelectedHarnesses, saved_config: str
) -> None:
    """Warn when an expected agent config-dir mount is missing.

    msb fixes mounts at sandbox creation, so adding a config directory
    mount (or creating ``~/.claude`` / ``~/.codex`` after the sandbox was
    created) only applies to a newly created sandbox. Failures here are
    non-fatal: an unreadable saved config skips the check.

    :param name: Sandbox name the document belongs to.
    :param harnesses: The selected harnesses.
    :param saved_config: The sandbox's saved config document.
    """
    if not resolve_agent_config_mounts(harnesses, warn_missing=False):
        return
    try:
        binds = parse_inspect_bind_mounts(saved_config)
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Agent config mount drift check for %s failed: %s", name, e)
        return
    missing = missing_agent_config_mounts(binds, harnesses)
    if not missing:
        return
    logger.warning(
        "Agent config directory mounts (%s) are missing from sandbox %s. "
        "Mounts are fixed at sandbox creation, so the harnesses start "
        "without host config and credentials in this sandbox. Remove and "
        "re-create it to apply: agent-circus rm -f && agent-circus up.",
        ", ".join(missing),
        name,
    )


def _warn_on_agent_skill_mount_drift(
    config: AgentCircusConfig,
    name: str,
    harnesses: SelectedHarnesses,
    saved_config: str,
) -> None:
    """Warn when an expected skill directory mount is missing.

    msb fixes mounts at sandbox creation, so a skill directory created
    later (on the host or in the system skill store) stays invisible in
    the sandbox until it is re-created. The ``:ro`` option is stripped
    before comparing, because the saved config may report the read-only
    flag separately from the guest path. Failures here are non-fatal:
    an unreadable saved config skips the check.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name the document belongs to.
    :param harnesses: The selected harnesses.
    :param saved_config: The sandbox's saved config document.
    """
    expected = resolve_agent_skill_mounts(harnesses) + resolve_system_skill_mounts(
        config, create=False
    )
    if not expected:
        return
    try:
        binds = parse_inspect_bind_mounts(saved_config)
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Agent skill mount drift check for %s failed: %s", name, e)
        return
    missing = missing_agent_skill_mounts(config, binds, harnesses)
    if not missing:
        return
    logger.warning(
        "User or system skill directory mounts (%s) are missing from "
        "sandbox %s, so agents in it cannot see all of your skills. "
        "Mounts are fixed at sandbox creation. Remove and re-create it "
        "to apply: agent-circus rm -f && agent-circus up.",
        ", ".join(missing),
        name,
    )


async def _ensure_host_entries(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str
) -> None:
    """Write the selected host entries into the guest ``/etc/hosts``.

    Re-reads the host hosts file on every call so changes apply without
    re-creating the sandbox. Best-effort: failures warn and never block
    the boot.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    """
    if config.hosts is None:
        return
    lines = validate_host_lines(
        select_host_lines(read_hosts_file(config.hosts.file), config.hosts.patterns)
    )
    if config.hosts.patterns and not lines:
        logger.info(
            "No host entries in %s match the [hosts] patterns", config.hosts.file
        )
    loop = loopback_names(lines)
    if loop:
        logger.warning(
            "Host entries resolve to loopback inside the sandbox, not to the "
            "host: %s. Use host.microsandbox.internal (with the 'host' network "
            "profile) to reach host services.",
            ", ".join(loop),
        )
    try:
        result = await guest_exec(
            write_hosts_command(render_host_block(lines)), check=False
        )
        if result.exit_code != 0:
            raise MsbCommandError(
                (result.stderr or result.stdout).strip(),
                returncode=result.exit_code,
                stderr=result.stderr,
            )
    except MsbCommandError as e:
        logger.warning(
            "Could not update /etc/hosts in %s; forwarded host entries may "
            "be missing or stale (%s)",
            name,
            e,
        )
        return
    logger.debug("Wrote %d host entries into %s", len(lines), name)


def _prepare_ssh_agent(config: AgentCircusConfig) -> Path | None:
    """Refresh the host agent link when SSH forwarding is configured.

    :param config: Resolved agent-circus configuration.
    :returns: The link path, or ``None`` when ``[ssh]`` is not configured.
    :raises typer.Exit: If the host agent is unusable (fatal, printed to
        stderr like other configuration errors).
    """
    if config.ssh is None:
        return None
    try:
        return refresh_agent_link()
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e


async def _ensure_ssh_files(
    guest_exec: GuestExec,
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
) -> None:
    """Copy the configured SSH config/known_hosts into the guest (one-way).

    Like the harness config copies: host edits are picked up after
    every boot/start/reuse, guest-side edits are lost on the next
    refresh. The copied files get ``chmod 600`` in the guest right
    after the copy (copied file modes do not survive the transfer, spike
    G4).
    Best-effort: missing host files warn and are skipped; failed copies
    warn and keep the previous guest copy. Never blocks the boot.

    :param guest_exec: Async runner for one captured guest command.
    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    """
    if config.ssh is None:
        return
    copies = ssh_file_copies(config.ssh)
    if not copies:
        return
    try:
        result = await guest_exec(prepare_ssh_dir_command(), check=False)
        if result.exit_code != 0:
            raise MsbCommandError(
                (result.stderr or result.stdout).strip(),
                returncode=result.exit_code,
                stderr=result.stderr,
            )
    except MsbCommandError as e:
        logger.warning(
            "Could not prepare the SSH directory in sandbox %s; SSH config "
            "files are not copied (%s)",
            name,
            e,
        )
        return
    for host, guest in copies:
        if not await asyncio.to_thread(Path(host).is_file):
            logger.warning(
                "SSH file %s not found on the host; skipping its sandbox copy",
                host,
            )
            continue
        try:
            await _copy_into_guest(invoker, gateway, name, host, guest)
            await guest_exec(["chmod", "600", guest])
        except MsbCommandError as e:
            logger.warning(
                "Could not copy the SSH file %s into sandbox %s; the guest "
                "keeps its previous copy (%s)",
                host,
                name,
                e,
            )


async def _ensure_git_config(
    guest_exec: GuestExec,
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
) -> None:
    """Forward the host git config and signing key into the guest.

    Writes a managed gitconfig under ``/root/.config/agent-circus/git``
    (include of the host gitconfig copy plus ``user.signingkey``) and
    inserts one managed include block at the top of the guest's
    ``/root/.gitconfig``; all other content there is kept, and agents'
    own ``git config --global`` settings win over host settings. The
    refresh runs on every boot, start, and reuse; guest edits of the
    managed file are overwritten.

    Best-effort and never raises: missing or invalid host files produce
    log messages and are skipped; failed copies keep the guest's
    previous copies.

    :param guest_exec: Async runner for one captured guest command.
    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    """
    if config.git is None:
        return
    host_config, level, message = resolve_host_gitconfig(config.git)
    if message is not None and level is not None:
        logger.log(level, message)
    reason = None
    if config.git.signing_key_path is not None:
        key_path = Path(config.git.signing_key_path)
        reason = check_ssh_public_key(key_path)
        if reason is not None:
            logger.warning(
                "git.signing_key_path %s: %s; the sandbox gets no signing key",
                config.git.signing_key_path,
                reason,
            )
        if config.ssh is None:
            logger.warning(
                "git.signing_key_path is set but [ssh] is not configured; "
                "commit signing in the sandbox needs the forwarded SSH agent"
            )
    if host_config is None and config.git.signing_key_path is None:
        return
    include_signing_key = reason is None and config.git.signing_key_path is not None
    if host_config is None and not include_signing_key:
        return
    content = render_managed_gitconfig(
        include_host_config=host_config is not None,
        include_signing_key=include_signing_key,
    )
    try:
        result = await guest_exec(write_gitconfig_command(content), check=False)
        if result.exit_code != 0:
            raise MsbCommandError(
                (result.stderr or result.stdout).strip(),
                returncode=result.exit_code,
                stderr=result.stderr,
            )
    except MsbCommandError as e:
        logger.warning(
            "Could not write the git config in sandbox %s; host git config "
            "is not forwarded (%s)",
            name,
            e,
        )
        return
    if host_config is not None:
        try:
            await _copy_into_guest(
                invoker, gateway, name, str(host_config), GIT_GUEST_HOST_CONFIG
            )
        except MsbCommandError as e:
            logger.warning(
                "Could not copy %s into sandbox %s; the guest keeps its "
                "previous copy (%s)",
                host_config,
                name,
                e,
            )
    if reason is None and config.git.signing_key_path is not None:
        try:
            await _copy_into_guest(
                invoker,
                gateway,
                name,
                config.git.signing_key_path,
                GIT_GUEST_SIGNING_KEY,
            )
        except MsbCommandError as e:
            logger.warning(
                "Could not copy %s into sandbox %s; the guest keeps its "
                "previous copy (%s)",
                config.git.signing_key_path,
                name,
                e,
            )


async def _check_ssh_agent(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str
) -> None:
    """Probe the forwarded SSH agent inside the guest; warn on problems.

    The probe is ``ssh-add -l``: exit code 0 lists keys, 1 means the agent
    has no identities, and 2 means it cannot connect (missing route or
    bridge). Exit code 2 is retried briefly, because the image's s6
    services start the guest bridge asynchronously after boot. Never raises.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    """
    if config.ssh is None:
        return
    for attempt in range(SSH_AGENT_PROBE_ATTEMPTS):
        try:
            result = await guest_exec(
                ssh_agent_probe_command(),
                env=SSH_AGENT_PROBE_ENV,
                check=False,
            )
        except MsbCommandError as e:
            logger.debug("SSH agent probe in %s failed: %s", name, e)
            return
        if result.exit_code != 2 or attempt == SSH_AGENT_PROBE_ATTEMPTS - 1:
            break
        await asyncio.sleep(SSH_AGENT_PROBE_DELAY)
    if result.exit_code == 0:
        logger.debug("SSH agent reachable in %s", name)
    elif result.exit_code == 1:
        logger.debug(
            "The forwarded SSH agent in %s has no keys; add one on the host "
            "with: ssh-add",
            name,
        )
    elif result.exit_code == 2:
        logger.warning(
            "Cannot reach the forwarded SSH agent in sandbox %s. If [ssh] "
            "was added after the sandbox was created, re-create it to "
            "apply: agent-circus rm -f && agent-circus up. Otherwise check the "
            "host agent (ssh-add -l) and the guest bridge log "
            "/tmp/ssh-agent-bridge.log.",
            name,
        )
    else:
        logger.debug(
            "ssh-add probe in %s exited with %s: %s (if the image predates "
            "openssh-client, rebuild the image with agent-circus build)",
            name,
            result.exit_code,
            (result.stderr or result.stdout).strip(),
        )


def _fail_on_linked_worktree(workspace: Path) -> None:
    """Exit with an error when the workspace is in a linked Git worktree.

    :param workspace: Workspace directory.
    :raises typer.Exit: If the workspace is in a linked Git worktree.
    """
    try:
        ensure_not_linked_worktree(workspace)
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e


def _repair_guest_path_worktrees(config: AgentCircusConfig, workspace: Path) -> None:
    """Repair worktrees that Git recorded through the guest mount.

    Only with ``[git] worktree_mirror``: without the mirror, guest paths
    are the only valid paths inside the sandbox. Never raises.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory (absolute host path).
    """
    if not config.git_worktree_mirror:
        return
    try:
        guest_root = _workspace_guest_path(config, workspace)
    except ConfigurationError as e:
        logger.debug("Worktree repair skipped: %s", e)
        return
    try:
        repaired = repair_guest_path_worktrees(workspace, guest_root)
    except subprocess.CalledProcessError as e:
        logger.warning(
            "Could not repair Git worktrees that record the sandbox path %s: %s",
            guest_root,
            (e.stderr or "").strip() or e,
        )
        return
    except OSError as e:
        logger.warning(
            "Could not repair Git worktrees that record the sandbox path %s: %s",
            guest_root,
            e,
        )
        return
    for path in repaired:
        logger.info(
            "Repaired Git worktree %s: Git had recorded its sandbox path below "
            "%s; it now records the host path.",
            path,
            guest_root,
        )


def _warn_on_missing_worktrees(workspace: Path) -> None:
    """Warn about registered Git worktrees that are missing on the host.

    Non-fatal; reads only host files.

    :param workspace: Workspace directory.
    """
    missing = find_missing_worktrees(workspace)
    if not missing:
        return
    logger.warning(
        "These Git worktrees of %s do not exist on the host: %s. A worktree "
        "created in the sandbox outside the workspace exists only in the "
        "sandbox, and its uncommitted changes are lost when the sandbox is "
        "removed. Create worktrees below .agent-circus/worktrees/ instead. "
        "Run 'git worktree prune' on the host to drop entries whose "
        "worktree is gone.",
        workspace,
        ", ".join(str(p) for p in missing),
    )


def _warn_on_broken_skill_links(config: AgentCircusConfig, workspace: Path) -> None:
    """Warn about project and user skill links that do not resolve.

    Checks the links against the mounts a new sandbox would get. For a
    sandbox created with other mounts, the result can differ; the mount
    drift warnings cover that case. Non-fatal; reads only host files.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    """
    try:
        skill_dirs, mounts = skill_link_inputs(config, workspace)
    except ConfigurationError as e:
        logger.debug("Skill link check skipped: %s", e)
        return
    broken = find_broken_skill_links(skill_dirs, mounts)
    if not broken:
        return
    logger.warning(
        "These skill links do not work in the sandbox: %s. Agents in the "
        "sandbox cannot load these skills. Use relative links between "
        "mounted directories (installers such as 'npx skills' create them), "
        "and reinstall skills whose target is missing.",
        "; ".join(f"{b.path} -> {b.target} ({b.problem})" for b in broken),
    )


def _prepare_sandbox_worktrees(config: AgentCircusConfig, workspace: Path) -> None:
    """Create the sandbox worktree directory and warn without the mirror.

    Non-fatal: a failure to create the directory only logs a warning.

    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    """
    try:
        ensure_sandbox_worktrees_dir(workspace)
    except OSError as e:
        logger.warning(
            "Could not create %s in %s: %s", SANDBOX_WORKTREES_DIR, workspace, e
        )
    if not config.git_worktree_mirror and has_sandbox_worktrees(workspace):
        logger.warning(
            "%s contains worktrees, but git.worktree_mirror is off. Git "
            "records their paths below /workspace, which do not exist on the "
            "host. Set [git] worktree_mirror = true and re-create the "
            "sandbox: agent-circus rm -f && agent-circus up.",
            workspace / SANDBOX_WORKTREES_DIR,
        )


async def _ensure_git_wrapper(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str, workspace: Path
) -> None:
    """Install the guest ``git`` wrapper that guides worktree locations.

    Rewritten on every boot, start, and reuse. With the git worktree
    mirror on, the wrapper sends worktrees from the workspace mount (e.g.
    ``/workspace``) to the mirror at the host path. Failures are
    non-fatal: the guest then uses the plain git.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory (absolute host path).
    """
    guest_spec = resolve_mounts(config.mounts, workspace).get(str(workspace), "")
    guest_root = guest_spec.split(":", 1)[0]
    mirror_root = str(workspace) if config.git_worktree_mirror else ""
    script = git_wrapper_script(guest_root, mirror_root)
    try:
        result = await guest_exec(
            install_executable_command(script, GIT_WRAPPER_GUEST_PATH), check=False
        )
        if result.exit_code == 0:
            return
        raise MsbCommandError(
            (result.stderr or result.stdout).strip(),
            returncode=result.exit_code,
            stderr=result.stderr,
        )
    except MsbCommandError as e:
        logger.warning(
            "Could not install the git wrapper in sandbox %s; worktree "
            "locations are not checked (%s)",
            name,
            e,
        )


def _folder_docker_volume_name(workspace: Path) -> str | None:
    """Return the docker volume name that 2.0.0 to 3.0.0rc2 used.

    Those releases ignored ``[project] name`` for the volume and always
    used the folder name.

    :param workspace: Workspace directory.
    :returns: The volume name, or ``None`` when the folder name cannot
        become a project name; those releases then created no sandbox.
    """
    try:
        return docker_volume_name_for_sandbox(sandbox_name_for_workspace(workspace))
    except ConfigurationError:
        return None


def _check_docker_volume(
    gateway: MsbGateway, config: AgentCircusConfig, volume: str, workspace: Path
) -> None:
    """Check that an existing persistent docker volume fits the config.

    Reads the volume list through the gateway and compares the volume's
    kind and size with ``msb.sandbox.docker_disk``. When msb itself
    cannot be queried the check is skipped at debug level: the boot
    still validates the volume when it attaches it. When the volume
    does not exist yet, the named-volume boot creates it with the
    configured size. In that case, a volume with the name that older
    releases used gives a warning. It is never renamed or deleted here,
    because it can belong to another project with the same folder name.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param volume: Name of the persistent docker volume.
    :param workspace: Workspace directory.
    :raises typer.Exit: If the volume exists with another kind or size.
    """
    try:
        volumes = run_async(gateway.list_volumes())
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug(
            "Could not list msb volumes to check %s; msb validates the "
            "volume at run time (%s)",
            volume,
            e,
        )
        return
    entry = next((v for v in volumes if v.name == volume), None)
    if entry is None:
        old_volume = _folder_docker_volume_name(workspace)
        if old_volume != volume and any(v.name == old_volume for v in volumes):
            logger.warning(
                "The docker volume %s can contain older docker data of this "
                "project. Earlier versions named the volume after the workspace "
                "folder. agent-circus now uses %s and does not change the old "
                "volume. If no other project uses it, delete it with: "
                "agent-circus msb volume rm %s",
                old_volume,
                volume,
                old_volume,
            )
        logger.info(
            "Creating persistent docker volume %s (%s).",
            volume,
            config.sandbox.docker_disk,
        )
        return
    if entry.kind is not None and entry.kind != "disk":
        typer.echo(
            f"Error: docker volume {volume} exists but is a {entry.kind} "
            f"volume, not a disk volume. Remove it with: msb volume rm {volume}",
            err=True,
        )
        raise typer.Exit(code=1)
    wanted_mib = (
        parse_size_mib(config.sandbox.docker_disk)
        if config.sandbox.docker_disk is not None
        else None
    )
    if (
        entry.capacity_bytes is not None
        and wanted_mib is not None
        and entry.capacity_bytes != wanted_mib * 1024 * 1024
    ):
        typer.echo(
            f"Error: docker volume {volume} has "
            f"{format_capacity(entry.capacity_bytes)}, but "
            f"msb.sandbox.docker_disk is {config.sandbox.docker_disk}. The "
            "size of an existing volume cannot change. Either set "
            f'docker_disk = "{format_capacity(entry.capacity_bytes)}", or '
            "delete the volume and its docker images with: "
            f"msb volume rm {volume}",
            err=True,
        )
        raise typer.Exit(code=1)
    logger.info(
        "Reusing persistent docker volume %s (%s).",
        volume,
        (
            format_capacity(entry.capacity_bytes)
            if entry.capacity_bytes is not None
            else config.sandbox.docker_disk
        ),
    )


def _resolve_data_volumes(
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    guest_paths: Sequence[str],
) -> list[tuple[str, str, int]]:
    """Resolve the configured data stores to named disk volumes.

    :param gateway: The SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Internal sandbox name (``agents-<project>``).
    :param guest_paths: Guest mount paths of the sandbox without mount
        options.
    :returns: ``(volume name, guest path, size in MiB)`` tuples.
    :raises typer.Exit: If a store overlaps a mount, an existing volume
        is not a disk, or a configured size cannot be parsed.
    """
    if not config.data_stores:
        return []
    for store in config.data_stores:
        for guest in guest_paths:
            if guest_paths_overlap(store.mount_path, guest):
                typer.echo(
                    f"Error: data store {store.name!r}: mount path "
                    f"{store.mount_path} overlaps the mount {guest}",
                    err=True,
                )
                raise typer.Exit(code=1)
    configured: list[tuple[DataStoreConfig, str, int]] = []
    for store in config.data_stores:
        size_mib = parse_size_mib(store.size)
        if size_mib is None:
            raise ConfigurationError(
                f"Cannot parse data store {store.name!r} size {store.size!r}"
            )
        configured.append((store, data_volume_name(name, store.name), size_mib))
    try:
        volumes = run_async(gateway.list_volumes())
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug(
            "Could not list msb volumes to check data stores; msb validates "
            "the volumes at run time (%s)",
            e,
        )
        return [
            (volume, store.mount_path, size_mib)
            for store, volume, size_mib in configured
        ]
    by_name = {volume.name: volume for volume in volumes}
    resolved: list[tuple[str, str, int]] = []
    for store, volume, configured_mib in configured:
        entry = by_name.get(volume)
        if entry is None:
            logger.info(
                "Creating data store %s (%s) as volume %s.",
                store.name,
                store.size,
                volume,
            )
            resolved.append((volume, store.mount_path, configured_mib))
            continue
        if entry.kind is not None and entry.kind != "disk":
            typer.echo(
                f"Error: data store volume {volume} is a {entry.kind} volume, "
                "not a disk volume.",
                err=True,
            )
            raise typer.Exit(code=1)
        size_mib = configured_mib
        if (
            entry.capacity_bytes is not None
            and entry.capacity_bytes != configured_mib * 1024 * 1024
        ):
            existing = format_capacity(entry.capacity_bytes)
            logger.warning(
                "Data store %s has %s, but the configuration says %s. The "
                "size of an existing store cannot change, so agent-circus "
                "uses %s.",
                store.name,
                existing,
                store.size,
                existing,
            )
            size_mib = entry.capacity_bytes // (1024 * 1024)
        resolved.append((volume, store.mount_path, size_mib))
    return resolved


def _sandbox_creation_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return the env values that can be persisted at sandbox creation.

    ``msb run --env`` passes values literally: a value containing ``$``
    would poison the persisted sandbox environment with an unexpanded
    string. Such values expand when agent-circus runs commands (exec,
    hooks, daemons), so they are skipped here; literal values keep the
    current behavior.

    :param env: Merged ``[env]`` variables.
    :returns: Values safe to pass to ``msb run --env``.
    """
    skipped = sorted(k for k, v in env.items() if "$" in v)
    if skipped:
        logger.debug(
            "Skipping $ references in %s at sandbox creation; they expand "
            "when agent-circus runs commands in the guest.",
            ", ".join(skipped),
        )
    return {k: v for k, v in env.items() if "$" not in v}


def _daemon_envs(
    config: AgentCircusConfig,
) -> dict[str, tuple[dict[str, str], frozenset[str]]]:
    """Return the merged environment of every configured daemon.

    The environment of a daemon is, in increasing precedence: the
    ``[env]`` variables, the top-level ``env_passthrough``
    variables, ``SSH_AUTH_SOCK`` (when ``[ssh]`` is configured), the
    daemon's own ``env_passthrough`` variables, and its ``env`` entries.
    ``HOME`` defaults to :data:`GUEST_HOME` (the guest runs as root, but
    the s6 boot environment msb does not guarantee ``HOME``; harnesses
    such as OpenCode resolve their config below ``$HOME``); explicit
    configuration wins.

    :param config: Resolved agent-circus configuration.
    :returns: Mapping of daemon name to ``(environment, shell word
        names)``.
    :raises ConfigurationError: If a passthrough variable is unset on the
        host.
    """
    envs: dict[str, tuple[dict[str, str], frozenset[str]]] = {}
    for daemon in config.daemons:
        env, shell_words = merged_env(config, daemon.env_passthrough, daemon.env)
        # Daemons run under s6 with the VM boot environment (with-contenv),
        # which msb does not guarantee to carry HOME; an interactive exec
        # shell always has it. Without HOME, harnesses like OpenCode cannot
        # resolve their config below ~/.config and fall back to defaults.
        env.setdefault("HOME", GUEST_HOME)
        envs[daemon.name] = (env, shell_words)
    return envs


def _daemon_url(config: AgentCircusConfig, port: int) -> str | None:
    """Return the host URL that reaches a guest TCP port, if forwarded.

    :param config: Resolved agent-circus configuration.
    :param port: Guest TCP port the daemon listens on.
    :returns: ``http://`` URL of the first matching TCP port forward, or
        ``None`` when no TCP forward publishes the port.
    """
    forward = next(
        (
            f
            for f in config.port_forwards
            if f.protocol == "tcp" and f.guest_port == port
        ),
        None,
    )
    if forward is None:
        return None
    if forward.host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    elif ":" in forward.host:
        host = f"[{forward.host}]"
    else:
        host = forward.host
    return f"http://{host}:{forward.host_port}"


def _proxy_port_or_default() -> int:
    """Return the resolved proxy port, falling back to the default.

    Uses ``resolve_proxy_port(None)``; an invalid
    ``AGENT_CIRCUS_PROXY_PORT`` falls back to :data:`DEFAULT_PROXY_PORT`
    with a debug log (the URLs should not break over it).

    :returns: The proxy host port to use in URL output.
    """
    try:
        return resolve_proxy_port(None)
    except ConfigurationError as e:
        logger.debug(
            "Ignoring invalid %s for URL output (%s); using %s",
            PROXY_PORT_ENV_VAR,
            e,
            DEFAULT_PROXY_PORT,
        )
        return DEFAULT_PROXY_PORT


def _display_url(
    config: AgentCircusConfig, name: str, daemon: DaemonConfig
) -> str | None:
    """Return the URL shown to the user for a daemon.

    Exposed daemons (a port plus ``expose``) show the central proxy URL;
    others fall back to the direct ``[[port_forwards]]`` URL.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name (the URL's second subdomain label).
    :param daemon: Daemon to describe.
    :returns: The URL, or ``None`` when the daemon has no port.
    """
    if daemon.port is None:
        return None
    if daemon.expose:
        return proxy_url(daemon.name, name, _proxy_port_or_default())
    return _daemon_url(config, daemon.port)


async def _wait_for_daemon_port(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str, daemon: DaemonConfig
) -> bool:
    """Wait until an autostarted daemon's guest port accepts connections.

    The daemon must have a ``port``; callers filter daemons without one.
    The wait probes the guest port for :data:`DAEMON_READY_TIMEOUT`
    seconds and never raises.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param daemon: Daemon to wait for; ``daemon.port`` must not be ``None``.
    :returns: Whether the port opened in time.
    """
    port = daemon.port
    if port is None:
        return True
    try:
        result = await guest_exec(
            ["sh", "-c", build_port_wait_script(port, DAEMON_READY_TIMEOUT)],
            check=False,
            timeout=DAEMON_READY_TIMEOUT + 15,
        )
    except MsbCommandError as e:
        logger.debug("Port wait for daemon %s in %s failed: %s", daemon.name, name, e)
        result = None
    url = _display_url(config, name, daemon)
    if result is not None and result.exit_code == 0:
        logger.info(
            "Daemon %s is ready on guest port %s%s",
            daemon.name,
            port,
            f" ({url})" if url else "",
        )
        return True
    logger.warning(
        "Daemon %s did not open guest port %s within %s s. "
        "See: agent-circus daemon logs %s",
        daemon.name,
        port,
        DAEMON_READY_TIMEOUT,
        daemon.name,
    )
    return False


async def _ensure_router(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str
) -> None:
    """Install or update the circus-router s6 service in the sandbox.

    The router carries the routes of every exposed daemon, so it is
    (re)installed on every boot, start and reuse, like the daemons.
    Never raises: failures warn (when any daemon is exposed; otherwise a
    debug note suffices) and leave the sandbox running without a router,
    so the proxy cannot reach its daemons.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    """
    if config.sandbox.init == INIT_NONE:
        return
    routes = exposed_routes(config.daemons)
    script = build_router_install_script(routes)
    try:
        result = await guest_exec(
            ["sh", "-c", script],
            env=encode_router_script(),
            check=False,
        )
    except MsbCommandError as e:
        _warn_router_failed(name, routes, str(e), None)
        return
    if result.exit_code == 0:
        if routes:
            logger.info("Router installed in %s (%d route(s))", name, len(routes))
        return
    reason = (result.stderr or result.stdout).strip()
    _warn_router_failed(name, routes, reason, result.exit_code)


def _warn_router_failed(
    name: str,
    routes: dict[str, int],
    reason: str,
    returncode: int | None,
) -> None:
    """Log a router install failure as a warning or a debug note.

    Without exposed daemons there is nothing the proxy could reach, so a
    failure only matters at debug level.

    :param name: Sandbox name.
    :param routes: Exposed daemon routes that were meant to be installed.
    :param reason: Captured failure reason.
    :param returncode: Exit code of the install exec, or ``None`` when it
        could not run at all.
    """
    message = _router_failure_message(name, routes, reason, returncode)
    if routes:
        logger.warning("%s", message)
    else:
        logger.debug("%s", message)


def _router_failure_message(
    name: str,
    routes: dict[str, int],
    reason: str,
    returncode: int | None,
) -> str:
    """Build the failure message for a router install attempt.

    :param name: Sandbox name.
    :param routes: Exposed daemon routes of the install attempt.
    :param reason: Captured failure reason (stderr/stdout or exception).
    :param returncode: Exit code of the install exec, or ``None``.
    :returns: The log message text.
    """
    if returncode == 3:
        return (
            f"The router is not installed in {name}: the sandbox image has "
            "no s6-overlay as PID 1"
        )
    if returncode == EXIT_SVSCAN_NOT_READY:
        return f"The router is not installed in {name}: s6-svscan did not start"
    if returncode == EXIT_NO_PYTHON:
        return (
            f"The sandbox image has no python3; the proxy cannot reach the "
            f"daemons of {name}. Install python3 in the image or re-create "
            "the sandbox with an image that has it"
        )
    detail = (
        f" (exit code {returncode}): {reason}"
        if returncode is not None
        else f": {reason}"
    )
    return f"The router is not installed in {name}{detail}"


async def _ensure_daemons(
    guest_exec: GuestExec, config: AgentCircusConfig, name: str, workspace: Path
) -> None:
    """Register the configured daemons with s6 inside the sandbox.

    Runs the install script from :mod:`agent_circus.daemons` in the guest
    and waits for the ports of autostarted daemons. Never raises: config
    or msb failures warn and leave the sandbox running without daemons.

    :param guest_exec: Async runner for one captured guest command.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory (for the daemon workdir).
    """
    if not config.daemons:
        return
    try:
        envs = _daemon_envs(config)
        script = build_install_script(
            config.daemons, resolve_agent_workdir(config, workspace)
        )
        result = await guest_exec(
            ["sh", "-c", script],
            env=encode_env_files(envs),
            check=False,
        )
    except (ConfigurationError, MsbCommandError, ValueError) as e:
        logger.warning("Daemons are not registered in %s: %s", name, e)
        return
    if result.exit_code == 3:
        logger.warning(
            "Daemons are not registered in %s: the sandbox image has no "
            "s6-overlay as PID 1",
            name,
        )
        return
    if result.exit_code == EXIT_SVSCAN_NOT_READY:
        logger.warning(
            "Daemons are not registered in %s: s6-svscan did not start within %.0f s",
            name,
            SVSCAN_WAIT_TRIES * SVSCAN_WAIT_INTERVAL_S,
        )
        return
    if result.exit_code != 0:
        logger.warning(
            "Daemons are not registered in %s (exit code %s): %s",
            name,
            result.exit_code,
            result.stderr.strip(),
        )
        return
    logger.info("Registered %d daemon(s) in %s", len(config.daemons), name)
    for daemon in config.daemons:
        if daemon.autostart and daemon.port is not None:
            await _wait_for_daemon_port(guest_exec, config, name, daemon)


def _hook_failed(hook: HookConfig, reason: str) -> bool:
    """Log a failed hook; return ``False`` only for a required hook.

    :param hook: The failed hook.
    :param reason: Short reason for the log message.
    :returns: ``True`` when the command may continue.
    """
    if hook.name.startswith(HARNESS_HOOK_PREFIX):
        # Harness hooks do not appear in 'agent-circus hook logs'.
        hint = f"log in the sandbox: {log_path(hook.name)}"
    else:
        hint = f"see 'agent-circus hook logs {hook.name}'"
    if hook.required:
        logger.error("The required %s hook failed (%s); %s.", hook.name, reason, hint)
        return False
    logger.warning("The %s hook failed (%s); %s.", hook.name, reason, hint)
    return True


async def _run_hook(
    guest_exec: GuestExec,
    guest_exec_pass_through: Callable[..., Coroutine[Any, Any, int]],
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    hook: HookConfig,
    content: str,
    *,
    force: bool,
    quiet: bool,
    strict: bool = False,
    literal_env: Mapping[str, str] | None = None,
) -> bool:
    """Run one hook in the sandbox.

    :param guest_exec: Async runner for one captured guest command
        (quiet mode).
    :param guest_exec_pass_through: Async runner for one guest command
        with live output (non-quiet mode).
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory (for the default workdir).
    :param hook: Hook to run.
    :param content: Script content (from :func:`load_hook_script`).
    :param force: Run even when the hook is up to date.
    :param quiet: Capture the output instead of showing it (ACP mode).
    :param strict: Treat every failure as fatal, even for an optional
        hook (interactive ``hook run`` mode).
    :param literal_env: Extra literal environment values for this hook;
        they are not expanded by the guest shell and they win over user
        values.
    :returns: ``True`` when the command may continue (success, or failure
        of an optional hook); always ``False`` on failure in strict mode.
    """

    def fail(reason: str) -> bool:
        """Log the failure; honor strict mode."""
        ok = _hook_failed(hook, reason)
        return ok and not strict

    key = hook_key_hash(content) if hook.name == "provision" else None
    try:
        merged, shell_keys = merged_env(config, hook.env_passthrough, hook.env)
        runner_env = build_run_env(content, key, hook.timeout)
        if literal_env:
            runner_env.update(literal_env)
        env = {**merged, **runner_env}
        # The runner's own variables are literal and win over user values.
        shell_env = {k: merged[k] for k in shell_keys if k not in runner_env}
    except ConfigurationError as e:
        return fail(str(e))
    workdir = hook.workdir or resolve_agent_workdir(config, workspace)
    logger.info(
        "Running the %s hook in %s (log in the sandbox: %s)...",
        hook.name,
        name,
        log_path(hook.name),
    )
    # The env wrapper (guest shell words) is shared by both backends:
    # the gateway takes the wrapped command, build_exec_args rebuilds
    # the same argv from it.
    command, exec_env = exec_command_with_env(
        build_hook_run_args(hook.name, force), env=env, shell_env=shell_env
    )
    try:
        if quiet:
            result = await guest_exec(
                command, env=exec_env or None, workdir=workdir, check=False
            )
            rc = result.exit_code
        else:
            rc = await guest_exec_pass_through(
                command, env=exec_env or None, workdir=workdir
            )
    except MsbCommandError as e:
        return fail(str(e))
    if rc == 0:
        logger.info("The %s hook finished in %s.", hook.name, name)
        return True
    if rc == EXIT_TIMEOUT and hook.timeout:
        reason = f"timed out after {hook.timeout} s"
    elif rc == EXIT_RUNNER_FAILED:
        reason = "the hook runner failed in the sandbox"
    else:
        reason = f"exit code {rc}"
    return fail(reason)


async def _ensure_hooks(
    guest_exec: GuestExec,
    guest_exec_pass_through: Callable[..., Coroutine[Any, Any, int]],
    config: AgentCircusConfig,
    name: str,
    workspace: Path,
    harnesses: SelectedHarnesses,
    *,
    run_provision: bool,
    quiet: bool,
    setting_values: Mapping[str, dict[str, str]] | None = None,
    missing_settings: Mapping[str, list[SettingDefinition]] | None = None,
    proxy_port: int = DEFAULT_PROXY_PORT,
) -> bool:
    """Run the due harness and project hooks in the sandbox.

    The startup hooks of the selected harnesses run first, in harness
    name order, under the hook name ``harness-<name>``; then the project
    hooks: ``provision``, then ``startup``. With *run_provision* false,
    a due ``provision`` hook is only reported. A failing check never
    blocks the sandbox.

    :param guest_exec: Async runner for one captured guest command.
    :param guest_exec_pass_through: Async runner for one guest command
        with live output.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param workspace: Workspace directory.
    :param harnesses: The selected harnesses.
    :param run_provision: Run a due ``provision`` hook (else warn only).
    :param quiet: Capture hook output instead of showing it (ACP mode).
    :param setting_values: Resolved harness setting values by harness
        name.
    :param missing_settings: Missing required harness settings by harness
        name.
    :param proxy_port: Host port of the central proxy for daemon URLs.
    :returns: ``False`` if a required hook failed, else ``True``.
    """
    values_by_harness = setting_values or {}
    missing_by_harness = missing_settings or {}
    for selected in harnesses.harnesses:
        definition_hook = selected.definition.startup_hook
        if definition_hook is None:
            continue
        hook = replace(definition_hook, name=f"harness-{selected.name}")
        missing_for_harness = missing_by_harness.get(selected.name, [])
        if missing_for_harness:
            names = ", ".join(setting.name for setting in missing_for_harness)
            if run_provision:
                logger.warning(
                    "Skipping the %s hook, because required harness settings "
                    "are missing: %s.",
                    hook.name,
                    names,
                )
            else:
                logger.debug(
                    "Skipping the %s hook, because required harness settings "
                    "are missing: %s.",
                    hook.name,
                    names,
                )
            continue
        try:
            content = load_hook_script(hook, selected.definition.path)
        except ConfigurationError as e:
            if not _hook_failed(hook, str(e)):
                return False
            continue
        literal_env = {
            f"HARNESS_SETTING_{key.upper()}": value
            for key, value in values_by_harness.get(selected.name, {}).items()
        }
        exposed = exposed_routes(config.daemons)
        for daemon in selected.definition.daemons:
            if daemon.name not in exposed:
                continue
            variable = f"HARNESS_DAEMON_URL_{daemon.name.upper().replace('-', '_')}"
            literal_env[variable] = proxy_url(daemon.name, name, proxy_port)
        if not await _run_hook(
            guest_exec,
            guest_exec_pass_through,
            config,
            name,
            workspace,
            hook,
            content,
            force=False,
            quiet=quiet,
            literal_env=literal_env,
        ):
            return False
    hooks = [h for h in (config.hooks.provision, config.hooks.startup) if h is not None]
    if not hooks:
        return True
    contents: dict[str, str] = {}
    for hook in hooks:
        try:
            contents[hook.name] = load_hook_script(hook, workspace)
        except ConfigurationError as e:
            if not _hook_failed(hook, str(e)):
                return False
    if not contents:
        return True
    provision_hash = (
        hook_key_hash(contents["provision"]) if "provision" in contents else None
    )
    try:
        check = await guest_exec(
            ["sh", "-c", build_check_script()],
            env=build_check_env(provision_hash, "startup" in contents) or None,
            check=False,
        )
    except MsbCommandError as e:
        logger.warning("Could not check the hooks in %s: %s", name, e)
        return True
    if check.exit_code != 0:
        logger.warning(
            "Could not check the hooks in %s (exit code %s).",
            name,
            check.exit_code,
        )
        return True
    due = parse_check_output(check.stdout)
    provision = config.hooks.provision
    if "provision" in due and provision is not None and "provision" in contents:
        if not run_provision:
            logger.warning(
                "The provision hook in %s is new or changed; run 'agent-circus up' "
                "to run it.",
                name,
            )
        else:
            if due["provision"] == "changed":
                logger.info(
                    "The provision script changed since the last run in %s.", name
                )
            if not await _run_hook(
                guest_exec,
                guest_exec_pass_through,
                config,
                name,
                workspace,
                provision,
                contents["provision"],
                force=False,
                quiet=quiet,
            ):
                return False
    startup = config.hooks.startup
    if "startup" in due and startup is not None and "startup" in contents:
        ran = await _run_hook(
            guest_exec,
            guest_exec_pass_through,
            config,
            name,
            workspace,
            startup,
            contents["startup"],
            force=False,
            quiet=quiet,
        )
        if not ran:
            return False
    return True


def _exit_on_hook_failure() -> None:
    """Exit after a required hook failed; the sandbox keeps running.

    :raises typer.Exit: Always, with exit code 1.
    """
    typer.echo(
        "Error: a required hook failed. The sandbox keeps running. Fix the "
        "hook and run 'agent-circus up' again.",
        err=True,
    )
    raise typer.Exit(code=1)


def _log_unused_host_agent_skills() -> None:
    """Log at debug level when host ``~/.agents/skills`` holds skills.

    Host ``~/.agents/skills`` is no longer mounted, so its skills are
    missing in new sandboxes. The note is debug level on purpose: host
    tools (e.g. ``npx skills -g``) also write there, and agent-circus is
    independent of that directory. Non-fatal; reads only host files.
    """
    skills_dir = Path(os.environ.get("HOME", str(Path.home()))) / ".agents" / "skills"
    try:
        has_entries = (
            skills_dir.is_dir() and next(skills_dir.iterdir(), None) is not None
        )
    except OSError as e:
        logger.debug("Could not read host skill directory %s: %s", skills_dir, e)
        return
    if not has_entries:
        return
    logger.debug(
        "Your host skills in %s are not available in agent-circus sandboxes. "
        "Install them as system skills: agent-circus skills add <source>. "
        "See 'System skills' at %s/agents.md#system-skills",
        skills_dir,
        DOCS_URL,
    )


def _ensure_sandbox_running(
    invoker: MsbInvoker,
    config: AgentCircusConfig,
    workspace: Path,
    *,
    target: ProjectTarget | None = None,
    pull: PullPolicy | None = None,
    assume_yes: bool = False,
    sync_daemons: bool = False,
    quiet: bool = False,
    tar_dir: Path | None = None,
) -> None:
    """Ensure the workspace sandbox exists and is running.

    Status messages go through logging (stderr by default, file-only in
    ACP mode), so this is safe to call before an ACP stream that owns
    stdout and must not receive stderr output. Fatal errors print to
    stderr and exit.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param workspace: Workspace directory.
    :param target: Pre-resolved project target from
        :func:`resolve_workspace_project_target`; ``None`` resolves it
        here (callers that already resolved pass it to avoid a second
        discovery round).
    :param pull: Pull policy for the base; ``None`` uses
        ``[image] pull`` from the config.
    :param assume_yes: Accept a new base major version without asking.
    :param sync_daemons: Also register daemons in an already-running
        sandbox, to apply config changes.
    :param quiet: Capture hook output (ACP mode).
    :param tar_dir: Directory for the temporary image archive when the
        image must be built; see :func:`image_tar_dir`.
    :raises typer.Exit: If the image is missing and building is not allowed,
        or the workspace is in a linked Git worktree, or a required hook
        fails. Hooks run after the dockerd check and before daemons.
    """
    # Ownership first: every step below has side effects, so a project
    # whose recorded workspace differs must stop here. This covers `up`
    # and the exec path that boots on demand. The linked-worktree guard
    # is a pure host check and stays first.
    _fail_on_linked_worktree(workspace)
    # A broken harness definition or a daemon clash stops the command
    # before its first side effect; `rm`, `ps`, and `logs` do not load
    # the selection. The merged env feeds merged_env and the creation
    # env below.
    config, harnesses = _merge_harnesses_or_exit(config, workspace)
    if target is None:
        try:
            target = resolve_workspace_project_target(
                create_gateway(config.binary), config, workspace, allow_create=True
            )
        except AgentCircusError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _repair_guest_path_worktrees(config, workspace)
    _warn_on_missing_worktrees(workspace)
    _warn_on_broken_skill_links(config, workspace)
    _prepare_sandbox_worktrees(config, workspace)
    # The current composite tag is only known when everything is cached;
    # an existing sandbox never triggers a pull, an install, or a
    # composition, so an unknown tag only skips the drift check.
    current = current_composite_tag(config, harnesses)
    try:
        # Config-only validation, no host state is created. The full
        # prospective mount list (with create=True) is built in the
        # fresh-sandbox branch only: an existing sandbox must be judged
        # against its own mounts, not against shares a new boot would
        # add.
        effective_mounts(config, workspace)
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e

    link = _prepare_ssh_agent(config)

    for entry in config.additional_dirs:
        if os.path.isdir(entry.path):
            continue
        if os.path.exists(entry.path):
            detail = "exists but is not a directory"
        else:
            detail = "does not exist on the host"
        typer.echo(
            f"Error: additional_dirs entry {entry.name!r}: host path "
            f"{entry.path!r} {detail}.",
            err=True,
        )
        raise typer.Exit(code=1)

    gateway = create_gateway(config.binary)
    sandboxes = _list_sandboxes(gateway, running_only=False)
    existing = {s.name: s for s in sandboxes}.get(name)
    is_running = existing is not None and (existing.status or "").lower() == "running"
    values, missing = resolve_harness_settings(config.harnesses, harnesses)
    if missing:
        lines = _missing_settings_lines(missing)
        if is_running:
            if sync_daemons:
                logger.warning(
                    "These harness settings are missing. The next start of the "
                    "sandbox will fail:\n%s",
                    "\n".join(lines),
                )
        else:
            _exit_on_missing_settings(missing)
    proxy_port = _resolve_proxy_port_or_exit()
    if is_running:
        logger.info("Sandbox %s is already running; reusing it.", name)
        run_async(
            _provision_reused_sandbox(
                invoker,
                gateway,
                config,
                name,
                workspace,
                harnesses,
                current=current,
                existing=existing,
                sync_daemons=sync_daemons,
                quiet=quiet,
                setting_values=values,
                missing_settings=missing,
                proxy_port=proxy_port,
            )
        )
        return

    if existing is not None:
        _fail_on_missing_kvm_access()
        logger.info("Starting existing sandbox %s...", name)
        _fail_on_occupied_ports(config)
        _warn_on_occupied_router_port(invoker, name)
        _ensure_shadow_masks(
            invoker,
            create_gateway(config.binary),
            config,
            name,
            workspace,
            running=False,
        )

        async def start_and_provision() -> None:
            """Start the sandbox, then refresh it, in one event loop."""
            try:
                await gateway.start(name)
            except MsbCommandError as e:
                _exit_on_boot_error(e)
            await _provision_after_start(
                invoker, gateway, config, name, workspace, harnesses
            )
            await _provision_shared_tail(
                invoker,
                gateway,
                config,
                name,
                workspace,
                harnesses,
                quiet=quiet,
                setting_values=values,
                missing_settings=missing,
                proxy_port=proxy_port,
            )

        run_async(start_and_provision())
        return
    else:
        _fail_on_missing_kvm_access()
        image_tag = _prepare_image_or_exit(
            invoker,
            config,
            harnesses,
            pull=pull or PullPolicy(config.image.pull),
            assume_yes=assume_yes,
            interactive=not quiet and sys.stdin.isatty(),
            tar_dir=tar_dir,
            progress=logger.info,
        )
        _log_unused_host_agent_skills()
        logger.info("Booting sandbox %s from %s...", name, image_tag)
        # Built once and used for both the mask validation and the boot
        # argv, so the validation sees exactly the shares this boot will
        # send, including the harness config and skill mounts. An
        # existing sandbox is verified against its own mounts instead:
        # a share the boot would add newly must not reject it.
        try:
            sandbox_mounts = collect_sandbox_mounts(
                config, workspace, harnesses, create=True
            )
            shadow_masks = resolve_shadow_masks(
                config, workspace, shares=sandbox_mounts
            )
        except ConfigurationError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1) from e
        if shadow_masks:
            ensure_shadow_source_file()
        docker_volume = (
            docker_volume_name_for_sandbox(name)
            if config.sandbox.docker_disk_persist
            else None
        )
        uv_environment = uv_project_environment(config)
        if docker_volume is not None:
            _check_docker_volume(
                create_gateway(config.binary), config, docker_volume, workspace
            )
        guest_paths = [
            guest.split(":", 1)[0] for _host, guest in [*sandbox_mounts, *shadow_masks]
        ]
        data_volumes = _resolve_data_volumes(
            create_gateway(config.binary), config, name, guest_paths
        )
        _fail_on_occupied_ports(config)

        async def boot_and_provision() -> None:
            """Boot the sandbox, then refresh it, in one event loop."""
            try:
                await _boot_via_sdk(
                    config,
                    workspace,
                    name,
                    link,
                    image=image_tag,
                    sandbox_mounts=sandbox_mounts,
                    shadow_masks=shadow_masks,
                    port_forwards=boot_port_forwards(config),
                    docker_volume=docker_volume,
                    uv_environment=uv_environment,
                    data_volumes=data_volumes,
                )
            except ConfigurationError as e:
                typer.echo(f"Error: {e}", err=True)
                raise typer.Exit(code=1) from e
            except MsbCommandError as e:
                if "already attached" in str(e):
                    matched_volume = next(
                        (
                            volume
                            for volume, _guest, _size in sorted(
                                data_volumes,
                                key=lambda entry: len(entry[0]),
                                reverse=True,
                            )
                            if volume in str(e)
                        ),
                        None,
                    )
                    if matched_volume is not None:
                        store = next(
                            store.name
                            for store in config.data_stores
                            if data_volume_name(name, store.name) == matched_volume
                        )
                        typer.echo(
                            f"Error: data store {store} is in use by another "
                            "running sandbox. A disk volume can only be attached "
                            "to one sandbox at a time. Stop the other sandbox and "
                            "try again.",
                            err=True,
                        )
                        raise typer.Exit(code=1) from e
                    if docker_volume is not None:
                        typer.echo(
                            f"Error: docker volume {docker_volume} is in use by "
                            "another running sandbox. A disk volume can only be "
                            "attached to one sandbox at a time. Stop the other "
                            "sandbox and try again.",
                            err=True,
                        )
                        raise typer.Exit(code=1) from e
                _exit_on_boot_error(e)
            await _provision_after_boot(
                invoker, gateway, config, name, workspace, harnesses
            )
            await _provision_shared_tail(
                invoker,
                gateway,
                config,
                name,
                workspace,
                harnesses,
                quiet=quiet,
                setting_values=values,
                missing_settings=missing,
                proxy_port=proxy_port,
            )

        run_async(boot_and_provision())


def _exit_on_boot_error(error: MsbCommandError) -> NoReturn:
    """Report a failed ``msb run`` or ``msb start`` and stop.

    The traceback goes to the debug log only; the user sees the msb
    message and its remedy hint as one error line.

    :param error: The failure raised by the boot command.
    :raises typer.Exit: Always, with code 1.
    """
    logger.debug("Sandbox boot failed", exc_info=error)
    typer.echo(f"Error: {error}", err=True)
    raise typer.Exit(code=1) from error


def _stop_sandbox(
    invoker: MsbInvoker,
    config: AgentCircusConfig,
    name: str,
    *,
    time_limit: float | None = None,
) -> None:
    """Stop the sandbox, working around msb's stop with an s6 init.

    With s6-overlay as PID 1, ``msb stop`` never completes (the guest
    agent no longer is PID 1). The shutdown is then triggered in the
    guest (``kill -TERM 1``) and agent-circus waits until the sandbox is
    reported as stopped, at most ``stop_timeout`` seconds, before it
    forces the stop. Other sandboxes use a plain stop. Both backends
    share the step flow (see :func:`_run_stop_steps`); the stop calls
    and the poll go through the gateway on the sdk backend and through
    the binary invoker on the cli backend.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param time_limit: Optional limit in seconds for the complete stop
        flow. Without it, the stop waits for ``_run_stop_steps``.
    :raises MsbCommandError: If the plain or forced stop fails.
    :raises TimeoutError: If *time_limit* expires before the flow ends.
    """
    gateway = create_gateway(config.binary)
    guest_exec = _guest_exec(name, invoker, gateway)

    async def listed() -> list[SandboxInfo]:
        """Read all sandboxes; failures read as empty (debug-logged)."""
        try:
            return await gateway.list_sandboxes(running_only=False)
        except (MsbCommandError, ConfigurationError) as e:
            logger.debug("Sandbox list during stop of %s failed: %s", name, e)
            return []

    async def plain_stop() -> None:
        await gateway.stop(name)

    async def force_stop() -> None:
        await gateway.stop(name, force=True)

    stop_steps = _run_stop_steps(
        config, name, listed, plain_stop, force_stop, guest_exec
    )
    if time_limit is None:
        run_async(stop_steps)
    else:
        run_async(asyncio.wait_for(stop_steps, timeout=time_limit))


def _stop_before_removal(
    invoker: MsbInvoker, config: AgentCircusConfig, name: str
) -> None:
    """Stop a running sandbox cleanly before its removal.

    A missing or non-running sandbox needs no stop. A failed or timed-out
    stop logs a warning and returns, so the forced removal still runs.
    The helper always probes PID 1 with the default init mode, because
    ``rm -f <project>`` can remove a project of another workspace and
    the loaded configuration may not match that project. Shortcoming:
    ``stop_timeout`` still comes from the loaded configuration, not from
    the project that is removed by name.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    """
    try:
        gateway = create_gateway(config.binary)
        entry = find_sandbox_entry(gateway, name)
        if entry is None or (entry.status or "").lower() != "running":
            return
        # The loaded configuration belongs to the current workspace, not
        # to a project that rm -f removes by name. Probe PID 1 anyway, so
        # a sandbox without s6 still gets the plain stop.
        stop_config = replace(
            config, sandbox=replace(config.sandbox, init=DEFAULT_INIT)
        )
        _stop_sandbox(
            invoker,
            stop_config,
            name,
            time_limit=config.sandbox.stop_timeout + REMOVE_STOP_MARGIN_S,
        )
    except (AgentCircusError, TimeoutError) as e:
        logger.warning(
            "Sandbox %s is removed without a clean stop. The last writes "
            "can be lost: %s",
            name,
            e,
        )


async def _run_stop_steps(
    config: AgentCircusConfig,
    name: str,
    listed: Callable[[], Awaitable[list[SandboxInfo]]],
    plain_stop: Callable[[], Awaitable[None]],
    force_stop: Callable[[], Awaitable[None]],
    guest_exec: GuestExec,
) -> None:
    """Run the shared s6 stop steps with async reads.

    The sdk and cli backends share the flow: no s6 init means a plain
    stop; an s6 init whose PID 1 probe fails or is not s6 gets a plain
    stop too; otherwise the daemons stop first, the guest init shuts
    the sandbox down, and a poll waits for the stopped status before a
    forced stop at the deadline. The stop calls and the poll go through
    the gateway on the sdk backend, and the guest commands (PID 1
    probe, daemon stop, sync, init shutdown) through *guest_exec*,
    which reaches the gateway on the sdk backend and the binary
    invoker on the cli backend.

    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param listed: Async read of all sandboxes.
    :param plain_stop: Async graceful stop.
    :param force_stop: Async forced stop.
    :param guest_exec: Async runner for one captured guest command.
    :raises MsbCommandError: If a stop call fails.
    """
    if config.sandbox.init == INIT_NONE:
        await plain_stop()
        return
    try:
        result = await guest_exec(["cat", "/proc/1/comm"], check=False)
    except MsbCommandError:
        result = None
    if (
        result is None
        or result.exit_code != 0
        or (result.stdout.strip() != S6_PID1_COMM)
    ):
        await plain_stop()
        return
    logger.info("Shutting down the services in %s...", name)
    logger.info("Stopping the daemons in %s...", name)
    try:
        await guest_exec(["sh", "-c", build_stop_all_script()], check=False)
    except MsbCommandError as e:
        logger.debug("Stopping the daemons in %s failed: %s", name, e)
    # Flush the guest page cache before the init shutdown: ext4 likely
    # keeps the inode of a file written seconds before the stop, so
    # without a sync the file comes back empty after the next start
    # (M10 finding, both backends; confirmed once M10 passes on the new
    # build). Best effort: a failed sync must not block the stop, and
    # the forced stop would lose the data anyway. The timeout goes into
    # the runner (the invoker kills the process; the SDK bounds the
    # exec natively), so the work really stops.
    try:
        await guest_exec(["sync"], check=False, timeout=STOP_SYNC_TIMEOUT_S)
    except MsbCommandError as e:
        logger.debug("Guest sync before stop of %s failed: %s", name, e)
    try:
        await guest_exec(["sh", "-c", "kill -TERM 1"], check=False)
    except MsbCommandError as e:
        logger.debug("Init shutdown exec in %s failed: %s", name, e)
    deadline = _monotonic() + config.sandbox.stop_timeout
    while _monotonic() < deadline:
        entries = await listed()
        entry = next((s for s in entries if s.name == name), None)
        status = (entry.status or "").lower() if entry is not None else None
        if status is None or status == "stopped":
            return
        await asyncio.sleep(STOP_POLL_INTERVAL)
    logger.warning(
        "Sandbox %s did not stop within %s s; forcing the stop "
        "(unsynced writes may be lost)",
        name,
        config.sandbox.stop_timeout,
    )
    await force_stop()


@app.command()
def stop(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Stop the workspace project sandbox."""
    config, invoker = _resolve_invoker(workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _stop_sandbox(invoker, config, name)
    typer.echo(f"✓ Stopped project {target.identity.project_name}")


@app.command(name="logs")
def logs(
    sources: Annotated[
        list[str] | None,
        typer.Argument(
            help="Log sources to show; default: all. Sources print grouped "
            "by source in a fixed presentation order, not merged by time; "
            "see --list for the available sources."
        ),
    ] = None,
    lines: Annotated[
        int,
        typer.Option("--lines", "-n", min=1, help="Number of lines per source."),
    ] = 50,
    follow: Annotated[
        bool,
        typer.Option("--follow", "-f", help="Keep printing new log lines."),
    ] = False,
    list_sources: Annotated[
        bool,
        typer.Option("--list", help="List the log sources and their guest paths."),
    ] = False,
    labels: Annotated[
        bool,
        typer.Option(
            "--labels/--no-labels",
            help="Prefix every line with its source. Without labels, each "
            "file is printed under a '==> path <==' header.",
        ),
    ] = True,
    timestamps: Annotated[
        bool,
        typer.Option(
            "--timestamps",
            "-t",
            help="Move the timestamps that sources embed in their lines "
            "(daemons, dockerd) to a podman-style leading position. This "
            "does not sort lines; lines without a per-line stamp print "
            "unchanged.",
        ),
    ] = False,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Show the logs of the workspace sandbox VM."""
    if list_sources:
        typer.echo("Log sources of a sandbox (guest paths):")
        typer.echo(
            f"  {'kernel':<10} dmesg (in the guest)\n"
            "            "
            + KERNEL_SOURCE.description
            + "; part of the default selection"
        )
        for source in GUEST_LOG_SOURCES:
            typer.echo(
                f"  {source.name:<10} {source.pattern}\n            {source.description}"
            )
        return
    try:
        selected = resolve_log_sources(sources)
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    _config, invoker = _resolve_invoker(workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(_config.binary), _config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _require_running_sandbox(invoker, name)
    gateway = create_gateway(_config.binary)
    if follow:
        run_async(
            _logs_follow(invoker, gateway, name, selected, lines, labels, timestamps)
        )
        return
    try:
        result = run_async(
            _guest_exec(name, invoker, gateway)(
                ["sh", "-c", build_logs_script(selected, lines, labels=labels)],
                check=False,
            )
        )
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if result.exit_code != 0:
        typer.echo(
            f"Error: reading the logs of {name} failed "
            f"(exit code {result.exit_code}): {result.stderr.strip()}",
            err=True,
        )
        raise typer.Exit(code=1)
    output = result.stdout
    if not output.strip():
        typer.echo(
            f"No log output found in {name}. The log files appear once the "
            "services and daemons have written to them."
        )
        return
    if timestamps:
        output = (
            "\n".join(normalize_log_line(line) for line in output.splitlines()) + "\n"
        )
    typer.echo(output, nl=False)


class _LineTransformStream:
    """Write adapter that transforms complete lines of a byte stream.

    Buffers incoming bytes, splits them at newlines, decodes each line,
    applies the transform, and writes the result to the terminal. Used
    as the ``stdout`` stream of a gateway pass-through exec so the log
    normalizer (``--timestamps``) also works on the sdk backend.

    Shortcoming: a trailing chunk without a final newline stays in the
    buffer until the next line arrives; ``tail -F`` output always ends
    with a newline, so a follower does not hit this.

    :param transform: Applied to every line (without its newline).
    """

    def __init__(self, transform: Callable[[str], str]) -> None:
        self._transform = transform
        self._buffer = b""

    def write(self, data: bytes) -> None:
        """Buffer *data* and write out every complete line.

        :param data: Next raw bytes of the guest output.
        """
        self._buffer += data
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            sys.stdout.write(self._transform(line.decode(errors="replace")) + "\n")
        sys.stdout.flush()

    def flush(self) -> None:
        """Flush the terminal stream (the buffer stays for more input)."""
        sys.stdout.flush()


async def _logs_follow(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    name: str,
    selected: tuple[LogSource, ...],
    lines: int,
    labels: bool,
    timestamps: bool,
) -> None:
    """Follow the selected log sources of a sandbox.

    Discovers the existing files first (so ``tail -F`` never retries a
    missing path), then streams through one exec. With labels,
    one labeled ``tail -F`` pipeline per file runs in the guest (see
    :func:`agent_circus.logs.build_follow_logs_script`); without labels,
    a single plain ``tail -F`` follows every file — and the two-stage
    kernel follower (limited snapshot plus ``dmesg --follow-new``, see
    :func:`agent_circus.logs.build_plain_follow_script`) joins when the
    kernel is selected. Order is preserved within each source; the
    concurrent pipelines interleave sources by arrival.

    On the sdk backend the discovery exec and the follower stream go
    through the gateway; the cli backend keeps the binary invoker.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway.
    :param name: Sandbox name.
    :param selected: Sources to follow; the kernel follows via a
        snapshot plus ``dmesg --follow-new``.
    :param lines: Number of trailing lines to print per source at start.
    :param labels: Prefix every line with its source label.
    :param timestamps: Normalize embedded stamps to a leading position.
    :raises typer.Exit: On msb failures (code 1) or Ctrl-C (code 130).
    """
    file_sources = [source for source in selected if source.pattern is not None]
    kernel_selected = any(source.pattern is None for source in selected)
    guest_exec = _guest_exec(name, invoker, gateway)
    try:
        result = await guest_exec(
            ["sh", "-c", build_log_files_script(file_sources)], check=False
        )
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if result.exit_code != 0:
        typer.echo(
            f"Error: discovering the log files of {name} failed "
            f"(exit code {result.exit_code}): {result.stderr.strip()}",
            err=True,
        )
        raise typer.Exit(code=1)
    files = parse_log_files_output(result.stdout)
    if not files and not kernel_selected:
        typer.echo(f"No log files exist yet in {name}.")
        return
    if labels:
        pairs = [(log_label(path), path) for path in files]
        follow_argv = [
            "sh",
            "-c",
            build_follow_logs_script(pairs, lines, kernel=kernel_selected),
            "sh",
            *(f"{label}|{path}" for label, path in pairs),
        ]
    elif kernel_selected:
        follow_argv = [
            "sh",
            "-c",
            build_plain_follow_script(lines),
            "sh",
            *files,
        ]
    else:
        follow_argv = ["tail", "-F", "-n", str(max(lines, 1)), "--", *files]
    try:
        if timestamps:
            # The transform runs on the host; it rides a line-splitting
            # write adapter in front of the gateway stream.
            returncode = await gateway.exec_pass_through(
                name, follow_argv, stdout=_LineTransformStream(normalize_log_line)
            )
        else:
            returncode = await _guest_exec_pass_through(name, invoker, gateway)(
                follow_argv
            )
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if returncode != 0:
        raise typer.Exit(code=returncode)


@app.command()
def start(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Start the workspace project sandbox and verify dockerd readiness."""
    _fail_on_linked_worktree(workspace)
    config, invoker = _resolve_invoker(workspace)
    # A broken harness definition stops the start before any side effect.
    config, harnesses = _merge_harnesses_or_exit(config, workspace)
    # Ownership before mount repair and port checks: both have effects
    # a foreign-workspace conflict must not trigger.
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _repair_guest_path_worktrees(config, workspace)
    _warn_on_missing_worktrees(workspace)
    _warn_on_broken_skill_links(config, workspace)
    _prepare_sandbox_worktrees(config, workspace)
    # A running sandbox holds its own forwarded ports; only probe before a
    # real start. If the status probe fails, still run the check.
    gateway = create_gateway(config.binary)
    try:
        running = {s.name for s in _list_sandboxes(gateway, running_only=True)}
    except (MsbCommandError, ConfigurationError):
        running = set()
    _ensure_shadow_masks(
        invoker,
        gateway,
        config,
        name,
        workspace,
        running=name in running,
    )
    values, missing = resolve_harness_settings(config.harnesses, harnesses)
    if name not in running and missing:
        _exit_on_missing_settings(missing)
    proxy_port = _resolve_proxy_port_or_exit()
    if name not in running:
        _fail_on_missing_kvm_access()
        _fail_on_occupied_ports(config)
        _warn_on_occupied_router_port(invoker, name)
    _prepare_ssh_agent(config)
    gateway = create_gateway(config.binary)

    async def start_and_provision() -> None:
        """Start the sandbox and refresh it, in one event loop."""
        try:
            await gateway.start(name)
        except MsbCommandError as e:
            _exit_on_boot_error(e)
        await _ensure_agent_config_copies(invoker, gateway, name, harnesses)
        guest_exec = _guest_exec(name, invoker, gateway)
        pass_through = _guest_exec_pass_through(name, invoker, gateway)
        if harnesses.is_selected("claude-code"):
            await _ensure_claude_trust(guest_exec, config, name, workspace)
        if harnesses.is_selected("maki"):
            await _ensure_maki_trust(guest_exec, config, name, workspace)
        await _ensure_host_entries(guest_exec, config, name)
        await _ensure_ssh_files(guest_exec, invoker, gateway, config, name)
        await _ensure_git_config(guest_exec, invoker, gateway, config, name)
        await _ensure_git_wrapper(guest_exec, config, name, workspace)
        await _check_ssh_agent(guest_exec, config, name)
        saved = await gateway.saved_config(name)
        await asyncio.to_thread(_warn_on_disk_drift, config, name, saved)
        await asyncio.to_thread(_warn_on_mount_drift, config, name, workspace, saved)
        await _warn_on_trust_host_cas_drift(guest_exec, config, name, saved)
        current = current_composite_tag(config, harnesses)
        if current is None:
            logger.debug(
                "The current composite image is unknown; skipping the image "
                "drift check for %s.",
                name,
            )
        else:
            try:
                entries = await gateway.list_sandboxes(running_only=False)
            except (MsbCommandError, ConfigurationError) as e:
                logger.debug(
                    "Cannot list sandboxes for the image drift check of %s: %s",
                    name,
                    e,
                )
            else:
                entry = {s.name: s for s in entries}.get(name)
                if entry is not None:
                    _warn_on_image_drift(entry, current)
        if docker_enabled(config):
            ready, last_error = await _probe_dockerd(guest_exec, name)
            if ready:
                typer.echo(
                    f"✓ Started project {target.identity.project_name}; "
                    "dockerd is ready."
                )
            else:
                typer.echo(_dockerd_warning(name, last_error), err=True)
        else:
            typer.echo(f"✓ Started project {target.identity.project_name}")
        if not await _ensure_hooks(
            guest_exec,
            pass_through,
            config,
            name,
            workspace,
            harnesses,
            run_provision=True,
            quiet=False,
            setting_values=values,
            missing_settings=missing,
            proxy_port=proxy_port,
        ):
            _exit_on_hook_failure()
        await _ensure_router(guest_exec, config, name)
        await _ensure_daemons(guest_exec, config, name, workspace)

    run_async(start_and_provision())


@app.command()
def destroy(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Skip confirmation prompt.",
        ),
    ] = False,
    volumes: Annotated[
        bool,
        typer.Option(
            "--volumes",
            help="Also delete the persistent docker volume (all docker images and data in it).",
        ),
    ] = False,
    data: Annotated[
        bool,
        typer.Option(
            "--data",
            help="Also delete the data stores of the project. This cannot be undone.",
        ),
    ] = False,
) -> None:
    """Remove the workspace project including all guest state.

    This stops the project sandbox if it is running and deletes
    guest-only state (image layers, caches). Workspace files mounted
    from the host are not affected. The project's recorded workspace
    must match this workspace. A persistent docker volume is kept
    unless --volumes is given. Data store volumes are kept unless
    --data is given.
    """
    _fail_on_linked_worktree(workspace)
    config, invoker = _resolve_invoker(workspace)
    gateway = create_gateway(config.binary)
    try:
        target = resolve_workspace_project_target(
            gateway, config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    volume = docker_volume_name_for_sandbox(name)
    existing = _docker_volumes(gateway)
    data_volumes = _sandbox_data_volumes(gateway, name)
    missing = find_missing_worktrees(workspace)
    if missing:
        typer.echo(
            "Warning: these Git worktrees do not exist on the host and are "
            "lost with the sandbox: "
            + ", ".join(str(p) for p in missing)
            + ". Commit and push their changes first.",
            err=True,
        )
    if not force:
        project = target.identity.project_name
        if volumes and existing is not None and volume in existing:
            prompt = (
                f"This will remove project {project} and all its guest state, "
                f"and delete docker volume {volume} with all docker images in it."
            )
        else:
            prompt = f"This will remove project {project} and all its guest state."
        if data and data_volumes:
            prompt += (
                " This will also delete these data store volumes: "
                + ", ".join(data_volumes)
                + "."
            )
        typer.echo(prompt)
        if not typer.confirm("Are you sure you want to continue?"):
            typer.echo("Aborted.")
            raise typer.Exit(code=0)
    _stop_before_removal(invoker, config, name)
    try:
        run_async(create_gateway(config.binary).remove(name, force=True))
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    typer.echo(f"✓ Destroyed project {target.identity.project_name}")
    _finish_docker_volume(invoker, existing, volume, delete=volumes)
    if not _finish_data_volumes(
        invoker, data_volumes, target.identity.project_name, delete=data
    ):
        raise typer.Exit(code=1)


#: Exit code of ``exec`` when the guest has no such command, as in a shell.
EXIT_COMMAND_NOT_FOUND = 127


def _is_missing_command_error(error: MsbCommandError) -> bool:
    """Return whether msb could not find the guest command.

    The gateway keeps only the text of an SDK error, so the check reads
    that text. A missing working directory can give the same text.

    :param error: Error of a guest command.
    :returns: ``True`` when the guest reported a missing file while it
        started the command.
    """
    return 'spawn "' in error.stderr and "No such file or directory" in error.stderr


@app.command(name="exec")
def exec_(
    ctx: typer.Context,
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help=(
                "Command to run in the sandbox (pass after '--'). Defaults "
                "to [msb] agent.command from the config."
            ),
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    acp: Annotated[
        bool,
        typer.Option(
            "--acp",
            help=(
                "Run in ACP streaming mode (--stream --quiet, piped stdin, "
                "no PTY); stdout carries only ACP messages."
            ),
        ),
    ] = False,
    env: Annotated[
        list[str] | None,
        typer.Option(
            "--env",
            "-e",
            help=(
                "Per-exec environment override KEY=VALUE (repeatable). "
                "Configured env_passthrough variables are always included."
            ),
        ),
    ] = None,
    user: Annotated[
        str | None,
        typer.Option("--user", "-u", help="Guest user to run the command as."),
    ] = None,
    workdir: Annotated[
        str | None,
        typer.Option(
            "--workdir",
            help="Guest working directory. Defaults to [msb] agent.workdir, or the "
            "workspace host path when git.worktree_mirror is on.",
        ),
    ] = None,
    trace: Annotated[
        bool | None,
        typer.Option(
            "--trace/--no-trace",
            help="Record resource and transport traces for this execution.",
        ),
    ] = None,
    trace_dir: Annotated[
        Path | None,
        typer.Option(
            "--trace-dir",
            help=(
                "Trace root directory. Relative paths use the project "
                "workspace as their base."
            ),
        ),
    ] = None,
    trace_payloads: Annotated[
        bool | None,
        typer.Option(
            "--trace-payloads/--no-trace-payloads",
            help="Save raw ACP streams. These files can contain sensitive data.",
        ),
    ] = None,
    trace_sample_interval: Annotated[
        float | None,
        typer.Option(
            "--trace-sample-interval",
            min=0.1,
            help="Seconds between resource samples.",
        ),
    ] = None,
) -> None:
    """Run a command (or an ACP session) in the workspace sandbox.

    Boot the sandbox first with 'agent-circus up'; this command boots it
    automatically when it is not running. In ACP mode, warnings and status
    messages go to the log file only (never stderr, which the ACP backend
    treats as an error channel) and stdout carries only the ACP byte
    stream. Fatal errors still print to stderr right before exiting.
    """
    if acp:
        _configure_acp_logging(ctx.obj)
    config, invoker = _resolve_invoker(workspace)
    # The linked-worktree guard is a pure host check and stays first;
    # then ownership is resolved and verified before the environment
    # preparation below: a conflict must stop before anything is
    # prepared.
    _fail_on_linked_worktree(workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, allow_create=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    cmd = list(command) if command else list(config.agent.command)
    # exec loads the definitions twice (here and in _ensure_sandbox_running);
    # the files are small.
    config, harnesses = _merge_harnesses_or_exit(config, workspace)
    # Only a harness that starts here cares about its missing folder; a
    # missing ~/.claude or ~/.codex is not a problem for other harnesses.
    missing = missing_harness_config_dir(cmd, harnesses)
    if missing is not None:
        harness, host_dir = missing
        logger.warning(
            "Host config directory %s for %s not found; the harness starts "
            "without host config and credentials. Log in inside the guest or "
            "create the directory, then re-create the sandbox: agent-circus "
            "rm -f && agent-circus up.",
            host_dir,
            harness,
        )
    guest_workdir = workdir or resolve_agent_workdir(config, workspace)

    try:
        # -e assignments are user-authored shell words, same as [env].
        env_map, shell_keys = merged_env(
            config, env_passthrough=(), env=parse_env_assignments(env or [])
        )
        shell_env = {k: env_map[k] for k in shell_keys}
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e

    _ensure_sandbox_running(invoker, config, workspace, target=target, quiet=acp)

    tracing = replace(
        config.tracing,
        enabled=(
            trace
            if trace is not None
            else (True if trace_payloads is True else config.tracing.enabled)
        ),
        directory=(
            str(trace_dir) if trace_dir is not None else config.tracing.directory
        ),
        capture_payloads=(
            trace_payloads
            if trace_payloads is not None
            else config.tracing.capture_payloads
        ),
        sample_interval=(
            trace_sample_interval
            if trace_sample_interval is not None
            else config.tracing.sample_interval
        ),
    )
    trace_session: TraceSession | None = None
    if tracing.enabled:
        root = Path(tracing.directory)
        if not root.is_absolute():
            root = workspace / root
        try:
            trace_session = TraceSession.create(
                workspace=workspace,
                root=root,
                tracing=tracing,
                config=config,
                sandbox=name,
                command=cmd,
                acp=acp,
                workdir=guest_workdir,
                env_names=list(env_map),
                msb_version=probe_version(invoker.binary),
            )
        except OSError as e:
            typer.echo(f"Error: could not create trace files: {e}", err=True)
            raise typer.Exit(code=1) from e
        logger.info("Trace directory: %s", trace_session.directory)

    gateway = create_gateway(config.binary)
    returncode = 1
    try:
        if acp:
            # The SDK exec_stream pump (G13): byte-exact stdout,
            # stderr events routed to the ACP log file, piped host
            # stdin. The trace observer records the stream directions.
            if trace_session is not None:
                trace_session.start_collectors(invoker.binary, name)
            command, literal_env = exec_command_with_env(
                cmd, env=env_map or None, shell_env=shell_env or None
            )
            with open(_acp_stderr_log_path(ctx.obj), "ab") as acp_log_file:
                returncode = run_async(
                    gateway.acp_stream(
                        name,
                        command,
                        env=literal_env or None,
                        workdir=guest_workdir,
                        user=user,
                        stdin=sys.stdin.buffer,
                        stdout=sys.stdout.buffer,
                        stderr=acp_log_file,
                        observer=(
                            trace_session.record_stream
                            if trace_session is not None
                            else None
                        ),
                    )
                )
        else:
            if trace_session is not None:
                trace_session.start_collectors(invoker.binary, name)
            command, literal_env = exec_command_with_env(
                cmd, env=env_map or None, shell_env=shell_env or None
            )
            if _host_tty():
                # The SDK attach (G13): the native call connects the
                # host terminal to a guest PTY and returns the exit
                # code. The trace collectors are host-side processes
                # and start the same way.
                returncode = run_async(
                    gateway.attach(
                        name,
                        command,
                        env=literal_env or None,
                        workdir=guest_workdir,
                        user=user,
                    )
                )
            else:
                # Attach needs a TTY on the host side; without one it
                # hangs. Run the command as a piped stream instead: the
                # host stdin is forwarded, the output is written out as
                # it arrives, and the guest exit code is returned.
                returncode = run_async(
                    gateway.exec_piped(
                        name,
                        command,
                        env=literal_env or None,
                        workdir=guest_workdir,
                        user=user,
                        stdin=sys.stdin.buffer,
                        stdout=sys.stdout.buffer,
                        stderr=sys.stderr.buffer,
                    )
                )
    except FileNotFoundError as e:
        typer.echo(f"Error: msb binary not found: {e}", err=True)
        raise typer.Exit(code=1) from e
    except MsbCommandError as e:
        if _is_missing_command_error(e):
            returncode = EXIT_COMMAND_NOT_FOUND
            typer.echo(
                f"Error: cannot start {cmd[0]!r} in the sandbox: no such file. "
                "Check the command name and the working directory, or use the "
                "full path of the command.",
                err=True,
            )
        else:
            typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=returncode) from e
    finally:
        if trace_session is not None:
            try:
                trace_session.finish(returncode)
            except OSError as e:
                logger.warning("Could not finish the execution trace: %s", e)
    if returncode != 0:
        raise typer.Exit(code=returncode)


def _format_columns(rows: list[list[str]]) -> str:
    """Format table rows as aligned, space-separated columns.

    Every column is padded with :meth:`str.ljust` to its widest cell
    plus 2 spaces of separation; the last column is not padded. Trailing
    spaces are stripped from each line.

    :param rows: Table rows, header row first, all of equal width.
    :returns: The rendered table, lines joined with newlines.
    """
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = []
    for row in rows:
        cells = [cell.ljust(width) for cell, width in zip(row[:-1], widths[:-1])]
        cells.append(row[-1])
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def _require_running_sandbox(invoker: MsbInvoker, name: str) -> None:
    """Exit with an error when the sandbox is not running.

    :param invoker: Invoker bound to the resolved msb binary.
    :param name: Sandbox name to look for among the running sandboxes.
    :raises typer.Exit: With code 1 when the list call fails or the
        sandbox is not running.
    """
    try:
        sandboxes = _list_sandboxes(
            create_gateway(str(invoker.binary)), running_only=True
        )
    except (MsbCommandError, ConfigurationError):
        sandboxes = []
    if not any(sandbox.name == name for sandbox in sandboxes):
        typer.echo(
            f"Error: sandbox {name} is not running. Start it with: agent-circus up",
            err=True,
        )
        raise typer.Exit(code=1)


def _require_daemon(config: AgentCircusConfig, daemon_name: str) -> DaemonConfig:
    """Return the configured daemon with the given name, or exit.

    :param config: Resolved agent-circus configuration.
    :param daemon_name: Daemon name to look up.
    :returns: The matching daemon configuration.
    :raises typer.Exit: With code 1 when no configured daemon matches.
    """
    for daemon in config.daemons:
        if daemon.name == daemon_name:
            return daemon
    names = [daemon.name for daemon in config.daemons]
    hint = f" (configured: {', '.join(names)})" if names else ""
    typer.echo(
        f"Error: no daemon named {daemon_name!r} in [[daemons]] or enabled "
        f"harnesses{hint}",
        err=True,
    )
    raise typer.Exit(code=1)


def _require_hook(config: AgentCircusConfig, hook_name: str) -> HookConfig:
    """Return the configured hook with the given name, or exit.

    :param config: Resolved agent-circus configuration.
    :param hook_name: Hook name to look up (``provision`` or ``startup``).
    :returns: The matching hook configuration.
    :raises typer.Exit: With code 1 when the name is unknown or the hook
        is not configured.
    """
    if hook_name not in HOOK_NAMES:
        typer.echo(
            f"Error: unknown hook {hook_name!r}; use provision or startup.",
            err=True,
        )
        raise typer.Exit(code=1)
    hook = getattr(config.hooks, hook_name)
    if hook is None:
        typer.echo(
            f"Error: the {hook_name} hook is not configured in [hooks].",
            err=True,
        )
        raise typer.Exit(code=1)
    return hook


async def _run_daemon_script(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    name: str,
    daemon_name: str,
    script: str,
) -> None:
    """Run a daemon control script in the sandbox or exit with an error.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway.
    :param name: Sandbox name.
    :param daemon_name: Daemon the script acts on (for error messages).
    :param script: Shell script text to run in the guest.
    :raises typer.Exit: With code 1 when the exec fails, the daemon is
        not registered (script exit code 4), or the script fails.
    """
    try:
        result = await _guest_exec(name, invoker, gateway)(
            ["sh", "-c", script], check=False
        )
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if result.exit_code == 4:
        typer.echo(
            f"Error: daemon {daemon_name} is not registered in {name}. "
            "Register it with: agent-circus up",
            err=True,
        )
        raise typer.Exit(code=1)
    if result.exit_code != 0:
        typer.echo(
            f"Error: the daemon command failed (exit code {result.exit_code}): "
            f"{result.stderr.strip()}",
            err=True,
        )
        raise typer.Exit(code=1)


async def _print_daemon_ready(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    name: str,
    daemon: DaemonConfig,
) -> None:
    """Wait for a daemon's port and print its host URL when it opened.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param name: Sandbox name.
    :param daemon: Daemon that was started or restarted.
    """
    if daemon.port is None:
        return
    guest_exec = _guest_exec(name, invoker, gateway)
    if not await _wait_for_daemon_port(guest_exec, config, name, daemon):
        return
    url = _display_url(config, name, daemon)
    if url:
        print(f"  {url}")


@app.command(name="daemons")
def daemons_list(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """List the configured daemons and their state in the workspace sandbox."""
    config, invoker = _resolve_invoker(workspace)
    config = _merge_harnesses_or_warn(config, workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _require_running_sandbox(invoker, name)
    gateway = create_gateway(config.binary)
    try:
        result = run_async(
            _guest_exec(name, invoker, gateway)(
                ["sh", "-c", build_status_script()], check=False
            )
        )
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if result.exit_code != 0:
        typer.echo(
            f"Error: the daemon status check failed (exit code {result.exit_code}): "
            f"{result.stderr.strip()}",
            err=True,
        )
        raise typer.Exit(code=1)
    statuses = parse_status_output(result.stdout)
    if not config.daemons and not statuses:
        typer.echo(
            "No daemons configured. Add them under [[daemons]] in "
            ".agent-circus/config.toml, or enable a harness that brings one."
        )
        return
    configured = {daemon.name for daemon in config.daemons}
    rows = [["NAME", "STATE", "PID", "UPTIME", "PORT", "URL"]]
    for daemon in config.daemons:
        status = statuses.get(daemon.name)
        url = _display_url(config, name, daemon) if daemon.port is not None else None
        rows.append(
            [
                daemon.name,
                status.state if status is not None else "not registered",
                str(status.pid)
                if status is not None and status.pid is not None
                else "-",
                format_duration(status.seconds) if status is not None else "-",
                str(daemon.port) if daemon.port is not None else "-",
                url or "-",
            ]
        )
    for status_name, status in statuses.items():
        if status_name in configured:
            continue
        rows.append(
            [
                status_name,
                f"{status.state} (not in config)",
                str(status.pid) if status.pid is not None else "-",
                format_duration(status.seconds),
                "-",
                "-",
            ]
        )
    print(_format_columns(rows))


def _proxy_probe_running(port: int) -> bool:
    """Return whether something listens on 127.0.0.1:*port* right now.

    :param port: Host port to probe.
    :returns: ``True`` when a TCP connect succeeds within 0.5 s.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


@app.command(name="urls")
def urls(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    proxy_port: Annotated[
        int | None,
        typer.Option(
            "--proxy-port",
            help="Port the proxy runs on (default: AGENT_CIRCUS_PROXY_PORT or 7700).",
        ),
    ] = None,
    format_: Annotated[
        str,
        typer.Option(
            "--format",
            help="Output format: table or json.",
        ),
    ] = "table",
) -> None:
    """List the proxy URLs of the exposed daemons of this workspace."""
    if format_ not in ("table", "json"):
        typer.echo(
            f"Error: unsupported --format {format_!r} (expected table or json)",
            err=True,
        )
        raise typer.Exit(code=1)
    config, invoker = _resolve_invoker(workspace)
    config = _merge_harnesses_or_warn(config, workspace)
    # The sandbox may not exist yet (the notes below say so); a
    # same-named sandbox from another workspace is still a conflict.
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, allow_create=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    # The proxy routes by internal sandbox name (subdomain), so the URLs
    # keep the internal name; the project is the public identity.
    name = target.identity.sandbox_name
    try:
        port = resolve_proxy_port(proxy_port)
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    rows = [
        daemon for daemon in config.daemons if daemon.port is not None and daemon.expose
    ]
    if not rows:
        typer.echo(
            "No exposed daemons. A daemon with a port in [[daemons]] "
            "is exposed by default."
        )
        return
    if len(name) > 63:
        typer.echo(
            "Note: the sandbox name is longer than 63 characters; browsers "
            "may not resolve the URL.",
            err=True,
        )
    if not _proxy_probe_running(port):
        typer.echo(
            "Note: the proxy is not running. Start it with: agent-circus proxy",
            err=True,
        )
    _note_sandbox_router_state(invoker, name)
    if format_ == "json":
        print(
            json.dumps(
                [
                    {
                        "name": daemon.name,
                        "port": daemon.port,
                        "url": proxy_url(daemon.name, name, port),
                        "direct_url": (
                            _daemon_url(config, daemon.port)
                            if daemon.port is not None
                            else None
                        ),
                    }
                    for daemon in rows
                ]
            )
        )
        return
    table_rows: list[list[str]] = [["NAME", "PORT", "URL", "DIRECT"]]
    for daemon in rows:
        direct = "-"
        if daemon.port is not None:
            direct = _daemon_url(config, daemon.port) or "-"
        table_rows.append(
            [
                daemon.name,
                str(daemon.port),
                proxy_url(daemon.name, name, port),
                direct,
            ]
        )
    print(_format_columns(table_rows))


@app.command(name="dashboard")
def dashboard(
    proxy_port: Annotated[
        int | None,
        typer.Option(
            "--proxy-port",
            help="Port the proxy runs on (default: AGENT_CIRCUS_PROXY_PORT or 7700).",
        ),
    ] = None,
    no_browser: Annotated[
        bool,
        typer.Option("--no-browser", help="Only print the URL."),
    ] = False,
    here: Annotated[
        bool,
        typer.Option(
            "--here",
            help="Open the detail view of this workspace's sandbox.",
        ),
    ] = False,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Open the dashboard of the running agent-circus proxy."""
    try:
        port = resolve_proxy_port(proxy_port)
        token = read_shell_token(shell_token_path())
        fragment = f"token={token}" if token else ""
        if here:
            # The dashboard routes by internal sandbox name; only the
            # name resolution is project-aware, no VM operation runs.
            config = load_config(workspace)
            identity = resolve_project_identity(config, workspace)
            route = f"#/sandbox/{urllib.parse.quote(identity.sandbox_name, safe='')}"
            url = f"http://localhost:{port}/{route}"
            if fragment:
                url += f"&{fragment}"
        else:
            url = f"http://localhost:{port}/"
            if fragment:
                url += f"#{fragment}"
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    typer.echo(url)
    if not _proxy_probe_running(port):
        typer.echo(
            "Note: the proxy is not running. Start it with: agent-circus proxy",
            err=True,
        )
        raise typer.Exit(code=1)
    if not no_browser:
        webbrowser.open(url)


def _note_sandbox_router_state(invoker: MsbInvoker, name: str) -> None:
    """Print a stderr note when the sandbox cannot serve URLs yet.

    Distinguishes a missing sandbox from one created without the router
    forward. Never raises; saved-config failures stay silent.

    :param invoker: Invoker holding the resolved msb binary.
    :param name: Sandbox name.
    """
    ports = _fetch_sandbox_ports(create_gateway(str(invoker.binary)), name)
    if ports and router_forward(ports) is not None:
        return
    if ports:
        typer.echo(
            f"Note: sandbox {name} was created without the router port. "
            "Re-create it: agent-circus rm -f && agent-circus up",
            err=True,
        )
        return
    try:
        sandboxes = _list_sandboxes(
            create_gateway(str(invoker.binary)), running_only=False
        )
    except (MsbCommandError, ConfigurationError) as e:
        logger.debug("Sandbox list for the urls notes failed: %s", e)
        return
    if not any(sandbox.name == name for sandbox in sandboxes):
        typer.echo(
            f"Note: sandbox {name} does not exist yet. The URLs work after: "
            "agent-circus up",
            err=True,
        )


@app.command(name="hooks")
def hooks_list(
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """List the configured hooks and their state in the workspace sandbox."""
    config, invoker = _resolve_invoker(workspace)
    if config.hooks.provision is None and config.hooks.startup is None:
        typer.echo(
            "No hooks configured. Add them under [hooks] in .agent-circus/config.toml."
        )
        return
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _require_running_sandbox(invoker, name)
    gateway = create_gateway(config.binary)
    try:
        result = run_async(
            _guest_exec(name, invoker, gateway)(
                ["sh", "-c", build_hook_status_script()], check=False
            )
        )
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if result.exit_code != 0:
        typer.echo(
            f"Error: the hook status check failed (exit code {result.exit_code}): "
            f"{result.stderr.strip()}",
            err=True,
        )
        raise typer.Exit(code=1)
    boot, statuses = parse_hook_status_output(result.stdout)
    rows = [["HOOK", "STATE", "LAST EXIT", "FINISHED"]]
    for hook_name in HOOK_NAMES:
        hook = getattr(config.hooks, hook_name)
        status = statuses.get(hook_name)
        if hook is None:
            rows.append([hook_name, "not configured", "-", "-"])
            continue
        if status is None:
            rows.append([hook_name, "never run", "-", "-"])
            continue
        if hook_name == "provision":
            try:
                content = load_hook_script(hook, workspace)
            except ConfigurationError as e:
                state = f"error: {e}"
            else:
                state = "up to date" if status.key == hook_key_hash(content) else "due"
        else:
            state = "up to date" if boot is not None and status.key == boot else "due"
        rows.append(
            [
                hook_name,
                state,
                str(status.exit_code) if status.exit_code is not None else "-",
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(status.finished))
                if status.finished is not None
                else "-",
            ]
        )
    print(_format_columns(rows))


@daemon_app.command(name="start")
def daemon_start(
    daemon_name: Annotated[str, typer.Argument(help="Daemon name from [[daemons]].")],
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Start a configured daemon in the workspace sandbox."""
    config, invoker = _resolve_invoker(workspace)
    config, _harnesses = _merge_harnesses_or_exit(config, workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    daemon = _require_daemon(config, daemon_name)
    _require_running_sandbox(invoker, name)
    gateway = create_gateway(config.binary)
    _ensure_shadow_masks(invoker, gateway, config, name, workspace, running=True)
    run_async(_daemon_start_steps(invoker, gateway, name, daemon_name, config, daemon))


async def _daemon_start_steps(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    name: str,
    daemon_name: str,
    config: AgentCircusConfig,
    daemon: DaemonConfig,
) -> None:
    """Run the start script, then wait for the daemon port.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway.
    :param name: Sandbox name.
    :param daemon_name: Daemon that was started.
    :param config: Resolved agent-circus configuration.
    :param daemon: Daemon that was started.
    """
    await _run_daemon_script(
        invoker, gateway, name, daemon_name, build_start_script(daemon_name)
    )
    print(f"✓ Started daemon {daemon_name}")
    await _print_daemon_ready(invoker, gateway, config, name, daemon)


@daemon_app.command(name="stop")
def daemon_stop(
    daemon_name: Annotated[str, typer.Argument(help="Daemon name from [[daemons]].")],
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Stop a configured daemon in the workspace sandbox."""
    config, invoker = _resolve_invoker(workspace)
    config = _merge_harnesses_or_warn(config, workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _require_daemon(config, daemon_name)
    _require_running_sandbox(invoker, name)
    run_async(
        _run_daemon_script(
            invoker,
            create_gateway(config.binary),
            name,
            daemon_name,
            build_stop_script(daemon_name),
        )
    )
    print(f"✓ Stopped daemon {daemon_name}")


@daemon_app.command(name="restart")
def daemon_restart(
    daemon_name: Annotated[str, typer.Argument(help="Daemon name from [[daemons]].")],
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Restart a configured daemon in the workspace sandbox."""
    config, invoker = _resolve_invoker(workspace)
    config, _harnesses = _merge_harnesses_or_exit(config, workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    daemon = _require_daemon(config, daemon_name)
    _require_running_sandbox(invoker, name)
    gateway = create_gateway(config.binary)
    _ensure_shadow_masks(invoker, gateway, config, name, workspace, running=True)
    run_async(
        _daemon_restart_steps(invoker, gateway, name, daemon_name, config, daemon)
    )


async def _daemon_restart_steps(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    name: str,
    daemon_name: str,
    config: AgentCircusConfig,
    daemon: DaemonConfig,
) -> None:
    """Run the restart script, then wait for the daemon port.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway.
    :param name: Sandbox name.
    :param daemon_name: Daemon that was restarted.
    :param config: Resolved agent-circus configuration.
    :param daemon: Daemon that was restarted.
    """
    await _run_daemon_script(
        invoker, gateway, name, daemon_name, build_restart_script(daemon_name)
    )
    print(f"✓ Restarted daemon {daemon_name}")
    await _print_daemon_ready(invoker, gateway, config, name, daemon)


@daemon_app.command(name="logs")
def daemon_logs(
    daemon_name: Annotated[str, typer.Argument(help="Daemon name from [[daemons]].")],
    lines: Annotated[
        int,
        typer.Option("--lines", "-n", min=1, help="Number of lines to show."),
    ] = 100,
    follow: Annotated[
        bool,
        typer.Option("--follow", "-f", help="Keep printing new log lines."),
    ] = False,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Show the log output of a configured daemon."""
    config, invoker = _resolve_invoker(workspace)
    config = _merge_harnesses_or_warn(config, workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _require_daemon(config, daemon_name)
    _require_running_sandbox(invoker, name)
    gateway = create_gateway(config.binary)
    try:
        returncode = run_async(
            _guest_exec_pass_through(name, invoker, gateway)(
                build_logs_command(daemon_name, lines, follow)
            )
        )
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if returncode != 0:
        raise typer.Exit(code=returncode)


@hook_app.command(name="run")
def hook_run(
    hook_name: Annotated[str, typer.Argument(help="provision or startup.")],
    force: Annotated[
        bool,
        typer.Option("--force", help="Run the hook even when it is up to date."),
    ] = False,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Run a project hook in the running workspace sandbox now."""
    config, invoker = _resolve_invoker(workspace)
    config, _harnesses = _merge_harnesses_or_exit(config, workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    hook = _require_hook(config, hook_name)
    _require_running_sandbox(invoker, name)
    try:
        content = load_hook_script(hook, workspace)
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    gateway = create_gateway(config.binary)
    guest_exec = _guest_exec(name, invoker, gateway)
    pass_through = _guest_exec_pass_through(name, invoker, gateway)
    ok = run_async(
        _run_hook(
            guest_exec,
            pass_through,
            config,
            name,
            workspace,
            hook,
            content,
            force=force,
            quiet=False,
            strict=True,
        )
    )
    if not ok:
        raise typer.Exit(code=1)


@hook_app.command(name="logs")
def hook_logs(
    hook_name: Annotated[str, typer.Argument(help="provision or startup.")],
    lines: Annotated[
        int,
        typer.Option("--lines", "-n", min=1, help="Number of lines to show."),
    ] = 100,
    follow: Annotated[
        bool,
        typer.Option("--follow", "-f", help="Keep printing new log lines."),
    ] = False,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
) -> None:
    """Show the log of the last run of a project hook."""
    config, invoker = _resolve_invoker(workspace)
    try:
        target = resolve_workspace_project_target(
            create_gateway(config.binary), config, workspace, require_existing=True
        )
    except AgentCircusError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    name = target.identity.sandbox_name
    _require_hook(config, hook_name)
    _require_running_sandbox(invoker, name)
    gateway = create_gateway(config.binary)
    try:
        returncode = run_async(
            _guest_exec_pass_through(name, invoker, gateway)(
                build_hook_logs_command(hook_name, lines, follow)
            )
        )
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None
    except MsbCommandError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    if returncode != 0:
        raise typer.Exit(code=returncode)


@app.command(name="proxy")
def proxy(
    port: Annotated[
        int | None,
        typer.Option("--port", "-p", help="Host port to listen on (default: 7700)."),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory path.",
            exists=True,
            file_okay=False,
            resolve_path=True,
        ),
    ] = Path("."),
    shell: Annotated[
        bool,
        typer.Option(
            "--shell",
            help=(
                "Allow opening shells into running sandboxes from the "
                "dashboard (off by default; needs the shell token)."
            ),
        ),
    ] = False,
    public_url: Annotated[
        str | None,
        typer.Option(
            "--public-url",
            help=(
                "URL under which a reverse proxy on this host serves the "
                "proxy, e.g. https://circus.example.ts.net. The reverse "
                "proxy must authenticate every request."
            ),
        ),
    ] = None,
    public_daemons: Annotated[
        bool,
        typer.Option(
            "--public-daemons",
            help=(
                "Also serve daemons at <daemon>.<sandbox>.<public host>. "
                "Needs --public-url and a reverse proxy with wildcard names."
            ),
        ),
    ] = False,
) -> None:
    """Serve all exposed daemons of all sandboxes on one local port."""
    _config, invoker = _resolve_invoker(workspace)
    try:
        resolved_port = resolve_proxy_port(port)
        if public_daemons and public_url is None:
            raise ConfigurationError("--public-daemons needs --public-url")
        public: PublicUrl | None = (
            parse_public_url(public_url, daemons=public_daemons)
            if public_url is not None
            else None
        )
    except ConfigurationError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1) from e
    typer.echo(
        f"agent-circus proxy listening on http://127.0.0.1:{resolved_port} "
        "(Ctrl-C to stop)"
    )
    typer.echo(
        f"URL pattern: http://<daemon>.<sandbox>.{PROXY_DOMAIN}:{resolved_port}/"
    )
    if public is not None and public.daemons:
        typer.echo(
            f"Public URL pattern: {public.scheme}://<daemon>.<sandbox>.{public.netloc}/"
        )
    elif public is not None:
        typer.echo("Public daemon URLs: off (start with --public-daemons to enable)")
    if public is not None:
        typer.echo(
            "Warning: agent-circus does not authenticate requests. The "
            f"reverse proxy for {public.origin} must authenticate every "
            "request."
        )
    if shell:
        try:
            token_path = shell_token_path()
            token = load_or_create_shell_token(token_path)
        except OSError as e:
            typer.echo(
                f"Error: cannot create the shell token file {shell_token_path()}: {e}",
                err=True,
            )
            raise typer.Exit(code=1) from e
    else:
        token = None

    # The shell sessions need the backend gateway; the dashboard
    # collector shares it (one gateway per process, see the plan's
    # backend rules).
    backend = _dashboard_backend(_config)

    def _shell_launch(sandbox: str, workspace: str | None) -> ShellLaunch:
        """Load the launch spec and verify the shadow masks.

        Uses the proxy's own msb binary (resolved at start), never the
        workspace config's ``binary``: the workspace is writable from
        the guest. Raises :class:`ConfigurationError` when the sandbox
        does not cover the workspace's shadow masks; the shell manager
        reports that to the browser and opens no shell.
        """
        launch = shell_launch_for_workspace(workspace)
        if workspace is not None:
            workspace_path = Path(workspace)
            _verify_shadow_masks(
                invoker,
                create_gateway(_config.binary),
                load_config(workspace_path),
                sandbox,
                workspace_path,
                running=True,
            )
        return launch

    async def spawn_shell(
        sandbox: str, workspace: str | None, cols: int, rows: int
    ) -> ShellProcess:
        """Start one shell session through the gateway.

        The session runs through the gateway's ``exec_stream`` with
        ``tty=True`` (G13) and carries the same guest environment and
        workdir as ``agent-circus exec``.
        """
        launch = await asyncio.to_thread(_shell_launch, sandbox, workspace)
        shell_env = {k: launch.env[k] for k in launch.shell_env} or None
        command, literal_env = exec_command_with_env(
            ["sh", "-c", SHELL_SCRIPT],
            env=launch.env or None,
            shell_env=shell_env,
        )
        return await backend.open_shell(
            sandbox,
            command,
            env=literal_env or None,
            workdir=launch.workdir,
            cols=cols,
            rows=rows,
        )

    shells = ShellManager(
        token=token,
        spawn=spawn_shell,
        # Audit lines go through the logger so they carry a level, like
        # every other proxy log line.
        notify=logger.info,
    )
    if shell:
        typer.echo(f"Dashboard: http://localhost:{resolved_port}/#token={token}")
        if public is not None:
            typer.echo(f"Public dashboard: {public.origin}/#token={token}")
        typer.echo(
            f"Shell: on (token in {token_path}). Anyone with the token "
            "can open a shell in every running sandbox."
        )
    else:
        typer.echo(f"Dashboard: http://localhost:{resolved_port}/")
        if public is not None:
            typer.echo(f"Public dashboard: {public.origin}/")
        typer.echo("Shell: off (start with --shell to enable)")
    try:
        tracker = ConnectionTracker()
        collector = DashboardCollector(invoker, resolved_port, backend=backend)
        dashboard = DashboardApp(
            collector, tracker, resolved_port, shells=shells, public_url=public
        )
        asyncio.run(
            serve(
                resolved_port,
                RouterResolver(invoker, backend),
                tracker=tracker,
                dashboard=dashboard,
                public_url=public,
            )
        )
    except KeyboardInterrupt:
        raise typer.Exit(code=0) from None
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            typer.echo(
                f"Error: port {resolved_port} is in use. Is another agent-circus "
                "proxy running? Use --port or AGENT_CIRCUS_PROXY_PORT.",
                err=True,
            )
            raise typer.Exit(code=1) from e
        raise


def run_cli() -> None:
    """Entry point for the CLI."""
    app()


if __name__ == "__main__":
    run_cli()
