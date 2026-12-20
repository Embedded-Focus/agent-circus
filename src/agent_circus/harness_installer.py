"""Staging of harness definitions and the guest install script."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_circus.base_image import StoredBase, ensure_base_loaded
from agent_circus.config import INIT_NONE, AgentCircusConfig
from agent_circus.exceptions import (
    AgentCircusError,
    ConfigurationError,
    HarnessError,
    HarnessInstallError,
    MsbCommandError,
)
from agent_circus.exec_ import build_exec_args
from agent_circus.harness import HarnessDefinition, SelectedHarness
from agent_circus.layers import LayerCache, LayerRecord, compute_layer_key
from agent_circus.msb import MsbInvoker
from agent_circus.msb_sdk import (
    ExecOutcome,
    MsbGateway,
    create_gateway,
    run_async,
    sdk_backend_selected,
)
from agent_circus.oci.blobs import BlobCache
from agent_circus.sandbox import (
    build_list_args,
    build_remove_args,
    build_run_args,
    parse_root_disk_spec,
    parse_sandbox_list_output,
    parse_size_mib,
)
from agent_circus.skills_installer import InstallerError, installer_lock
from agent_circus.utils import image_tar_dir

logger = logging.getLogger(__name__)


def _exec_outcome(result: Any) -> ExecOutcome:
    """Convert an invoker run result into the gateway outcome shape.

    A ``capture_output=True`` result carries ``str`` streams; ``None``
    streams read as empty text.

    :param result: Completed invoker run.
    :returns: Exit code and output text.
    """
    return ExecOutcome(
        exit_code=result.returncode,
        stdout=result.stdout or "",
        stderr=result.stderr or "",
    )


#: Name of the installer sandbox.
INSTALLER_SANDBOX_NAME = "circus-harness-installer"
#: Guest folder that holds the read-only definition copies.
GUEST_INPUT_DIR = "/harness-input"
#: Guest folder that receives the layer files.
GUEST_OUTPUT_DIR = "/harness-output"
#: Guest folder that holds one prefix per harness.
GUEST_PREFIX_ROOT = "/opt/harnesses"
#: Guest folder that holds the copies of the definitions during install.
GUEST_SOURCE_ROOT = "/opt/harness-src"
#: Guest folder of the generated command links.
GUEST_BIN_DIR = "/usr/local/bin"
#: Timeout of one harness install in seconds.
INSTALL_TIMEOUT_SECONDS = 1800

#: Exit codes the guest script uses to name the failed step.
EXIT_INSTALL_FAILED = 10
EXIT_NO_VERSIONS_FILE = 11
EXIT_COMMAND_TARGET_MISSING = 12
EXIT_COMMAND_CLASH = 13
EXIT_CHECK_FAILED = 14


def stage_definition(definition: HarnessDefinition, staging_dir: Path) -> Path:
    """Copy one definition folder into the staging folder.

    :param definition: Definition to copy.
    :param staging_dir: Folder that receives ``<name>/``; it must not
        hold that folder yet.
    :returns: The staged folder.
    :raises FileExistsError: When the target already exists.
    """
    target = staging_dir / definition.name
    shutil.copytree(definition.path, target)
    return target


def build_install_script(harness: SelectedHarness, key: str, arch: str) -> str:
    """Build the guest script that installs one harness and tars its layer.

    The script is pure text: the host runs it with
    ``msb exec ... -- sh -c <script>``. Every variable part is quoted.
    The script installs into the prefix, checks the harness, makes the
    command links, tars the layer into the output folder, and removes
    the prefix, the source copy, and the links afterwards, so the next
    harness starts clean and disk space is freed.

    :param harness: The harness to install, with its effective versions.
    :param key: Layer key; names the output files.
    :param arch: CPU architecture, passed as ``HARNESS_ARCH``.
    :returns: The script text.
    """
    definition = harness.definition
    name = shlex.quote(definition.name)
    quoted_key = shlex.quote(key)
    prefix = f"{GUEST_PREFIX_ROOT}/{definition.name}"
    source = f"{GUEST_SOURCE_ROOT}/{definition.name}"
    lines = [
        "set -eu",
        f"n={name}; key={quoted_key}",
        f"p={shlex.quote(prefix)}; src={shlex.quote(source)}",
        f'out={shlex.quote(GUEST_OUTPUT_DIR)}; log="$out/$key.log"',
        'rm -rf "$src" "$p"',
        f'mkdir -p {shlex.quote(GUEST_SOURCE_ROOT)} "$p"',
        f'cp -R {shlex.quote(f"{GUEST_INPUT_DIR}/{definition.name}")} "$src"',
        ': > "$log"',
        'cd "$src"',
    ]
    env_parts = [
        'HARNESS_NAME="$n"',
        'HARNESS_PREFIX="$p"',
        f"HARNESS_ARCH={shlex.quote(arch)}",
    ]
    for key_name, value in sorted(harness.version_env().items()):
        env_parts.append(f"{key_name}={shlex.quote(value)}")
    lines.append(f"env {' '.join(env_parts)} sh {shlex.quote(definition.install_file)}")
    lines[-1] += ' >>"$log" 2>&1 || exit 10'
    lines.extend(
        (
            '[ -f "$p/.harness/versions.json" ] || exit 11',
            'cp "$p/.harness/versions.json" "$out/$key.versions.json"',
        )
    )
    links = sorted(definition.commands.items())
    # Check every link before the first one is made, so a clash leaves
    # no partial set of links behind.
    for link, target in links:
        quoted_target = shlex.quote(f"{prefix}/{target}")
        quoted_link = shlex.quote(f"{GUEST_BIN_DIR}/{link}")
        lines.extend(
            (
                (
                    f'[ -e {quoted_target} ] || {{ echo "command {link}: '
                    f'{quoted_target} does not exist" >>"$log"; exit 12; }}'
                ),
                f"if [ -e {quoted_link} ] || [ -L {quoted_link} ]; then",
                (
                    f'    echo "command {link}: {quoted_link} exists in the base '
                    'image" >>"$log"; exit 13'
                ),
                "fi",
            )
        )
    for link, target in links:
        quoted_target = shlex.quote(f"{prefix}/{target}")
        quoted_link = shlex.quote(f"{GUEST_BIN_DIR}/{link}")
        lines.append(f"ln -s {quoted_target} {quoted_link}")
    if definition.check_command is not None:
        check_parts = [
            f"{name_}={shlex.quote(value)}"
            for name_, value in sorted(definition.env.items())
        ]
        check_parts += [shlex.quote(word) for word in definition.check_command]
        lines.append(f'env {" ".join(check_parts)} >>"$log" 2>&1 || exit 14')
    lines.append("cd /")
    tar_entries = [f"{GUEST_PREFIX_ROOT}/{definition.name}".removeprefix("/")]
    tar_entries += [f"{GUEST_BIN_DIR}/{link}".removeprefix("/") for link, _ in links]
    entries_quoted = " ".join(shlex.quote(entry) for entry in tar_entries)
    lines.extend(
        (
            (
                "tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner "
                f'-cf "$out/$key.tar.part" {entries_quoted}'
            ),
            'mv "$out/$key.tar.part" "$out/$key.tar"',
        )
    )
    if links:
        removals = " ".join(shlex.quote(f"{GUEST_BIN_DIR}/{link}") for link, _ in links)
        lines.append(f"rm -f {removals}")
    lines.append('rm -rf "$p" "$src"')
    return "\n".join(lines) + "\n"


def describe_exit_code(code: int) -> str:
    """Return a short text for an exit code of the guest script.

    :param code: Exit code of the ``msb exec`` call.
    :returns: A text that names the failed step.
    """
    return {
        EXIT_INSTALL_FAILED: "install.sh failed",
        EXIT_NO_VERSIONS_FILE: "install.sh did not write .harness/versions.json",
        EXIT_COMMAND_TARGET_MISSING: "a command target does not exist",
        EXIT_COMMAND_CLASH: "a command link exists in the base image",
        EXIT_CHECK_FAILED: "the check command failed",
    }.get(code, f"the installer step failed with exit code {code}")


def harness_installer_lock_path(
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the path of the host lock file of the harness installer.

    ``$XDG_STATE_HOME/agent-circus/harness-installer.lock`` when
    ``XDG_STATE_HOME`` is absolute, else below ``$HOME/.local/state``.

    :param environ: Environment mapping for the XDG lookup; defaults to
        :data:`os.environ`.
    :returns: Lock file path (not created).
    """
    env = os.environ if environ is None else environ
    state_home = env.get("XDG_STATE_HOME")
    if state_home and Path(state_home).is_absolute():
        base = Path(state_home)
    else:
        base = Path(env.get("HOME", str(Path.home()))) / ".local/state"
    return base / "agent-circus" / "harness-installer.lock"


@dataclass(frozen=True)
class LayerJob:
    """One harness layer that the installer builds.

    :ivar harness: The harness to install, with its effective versions.
    :ivar key: The layer key computed before the run.
    """

    harness: SelectedHarness
    key: str


def run_harness_installer(
    invoker: MsbInvoker,
    config: AgentCircusConfig,
    base_tag: str,
    arch: str,
    image_api_major: int,
    jobs: Sequence[LayerJob],
    cache: LayerCache,
    *,
    on_start: Callable[[LayerJob], None] | None = None,
    on_done: Callable[[LayerRecord], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[LayerRecord]:
    """Build the missing harness layers in one installer sandbox.

    The run holds a host lock, boots one sandbox from the stored base,
    and installs the jobs one after the other. Each harness gets its own
    guest script (see :func:`build_install_script`); a failed harness
    stops the run with its log, and layers that finished before it stay
    in the cache. The sandbox is removed when the run ends, also after a
    failure. On the sdk backend the boot, the list, the removal, and the
    install execs go through the gateway in one event loop; the cli
    backend keeps the binary invoker in worker threads.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param base_tag: msb tag of the stored base image.
    :param arch: CPU architecture of the base.
    :param image_api_major: Image-api major of the base.
    :param jobs: Layers to build, in order.
    :param cache: The layer cache; also provides the work folders.
    :param on_start: Called before each harness install.
    :param on_done: Called with the record of each finished layer.
    :param environ: Environment mapping for the lock path lookup;
        defaults to :data:`os.environ`.
    :returns: The records of the finished layers, in job order.
    :raises HarnessInstallError: When another installer run holds the
        lock, a definition changes during the run, the sandbox cannot be
        booted, or a harness install fails.
    """
    if not jobs:
        return []
    lock_path = harness_installer_lock_path(environ)
    try:
        with installer_lock(lock_path, description="agent-circus harness install"):
            gateway = create_gateway() if sdk_backend_selected() else None
            return run_async(
                _run_locked(
                    invoker,
                    gateway,
                    config,
                    base_tag,
                    arch,
                    image_api_major,
                    jobs,
                    cache,
                    on_start=on_start,
                    on_done=on_done,
                )
            )
    except InstallerError as error:
        raise HarnessInstallError(str(error)) from error


async def _boot_installer_sandbox(
    invoker: MsbInvoker,
    gateway: MsbGateway | None,
    config: AgentCircusConfig,
    cache: LayerCache,
    base_tag: str,
) -> None:
    """Boot the installer sandbox on the selected backend.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway, or ``None`` on the cli backend.
    :param config: Resolved agent-circus configuration.
    :param cache: The layer cache; provides the staged mounts.
    :param base_tag: msb tag of the stored base image.
    :raises HarnessInstallError: When the boot fails.
    """
    if gateway is not None:
        installer = config.harnesses.installer
        memory_mib = parse_size_mib(installer.memory)
        if memory_mib is None:
            raise HarnessInstallError(
                f"cannot parse the installer memory {installer.memory!r} as a size"
            )
        root_disk_kind, root_disk_size_mib = (
            parse_root_disk_spec(installer.root_disk)
            if installer.root_disk
            else (None, None)
        )
        try:
            await gateway.boot(
                INSTALLER_SANDBOX_NAME,
                image=base_tag,
                memory_mib=memory_mib,
                cpus=installer.cpus,
                mounts=[
                    (str(cache.staging_dir), GUEST_INPUT_DIR, True),
                    (str(cache.incoming_dir), GUEST_OUTPUT_DIR, False),
                ],
                network_mode=config.network.mode,
                init=None if config.sandbox.init == INIT_NONE else config.sandbox.init,
                root_disk_kind=root_disk_kind,
                root_disk_size_mib=root_disk_size_mib,
                trust_host_cas=config.network.trust_host_cas,
                workdir="/root",
            )
            return
        except ConfigurationError as error:
            raise HarnessInstallError(str(error)) from error
        except AgentCircusError as error:
            raise HarnessInstallError(
                f"cannot boot the installer sandbox {INSTALLER_SANDBOX_NAME}: {error}"
            ) from error
    try:
        await asyncio.to_thread(
            invoker.run,
            build_run_args(
                name=INSTALLER_SANDBOX_NAME,
                image=base_tag,
                memory=config.harnesses.installer.memory,
                cpus=config.harnesses.installer.cpus,
                root_disk=config.harnesses.installer.root_disk,
                mounts=[
                    (str(cache.staging_dir), f"{GUEST_INPUT_DIR}:ro"),
                    (str(cache.incoming_dir), GUEST_OUTPUT_DIR),
                ],
                net=config.network.mode,
                init=(
                    None if config.sandbox.init == INIT_NONE else config.sandbox.init
                ),
                trust_host_cas=config.network.trust_host_cas,
                workdir="/root",
            ),
        )
    except AgentCircusError as error:
        raise HarnessInstallError(
            f"cannot boot the installer sandbox {INSTALLER_SANDBOX_NAME}: {error}"
        ) from error


async def _remove_installer_sandbox(
    invoker: MsbInvoker, gateway: MsbGateway | None, *, check: bool = True
) -> None:
    """Remove the installer sandbox on the selected backend.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway, or ``None`` on the cli backend.
    :param check: Raise on failure instead of logging it.
    :raises HarnessInstallError: When *check* is set and the removal
        fails.
    """
    try:
        if gateway is not None:
            await gateway.remove(INSTALLER_SANDBOX_NAME, force=True)
        else:
            await asyncio.to_thread(
                invoker.run,
                build_remove_args(INSTALLER_SANDBOX_NAME, force=True),
                check=check,
            )
    except AgentCircusError as error:
        if not check:
            logger.debug(
                "Removing the installer sandbox %s failed: %s",
                INSTALLER_SANDBOX_NAME,
                error,
            )
            return
        raise HarnessInstallError(
            f"cannot remove the installer sandbox {INSTALLER_SANDBOX_NAME}: {error}"
        ) from error


async def _run_locked(
    invoker: MsbInvoker,
    gateway: MsbGateway | None,
    config: AgentCircusConfig,
    base_tag: str,
    arch: str,
    image_api_major: int,
    jobs: Sequence[LayerJob],
    cache: LayerCache,
    *,
    on_start: Callable[[LayerJob], None] | None,
    on_done: Callable[[LayerRecord], None] | None,
) -> list[LayerRecord]:
    """Run the installs while the host lock is held.

    The boot, the list, the removal, and the install execs go through
    the gateway on the sdk backend and through the binary invoker in
    worker threads on the cli backend.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway, or ``None`` on the cli backend.
    :param config: Resolved agent-circus configuration.
    :param base_tag: msb tag of the stored base image.
    :param arch: CPU architecture of the base.
    :param image_api_major: Image-api major of the base.
    :param jobs: Layers to build, in order.
    :param cache: The layer cache; also provides the work folders.
    :param on_start: Called before each harness install.
    :param on_done: Called with the record of each finished layer.
    :returns: The records of the finished layers, in job order.
    :raises HarnessInstallError: When a definition changes during the
        run, the sandbox cannot be booted, or a harness install fails.
    """
    cache.reset_work_dirs()
    try:
        # The key is computed again from the staged folder: a definition
        # that changes between the key computation and the install would
        # produce a layer that no longer matches its key.
        for job in jobs:
            staged = stage_definition(job.harness.definition, cache.staging_dir)
            actual = compute_layer_key(
                staged,
                job.harness.name,
                job.harness.versions,
                image_api_major,
                arch,
            )
            if actual != job.key:
                raise HarnessInstallError(
                    f"The harness definition {job.harness.name} changed during "
                    "the install. Run the command again."
                )
        await _remove_leftover_sandbox(invoker, gateway)
        await _boot_installer_sandbox(invoker, gateway, config, cache, base_tag)
        records: list[LayerRecord] = []
        try:
            for job in jobs:
                if on_start is not None:
                    on_start(job)
                started = time.monotonic()
                script = build_install_script(job.harness, job.key, arch)
                try:
                    if gateway is not None:
                        outcome = await gateway.exec(
                            INSTALLER_SANDBOX_NAME,
                            ["sh", "-c", script],
                            workdir="/root",
                            timeout=INSTALL_TIMEOUT_SECONDS,
                            check=False,
                        )
                    else:
                        outcome = _exec_outcome(
                            await asyncio.to_thread(
                                invoker.run,
                                build_exec_args(
                                    INSTALLER_SANDBOX_NAME,
                                    ["sh", "-c", script],
                                    workdir="/root",
                                    tty=None,
                                ),
                                timeout=INSTALL_TIMEOUT_SECONDS,
                                check=False,
                            )
                        )
                except MsbCommandError as error:
                    raise _install_failed(job, cache, None, error) from error
                if outcome.exit_code != 0:
                    raise _install_failed(job, cache, outcome, None)
                seconds = time.monotonic() - started
                record = cache.accept(
                    job.key,
                    job.harness.name,
                    job.harness.versions,
                    image_api_major,
                    arch,
                    seconds=seconds,
                )
                if on_done is not None:
                    on_done(record)
                records.append(record)
        finally:
            cache.reset_work_dirs()
        return records
    finally:
        try:
            await _remove_installer_sandbox(invoker, gateway, check=False)
        except HarnessInstallError as error:
            logger.debug(
                "Removing the installer sandbox %s failed: %s",
                INSTALLER_SANDBOX_NAME,
                error,
            )


async def _remove_leftover_sandbox(
    invoker: MsbInvoker, gateway: MsbGateway | None
) -> None:
    """Remove an installer sandbox left behind by a dead run.

    The caller holds the installer lock, so a leftover sandbox cannot
    belong to a live run.

    :param invoker: Invoker bound to the resolved msb binary (cli
        backend).
    :param gateway: SDK gateway, or ``None`` on the cli backend.
    :raises HarnessInstallError: When the sandbox list or the removal
        fails.
    """
    if gateway is not None:
        try:
            sandboxes = await gateway.list_sandboxes(running_only=False)
        except AgentCircusError as error:
            raise HarnessInstallError(str(error)) from error
    else:
        try:
            result = await asyncio.to_thread(
                invoker.run, build_list_args(running_only=False)
            )
        except AgentCircusError as error:
            raise HarnessInstallError(str(error)) from error
        sandboxes = parse_sandbox_list_output(result.stdout)
    if not any(s.name == INSTALLER_SANDBOX_NAME for s in sandboxes):
        return
    try:
        await _remove_installer_sandbox(invoker, gateway, check=True)
    except AgentCircusError as error:
        raise HarnessInstallError(
            f"cannot remove the leftover installer sandbox "
            f"{INSTALLER_SANDBOX_NAME}: {error}"
        ) from error


def _install_failed(
    job: LayerJob,
    cache: LayerCache,
    result: Any,
    error: MsbCommandError | None,
) -> HarnessInstallError:
    """Build the error for a failed harness install.

    The install log of the harness, when the guest wrote one, is moved
    into the cache so the user can read it after the run.

    :param job: The failed job.
    :param cache: The layer cache.
    :param result: The completed exec call, or ``None`` when the call
        itself failed (for example a timeout).
    :param error: The raised msb error, or ``None``.
    :returns: The error to raise.
    """
    code = (
        (result.exit_code if isinstance(result, ExecOutcome) else result.returncode)
        if result is not None
        else None
    )
    incoming_log = cache.incoming_dir / f"{job.key}.log"
    log_path: Path | None = None
    detail = ""
    if incoming_log.is_file():
        cache.root.mkdir(parents=True, exist_ok=True)
        log_path = cache.log_path(job.key)
        os.replace(incoming_log, log_path)
    elif result is not None:
        stderr = (result.stderr or "").strip()
        if stderr:
            detail = f" Last stderr lines: ...{stderr[-2000:]}"
    reason = (
        f"the msb exec failed ({error})"
        if error is not None
        else describe_exit_code(int(code or 0))
    )
    return HarnessInstallError(
        f"Installing harness {job.harness.name} failed: {reason}.{detail}",
        log_path=log_path,
    )


def install_layers(
    invoker: MsbInvoker,
    config: AgentCircusConfig,
    harnesses: Sequence[SelectedHarness],
    base: StoredBase,
    cache: LayerCache,
    blob_cache: BlobCache,
    *,
    refresh: bool = False,
    tar_dir: Path | None = None,
    progress: Callable[[str], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, LayerRecord]:
    """Install the layers of the given harnesses when they are missing.

    The shared layer step of ``harness install`` and the composite
    preparation: compute each layer key, keep a cached layer unless
    *refresh* is set, load the base into msb when anything is missing,
    and run the installer for the missing layers.

    :param invoker: Invoker bound to the resolved msb binary.
    :param config: Resolved agent-circus configuration.
    :param harnesses: Harnesses to install, in any order.
    :param base: The stored base image.
    :param cache: The layer cache.
    :param blob_cache: Blob cache that holds the base blobs.
    :param refresh: Build the layers again, also when they are cached.
    :param tar_dir: Directory for the temporary base archive; ``None``
        uses the environment-based default.
    :param progress: Called with finished progress lines.
    :param environ: Environment mapping for the lock path lookup;
        defaults to :data:`os.environ`.
    :returns: The layer record of every given harness, keyed by name, in
        name order (cached and newly installed).
    :raises HarnessError: When a harness does not support the base
        image-api or a key cannot be computed.
    :raises HarnessInstallError: When an install fails.
    :raises OciError: When the base cannot be loaded.
    :raises MsbCommandError: When an msb call fails.
    """

    def report(line: str) -> None:
        if progress is not None:
            progress(line)

    for selected in harnesses:
        if not selected.definition.supports_image_api(base.image_api):
            raise HarnessError(
                f"harness {selected.name} needs base image-api "
                f"{selected.definition.image_api} or newer in the same major, "
                f"but the base has {base.image_api}."
            )
    jobs: list[LayerJob] = []
    records: dict[str, LayerRecord] = {}
    for selected in sorted(harnesses, key=lambda entry: entry.name):
        key = compute_layer_key(
            selected.definition.path,
            selected.name,
            selected.versions,
            base.image_api.major,
            base.arch,
        )
        if not refresh:
            record = cache.get(key)
            if record is not None:
                records[selected.name] = record
                report(f"{selected.name}: cached ({key[:12]})")
                continue
        jobs.append(LayerJob(harness=selected, key=key))
    if jobs:
        base_tag = ensure_base_loaded(
            invoker, base, blob_cache, image_tar_dir(tar_dir, environ)
        )
        installed = run_harness_installer(
            invoker,
            config,
            base_tag,
            base.arch,
            base.image_api.major,
            jobs,
            cache,
            on_start=lambda job: report(f"{job.harness.name}: installing ..."),
            on_done=lambda record: report(
                f"{record.harness}: installed in {record.seconds:.0f} s, "
                f"{record.size / (1024 * 1024):.1f} MiB ({record.key[:12]})"
            ),
            environ=environ,
        )
        for record in installed:
            records[record.harness] = record
    return {name: records[name] for name in sorted(records)}
