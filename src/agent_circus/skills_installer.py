"""Installer sandbox flow for system skills.

Runs the ``skills`` CLI (npm, vercel-labs/skills) inside a short-lived
installer sandbox (``circus-skills``) that mounts the system skill store
read-write; the installer is the only sandbox with write access to the
store. This module is the orchestration layer: the typer command in
:mod:`agent_circus.cli` forwards its arguments here and maps
:class:`InstallerError` to CLI exit codes.
"""

from __future__ import annotations

import fcntl
import logging
import sys
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path

from .base_image import ensure_base_loaded, ensure_stored_base
from .config import INIT_NONE, AgentCircusConfig
from .exceptions import AgentCircusError, OciError
from .msb import MsbCommandError, MsbInvoker
from .msb_sdk import (
    MsbGateway,
    create_gateway,
    run_async,
)
from .oci.blobs import BlobCache, default_blob_cache_dir
from .oci.state import default_state_path
from .sandbox import (
    parse_root_disk_spec,
    parse_size_mib,
)
from .system_skills import (
    INSTALLER_ENV,
    INSTALLER_SANDBOX_NAME,
    build_skills_command,
    ensure_store,
    installer_lock_path,
    installer_mounts,
    system_skills_store,
)
from .utils import image_tar_dir

logger = logging.getLogger(__name__)


class InstallerError(AgentCircusError):
    """A skills installer step failed; carries the CLI exit code.

    :ivar exit_code: Exit code for the CLI (1 or 2).
    """

    def __init__(self, message: str, exit_code: int = 1) -> None:
        """Initialize the error.

        :param message: Human-readable error description.
        :param exit_code: Exit code for the CLI (1 or 2).
        """
        super().__init__(message)
        self.exit_code = exit_code


@contextmanager
def installer_lock(
    path: Path, description: str = "agent-circus skills command"
) -> Generator[None, None, None]:
    """Hold an exclusive host lock for the whole installer run.

    Only works between agent-circus processes on this host; the OS releases
    the lock when the process dies, so a crash leaves no stale lock. The
    lock file itself is kept (only its lock is released).

    :param path: Lock file path (see :func:`system_skills.installer_lock_path`).
    :param description: Name of the command in the busy message.
    :raises InstallerError: When another process holds the lock, or the
        lock file cannot be created or opened.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = open(path, "a", encoding="utf-8")  # ruff: ignore[open-file-without-context-manager] - closed in the finally below
    except OSError as e:
        raise InstallerError(f"cannot open the installer lock {path}: {e}") from e
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise InstallerError(
                f"another {description} is running (lock: {path})"
            ) from e
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        fd.close()


def run_skills_installer(
    invoker: MsbInvoker,
    config: AgentCircusConfig,
    args: Sequence[str],
) -> int:
    """Run the ``skills`` CLI in the short-lived installer sandbox.

    Boot a minimal sandbox (``circus-skills``) with only the system
    skill store mounted read-write, run the command interactively in it,
    and always remove the sandbox afterwards (also on Ctrl-C or a failed
    boot). The sandbox boots from the stored base image, which carries
    the ``skills`` CLI; a missing base is pulled (pull policy
    ``missing``). The interactive run goes through the gateway, so the
    guest terminal reaches the host terminal when one exists.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param args: Forwarded user arguments (subcommand first).
    :returns: Exit code of the ``skills`` CLI.
    :raises InstallerError: On a disallowed subcommand (code 2), a base
        pull or load failure, an msb failure (list, leftover removal,
        boot) (code 1), or when another agent-circus skills command
        holds the installer lock (code 1).
    """
    try:
        base = ensure_stored_base(
            config.image.base,
            BlobCache(default_blob_cache_dir()),
            default_state_path(),
        )
        image_tag = ensure_base_loaded(
            invoker, base, BlobCache(default_blob_cache_dir()), image_tar_dir(None)
        )
    except (OciError, MsbCommandError) as e:
        raise InstallerError(str(e)) from e
    try:
        command = build_skills_command(args)
    except ValueError as e:
        raise InstallerError(str(e), exit_code=2) from e
    store = system_skills_store(config.skills.store)
    try:
        ensure_store(store)
    except OSError as e:
        raise InstallerError(
            f"cannot create the system skill store {store}: {e}"
        ) from e
    with installer_lock(installer_lock_path()):
        # Pin the same binary the invoker uses, so the SDK runtime and
        # the cli-backend binary calls share one runtime home ([msb]
        # binary, MSB_PATH, or the wheel bundle).
        gateway = create_gateway(str(invoker.binary))
        try:
            returncode = run_async(
                _run_locked(invoker, gateway, config, image_tag, store, command)
            )
        except AgentCircusError as e:
            raise InstallerError(str(e)) from e
    return returncode


async def _run_locked(
    invoker: MsbInvoker,
    gateway: MsbGateway,
    config: AgentCircusConfig,
    image_tag: str,
    store: Path,
    command: Sequence[str],
) -> int:
    """Run the installer sandbox lifecycle while the host lock is held.

    The list, the leftover removal, the boot, and the ``skills`` CLI
    run go through the gateway: attach when the host offers a terminal
    (the same split as the exec command), a piped session otherwise.

    :param invoker: Invoker holding the resolved msb binary; unused,
        kept so callers can pass their resolved invoker (the gateway
        pins the same binary at creation).
    :param gateway: SDK gateway.
    :param config: Resolved agent-circus configuration.
    :param image_tag: Tag of the stored base image to boot.
    :param store: System skill store root.
    :param command: Guest command of the ``skills`` CLI run.
    :returns: Exit code of the ``skills`` CLI.
    :raises InstallerError: When the list, the leftover removal, or the
        boot fails.
    """
    try:
        sandboxes = await gateway.list_sandboxes(running_only=False)
    except AgentCircusError as e:
        raise InstallerError(str(e)) from e
    # The lock is held, so any leftover installer sandbox is from a
    # dead run: remove it whatever its status.
    if any(s.name == INSTALLER_SANDBOX_NAME for s in sandboxes):
        try:
            await gateway.remove(INSTALLER_SANDBOX_NAME, force=True)
        except AgentCircusError as e:
            raise InstallerError(
                "cannot remove the leftover installer sandbox "
                f"{INSTALLER_SANDBOX_NAME}: {e}"
            ) from e
    logger.info(
        "Running the skills CLI in sandbox %s (store: %s)...",
        INSTALLER_SANDBOX_NAME,
        store,
    )
    # The boot is inside the try: a failed or interrupted boot can leave
    # the sandbox behind, and the finally block removes it.
    try:
        try:
            memory_mib = parse_size_mib(config.sandbox.memory)
            if memory_mib is None:
                raise InstallerError(
                    f"cannot parse msb.sandbox.memory {config.sandbox.memory!r} as a size"
                )
            root_disk_kind, root_disk_size_mib = (
                parse_root_disk_spec(config.sandbox.root_disk)
                if config.sandbox.root_disk
                else (None, None)
            )
            await gateway.boot(
                INSTALLER_SANDBOX_NAME,
                image=image_tag,
                memory_mib=memory_mib,
                cpus=config.sandbox.cpus,
                mounts=[
                    (host, guest, False) for host, guest in installer_mounts(store)
                ],
                network_mode=config.network.mode,
                init=(
                    None if config.sandbox.init == INIT_NONE else config.sandbox.init
                ),
                root_disk_kind=root_disk_kind,
                root_disk_size_mib=root_disk_size_mib,
                trust_host_cas=config.network.trust_host_cas,
                env=INSTALLER_ENV,
                workdir="/root",
            )
        except AgentCircusError as e:
            raise InstallerError(
                f"cannot boot the installer sandbox {INSTALLER_SANDBOX_NAME}: {e}"
            ) from e
        # The skills CLI talks to the user. Attach connects the host
        # terminal to a guest PTY and needs a TTY on both sides; with
        # pipes (scripts, CI) attach would hang, so the run goes
        # through a piped session instead (same split as the exec
        # command).
        if sys.stdin.isatty() and sys.stdout.isatty():
            returncode = await gateway.attach(
                INSTALLER_SANDBOX_NAME, list(command), workdir="/root"
            )
        else:
            returncode = await gateway.exec_piped(
                INSTALLER_SANDBOX_NAME,
                list(command),
                workdir="/root",
                stdin=sys.stdin.buffer,
                stdout=sys.stdout.buffer,
                stderr=sys.stderr.buffer,
            )
        return returncode
    finally:
        try:
            await gateway.remove(INSTALLER_SANDBOX_NAME, force=True)
        except AgentCircusError as e:
            logger.debug(
                "Removing the installer sandbox %s failed: %s",
                INSTALLER_SANDBOX_NAME,
                e,
            )
